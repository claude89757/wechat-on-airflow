import Foundation

enum APIError: LocalizedError, Equatable, Sendable {
    case invalidURL
    case serverError(statusCode: Int, message: String)
    case decodingFailed
    case networkUnavailable(String)

    var errorDescription: String? {
        switch self {
        case .invalidURL:
            return "接口地址配置无效，请检查设置。"
        case .serverError(_, let message):
            return message
        case .decodingFailed:
            return "服务器返回的数据格式异常，请稍后重试。"
        case .networkUnavailable(let detail):
            return detail.isEmpty ? "网络连接异常，请检查网络后重试。" : detail
        }
    }
}

private struct ServerErrorEnvelope: Decodable {
    let error: String?
}

private struct EmptyResponse: Decodable {}

protocol TennisAPIClient: Sendable {
    func fetchBootstrap() async throws -> IosBootstrapResponse
    func fetchVenueSlots(venueID: String) async throws -> VenueSlotsResponse
    func signInWithApple(
        payload: AppleSignInPayload,
        deviceID: String
    ) async throws -> AuthSessionResponse
    func logout() async throws
    func deleteAccount(authorizationCode: String?) async throws -> DeleteAccountResponse
    func registerAPNsDevice(
        deviceID: String,
        apnsToken: String,
        apnsEnvironment: String,
        appVersion: String,
        iosVersion: String,
        notificationsAuthorized: Bool
    ) async throws
    func updatePreferences(_ preferences: UserPreferences) async throws -> UserPreferences
    func sendSelfTestPush() async throws -> SelfTestPushResponse
    func fetchSubscriptions() async throws -> SubscriptionsListResponse
    func createSubscription(_ payload: CreateSubscriptionPayload) async throws -> IosSubscriptionItem
    func deleteSubscription(id: String) async throws
    func updateDatePauses(action: String, dates: [String]) async throws -> DatePausesResponse
    func fetchAlertHistory() async throws -> AlertHistoryResponse
    func verifyAppleTransaction(jwsRepresentation: String) async throws -> VerifyIapResponse
}

final class URLSessionTennisAPIClient: TennisAPIClient, Sendable {
    private let baseURL: URL
    private let session: URLSession
    private let authCoordinator: AuthSessionCoordinator?

    init(
        baseURL: URL,
        session: URLSession = .shared,
        authCoordinator: AuthSessionCoordinator? = nil
    ) {
        self.baseURL = baseURL
        self.session = session
        self.authCoordinator = authCoordinator
    }

    func fetchBootstrap() async throws -> IosBootstrapResponse {
        try await send(method: "GET", path: "api/ios/bootstrap", authMode: .optional)
    }

    func fetchVenueSlots(venueID: String) async throws -> VenueSlotsResponse {
        guard let encoded = venueID.addingPercentEncoding(withAllowedCharacters: .urlPathAllowed) else {
            throw APIError.invalidURL
        }
        return try await send(method: "GET", path: "api/ios/venues/\(encoded)/slots", authMode: .none)
    }

    func signInWithApple(
        payload: AppleSignInPayload,
        deviceID: String
    ) async throws -> AuthSessionResponse {
        struct Body: Encodable {
            let identityToken: String
            let rawNonce: String
            let authorizationCode: String?
            let deviceId: String
        }
        return try await send(
            method: "POST",
            path: "api/ios/auth/apple",
            body: Body(
                identityToken: payload.identityToken,
                rawNonce: payload.rawNonce,
                authorizationCode: payload.authorizationCode,
                deviceId: deviceID
            ),
            authMode: .none
        )
    }

    func logout() async throws {
        let _: EmptyResponse = try await send(
            method: "POST",
            path: "api/ios/auth/logout",
            authMode: .required
        )
    }

    func deleteAccount(authorizationCode: String?) async throws -> DeleteAccountResponse {
        struct Body: Encodable {
            let confirm: Bool
            let authorizationCode: String?
        }
        return try await send(
            method: "DELETE",
            path: "api/ios/account",
            body: Body(confirm: true, authorizationCode: authorizationCode),
            authMode: .required
        )
    }

    func registerAPNsDevice(
        deviceID: String,
        apnsToken: String,
        apnsEnvironment: String,
        appVersion: String,
        iosVersion: String,
        notificationsAuthorized: Bool
    ) async throws {
        struct Body: Encodable {
            let deviceId: String
            let apnsToken: String
            let apnsEnvironment: String
            let appVersion: String
            let iosVersion: String
            let notificationsAuthorized: Bool
        }
        let _: EmptyResponse = try await send(
            method: "PUT",
            path: "api/ios/devices/apns",
            body: Body(
                deviceId: deviceID,
                apnsToken: apnsToken,
                apnsEnvironment: apnsEnvironment,
                appVersion: appVersion,
                iosVersion: iosVersion,
                notificationsAuthorized: notificationsAuthorized
            ),
            authMode: .required
        )
    }

    func updatePreferences(_ preferences: UserPreferences) async throws -> UserPreferences {
        try await send(
            method: "PATCH",
            path: "api/ios/preferences",
            body: preferences,
            authMode: .required
        )
    }

    func sendSelfTestPush() async throws -> SelfTestPushResponse {
        try await send(method: "POST", path: "api/ios/push/test", authMode: .required)
    }

    func fetchSubscriptions() async throws -> SubscriptionsListResponse {
        try await send(method: "GET", path: "api/ios/subscriptions", authMode: .required)
    }

    func createSubscription(_ payload: CreateSubscriptionPayload) async throws -> IosSubscriptionItem {
        let wrapped: CreateSubscriptionResponse = try await send(
            method: "POST",
            path: "api/ios/subscriptions",
            body: payload,
            authMode: .required
        )
        return wrapped.subscription
    }

    func deleteSubscription(id: String) async throws {
        guard let encoded = id.addingPercentEncoding(withAllowedCharacters: .urlPathAllowed) else {
            throw APIError.invalidURL
        }
        let _: EmptyResponse = try await send(
            method: "DELETE",
            path: "api/ios/subscriptions/\(encoded)",
            authMode: .required
        )
    }

    func updateDatePauses(action: String, dates: [String]) async throws -> DatePausesResponse {
        struct Body: Encodable {
            let action: String
            let dates: [String]
        }
        return try await send(
            method: "POST",
            path: "api/ios/notification-pauses",
            body: Body(action: action, dates: dates),
            authMode: .required
        )
    }

    func fetchAlertHistory() async throws -> AlertHistoryResponse {
        try await send(method: "GET", path: "api/ios/alerts/history", authMode: .required)
    }

    func verifyAppleTransaction(jwsRepresentation: String) async throws -> VerifyIapResponse {
        struct Body: Encodable {
            let signedTransactionInfo: String
        }
        return try await send(
            method: "POST",
            path: "api/ios/iap/verify",
            body: Body(signedTransactionInfo: jwsRepresentation),
            authMode: .required
        )
    }

    private enum AuthMode {
        case none
        case optional
        case required
    }

    private func send<T: Decodable>(
        method: String,
        path: String,
        authMode: AuthMode
    ) async throws -> T {
        try await execute(method: method, path: path, encodedBody: nil, authMode: authMode)
    }

    private func send<T: Decodable, B: Encodable>(
        method: String,
        path: String,
        body: B,
        authMode: AuthMode
    ) async throws -> T {
        let encoded = try JSONEncoder().encode(body)
        return try await execute(method: method, path: path, encodedBody: encoded, authMode: authMode)
    }

    private func execute<T: Decodable>(
        method: String,
        path: String,
        encodedBody: Data?,
        authMode: AuthMode,
        allowRefreshRetry: Bool = true
    ) async throws -> T {
        let sessionSnapshot: StoredAuthSession?
        if authMode != .none {
            sessionSnapshot = await authCoordinator?.currentSession()
        } else {
            sessionSnapshot = nil
        }
        if authMode == .required && sessionSnapshot == nil {
            throw APIError.serverError(statusCode: 401, message: "请先通过 Apple 账号登录")
        }

        let endpoint = baseURL.appending(path: path)
        var request = URLRequest(url: endpoint)
        request.httpMethod = method
        request.timeoutInterval = 15
        request.setValue("application/json", forHTTPHeaderField: "Accept")
        if let encodedBody {
            request.httpBody = encodedBody
            request.setValue("application/json", forHTTPHeaderField: "Content-Type")
        }
        if let token = sessionSnapshot?.accessToken {
            request.setValue("Bearer \(token)", forHTTPHeaderField: "Authorization")
        }

        let data: Data
        let response: URLResponse
        do {
            (data, response) = try await session.data(for: request)
        } catch {
            throw APIError.networkUnavailable("无法连接场馆服务，请稍后下拉重试。")
        }

        guard let http = response as? HTTPURLResponse else {
            throw APIError.networkUnavailable("响应无效，请稍后重试。")
        }

        if http.statusCode == 401,
           allowRefreshRetry,
           let coordinator = authCoordinator,
           let failingToken = sessionSnapshot?.accessToken {
            do {
                _ = try await coordinator.refreshIfNeeded(failingAccessToken: failingToken) { current in
                    try await self.performRawRefresh(current: current)
                }
                return try await execute(
                    method: method,
                    path: path,
                    encodedBody: encodedBody,
                    authMode: authMode,
                    allowRefreshRetry: false
                )
            } catch {
                if authMode == .optional {
                    return try await execute(
                        method: method,
                        path: path,
                        encodedBody: encodedBody,
                        authMode: .none,
                        allowRefreshRetry: false
                    )
                }
                throw error
            }
        }

        guard (200 ..< 300).contains(http.statusCode) else {
            let envelope = try? JSONDecoder().decode(ServerErrorEnvelope.self, from: data)
            let fallback = http.statusCode == 503
                ? "场馆巡检服务暂时不可用，请稍后重试。"
                : "请求失败（HTTP \(http.statusCode)）。"
            throw APIError.serverError(statusCode: http.statusCode, message: envelope?.error ?? fallback)
        }

        if T.self == EmptyResponse.self {
            return EmptyResponse() as! T
        }
        do {
            return try JSONDecoder().decode(T.self, from: data)
        } catch {
            throw APIError.decodingFailed
        }
    }

    private func performRawRefresh(current: StoredAuthSession) async throws -> AuthSessionResponse {
        struct RefreshBody: Encodable {
            let refreshToken: String
            let deviceId: String
        }
        return try await send(
            method: "POST",
            path: "api/ios/auth/refresh",
            body: RefreshBody(refreshToken: current.refreshToken, deviceId: current.deviceId),
            authMode: .none
        )
    }
}
