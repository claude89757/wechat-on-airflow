import Foundation
import XCTest
@testable import ZacksTennisApp

final class BootstrapContractTests: XCTestCase {
    private static let sampleBootstrapJSON = """
    {
      "generatedAt": "2026-12-11T06:00:00+00:00",
      "service": {
        "pushEnabled": false,
        "minimumIosVersion": "17.0"
      },
      "inspectionWindow": {
        "isOffHours": false,
        "timezone": "Asia/Shanghai",
        "localTimeLabel": "14:00",
        "title": "实时巡检运行中",
        "message": "所有活跃深圳网球场馆正在按分钟级频率自动巡检空位。",
        "nextResumeLabel": null
      },
      "lulu": {
        "state": "celebrating",
        "label": "噜噜发现了新空场",
        "detail": "当前发现 2 个可订空位"
      },
      "metrics": {
        "totalVenues": 2,
        "healthyVenues": 2,
        "venuesWithSlots": 1,
        "totalAvailableSlots": 2
      },
      "tierPolicy": {
        "free": {
          "maxSubscriptions": 2,
          "dailyPushLimit": 10,
          "terms": ["7d", "14d"],
          "timeSensitiveEnabled": false,
          "widgetsEnabled": false
        },
        "pro": {
          "maxSubscriptions": 20,
          "dailyPushLimit": 200,
          "terms": ["7d", "14d", "pro_ongoing"],
          "timeSensitiveEnabled": true,
          "widgetsEnabled": true
        }
      },
      "subscriptionCatalog": {
        "subscriptionGroup": "Zacks Pro",
        "products": [
          {
            "productId": "com.zacks.tennisalerts.pro.monthly",
            "billingPeriod": "monthly",
            "displayName": "月度 Pro",
            "referencePriceCny": 15,
            "trialDays": 7,
            "recommended": false
          },
          {
            "productId": "com.zacks.tennisalerts.pro.yearly",
            "billingPeriod": "yearly",
            "displayName": "年度 Pro",
            "referencePriceCny": 108,
            "trialDays": 7,
            "recommended": true
          }
        ]
      },
      "identity": {
        "authenticated": false,
        "userId": null,
        "tier": "free",
        "activeSubscriptions": 0,
        "pushesToday": 0
      },
      "venues": [
        {
          "id": "szw",
          "name": "深圳湾",
          "healthy": true,
          "lastInspectionAt": "2026-12-11T05:59:00+00:00",
          "lastNotificationAt": null,
          "availableSlotCount": 2,
          "availableSlots": [
            {
              "eventKey": "szw:2026-12-12:2号场:20:00-21:00",
              "venueId": "szw",
              "courtName": "2号场",
              "bookingDate": "2026-12-12",
              "startTime": "20:00",
              "endTime": "21:00",
              "firstObservedAt": "2026-12-11T05:59:00+00:00",
              "lastObservedAt": "2026-12-11T05:59:00+00:00"
            },
            {
              "eventKey": "szw:2026-12-12:1号场:19:00-20:00",
              "venueId": "szw",
              "courtName": "1号场",
              "bookingDate": "2026-12-12",
              "startTime": "19:00",
              "endTime": "20:00",
              "firstObservedAt": "2026-12-11T05:59:00+00:00",
              "lastObservedAt": "2026-12-11T05:59:00+00:00"
            }
          ],
          "bookingChannel": {
            "programId": "weilaihui",
            "miniProgramName": "未来荟",
            "miniProgramLink": "#小程序://未来荟/XL8wsbG5boBuZSl",
            "copyHint": "复制口令后打开微信粘贴即可进入「未来荟」订场。"
          }
        },
        {
          "id": "tops",
          "name": "TOPS 科技园",
          "healthy": true,
          "lastInspectionAt": "2026-12-11T05:58:00+00:00",
          "lastNotificationAt": null,
          "availableSlotCount": 0,
          "availableSlots": [],
          "bookingChannel": {
            "programId": "tops",
            "miniProgramName": "Tops网球",
            "miniProgramLink": "#小程序://Tops网球/lo2x6SO0XGpdUph",
            "copyHint": "复制口令后打开微信粘贴即可进入「Tops网球」订场。"
          }
        }
      ]
    }
    """

    func testDecodesBackendBootstrapPayloadAndGroupsSlotsDeterministically() throws {
        let data = Data(Self.sampleBootstrapJSON.utf8)
        let decoded = try JSONDecoder().decode(IosBootstrapResponse.self, from: data)

        XCTAssertEqual(decoded.lulu.state, .celebrating)
        XCTAssertEqual(decoded.metrics.totalAvailableSlots, 2)
        XCTAssertEqual(decoded.tierPolicy.free.maxSubscriptions, 2)
        XCTAssertEqual(decoded.tierPolicy.pro.maxSubscriptions, 20)
        XCTAssertEqual(decoded.venues.count, 2)

        let szw = try XCTUnwrap(decoded.venues.first)
        XCTAssertEqual(szw.bookingChannel.copyablePayload, "#小程序://未来荟/XL8wsbG5boBuZSl")
        let groups = szw.groupedSlotsByDate
        XCTAssertEqual(groups.count, 1)
        XCTAssertEqual(groups[0].displayHeader, "12-12 周六")
        XCTAssertEqual(groups[0].slots.map(\.startTime), ["19:00", "20:00"])
    }

    func testSnapshotCacheRoundTripsBootstrapPayload() throws {
        let tempURL = FileManager.default.temporaryDirectory
            .appending(path: "zacks_ios_test_\(UUID().uuidString).json")
        defer { try? FileManager.default.removeItem(at: tempURL) }

        let cache = SnapshotCache(fileURL: tempURL)
        XCTAssertNil(cache.loadBootstrap())

        let decoded = try JSONDecoder().decode(IosBootstrapResponse.self, from: Data(Self.sampleBootstrapJSON.utf8))
        cache.saveBootstrap(decoded)
        XCTAssertEqual(cache.loadBootstrap(), decoded)

        cache.clear()
        XCTAssertNil(cache.loadBootstrap())
    }

    func testAppConfigNormalizesURLAndRejectsInvalidSchemes() {
        XCTAssertEqual(
            AppConfig.normalizedURL(from: "https://courts.zacks.vision/")?.absoluteString,
            "https://courts.zacks.vision"
        )
        XCTAssertNil(AppConfig.normalizedURL(from: "ftp://courts.zacks.vision"))
        XCTAssertNil(AppConfig.normalizedURL(from: ""))
    }

    @MainActor
    func testAppStoreFilteringAndOfflineCachedFallback() async throws {
        let decoded = try JSONDecoder().decode(IosBootstrapResponse.self, from: Data(Self.sampleBootstrapJSON.utf8))
        let cache = InMemorySnapshotStore(initial: decoded)
        let failingAPI = StubTennisAPIClient(bootstrapResult: .failure(APIError.networkUnavailable("offline")))

        let store = AppStore(
            config: AppConfig(
                apiBaseURL: URL(string: "https://courts.zacks.vision")!,
                appGroupID: "group.com.zacks.tennisalerts.test",
                legalBaseURL: URL(string: "https://courts.zacks.vision")!,
                appVersion: "1.0.0",
                buildNumber: "1"
            ),
            apiClient: failingAPI,
            snapshotCache: cache
        )

        XCTAssertTrue(store.isShowingCachedSnapshot)
        XCTAssertEqual(store.filteredVenues.count, 2)

        store.filterMode = .availableOnly
        XCTAssertEqual(store.filteredVenues.map(\.id), ["szw"])

        store.filterMode = .all
        store.searchText = "Tops"
        XCTAssertEqual(store.filteredVenues.map(\.id), ["tops"])

        await store.refresh()
        XCTAssertNotNil(store.errorMessage)
        XCTAssertTrue(store.isShowingCachedSnapshot)
        XCTAssertEqual(store.bootstrap?.venues.count, 2)
    }

    @MainActor
    func testAppStoreLogoutClearsProStateCacheAndStripsIdentity() async throws {
        let base = try JSONDecoder().decode(IosBootstrapResponse.self, from: Data(Self.sampleBootstrapJSON.utf8))
        let proBootstrap = IosBootstrapResponse(
            generatedAt: base.generatedAt,
            service: base.service,
            inspectionWindow: base.inspectionWindow,
            lulu: base.lulu,
            metrics: base.metrics,
            tierPolicy: base.tierPolicy,
            subscriptionCatalog: base.subscriptionCatalog,
            identity: IdentitySummary(
                authenticated: true,
                userId: "user-pro-1",
                shortId: "PRO01",
                tier: "pro",
                activeSubscriptions: 3,
                pushesToday: 12,
                preferences: .defaultValue,
                entitlement: EntitlementSummary(
                    tier: "pro",
                    active: true,
                    source: "apple_iap",
                    productId: "com.zacks.tennisalerts.pro.yearly",
                    expiresAt: "2027-12-11T00:00:00Z",
                    autoRenewStatus: true
                )
            ),
            venues: base.venues
        )
        let cache = InMemorySnapshotStore(initial: proBootstrap)
        let sessionStore = TestSessionStore(
            session: StoredAuthSession(
                accessToken: "acc-1",
                refreshToken: "ref-1",
                userId: "user-pro-1",
                deviceId: "11111111-1111-4111-8111-111111111111"
            )
        )
        // Simulate offline logout so refresh fails — Pro state & cache must still be cleared!
        let offlineAPI = StubTennisAPIClient(bootstrapResult: .failure(APIError.networkUnavailable("offline")))
        let store = AppStore(
            config: AppConfig(
                apiBaseURL: URL(string: "https://courts.zacks.vision")!,
                appGroupID: "group.com.zacks.tennisalerts.test",
                legalBaseURL: URL(string: "https://courts.zacks.vision")!,
                appVersion: "1.0.0",
                buildNumber: "3"
            ),
            apiClient: offlineAPI,
            snapshotCache: cache,
            sessionStore: sessionStore
        )

        XCTAssertTrue(store.isAuthenticated)
        XCTAssertTrue(store.isPro)
        XCTAssertEqual(store.latestVenueInspectionAt, "2026-12-11T05:59:00+00:00")

        await store.signOutCurrentDevice()

        XCTAssertFalse(store.isAuthenticated)
        XCTAssertFalse(store.isPro)
        XCTAssertNil(cache.loadBootstrap())
        XCTAssertNil(sessionStore.loadSession())
        XCTAssertEqual(store.bootstrap?.identity.authenticated, false)
        XCTAssertEqual(store.bootstrap?.identity.tier, "free")
    }

    @MainActor
    func testAppStoreMidnightRolloverAndEqualQuietHoursGuard() async throws {
        let decoded = try JSONDecoder().decode(IosBootstrapResponse.self, from: Data(Self.sampleBootstrapJSON.utf8))
        let store = AppStore(
            config: AppConfig(
                apiBaseURL: URL(string: "https://courts.zacks.vision")!,
                appGroupID: "group.com.zacks.tennisalerts.test",
                legalBaseURL: URL(string: "https://courts.zacks.vision")!,
                appVersion: "1.0.0",
                buildNumber: "3"
            ),
            apiClient: StubTennisAPIClient(bootstrapResult: .success(decoded)),
            snapshotCache: InMemorySnapshotStore(initial: decoded),
            sessionStore: TestSessionStore(session: nil)
        )

        store.selectedDateISO = "2026-12-10"
        let dec12Shanghai = TimestampFormatter.parseISO8601("2026-12-12T01:00:00+08:00")!
        store.rollSelectedDateForwardIfNeeded(now: dec12Shanghai)
        XCTAssertEqual(store.selectedDateISO, "2026-12-12")

        var invalidPrefs = UserPreferences.defaultValue
        invalidPrefs.quietHoursStart = 23
        invalidPrefs.quietHoursEnd = 23
        await store.savePreferences(invalidPrefs)
        XCTAssertNotNil(store.errorMessage)
        XCTAssertNil(store.preferences.quietHoursStart)
    }
}

private final class TestSessionStore: SessionStoring, @unchecked Sendable {
    private var session: StoredAuthSession?

    init(session: StoredAuthSession?) {
        self.session = session
    }

    func loadSession() -> StoredAuthSession? { session }
    func saveSession(_ session: StoredAuthSession) { self.session = session }
    func clearSession() { self.session = nil }
    func loadOrCreateDeviceID() -> String { "11111111-1111-4111-8111-111111111111" }
}

private final class InMemorySnapshotStore: SnapshotStoring, @unchecked Sendable {
    private var stored: IosBootstrapResponse?

    init(initial: IosBootstrapResponse? = nil) {
        self.stored = initial
    }

    func loadBootstrap() -> IosBootstrapResponse? {
        stored
    }

    func saveBootstrap(_ payload: IosBootstrapResponse) {
        stored = payload
    }

    func clear() {
        stored = nil
    }
}

private struct StubTennisAPIClient: TennisAPIClient {
    let bootstrapResult: Result<IosBootstrapResponse, Error>

    func fetchBootstrap() async throws -> IosBootstrapResponse {
        try bootstrapResult.get()
    }

    func fetchVenueSlots(venueID: String) async throws -> VenueSlotsResponse {
        throw APIError.networkUnavailable("stub")
    }

    func signInWithApple(payload: AppleSignInPayload, deviceID: String) async throws -> AuthSessionResponse {
        throw APIError.networkUnavailable("stub")
    }

    func logout() async throws {}

    func deleteAccount(authorizationCode: String?) async throws -> DeleteAccountResponse {
        DeleteAccountResponse(success: true, deletedAt: "2026-12-11T00:00:00Z", appleTokenRevoked: true)
    }

    func registerAPNsDevice(
        deviceID: String,
        apnsToken: String,
        apnsEnvironment: String,
        appVersion: String,
        iosVersion: String,
        notificationsAuthorized: Bool
    ) async throws {}

    func updatePreferences(_ preferences: UserPreferences) async throws -> UserPreferences {
        preferences
    }

    func sendSelfTestPush() async throws -> SelfTestPushResponse {
        SelfTestPushResponse(queued: true, outboxId: "outbox-1", deviceId: "dev-1")
    }

    func fetchSubscriptions() async throws -> SubscriptionsListResponse {
        SubscriptionsListResponse(tier: "free", maxSubscriptions: 2, serverDate: "2026-12-11", pausedDates: [], subscriptions: [])
    }

    func createSubscription(_ payload: CreateSubscriptionPayload) async throws -> IosSubscriptionItem {
        throw APIError.networkUnavailable("stub")
    }

    func deleteSubscription(id: String) async throws {}

    func updateDatePauses(action: String, dates: [String]) async throws -> DatePausesResponse {
        DatePausesResponse(action: action, serverDate: "2026-12-11", changedDates: dates, pausedDates: action == "pause" ? dates : [])
    }

    func fetchAlertHistory() async throws -> AlertHistoryResponse {
        AlertHistoryResponse(generatedAt: "2026-12-11T00:00:00Z", alerts: [])
    }

    func verifyAppleTransaction(jwsRepresentation: String) async throws -> VerifyIapResponse {
        VerifyIapResponse(
            verified: true,
            entitlement: EntitlementSummary(
                tier: "pro",
                active: true,
                source: "apple_iap",
                productId: "com.zacks.tennisalerts.pro.yearly",
                expiresAt: "2027-12-11T00:00:00Z",
                autoRenewStatus: true
            ),
            restoredSubscriptions: 0,
            pausedExcessSubscriptions: 0
        )
    }
}
