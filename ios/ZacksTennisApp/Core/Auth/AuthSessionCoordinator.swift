import Darwin
import Foundation

/// Serializes refresh-token rotation across both the main App and WidgetKit Extension
/// via an App Group POSIX file lock so concurrent refreshes never invalidate the family.
actor AuthSessionCoordinator {
    private let store: any SessionStoring
    private let lockFileURL: URL

    init(store: any SessionStoring, appGroupID: String, fileManager: FileManager = .default) {
        self.store = store
        let dir = fileManager.containerURL(forSecurityApplicationGroupIdentifier: appGroupID)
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
        store.saveSession(session)
    }

    func clearSession() {
        store.clearSession()
    }

    func refreshIfNeeded(
        failingAccessToken: String?,
        performRefresh: @Sendable (StoredAuthSession) async throws -> AuthSessionResponse
    ) async throws -> StoredAuthSession {
        let fd = acquireCrossProcessLock()
        defer { releaseCrossProcessLock(fd) }

        guard let latest = store.loadSession() else {
            throw APIError.serverError(statusCode: 401, message: "请先通过 Apple 账号登录")
        }
        // Another process (e.g. Widget) already rotated the session while we waited on the lock.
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
            store.saveSession(updated)
            return updated
        } catch let apiError as APIError {
            if case .serverError(let code, _) = apiError, code == 401 {
                store.clearSession()
            }
            throw apiError
        }
    }

    private func acquireCrossProcessLock() -> Int32 {
        let dir = lockFileURL.deletingLastPathComponent()
        try? FileManager.default.createDirectory(at: dir, withIntermediateDirectories: true)
        let fd = open(lockFileURL.path, O_CREAT | O_RDWR, 0o600)
        if fd >= 0 {
            flock(fd, LOCK_EX)
        }
        return fd
    }

    private func releaseCrossProcessLock(_ fd: Int32) {
        if fd >= 0 {
            flock(fd, LOCK_UN)
            close(fd)
        }
    }
}
