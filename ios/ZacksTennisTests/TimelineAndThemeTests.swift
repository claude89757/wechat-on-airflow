import Foundation
import XCTest
@testable import ZacksTennisApp

final class TimelineAndThemeTests: XCTestCase {
    func testCoalescesOverlappingAndAdjacentCourtSlicesIntoMaximalBlocks() {
        let rawSlots = [
            CourtSlot(
                eventKey: "1", venueId: "swjj", courtName: "VIP网球风雨场4号",
                bookingDate: "2026-12-12", startTime: "07:00", endTime: "08:00",
                firstObservedAt: nil, lastObservedAt: nil
            ),
            CourtSlot(
                eventKey: "2", venueId: "swjj", courtName: "VIP网球风雨场4号",
                bookingDate: "2026-12-12", startTime: "07:00", endTime: "10:00",
                firstObservedAt: nil, lastObservedAt: nil
            ),
            CourtSlot(
                eventKey: "3", venueId: "swjj", courtName: "VIP网球风雨场4号",
                bookingDate: "2026-12-12", startTime: "10:00", endTime: "13:00",
                firstObservedAt: nil, lastObservedAt: nil
            ),
            CourtSlot(
                eventKey: "4", venueId: "swjj", courtName: "VIP网球风雨场4号",
                bookingDate: "2026-12-12", startTime: "19:00", endTime: "21:00",
                firstObservedAt: nil, lastObservedAt: nil
            ),
        ]

        let blocks = SlotTimelineEngine.coalesce(slots: rawSlots)
        XCTAssertEqual(blocks.count, 2)
        XCTAssertEqual(blocks[0].rangeLabel, "07:00–13:00")
        XCTAssertEqual(blocks[0].durationLabel, "6h")
        XCTAssertFalse(blocks[0].isPrimeEvening)

        XCTAssertEqual(blocks[1].rangeLabel, "19:00–21:00")
        XCTAssertEqual(blocks[1].durationLabel, "2h")
        XCTAssertTrue(blocks[1].isPrimeEvening)
    }

    func testRejectsMalformedClockValuesAndHidesOutOfTimelineWindowBlocks() {
        let malformed = [
            CourtSlot(
                eventKey: "bad1", venueId: "dsh", courtName: "1号场",
                bookingDate: "2026-12-12", startTime: "24:30", endTime: "25:00",
                firstObservedAt: nil, lastObservedAt: nil
            ),
            CourtSlot(
                eventKey: "early", venueId: "dsh", courtName: "1号场",
                bookingDate: "2026-12-12", startTime: "05:00", endTime: "06:30",
                firstObservedAt: nil, lastObservedAt: nil
            ),
            CourtSlot(
                eventKey: "valid", venueId: "dsh", courtName: "1号场",
                bookingDate: "2026-12-12", startTime: "23:00", endTime: "24:00",
                firstObservedAt: nil, lastObservedAt: nil
            ),
        ]
        let blocks = SlotTimelineEngine.coalesce(slots: malformed)
        XCTAssertEqual(blocks.count, 2)
        XCTAssertEqual(blocks[0].rangeLabel, "05:00–06:30")
        XCTAssertEqual(blocks[0].timelineWidthFraction, 0)
        XCTAssertEqual(blocks[1].rangeLabel, "23:00–24:00")
        XCTAssertEqual(blocks[1].timelineWidthFraction, 0)
    }

    func testSnapshotComputesEveningRadarVectorAndPrioritizesPrimeEveningCourts() {
        let venue = VenueSummary(
            id: "dsh",
            name: "大沙河国际网球中心",
            healthy: true,
            lastInspectionAt: "2026-12-12T01:00:00Z",
            lastNotificationAt: nil,
            availableSlotCount: 3,
            availableSlots: [
                CourtSlot(
                    eventKey: "a", venueId: "dsh", courtName: "网球场3",
                    bookingDate: "2026-12-12", startTime: "08:00", endTime: "10:00",
                    firstObservedAt: nil, lastObservedAt: nil
                ),
                CourtSlot(
                    eventKey: "b", venueId: "dsh", courtName: "1号风雨场",
                    bookingDate: "2026-12-12", startTime: "19:00", endTime: "21:00",
                    firstObservedAt: nil, lastObservedAt: nil
                ),
                CourtSlot(
                    eventKey: "c", venueId: "dsh", courtName: "2号风雨场",
                    bookingDate: "2026-12-12", startTime: "20:00", endTime: "22:00",
                    firstObservedAt: nil, lastObservedAt: nil
                ),
            ],
            bookingChannel: BookingChannel(
                programId: "wx", miniProgramName: "威逊文体", miniProgramLink: "#小程序://威逊文体/abc", copyHint: ""
            )
        )

        let snap = SlotTimelineEngine.snapshot(for: venue, on: "2026-12-12")
        XCTAssertEqual(snap.totalBlockCount, 3)
        XCTAssertEqual(snap.primeEveningBlockCount, 2)
        // [18:00, 19:00, 20:00, 21:00] -> 0 courts @18, 1 @19, 2 @20, 1 @21
        XCTAssertEqual(snap.eveningHourCounts, [0, 1, 2, 1])
        XCTAssertEqual(snap.courts.first?.courtName, "1号风雨场")
        XCTAssertEqual(snap.previewBlocks.first?.rangeLabel, "19:00–21:00")
    }

    func testVenueDirectoryResolvesDistrictsAndIndoorBadges() {
        let ppba = VenueSummary(
            id: "ppba", name: "PICKLE POP宝安", healthy: true,
            lastInspectionAt: nil, lastNotificationAt: nil,
            availableSlotCount: 0, availableSlots: [],
            bookingChannel: BookingChannel(programId: nil, miniProgramName: nil, miniProgramLink: nil, copyHint: "")
        )
        let meta = VenueDirectory.metadata(for: ppba)
        XCTAssertEqual(meta.district, .baoan)
        XCTAssertTrue(meta.hasIndoorCourts)

        let unknownIndoor = VenueSummary(
            id: "custom_venue", name: "龙华新建网球中心", healthy: true,
            lastInspectionAt: nil, lastNotificationAt: nil,
            availableSlotCount: 1,
            availableSlots: [
                CourtSlot(
                    eventKey: "x", venueId: "custom_venue", courtName: "1号风雨场",
                    bookingDate: "2026-12-12", startTime: "19:00", endTime: "20:00",
                    firstObservedAt: nil, lastObservedAt: nil
                )
            ],
            bookingChannel: BookingChannel(programId: nil, miniProgramName: nil, miniProgramLink: nil, copyHint: "")
        )
        let inferred = VenueDirectory.metadata(for: unknownIndoor)
        XCTAssertEqual(inferred.district, .longhua)
        XCTAssertTrue(inferred.hasIndoorCourts)
    }

    @MainActor
    func testThemeManagerPersistsAllFourGrandSlamThemesAndIgnoresLegacyAppearanceOverride() {
        let suite = "group.com.zacks.tennisalerts.test.\(UUID().uuidString)"
        defer { UserDefaults(suiteName: suite)?.removePersistentDomain(forName: suite) }

        let manager = ThemeManager(appGroupID: suite)
        XCTAssertEqual(manager.theme, .wimbledon)

        for slam in GrandSlamTheme.allCases {
            manager.theme = slam
            XCTAssertEqual(ThemeStorageKeys.loadTheme(appGroupID: suite), slam)
            let lightPalette = slam.palette(for: .light)
            let darkPalette = slam.palette(for: .dark)
            XCTAssertFalse(lightPalette.isDark)
            XCTAssertTrue(darkPalette.isDark)
        }

        // Legacy forced Light/Dark preference is discarded on launch.
        let defaults = ThemeStorageKeys.sharedDefaults(appGroupID: suite)
        defaults.set("dark", forKey: ThemeStorageKeys.appearanceKey)
        _ = ThemeManager(appGroupID: suite)
        XCTAssertNil(defaults.object(forKey: ThemeStorageKeys.appearanceKey))
    }

    func testDateOptionsAndFullDateAlwaysIncludeWeekdayWithoutDuplication() {
        let ref = TimestampFormatter.parseISO8601("2026-12-12T10:00:00+08:00")!
        let options = SlotTimelineEngine.upcomingDateOptions(from: ref, count: 4)
        XCTAssertEqual(options.count, 4)

        XCTAssertEqual(options[0].primaryLabel, "今天")
        XCTAssertEqual(options[0].compactSubLabel, "12/12 周六")
        XCTAssertEqual(options[0].fullDisplayLabel, "今天 12/12 周六")

        XCTAssertEqual(options[1].primaryLabel, "明天")
        XCTAssertEqual(options[1].compactSubLabel, "12/13 周日")
        XCTAssertEqual(options[1].fullDisplayLabel, "明天 12/13 周日")

        XCTAssertEqual(options[2].primaryLabel, "后天")
        XCTAssertEqual(options[2].compactSubLabel, "12/14 周一")
        XCTAssertEqual(options[2].fullDisplayLabel, "后天 12/14 周一")

        XCTAssertEqual(options[3].primaryLabel, "周二")
        XCTAssertEqual(options[3].compactSubLabel, "12/15")
        XCTAssertEqual(options[3].fullDisplayLabel, "周二 12/15")

        XCTAssertEqual(VenueSummary.formatFullDateWithWeekday("2026-12-13"), "2026-12-13 周日")
        XCTAssertEqual(VenueSummary.formatBookingDate("2026-12-14"), "12-14 周一")
    }
}
