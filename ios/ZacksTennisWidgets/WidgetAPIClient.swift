import Darwin
import Foundation

/// Lightweight, low-memory (<30MB safe) network client for `ZacksTennisWidgets`.
/// Reads the shared App Group Keychain session and serializes token refreshes via the same POSIX lock.
final class WidgetAPIClient: Sendable {
    private let config: AppConfig
    private let store: KeychainSessionStore
    private let lockFileURL: URL

    init(config: AppConfig = .load(), fileManager: FileManager = .default) {
        self.config = config
        self.store = KeychainSessionStore(accessGroup: config.appGroupID)
        let dir = fileManager.containerURL(forSecurityApplicationGroupIdentifier: config.appGroupID)
            ?? fileManager.urls(for: .cachesDirectory, in: .userDomainMask).first
            ?? fileManager.temporaryDirectory
        self.lockFileURL = dir.appending(path: "zacks_ios_refresh.lock")
    }

    func fetchSummary() async -> WidgetFetchResult {
        guard let session = store.loadSession() else {
            return .signedOut
        }
        if let summary = await requestSummary(accessToken: session.accessToken) {
            return summary
        }
        // Retry once after cross-process locked refresh on 401.
        guard let refreshed = await refreshSession(failingToken: session.accessToken) else {
            return .signedOut
        }
        return await requestSummary(accessToken: refreshed.accessToken) ?? .unavailable
    }

    private func requestSummary(accessToken: String) async -> WidgetFetchResult? {
        var request = URLRequest(url: config.apiBaseURL.appending(path: "api/ios/widget/summary"))
        request.httpMethod = "GET"
        request.timeoutInterval = 10
        request.setValue("application/json", forHTTPHeaderField: "Accept")
        request.setValue("Bearer \(accessToken)", forHTTPHeaderField: "Authorization")

        guard let (data, response) = try? await URLSession.shared.data(for: request),
              let http = response as? HTTPURLResponse else {
            return .unavailable
        }
        if http.statusCode == 401 {
            return nil
        }
        guard (200 ..< 300).contains(http.statusCode),
              let decoded = try? JSONDecoder().decode(WidgetSummaryResponse.self, from: data) else {
            return .unavailable
        }
        return .loaded(decoded)
    }

    private func refreshSession(failingToken: String) async -> StoredAuthSession? {
        let dir = lockFileURL.deletingLastPathComponent()
        try? FileManager.default.createDirectory(at: dir, withIntermediateDirectories: true)
        let fd = open(lockFileURL.path, O_CREAT | O_RDWR, 0o600)
        if fd >= 0 { flock(fd, LOCK_EX) }
        defer {
            if fd >= 0 {
                flock(fd, LOCK_UN)
                close(fd)
            }
        }

        guard let latest = store.loadSession() else { return nil }
        if latest.accessToken != failingToken {
            return latest
        }

        struct RefreshBody: Encodable {
            let refreshToken: String
            let deviceId: String
        }
        var request = URLRequest(url: config.apiBaseURL.appending(path: "api/ios/auth/refresh"))
        request.httpMethod = "POST"
        request.timeoutInterval = 10
        request.setValue("application/json", forHTTPHeaderField: "Content-Type")
        request.httpBody = try? JSONEncoder().encode(
            RefreshBody(refreshToken: latest.refreshToken, deviceId: latest.deviceId)
        )

        guard let (data, response) = try? await URLSession.shared.data(for: request),
              let http = response as? HTTPURLResponse,
              (200 ..< 300).contains(http.statusCode),
              let decoded = try? JSONDecoder().decode(AuthSessionResponse.self, from: data) else {
            return nil
        }
        let updated = StoredAuthSession(
            accessToken: decoded.accessToken,
            refreshToken: decoded.refreshToken,
            userId: decoded.user.userId,
            deviceId: latest.deviceId
        )
        store.saveSession(updated)
        return updated
    }
}

enum WidgetFetchResult: Equatable, Sendable {
    case signedOut
    case loaded(WidgetSummaryResponse)
    case unavailable
}
