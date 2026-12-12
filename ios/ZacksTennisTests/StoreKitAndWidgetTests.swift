import Foundation
import XCTest
@testable import ZacksTennisApp

final class StoreKitAndWidgetTests: XCTestCase {
    func testDecodesWidgetSummaryPayloadAndValidatesDeepLinks() throws {
        let json = """
        {
          "generatedAt": "2026-12-11T06:00:00+00:00",
          "proActive": true,
          "isOffHours": false,
          "luluState": "celebrating",
          "luluLabel": "噜噜发现了新空场",
          "totalOpenSlots": 3,
          "lastInspectionAt": "2026-12-11T05:59:00+00:00",
          "venues": [
            {
              "id": "szw",
              "name": "深圳湾",
              "healthy": true,
              "openSlots": 2,
              "nextSlotLabel": "12-12 19:00"
            },
            {
              "id": "tops",
              "name": "TOPS 科技园",
              "healthy": true,
              "openSlots": 1,
              "nextSlotLabel": "12-12 20:00"
            }
          ]
        }
        """
        let decoded = try JSONDecoder().decode(WidgetSummaryResponse.self, from: Data(json.utf8))
        XCTAssertTrue(decoded.proActive)
        XCTAssertEqual(decoded.totalOpenSlots, 3)
        XCTAssertEqual(decoded.venues.map(\.id), ["szw", "tops"])

        XCTAssertEqual(
            ZacksDeepLink.parse(ZacksDeepLink.url(for: "szw")),
            .venue("szw")
        )
        XCTAssertEqual(
            ZacksDeepLink.parse(ZacksDeepLink.paywallURL),
            .paywall
        )
        XCTAssertEqual(
            ZacksDeepLink.parse(ZacksDeepLink.alertsURL),
            .alerts
        )
        XCTAssertEqual(
            ZacksDeepLink.parse(ZacksDeepLink.accountURL),
            .account
        )
        XCTAssertEqual(
            ZacksDeepLink.parse(ZacksDeepLink.courtsURL),
            .courts
        )
        let encodedVenue = ZacksDeepLink.url(for: "venue with spaces")
        XCTAssertEqual(ZacksDeepLink.parse(encodedVenue), .venue("venue with spaces"))
        XCTAssertNil(ZacksDeepLink.parse(URL(string: "https://courts.zacks.vision")!))
    }

    func testRelativePushLabelUsesPushVerbInsteadOfInspection() {
        let now = TimestampFormatter.parseISO8601("2026-12-12T10:10:00Z")!
        XCTAssertEqual(
            TimestampFormatter.relativePushLabel(from: "2026-12-12T10:05:00Z", now: now),
            "5 分钟前推送"
        )
        XCTAssertEqual(
            TimestampFormatter.relativePushLabel(from: "2026-12-12T10:09:40Z", now: now),
            "刚刚推送"
        )
        XCTAssertEqual(
            TimestampFormatter.relativeInspectionLabel(from: "2026-12-12T10:05:00Z", now: now),
            "5 分钟前巡检"
        )
    }

    func testStoreKitProductIDsMatchBackendCatalogContract() {
        XCTAssertEqual(
            StoreKitManager.productIDs,
            [
                "com.zacks.tennisalerts.pro.monthly",
                "com.zacks.tennisalerts.pro.quarterly",
                "com.zacks.tennisalerts.pro.yearly",
            ]
        )
    }
}
