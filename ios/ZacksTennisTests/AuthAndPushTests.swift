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
}

private final class InMemorySessionStore: SessionStoring, @unchecked Sendable {
    private var session: StoredAuthSession?
    private let deviceID = "11111111-1111-4111-8111-111111111111"

    init(session: StoredAuthSession?) {
        self.session = session
    }

    func loadSession() -> StoredAuthSession? { session }
    func saveSession(_ session: StoredAuthSession) { self.session = session }
    func clearSession() { self.session = nil }
    func loadOrCreateDeviceID() -> String { deviceID }
}
