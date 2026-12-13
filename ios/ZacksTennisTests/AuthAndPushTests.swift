import Foundation
import XCTest
@testable import ZacksTennisApp

final class AuthAndPushTests: XCTestCase {
    func testAppleSignInNonceProducesUniqueRandomValuesAndDeterministicSHA256() {
        let a = AppleSignInNonce.generate(length: 32)
        let b = AppleSignInNonce.generate(length: 32)
        XCTAssertEqual(a.count, 32)
        XCTAssertNotEqual(a, b)
        XCTAssertEqual(
            AppleSignInNonce.sha256Hex("hello"),
            "2cf24dba5fb0a30e26e83b2ac5b9e29e1b161e5c1fa7425e73043362938b9824"
        )
    }

    func testParsedPushPayloadExtractsCourtAlertAndSelfTestFields() {
        let alert = ParsedPushPayload.parse(userInfo: [
            "venueId": "szw",
            "bookingDate": "2026-12-12",
            "selfTest": false,
        ])
        XCTAssertEqual(alert.venueId, "szw")
        XCTAssertEqual(alert.bookingDate, "2026-12-12")
        XCTAssertFalse(alert.selfTest)

        let selfTest = ParsedPushPayload.parse(userInfo: [
            "venueId": "self_test",
            "bookingDate": "2026-12-11",
            "selfTest": true,
        ])
        XCTAssertTrue(selfTest.selfTest)
        XCTAssertEqual(selfTest.venueId, "self_test")
    }

    func testResolveApnsEnvironmentReadsEmbeddedProvisioningEntitlementOverBuildMode() {
        let cmsPrefix = Data([0x30, 0x82, 0xFF, 0xFE, 0x06, 0x09])
        let cmsSuffix = Data([0xA0, 0x82, 0x01, 0xFF, 0x00])

        let devPlist = """
        <?xml version="1.0" encoding="UTF-8"?>
        <!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
        <plist version="1.0">
        <dict>
            <key>Entitlements</key>
            <dict>
                <key>aps-environment</key>
                <string>development</string>
            </dict>
        </dict>
        </plist>
        """
        let devProvision = cmsPrefix + Data(devPlist.utf8) + cmsSuffix
        XCTAssertEqual(
            ZacksAppDelegate.resolveApnsEnvironment(embeddedProvisioningData: devProvision, isDebugBuild: false),
            "sandbox",
            "Release build signed with a Development profile must report sandbox APNs environment"
        )

        let prodPlist = devPlist.replacingOccurrences(of: "development", with: "production")
        let prodProvision = cmsPrefix + Data(prodPlist.utf8) + cmsSuffix
        XCTAssertEqual(
            ZacksAppDelegate.resolveApnsEnvironment(embeddedProvisioningData: prodProvision, isDebugBuild: true),
            "production",
            "Ad Hoc / Production profile must report production APNs environment"
        )

        XCTAssertEqual(
            ZacksAppDelegate.resolveApnsEnvironment(embeddedProvisioningData: nil, isDebugBuild: false),
            "production"
        )
        XCTAssertEqual(
            ZacksAppDelegate.resolveApnsEnvironment(embeddedProvisioningData: nil, isDebugBuild: true),
            "sandbox"
        )
        XCTAssertEqual(
            ZacksAppDelegate.resolveApnsEnvironment(embeddedProvisioningData: Data([0xFF, 0x00, 0x42]), isDebugBuild: false),
            "production"
        )
    }

    func testAuthSessionCoordinatorSkipsNetworkRefreshWhenAnotherProcessAlreadyRotatedToken() async throws {
        let store = InMemorySessionStore(
            session: StoredAuthSession(
                accessToken: "fresh-token-from-widget",
                refreshToken: "fresh-refresh",
                userId: "user-1",
                deviceId: "11111111-1111-4111-8111-111111111111"
            )
        )
        let coordinator = AuthSessionCoordinator(store: store, appGroupID: "group.com.zacks.tennisalerts.test")
        let result = try await coordinator.refreshIfNeeded(failingAccessToken: "stale-access-token") { _ in
            XCTFail("Network refresh must not fire when session was already rotated by another process")
            throw APIError.networkUnavailable("unexpected")
        }
        XCTAssertEqual(result.accessToken, "fresh-token-from-widget")
    }

    func testAuthSessionCoordinatorConcurrentRefreshSingleFlightDoesNotDeadlock() async throws {
        let store = InMemorySessionStore(
            session: StoredAuthSession(
                accessToken: "expired-token",
                refreshToken: "refresh-1",
                userId: "user-1",
                deviceId: "11111111-1111-4111-8111-111111111111"
            )
        )
        let coordinator = AuthSessionCoordinator(
            store: store,
            appGroupID: "group.com.zacks.tennisalerts.test.\(UUID().uuidString)"
        )
        let counter = RefreshCallCounter()

        let tokens = try await withThrowingTaskGroup(of: String.self) { group in
            for _ in 0 ..< 8 {
                group.addTask {
                    let refreshed = try await coordinator.refreshIfNeeded(failingAccessToken: "expired-token") { _ in
                        await counter.increment()
                        try await Task.sleep(for: .milliseconds(60))
                        return makeTestAuthResponse(access: "rotated-token-2", refresh: "refresh-2")
                    }
                    return refreshed.accessToken
                }
            }
            var collected: [String] = []
            for try await token in group {
                collected.append(token)
            }
            return collected
        }

        let callCount = await counter.count
        XCTAssertEqual(callCount, 1, "Concurrent callers must share a single refresh flight without deadlocking")
        XCTAssertEqual(tokens.count, 8)
        XCTAssertTrue(tokens.allSatisfy { $0 == "rotated-token-2" })
    }

    func testAuthSessionCoordinatorClearSessionPreventsStaleRefreshWriteback() async throws {
        let store = InMemorySessionStore(
            session: StoredAuthSession(
                accessToken: "expired-token",
                refreshToken: "refresh-1",
                userId: "user-1",
                deviceId: "11111111-1111-4111-8111-111111111111"
            )
        )
        let coordinator = AuthSessionCoordinator(
            store: store,
            appGroupID: "group.com.zacks.tennisalerts.test.\(UUID().uuidString)"
        )

        let refreshTask = Task<StoredAuthSession, Error>.detached {
            try await coordinator.refreshIfNeeded(failingAccessToken: "expired-token") { _ in
                try await Task.sleep(for: .milliseconds(120))
                return makeTestAuthResponse(access: "zombie-token", refresh: "zombie-refresh")
            }
        }

        try await Task.sleep(for: .milliseconds(30))
        await coordinator.clearSession()

        do {
            _ = try await refreshTask.value
            XCTFail("Stale refresh must not succeed after clearSession()")
        } catch is CancellationError {
            // Expected
        }
        XCTAssertNil(store.loadSession(), "Cleared session must not be overwritten by in-flight refresh")
    }

    func testAuthSessionCoordinatorCrossProcessAccountSwitchDoesNotWipeNewSession() async throws {
        let store = InMemorySessionStore(
            session: StoredAuthSession(
                accessToken: "acctA-expired",
                refreshToken: "acctA-refresh",
                userId: "user-A",
                deviceId: "11111111-1111-4111-8111-111111111111"
            )
        )
        let coordinator = AuthSessionCoordinator(
            store: store,
            appGroupID: "group.com.zacks.tennisalerts.test.\(UUID().uuidString)"
        )

        let staleWidgetRefresh = Task<StoredAuthSession, Error>.detached {
            try await coordinator.refreshIfNeeded(
                failingAccessToken: "acctA-expired",
                shouldClearSessionOnError: { _ in true }
            ) { _ in
                try await Task.sleep(for: .milliseconds(100))
                throw APIError.serverError(statusCode: 401, message: "revoked")
            }
        }

        // Simulate Main App signing out Account A and signing into Account B in shared Keychain
        // (bypassing this coordinator's in-process epoch, just like another process would).
        try await Task.sleep(for: .milliseconds(25))
        store.saveSession(
            StoredAuthSession(
                accessToken: "acctB-access",
                refreshToken: "acctB-refresh",
                userId: "user-B",
                deviceId: "11111111-1111-4111-8111-111111111111"
            )
        )

        _ = try? await staleWidgetRefresh.value
        XCTAssertEqual(
            store.loadSession()?.userId,
            "user-B",
            "Failed refresh from Account A must NEVER wipe Account B's shared Keychain session"
        )
    }

    func testUserPreferencesExplicitlyEncodesNullQuietHoursForPartialPatchClearing() throws {
        let prefs = UserPreferences(
            quietHoursStart: nil,
            quietHoursEnd: nil,
            weatherGateEnabled: true,
            soundPreference: "tennis_pop",
            timeSensitiveEnabled: false
        )
        let data = try JSONEncoder().encode(prefs)
        let object = try XCTUnwrap(try JSONSerialization.jsonObject(with: data) as? [String: Any])
        XCTAssertTrue(object.keys.contains("quietHoursStart"), "quietHoursStart key must be explicitly present")
        XCTAssertTrue(object.keys.contains("quietHoursEnd"), "quietHoursEnd key must be explicitly present")
        XCTAssertTrue(object["quietHoursStart"] is NSNull)
        XCTAssertTrue(object["quietHoursEnd"] is NSNull)
    }

    func testAPIClientRefreshesOn401AndDefenseInDepth200GuestAndPropagatesCancel() async throws {
        let config = URLSessionConfiguration.ephemeral
        config.protocolClasses = [StubURLProtocol.self]
        let session = URLSession(configuration: config)

        let store = InMemorySessionStore(
            session: StoredAuthSession(
                accessToken: "expired-access",
                refreshToken: "valid-refresh",
                userId: "user-1",
                deviceId: "11111111-1111-4111-8111-111111111111"
            )
        )
        let coordinator = AuthSessionCoordinator(
            store: store,
            appGroupID: "group.com.zacks.tennisalerts.test.\(UUID().uuidString)"
        )
        let client = URLSessionTennisAPIClient(
            baseURL: URL(string: "https://courts.zacks.vision")!,
            session: session,
            authCoordinator: coordinator
        )

        // Scenario 1: Server returns 401 on expired token -> client refreshes and retries -> authenticated!
        StubURLProtocol.setHandler { request in
            let path = request.url?.path ?? ""
            if path.hasSuffix("/api/ios/auth/refresh") {
                let data = try JSONEncoder().encode(makeTestAuthResponse(access: "fresh-access-1", refresh: "fresh-refresh-1"))
                return (200, data)
            }
            if request.value(forHTTPHeaderField: "Authorization") == "Bearer expired-access" {
                return (401, Data("{\"error\":\"token expired\"}".utf8))
            }
            XCTAssertEqual(request.value(forHTTPHeaderField: "Authorization"), "Bearer fresh-access-1")
            return (200, Data(Self.minimalBootstrapJSON(authenticated: true).utf8))
        }
        let first = try await client.fetchBootstrap()
        XCTAssertTrue(first.identity.authenticated)
        XCTAssertEqual(store.loadSession()?.accessToken, "fresh-access-1")

        // Scenario 2: Legacy server returns 200 guest despite local session -> defense-in-depth refreshes!
        StubURLProtocol.setHandler { request in
            let path = request.url?.path ?? ""
            if path.hasSuffix("/api/ios/auth/refresh") {
                let data = try JSONEncoder().encode(makeTestAuthResponse(access: "fresh-access-2", refresh: "fresh-refresh-2"))
                return (200, data)
            }
            if request.value(forHTTPHeaderField: "Authorization") == "Bearer fresh-access-1" {
                return (200, Data(Self.minimalBootstrapJSON(authenticated: false).utf8))
            }
            XCTAssertEqual(request.value(forHTTPHeaderField: "Authorization"), "Bearer fresh-access-2")
            return (200, Data(Self.minimalBootstrapJSON(authenticated: true).utf8))
        }
        let second = try await client.fetchBootstrap()
        XCTAssertTrue(second.identity.authenticated)
        XCTAssertEqual(store.loadSession()?.accessToken, "fresh-access-2")

        // Scenario 3: URLError(.cancelled) maps to CancellationError rather than APIError.networkUnavailable
        StubURLProtocol.setHandler { _ in
            throw URLError(.cancelled)
        }
        do {
            _ = try await client.fetchBootstrap()
            XCTFail("Expected CancellationError")
        } catch is CancellationError {
            // Expected
        }
        StubURLProtocol.setHandler(nil)
    }

    private static func minimalBootstrapJSON(authenticated: Bool) -> String {
        """
        {
          "generatedAt": "2026-12-12T06:00:00+00:00",
          "service": { "pushEnabled": true, "minimumIosVersion": "17.0" },
          "inspectionWindow": { "isOffHours": false, "timezone": "Asia/Shanghai", "localTimeLabel": "14:00", "title": "运行中", "message": "ok", "nextResumeLabel": null },
          "lulu": { "state": "watching", "label": "巡检中", "detail": "ok" },
          "metrics": { "totalVenues": 0, "healthyVenues": 0, "venuesWithSlots": 0, "totalAvailableSlots": 0 },
          "tierPolicy": {
            "free": { "maxSubscriptions": 2, "dailyPushLimit": 10, "terms": ["7d","14d"], "timeSensitiveEnabled": false, "widgetsEnabled": false },
            "pro": { "maxSubscriptions": 20, "dailyPushLimit": 200, "terms": ["7d","14d","pro_ongoing"], "timeSensitiveEnabled": true, "widgetsEnabled": true }
          },
          "subscriptionCatalog": { "subscriptionGroup": "Zacks Pro", "products": [] },
          "identity": {
            "authenticated": \(authenticated ? "true" : "false"),
            "userId": \(authenticated ? "\"user-1\"" : "null"),
            "shortId": \(authenticated ? "\"USR01\"" : "null"),
            "tier": "free",
            "activeSubscriptions": 0,
            "pushesToday": 0
          },
          "venues": []
        }
        """
    }
}

private func makeTestAuthResponse(access: String, refresh: String) -> AuthSessionResponse {
    AuthSessionResponse(
        accessToken: access,
        expiresIn: 900,
        refreshToken: refresh,
        refreshExpiresAt: "2027-03-12T00:00:00Z",
        user: UserProfileDTO(
            userId: "user-1",
            shortId: "USR01",
            tier: "free",
            entitlement: EntitlementSummary(
                tier: "free",
                active: false,
                source: "none",
                productId: nil,
                expiresAt: nil,
                autoRenewStatus: false
            ),
            preferences: .defaultValue,
            createdAt: nil
        )
    )
}

private actor RefreshCallCounter {
    private(set) var count = 0
    func increment() { count += 1 }
}

private final class StubURLProtocol: URLProtocol, @unchecked Sendable {
    private static let lock = NSLock()
    nonisolated(unsafe) private static var handler: (@Sendable (URLRequest) throws -> (Int, Data))?

    static func setHandler(_ newHandler: (@Sendable (URLRequest) throws -> (Int, Data))?) {
        lock.lock()
        defer { lock.unlock() }
        handler = newHandler
    }

    override class func canInit(with request: URLRequest) -> Bool { true }
    override class func canonicalRequest(for request: URLRequest) -> URLRequest { request }

    override func startLoading() {
        Self.lock.lock()
        let activeHandler = Self.handler
        Self.lock.unlock()

        guard let activeHandler, let url = request.url else {
            client?.urlProtocol(self, didFailWithError: URLError(.badURL))
            return
        }
        do {
            let (status, data) = try activeHandler(request)
            let response = HTTPURLResponse(url: url, statusCode: status, httpVersion: "HTTP/1.1", headerFields: nil)!
            client?.urlProtocol(self, didReceive: response, cacheStoragePolicy: .notAllowed)
            client?.urlProtocol(self, didLoad: data)
            client?.urlProtocolDidFinishLoading(self)
        } catch {
            client?.urlProtocol(self, didFailWithError: error)
        }
    }

    override func stopLoading() {}
}

private final class InMemorySessionStore: SessionStoring, @unchecked Sendable {
    private let lock = NSLock()
    private var session: StoredAuthSession?
    private let deviceID = "11111111-1111-4111-8111-111111111111"

    init(session: StoredAuthSession?) {
        self.session = session
    }

    func loadSession() -> StoredAuthSession? {
        lock.lock()
        defer { lock.unlock() }
        return session
    }

    func saveSession(_ session: StoredAuthSession) {
        lock.lock()
        defer { lock.unlock() }
        self.session = session
    }

    func clearSession() {
        lock.lock()
        defer { lock.unlock() }
        self.session = nil
    }

    func loadOrCreateDeviceID() -> String { deviceID }
}
