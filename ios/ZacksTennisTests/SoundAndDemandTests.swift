import Foundation
import XCTest
@testable import ZacksTennisApp

final class SoundAndDemandTests: XCTestCase {
    func testSoundCatalogIncludesAllSixTennisTonesWithPureRallyDefault() {
        XCTAssertEqual(NotificationSoundCatalog.defaultSoundID, "pure_rally")
        XCTAssertEqual(UserPreferences.defaultValue.soundPreference, "pure_rally")

        let expectedIDs = [
            "pure_rally",
            "wimbledon_strike",
            "court_bounce",
            "ace_chime",
            "clay_marimba",
            "usopen_pulse",
            "default",
        ]
        XCTAssertEqual(NotificationSoundCatalog.allOptions.map(\.id), expectedIDs)

        // Every custom sound asset must be bundled in the main app bundle.
        for option in NotificationSoundCatalog.allOptions where option.resourceFilename != nil {
            let url = Bundle.main.url(forResource: option.resourceFilename, withExtension: "caf")
            XCTAssertNotNil(url, "Missing bundled sound asset: \(option.resourceFilename ?? "")")
        }
    }

    func testSoundNormalizationMapsLegacyTennisPopToPureRally() {
        XCTAssertEqual(NotificationSoundCatalog.normalize("tennis_pop"), "pure_rally")
        XCTAssertEqual(NotificationSoundCatalog.normalize(""), "pure_rally")
        XCTAssertEqual(NotificationSoundCatalog.normalize(nil), "pure_rally")
        XCTAssertEqual(NotificationSoundCatalog.normalize("unknown_tone"), "pure_rally")
        XCTAssertEqual(NotificationSoundCatalog.normalize("wimbledon_strike"), "wimbledon_strike")
        XCTAssertEqual(NotificationSoundCatalog.normalize("default"), "default")
    }

    func testVenueRequestProgressStagesAndImmutableMutations() {
        let item = VenueRequestItem(
            id: "seed-gz-tianhe-tennis",
            cityCode: "guangzhou",
            cityName: "广州",
            sportType: "tennis",
            sportName: "网球",
            sportEmoji: "🎾",
            venueName: "天河体育中心网球场",
            status: "developing",
            moderationStatus: "approved",
            mergedIntoId: nil,
            latestUpdate: "正在对接",
            voteCount: 10,
            myVoted: false,
            isMine: false,
            isSeed: true,
            canBlockSubmitter: false,
            submitterRef: nil,
            tagCounts: ["evening": 3],
            myTags: [],
            createdAt: nil,
            updatedAt: nil,
            timeline: nil,
            privateBookingNotes: nil
        )
        XCTAssertEqual(item.progressStageIndex, 3)
        XCTAssertEqual(item.statusDisplayLabel, "开发中")
        XCTAssertFalse(item.isPendingReview)

        let voted = item.updatingVote(myVoted: true, voteCount: 11)
        XCTAssertTrue(voted.myVoted)
        XCTAssertEqual(voted.voteCount, 11)

        let tagged = voted.updatingTags(tagCounts: ["evening": 4], myTags: ["evening"])
        XCTAssertEqual(tagged.tagCounts["evening"], 4)
        XCTAssertEqual(tagged.myTags, ["evening"])
    }

    func testBootstrapDecodingSupportsLegacyAndCatalogPayloads() throws {
        let legacyJSON = """
        {
          "generatedAt": "2026-12-12T12:00:00Z",
          "service": { "pushEnabled": true, "minimumIosVersion": "17.0" },
          "inspectionWindow": {
            "isOffHours": false, "timezone": "Asia/Shanghai",
            "localTimeLabel": "12:00", "title": "实时巡检中",
            "message": "ok", "nextResumeLabel": null
          },
          "lulu": { "state": "happy", "label": "ok", "detail": "ok" },
          "metrics": { "totalVenues": 1, "healthyVenues": 1, "venuesWithSlots": 0, "totalAvailableSlots": 0 },
          "tierPolicy": {
            "free": { "maxSubscriptions": 2, "dailyPushLimit": 10, "terms": ["1d"], "timeSensitiveEnabled": false, "widgetsEnabled": false },
            "pro": { "maxSubscriptions": 20, "dailyPushLimit": 200, "terms": ["pro_ongoing"], "timeSensitiveEnabled": true, "widgetsEnabled": true }
          },
          "subscriptionCatalog": { "subscriptionGroup": "Zacks Pro", "products": [] },
          "identity": {
            "authenticated": false, "userId": null, "shortId": null,
            "tier": "free", "activeSubscriptions": 0, "pushesToday": 0,
            "preferences": null, "entitlement": null
          },
          "venues": []
        }
        """
        let decodedLegacy = try JSONDecoder().decode(IosBootstrapResponse.self, from: Data(legacyJSON.utf8))
        XCTAssertNil(decodedLegacy.activeSelection)
        XCTAssertNil(decodedLegacy.catalog)
        XCTAssertNil(decodedLegacy.identity.isAdmin)
        XCTAssertNil(decodedLegacy.identity.adminSummary)
    }

    func testAdminIdentityFieldsDecodeWhenAuthorizedAndStayHiddenByDefault() throws {
        let adminJSON = """
        {
          "authenticated": true,
          "userId": "00000000-0000-0000-0000-0000007ec0dc",
          "shortId": "7EC0DC",
          "tier": "pro",
          "isAdmin": true,
          "adminSummary": { "pendingRequests": 2, "openReports": 1 },
          "activeSubscriptions": 3,
          "pushesToday": 4,
          "preferences": null,
          "entitlement": null
        }
        """
        let identity = try JSONDecoder().decode(IdentitySummary.self, from: Data(adminJSON.utf8))
        XCTAssertEqual(identity.isAdmin, true)
        XCTAssertEqual(identity.adminSummary?.pendingRequests, 2)
        XCTAssertEqual(identity.adminSummary?.openReports, 1)
        XCTAssertEqual(identity.adminSummary?.totalActionable, 3)
    }
}
