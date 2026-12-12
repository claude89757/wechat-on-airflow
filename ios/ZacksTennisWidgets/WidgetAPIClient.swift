import Foundation

/// Lightweight, low-memory (<30MB safe) network client for `ZacksTennisWidgets`.
/// Shares `KeychainSessionStore` + deadlock-free `AuthSessionCoordinator` with the main App.
final class WidgetAPIClient: Sendable {
    private let config: AppConfig
    private let coordinator: AuthSessionCoordinator

    init(config: AppConfig = .load()) {
        self.config = config
        let store = KeychainSessionStore(
            accessGroup: config.keychainAccessGroup,
            legacyAccessGroup: config.appGroupID
        )
        self.coordinator = AuthSessionCoordinator(
            store: store,
            appGroupID: config.appGroupID
        )
    }

    func fetchSummary() async -> WidgetFetchResult {
        guard let session = await coordinator.currentSession() else {
            return .signedOut
        }
        switch await requestSummary(accessToken: session.accessToken) {
        case .loaded(let summary):
            return .loaded(summary)
        case .unavailable:
            return .unavailable
        case .unauthorized:
            break
        }

        // Retry once after single-flight + cross-process locked refresh on 401.
        do {
            let refreshed = try await coordinator.refreshIfNeeded(
                failingAccessToken: session.accessToken,
                shouldClearSessionOnError: Self.isUnauthorizedError
            ) { current in
                try await self.performRawRefresh(current: current)
            }
            switch await requestSummary(accessToken: refreshed.accessToken) {
            case .loaded(let summary):
                return .loaded(summary)
            case .unauthorized:
                return .signedOut
            case .unavailable:
                return .unavailable
            }
        } catch {
            if Self.isUnauthorizedError(error) || (error as? AuthCoordinatorError) == .unauthenticated {
                return .signedOut
            }
            // Transient offline / 5xx / cross-process lock timeout must NOT falsely show signed out.
            return .unavailable
        }
    }

    private enum SummaryAttempt {
        case loaded(WidgetSummaryResponse)
        case unauthorized
        case unavailable
    }

    private enum WidgetRefreshError: Error {
        case unauthorized
        case unavailable
    }

    private static func isUnauthorizedError(_ error: Error) -> Bool {
        if let refreshErr = error as? WidgetRefreshError, case .unauthorized = refreshErr {
            return true
        }
        return false
    }

    private func requestSummary(accessToken: String) async -> SummaryAttempt {
        let url = config.apiBaseURL
            .appending(component: "api")
            .appending(component: "ios")
            .appending(component: "widget")
            .appending(component: "summary")
        var request = URLRequest(url: url)
        request.httpMethod = "GET"
        request.timeoutInterval = 10
        request.setValue("application/json", forHTTPHeaderField: "Accept")
        request.setValue("Bearer \(accessToken)", forHTTPHeaderField: "Authorization")

        guard let (data, response) = try? await URLSession.shared.data(for: request),
              let http = response as? HTTPURLResponse else {
            return .unavailable
        }
        if http.statusCode == 401 {
            return .unauthorized
        }
        guard (200 ..< 300).contains(http.statusCode),
              let decoded = try? JSONDecoder().decode(WidgetSummaryResponse.self, from: data) else {
            return .unavailable
        }
        return .loaded(decoded)
    }

    private func performRawRefresh(current: StoredAuthSession) async throws -> AuthSessionResponse {
        struct RefreshBody: Encodable {
            let refreshToken: String
            let deviceId: String
        }
        let url = config.apiBaseURL
            .appending(component: "api")
            .appending(component: "ios")
            .appending(component: "auth")
            .appending(component: "refresh")
        var request = URLRequest(url: url)
        request.httpMethod = "POST"
        request.timeoutInterval = 10
        request.setValue("application/json", forHTTPHeaderField: "Content-Type")
        request.httpBody = try JSONEncoder().encode(
            RefreshBody(refreshToken: current.refreshToken, deviceId: current.deviceId)
        )

        let (data, response): (Data, URLResponse)
        do {
            (data, response) = try await URLSession.shared.data(for: request)
        } catch {
            throw WidgetRefreshError.unavailable
        }
        guard let http = response as? HTTPURLResponse else {
            throw WidgetRefreshError.unavailable
        }
        if http.statusCode == 401 {
            throw WidgetRefreshError.unauthorized
        }
        guard (200 ..< 300).contains(http.statusCode),
              let decoded = try? JSONDecoder().decode(AuthSessionResponse.self, from: data) else {
            throw WidgetRefreshError.unavailable
        }
        return decoded
    }
}

enum WidgetFetchResult: Equatable, Sendable {
    case signedOut
    case loaded(WidgetSummaryResponse)
    case unavailable
}
