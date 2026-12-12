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
    let detail: String?

    var bestMessage: String? {
        if let error, !error.isEmpty { return error }
        if let detail, !detail.isEmpty { return detail }
        return nil
    }
}

private struct EmptyResponse: Decodable {}

protocol TennisAPIClient: Sendable {
    func fetchBootstrap() async throws -> IosBootstrapResponse
    func fetchBootstrap(city: String?, sport: String?) async throws -> IosBootstrapResponse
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

    func fetchCatalog() async throws -> CatalogPayload
    func fetchVenueRequests(
        status: String?,
        city: String?,
        sport: String?,
        mine: Bool,
        query: String?
    ) async throws -> VenueRequestsResponse
    func fetchSimilarVenueRequests(
        query: String,
        city: String?,
        sport: String?
    ) async throws -> [SimilarVenueRequestMatch]
    func fetchVenueRequestDetail(id: String) async throws -> VenueRequestDetailResponse
    func createVenueRequest(_ payload: CreateVenueRequestPayload) async throws -> CreateVenueRequestResponse
    func toggleVenueRequestVote(id: String) async throws -> ToggleVoteResponse
    func toggleVenueRequestTag(id: String, tagCode: String) async throws -> ToggleTagResponse
    func submitVenueRequestPrivateNote(id: String, noteText: String) async throws -> PrivateNoteResponse
    func reportVenueRequest(id: String, reason: String, detail: String?) async throws -> ReportContentResponse
    func blockUser(blockedUserId: String) async throws -> BlockUserResponse

    func fetchAdminOverview() async throws -> AdminOverviewResponse
    func fetchAdminRequests(moderation: String) async throws -> AdminRequestsResponse
    func approveAdminRequest(id: String, title: String?, status: String?, updateText: String?) async throws
    func updateAdminRequestStatus(id: String, status: String, updateText: String) async throws
    func rejectAdminRequest(id: String, reason: String?) async throws
    func mergeAdminRequest(sourceID: String, targetID: String) async throws
    func fetchAdminReports(status: String) async throws -> AdminReportsResponse
    func resolveAdminReport(id: String, action: String, note: String?) async throws
    func fetchAdminUsers(query: String?) async throws -> AdminUsersResponse
    func setAdminCompPro(userID: String, action: String, durationDays: Int) async throws -> AdminCompProResponse
}

extension TennisAPIClient {
    func fetchBootstrap(city: String?, sport: String?) async throws -> IosBootstrapResponse {
        try await fetchBootstrap()
    }

    func fetchCatalog() async throws -> CatalogPayload {
        throw APIError.networkUnavailable("目录服务未配置")
    }

    func fetchVenueRequests(
        status: String?,
        city: String?,
        sport: String?,
        mine: Bool,
        query: String?
    ) async throws -> VenueRequestsResponse {
        VenueRequestsResponse(
            items: [],
            summary: DemandSummary(
                totalApproved: 0,
                developingCount: 0,
                evaluatingCount: 0,
                collectedCount: 0,
                launchedCount: 0
            ),
            featureFlags: .disabled
        )
    }

    func fetchSimilarVenueRequests(
        query: String,
        city: String?,
        sport: String?
    ) async throws -> [SimilarVenueRequestMatch] {
        []
    }

    func fetchVenueRequestDetail(id: String) async throws -> VenueRequestDetailResponse {
        throw APIError.serverError(statusCode: 404, message: "未找到该需求单")
    }

    func createVenueRequest(_ payload: CreateVenueRequestPayload) async throws -> CreateVenueRequestResponse {
        throw APIError.networkUnavailable("需求提交暂不可用")
    }

    func toggleVenueRequestVote(id: String) async throws -> ToggleVoteResponse {
        throw APIError.networkUnavailable("投票服务暂不可用")
    }

    func toggleVenueRequestTag(id: String, tagCode: String) async throws -> ToggleTagResponse {
        throw APIError.networkUnavailable("表态服务暂不可用")
    }

    func submitVenueRequestPrivateNote(id: String, noteText: String) async throws -> PrivateNoteResponse {
        throw APIError.networkUnavailable("线索提交暂不可用")
    }

    func reportVenueRequest(id: String, reason: String, detail: String?) async throws -> ReportContentResponse {
        throw APIError.networkUnavailable("举报服务暂不可用")
    }

    func blockUser(blockedUserId: String) async throws -> BlockUserResponse {
        throw APIError.networkUnavailable("屏蔽服务暂不可用")
    }

    func fetchAdminOverview() async throws -> AdminOverviewResponse {
        throw APIError.serverError(statusCode: 403, message: "仅管理员可访问")
    }

    func fetchAdminRequests(moderation: String) async throws -> AdminRequestsResponse {
        AdminRequestsResponse(items: [])
    }

    func approveAdminRequest(id: String, title: String?, status: String?, updateText: String?) async throws {
        throw APIError.serverError(statusCode: 403, message: "仅管理员可访问")
    }

    func updateAdminRequestStatus(id: String, status: String, updateText: String) async throws {
        throw APIError.serverError(statusCode: 403, message: "仅管理员可访问")
    }

    func rejectAdminRequest(id: String, reason: String?) async throws {
        throw APIError.serverError(statusCode: 403, message: "仅管理员可访问")
    }

    func mergeAdminRequest(sourceID: String, targetID: String) async throws {
        throw APIError.serverError(statusCode: 403, message: "仅管理员可访问")
    }

    func fetchAdminReports(status: String) async throws -> AdminReportsResponse {
        AdminReportsResponse(items: [])
    }

    func resolveAdminReport(id: String, action: String, note: String?) async throws {
        throw APIError.serverError(statusCode: 403, message: "仅管理员可访问")
    }

    func fetchAdminUsers(query: String?) async throws -> AdminUsersResponse {
        AdminUsersResponse(users: [])
    }

    func setAdminCompPro(userID: String, action: String, durationDays: Int) async throws -> AdminCompProResponse {
        throw APIError.serverError(statusCode: 403, message: "仅管理员可访问")
    }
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
        try await fetchBootstrap(city: nil, sport: nil)
    }

    func fetchBootstrap(city: String?, sport: String?) async throws -> IosBootstrapResponse {
        var queryItems: [URLQueryItem] = []
        if let city, !city.isEmpty {
            queryItems.append(URLQueryItem(name: "city", value: city))
        }
        if let sport, !sport.isEmpty {
            queryItems.append(URLQueryItem(name: "sport", value: sport))
        }
        let existingSession = await authCoordinator?.currentSession()
        let response: IosBootstrapResponse = try await send(
            method: "GET",
            pathComponents: ["api", "ios", "bootstrap"],
            queryItems: queryItems,
            authMode: .optional
        )
        // Defense in depth: if a server returned 200 guest while we still hold a local session,
        // coordinate one refresh (if token unchanged) and retry before accepting guest state.
        if !response.identity.authenticated,
           let coordinator = authCoordinator,
           let currentSession = await coordinator.currentSession() {
            if let staleSession = existingSession,
               currentSession.accessToken == staleSession.accessToken {
                do {
                    _ = try await coordinator.refreshIfNeeded(
                        failingAccessToken: staleSession.accessToken,
                        shouldClearSessionOnError: Self.isUnauthorizedError
                    ) { current in
                        try await self.performRawRefresh(current: current)
                    }
                } catch {
                    if Self.isUnauthorizedError(error) || (error as? AuthCoordinatorError) == .unauthenticated {
                        return response
                    }
                    throw error
                }
            }
            return try await send(
                method: "GET",
                pathComponents: ["api", "ios", "bootstrap"],
                queryItems: queryItems,
                authMode: .optional
            )
        }
        return response
    }

    func fetchVenueSlots(venueID: String) async throws -> VenueSlotsResponse {
        try await send(
            method: "GET",
            pathComponents: ["api", "ios", "venues", venueID, "slots"],
            authMode: .none
        )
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
        let _: EmptyResponse = try await send(
            method: "DELETE",
            pathComponents: ["api", "ios", "subscriptions", id],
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

    func fetchCatalog() async throws -> CatalogPayload {
        try await send(
            method: "GET",
            pathComponents: ["api", "ios", "catalog"],
            authMode: .none
        )
    }

    func fetchVenueRequests(
        status: String?,
        city: String?,
        sport: String?,
        mine: Bool,
        query: String?
    ) async throws -> VenueRequestsResponse {
        var items: [URLQueryItem] = []
        if let status, !status.isEmpty {
            items.append(URLQueryItem(name: "status", value: status))
        }
        if let city, !city.isEmpty {
            items.append(URLQueryItem(name: "city", value: city))
        }
        if let sport, !sport.isEmpty {
            items.append(URLQueryItem(name: "sport", value: sport))
        }
        if mine {
            items.append(URLQueryItem(name: "mine", value: "true"))
        }
        if let query, !query.isEmpty {
            items.append(URLQueryItem(name: "q", value: query))
        }
        return try await send(
            method: "GET",
            pathComponents: ["api", "ios", "requests"],
            queryItems: items,
            authMode: .optional
        )
    }

    func fetchSimilarVenueRequests(
        query: String,
        city: String?,
        sport: String?
    ) async throws -> [SimilarVenueRequestMatch] {
        var items = [URLQueryItem(name: "q", value: query)]
        if let city, !city.isEmpty {
            items.append(URLQueryItem(name: "city", value: city))
        }
        if let sport, !sport.isEmpty {
            items.append(URLQueryItem(name: "sport", value: sport))
        }
        let wrapped: SimilarVenueRequestsResponse = try await send(
            method: "GET",
            pathComponents: ["api", "ios", "requests", "similar"],
            queryItems: items,
            authMode: .none
        )
        return wrapped.matches
    }

    func fetchVenueRequestDetail(id: String) async throws -> VenueRequestDetailResponse {
        try await send(
            method: "GET",
            pathComponents: ["api", "ios", "requests", id],
            authMode: .optional
        )
    }

    func createVenueRequest(_ payload: CreateVenueRequestPayload) async throws -> CreateVenueRequestResponse {
        try await send(
            method: "POST",
            path: "api/ios/requests",
            body: payload,
            authMode: .required
        )
    }

    func toggleVenueRequestVote(id: String) async throws -> ToggleVoteResponse {
        try await send(
            method: "POST",
            pathComponents: ["api", "ios", "requests", id, "vote"],
            authMode: .required
        )
    }

    func toggleVenueRequestTag(id: String, tagCode: String) async throws -> ToggleTagResponse {
        try await send(
            method: "POST",
            pathComponents: ["api", "ios", "requests", id, "tags", tagCode],
            authMode: .required
        )
    }

    func submitVenueRequestPrivateNote(id: String, noteText: String) async throws -> PrivateNoteResponse {
        struct Body: Encodable {
            let noteText: String
        }
        return try await send(
            method: "POST",
            pathComponents: ["api", "ios", "requests", id, "notes"],
            body: Body(noteText: noteText),
            authMode: .required
        )
    }

    func reportVenueRequest(id: String, reason: String, detail: String?) async throws -> ReportContentResponse {
        struct Body: Encodable {
            let reason: String
            let detail: String?
            let targetType: String
        }
        return try await send(
            method: "POST",
            pathComponents: ["api", "ios", "requests", id, "report"],
            body: Body(reason: reason, detail: detail, targetType: "venue_request"),
            authMode: .required
        )
    }

    func blockUser(blockedUserId: String) async throws -> BlockUserResponse {
        struct Body: Encodable {
            let blockedUserId: String
        }
        return try await send(
            method: "POST",
            path: "api/ios/blocks",
            body: Body(blockedUserId: blockedUserId),
            authMode: .required
        )
    }

    func fetchAdminOverview() async throws -> AdminOverviewResponse {
        try await send(
            method: "GET",
            pathComponents: ["api", "ios", "admin", "overview"],
            authMode: .required
        )
    }

    func fetchAdminRequests(moderation: String) async throws -> AdminRequestsResponse {
        try await send(
            method: "GET",
            pathComponents: ["api", "ios", "admin", "requests"],
            queryItems: [URLQueryItem(name: "moderation", value: moderation)],
            authMode: .required
        )
    }

    func approveAdminRequest(id: String, title: String?, status: String?, updateText: String?) async throws {
        struct Body: Encodable {
            let title: String?
            let status: String?
            let updateText: String?
        }
        let _: EmptyResponse = try await send(
            method: "POST",
            pathComponents: ["api", "ios", "admin", "requests", id, "approve"],
            body: Body(title: title, status: status, updateText: updateText),
            authMode: .required
        )
    }

    func updateAdminRequestStatus(id: String, status: String, updateText: String) async throws {
        struct Body: Encodable {
            let status: String
            let updateText: String
        }
        let _: EmptyResponse = try await send(
            method: "POST",
            pathComponents: ["api", "ios", "admin", "requests", id, "status"],
            body: Body(status: status, updateText: updateText),
            authMode: .required
        )
    }

    func rejectAdminRequest(id: String, reason: String?) async throws {
        struct Body: Encodable {
            let reason: String?
        }
        let _: EmptyResponse = try await send(
            method: "POST",
            pathComponents: ["api", "ios", "admin", "requests", id, "reject"],
            body: Body(reason: reason),
            authMode: .required
        )
    }

    func mergeAdminRequest(sourceID: String, targetID: String) async throws {
        struct Body: Encodable {
            let targetRequestId: String
        }
        let _: EmptyResponse = try await send(
            method: "POST",
            pathComponents: ["api", "ios", "admin", "requests", sourceID, "merge"],
            body: Body(targetRequestId: targetID),
            authMode: .required
        )
    }

    func fetchAdminReports(status: String) async throws -> AdminReportsResponse {
        try await send(
            method: "GET",
            pathComponents: ["api", "ios", "admin", "reports"],
            queryItems: [URLQueryItem(name: "status", value: status)],
            authMode: .required
        )
    }

    func resolveAdminReport(id: String, action: String, note: String?) async throws {
        struct Body: Encodable {
            let action: String
            let note: String?
        }
        let _: EmptyResponse = try await send(
            method: "POST",
            pathComponents: ["api", "ios", "admin", "reports", id, "resolve"],
            body: Body(action: action, note: note),
            authMode: .required
        )
    }

    func fetchAdminUsers(query: String?) async throws -> AdminUsersResponse {
        var items: [URLQueryItem] = []
        if let query, !query.isEmpty {
            items.append(URLQueryItem(name: "q", value: query))
        }
        return try await send(
            method: "GET",
            pathComponents: ["api", "ios", "admin", "users"],
            queryItems: items,
            authMode: .required
        )
    }

    func setAdminCompPro(userID: String, action: String, durationDays: Int) async throws -> AdminCompProResponse {
        struct Body: Encodable {
            let action: String
            let durationDays: Int
        }
        return try await send(
            method: "POST",
            pathComponents: ["api", "ios", "admin", "users", userID, "pro"],
            body: Body(action: action, durationDays: durationDays),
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
        let components = path.split(separator: "/").map(String.init)
        return try await execute(method: method, pathComponents: components, encodedBody: nil, authMode: authMode)
    }

    private func send<T: Decodable>(
        method: String,
        pathComponents: [String],
        queryItems: [URLQueryItem] = [],
        authMode: AuthMode
    ) async throws -> T {
        try await execute(
            method: method,
            pathComponents: pathComponents,
            queryItems: queryItems,
            encodedBody: nil,
            authMode: authMode
        )
    }

    private func send<T: Decodable, B: Encodable>(
        method: String,
        path: String,
        body: B,
        authMode: AuthMode
    ) async throws -> T {
        let encoded = try JSONEncoder().encode(body)
        let components = path.split(separator: "/").map(String.init)
        return try await execute(
            method: method,
            pathComponents: components,
            queryItems: [],
            encodedBody: encoded,
            authMode: authMode
        )
    }

    private func send<T: Decodable, B: Encodable>(
        method: String,
        pathComponents: [String],
        body: B,
        authMode: AuthMode
    ) async throws -> T {
        let encoded = try JSONEncoder().encode(body)
        return try await execute(
            method: method,
            pathComponents: pathComponents,
            queryItems: [],
            encodedBody: encoded,
            authMode: authMode
        )
    }

    private static func isUnauthorizedError(_ error: Error) -> Bool {
        if let apiError = error as? APIError,
           case .serverError(let code, _) = apiError,
           code == 401 {
            return true
        }
        return false
    }

    private func execute<T: Decodable>(
        method: String,
        pathComponents: [String],
        queryItems: [URLQueryItem] = [],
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

        let pathURL = pathComponents.reduce(baseURL) { url, component in
            url.appending(component: component)
        }
        let endpoint: URL
        if queryItems.isEmpty {
            endpoint = pathURL
        } else {
            var comps = URLComponents(url: pathURL, resolvingAgainstBaseURL: false)
            comps?.queryItems = queryItems
            endpoint = comps?.url ?? pathURL
        }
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
        } catch is CancellationError {
            throw CancellationError()
        } catch let urlError as URLError where urlError.code == .cancelled {
            throw CancellationError()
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
                _ = try await coordinator.refreshIfNeeded(
                    failingAccessToken: failingToken,
                    shouldClearSessionOnError: Self.isUnauthorizedError
                ) { current in
                    try await self.performRawRefresh(current: current)
                }
                return try await execute(
                    method: method,
                    pathComponents: pathComponents,
                    queryItems: queryItems,
                    encodedBody: encodedBody,
                    authMode: authMode,
                    allowRefreshRetry: false
                )
            } catch {
                if authMode == .optional && (Self.isUnauthorizedError(error) || (error as? AuthCoordinatorError) == .unauthenticated) {
                    return try await execute(
                        method: method,
                        pathComponents: pathComponents,
                        queryItems: queryItems,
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
            throw APIError.serverError(statusCode: http.statusCode, message: envelope?.bestMessage ?? fallback)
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
