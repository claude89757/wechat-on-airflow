import Darwin
import Foundation

/// Serializes refresh-token rotation both within the current process (single-flight Task)
/// and across App + WidgetKit processes (non-blocking POSIX `flock` with async backoff),
/// preventing actor-reentrancy self-deadlocks and cooperative-pool starvation.
actor AuthSessionCoordinator {
    private let store: any SessionStoring
    private let lockFileURL: URL
    private var inFlightRefresh: Task<StoredAuthSession, Error>?
    private var inFlightGeneration: UInt64 = 0
    private var sessionEpoch: UInt64 = 0

    init(store: any SessionStoring, appGroupID: String, lockDirectoryURL: URL? = nil) {
        self.store = store
        let fileManager = FileManager.default
        let dir = lockDirectoryURL
            ?? fileManager.containerURL(forSecurityApplicationGroupIdentifier: appGroupID)
            ?? fileManager.urls(for: .cachesDirectory, in: .userDomainMask).first
            ?? fileManager.temporaryDirectory
        self.lockFileURL = dir.appending(path: "zacks_ios_refresh.lock")
    }

    func currentSession() -> StoredAuthSession? {
        store.loadSession()
    }

    func deviceID() -> String {
        store.loadOrCreateDeviceID()
    }

    func saveSession(_ session: StoredAuthSession) {
        sessionEpoch &+= 1
        inFlightRefresh?.cancel()
        inFlightRefresh = nil
        store.saveSession(session)
    }

    func clearSession() {
        sessionEpoch &+= 1
        inFlightRefresh?.cancel()
        inFlightRefresh = nil
        store.clearSession()
    }

    private func commitRefreshedSession(
        _ updated: StoredAuthSession,
        expectedEpoch: UInt64,
        expectedRefreshToken: String
    ) throws -> StoredAuthSession {
        guard sessionEpoch == expectedEpoch, !Task.isCancelled else {
            throw CancellationError()
        }
        // Cross-process guard: ensure another process (Main App / Widget) did not sign out
        // or switch accounts while this refresh request was in flight.
        guard store.loadSession()?.refreshToken == expectedRefreshToken else {
            throw CancellationError()
        }
        store.saveSession(updated)
        return updated
    }

    private func clearSessionIfEpochMatches(
        _ expectedEpoch: UInt64,
        expectedRefreshToken: String
    ) {
        guard sessionEpoch == expectedEpoch else { return }
        guard store.loadSession()?.refreshToken == expectedRefreshToken else { return }
        store.clearSession()
    }

    func refreshIfNeeded(
        failingAccessToken: String?,
        shouldClearSessionOnError: @escaping @Sendable (Error) -> Bool = { error in
            if let nsErr = error as NSError?, nsErr.domain == "zacks.http.401" {
                return true
            }
            return false
        },
        performRefresh: @escaping @Sendable (StoredAuthSession) async throws -> AuthSessionResponse
    ) async throws -> StoredAuthSession {
        if let existing = inFlightRefresh {
            return try await existing.value
        }

        let startEpoch = sessionEpoch
        inFlightGeneration &+= 1
        let myGeneration = inFlightGeneration

        let task = Task<StoredAuthSession, Error> { [store, lockFileURL] in
            let lockResult = await Self.acquireCrossProcessLockAsync(at: lockFileURL)
            if case .timedOut = lockResult {
                throw AuthCoordinatorError.lockTimeout
            }
            defer {
                if case .acquired(let fd) = lockResult {
                    Self.releaseCrossProcessLock(fd)
                }
            }

            try Task.checkCancellation()
            guard let latest = store.loadSession() else {
                throw AuthCoordinatorError.unauthenticated
            }
            // Another process (e.g. Widget) or concurrent task already rotated the session.
            if let failingAccessToken, latest.accessToken != failingAccessToken {
                return latest
            }

            do {
                let response = try await performRefresh(latest)
                let updated = StoredAuthSession(
                    accessToken: response.accessToken,
                    refreshToken: response.refreshToken,
                    userId: response.user.userId,
                    deviceId: latest.deviceId
                )
                return try self.commitRefreshedSession(
                    updated,
                    expectedEpoch: startEpoch,
                    expectedRefreshToken: latest.refreshToken
                )
            } catch {
                if shouldClearSessionOnError(error) {
                    self.clearSessionIfEpochMatches(
                        startEpoch,
                        expectedRefreshToken: latest.refreshToken
                    )
                }
                throw error
            }
        }
        inFlightRefresh = task
        defer {
            if inFlightGeneration == myGeneration {
                inFlightRefresh = nil
            }
        }
        return try await task.value
    }

    private enum CrossProcessLockResult: Sendable {
        case acquired(Int32)
        case unavailable
        case timedOut
    }

    private static func acquireCrossProcessLockAsync(at lockFileURL: URL) async -> CrossProcessLockResult {
        let dir = lockFileURL.deletingLastPathComponent()
        try? FileManager.default.createDirectory(at: dir, withIntermediateDirectories: true)
        let fd = open(lockFileURL.path, O_CREAT | O_RDWR, 0o600)
        guard fd >= 0 else { return .unavailable }

        // Non-blocking lock retry loop (up to ~12s, covering 10s widget refresh timeout)
        // so Swift's cooperative pool is never blocked and concurrent processes never run unlocked.
        let deadline = Date().addingTimeInterval(12.0)
        while flock(fd, LOCK_EX | LOCK_NB) != 0 {
            let err = errno
            if Task.isCancelled {
                close(fd)
                return .timedOut
            }
            if err != EWOULDBLOCK {
                close(fd)
                return .unavailable
            }
            if Date() >= deadline {
                close(fd)
                return .timedOut
            }
            try? await Task.sleep(for: .milliseconds(40))
        }
        return .acquired(fd)
    }

    private static func releaseCrossProcessLock(_ fd: Int32) {
        if fd >= 0 {
            flock(fd, LOCK_UN)
            close(fd)
        }
    }
}

enum AuthCoordinatorError: LocalizedError, Equatable, Sendable {
    case unauthenticated
    case lockTimeout

    var errorDescription: String? {
        switch self {
        case .unauthenticated:
            return "请先通过 Apple 账号登录"
        case .lockTimeout:
            return "正在同步登录状态，请稍后重试。"
        }
    }
}
