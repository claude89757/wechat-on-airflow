#if DEBUG
import Foundation
import SwiftUI

enum ScreenshotDemoSupport {
    static var requestedScene: String? {
        argumentValue(after: "--screenshot-scene")
    }

    static var requestedTheme: GrandSlamTheme? {
        argumentValue(after: "--screenshot-theme").flatMap(GrandSlamTheme.init(rawValue:))
    }

    static var requestedAppearance: AppAppearanceMode? {
        argumentValue(after: "--screenshot-appearance").flatMap(AppAppearanceMode.init(rawValue:))
    }

    private static func argumentValue(after flag: String) -> String? {
        let args = ProcessInfo.processInfo.arguments
        guard let idx = args.firstIndex(of: flag), idx + 1 < args.count else {
            return nil
        }
        return args[idx + 1]
    }

    @MainActor
    static func applyIfRequested(store: AppStore, themeManager: ThemeManager) -> Bool {
        guard let scene = requestedScene else { return false }

        if let theme = requestedTheme {
            themeManager.theme = theme
        }
        if let appearance = requestedAppearance {
            themeManager.appearance = appearance
        }

        let dates = SlotTimelineEngine.upcomingDateOptions(count: 4)
        let today = dates.first?.isoDate ?? "2026-12-12"
        let tomorrow = dates.count > 1 ? dates[1].isoDate : "2026-12-13"
        let nowISO = ISO8601DateFormatter().string(from: Date())

        let venues: [VenueSummary] = [
            VenueSummary(
                id: "dsh",
                name: "大沙河国际网球中心",
                healthy: true,
                lastInspectionAt: nowISO,
                lastNotificationAt: nowISO,
                availableSlotCount: 6,
                availableSlots: [
                    CourtSlot(eventKey: "d1", venueId: "dsh", courtName: "1号风雨场", bookingDate: today, startTime: "08:00", endTime: "10:00", firstObservedAt: nowISO, lastObservedAt: nowISO),
                    CourtSlot(eventKey: "d2", venueId: "dsh", courtName: "1号风雨场", bookingDate: today, startTime: "19:00", endTime: "21:00", firstObservedAt: nowISO, lastObservedAt: nowISO),
                    CourtSlot(eventKey: "d3", venueId: "dsh", courtName: "2号风雨场", bookingDate: today, startTime: "10:00", endTime: "12:00", firstObservedAt: nowISO, lastObservedAt: nowISO),
                    CourtSlot(eventKey: "d4", venueId: "dsh", courtName: "2号风雨场", bookingDate: today, startTime: "20:00", endTime: "22:00", firstObservedAt: nowISO, lastObservedAt: nowISO),
                    CourtSlot(eventKey: "d5", venueId: "dsh", courtName: "网球场 3", bookingDate: today, startTime: "16:00", endTime: "18:00", firstObservedAt: nowISO, lastObservedAt: nowISO),
                    CourtSlot(eventKey: "d6", venueId: "dsh", courtName: "网球场 3", bookingDate: today, startTime: "19:00", endTime: "20:00", firstObservedAt: nowISO, lastObservedAt: nowISO),
                ],
                bookingChannel: BookingChannel(
                    programId: "dsh",
                    miniProgramName: "威逊文体",
                    miniProgramLink: "#小程序://威逊文体/il2QpVgwVeghPtg",
                    copyHint: "复制口令后，打开微信粘贴发送给自己或任意聊天，点击即可进入「威逊文体」订场。"
                )
            ),
            VenueSummary(
                id: "swjj",
                name: "深湾竞界",
                healthy: true,
                lastInspectionAt: nowISO,
                lastNotificationAt: nowISO,
                availableSlotCount: 4,
                availableSlots: [
                    CourtSlot(eventKey: "s1", venueId: "swjj", courtName: "VIP网球风雨场4号", bookingDate: today, startTime: "18:00", endTime: "20:00", firstObservedAt: nowISO, lastObservedAt: nowISO),
                    CourtSlot(eventKey: "s2", venueId: "swjj", courtName: "VIP网球风雨场5号", bookingDate: today, startTime: "19:00", endTime: "21:00", firstObservedAt: nowISO, lastObservedAt: nowISO),
                    CourtSlot(eventKey: "s3", venueId: "swjj", courtName: "网球标准场1号", bookingDate: today, startTime: "21:00", endTime: "22:00", firstObservedAt: nowISO, lastObservedAt: nowISO),
                    CourtSlot(eventKey: "s4", venueId: "swjj", courtName: "VIP网球风雨场4号", bookingDate: tomorrow, startTime: "19:00", endTime: "21:00", firstObservedAt: nowISO, lastObservedAt: nowISO),
                ],
                bookingChannel: BookingChannel(
                    programId: "swjj",
                    miniProgramName: "深湾竞界智享订场",
                    miniProgramLink: "#小程序://深湾竞界智享订场/sPHQZElfQM9p8ie",
                    copyHint: "复制口令后打开微信即可进入「深湾竞界智享订场」订场。"
                )
            ),
            VenueSummary(
                id: "szw",
                name: "深圳湾",
                healthy: true,
                lastInspectionAt: nowISO,
                lastNotificationAt: nowISO,
                availableSlotCount: 3,
                availableSlots: [
                    CourtSlot(eventKey: "z1", venueId: "szw", courtName: "风雨网球1号", bookingDate: today, startTime: "19:30", endTime: "21:30", firstObservedAt: nowISO, lastObservedAt: nowISO),
                    CourtSlot(eventKey: "z2", venueId: "szw", courtName: "网球5号", bookingDate: today, startTime: "18:00", endTime: "20:00", firstObservedAt: nowISO, lastObservedAt: nowISO),
                    CourtSlot(eventKey: "z3", venueId: "szw", courtName: "风雨网球2号", bookingDate: tomorrow, startTime: "18:30", endTime: "20:30", firstObservedAt: nowISO, lastObservedAt: nowISO),
                ],
                bookingChannel: BookingChannel(
                    programId: "weilaihui",
                    miniProgramName: "未来荟",
                    miniProgramLink: "#小程序://未来荟/XL8wsbG5boBuZSl",
                    copyHint: "复制口令后打开微信即可进入「未来荟」订场。"
                )
            ),
            VenueSummary(
                id: "ppba",
                name: "PICKLE POP宝安",
                healthy: true,
                lastInspectionAt: nowISO,
                lastNotificationAt: nowISO,
                availableSlotCount: 2,
                availableSlots: [
                    CourtSlot(eventKey: "p1", venueId: "ppba", courtName: "1号澳网风VIP风雨馆", bookingDate: today, startTime: "19:00", endTime: "21:00", firstObservedAt: nowISO, lastObservedAt: nowISO),
                    CourtSlot(eventKey: "p2", venueId: "ppba", courtName: "2号法网风VIP风雨馆", bookingDate: today, startTime: "20:00", endTime: "22:00", firstObservedAt: nowISO, lastObservedAt: nowISO),
                ],
                bookingChannel: BookingChannel(
                    programId: "ppba",
                    miniProgramName: "PICKLEPOP宝安摩天轮馆",
                    miniProgramLink: "#小程序://PICKLEPOP宝安摩天轮馆/PK3I72u2dNFoA2b",
                    copyHint: "复制口令后打开微信即可进入「PICKLEPOP宝安摩天轮馆」订场。"
                )
            ),
            VenueSummary(
                id: "tyzx",
                name: "深圳市体育中心",
                healthy: true,
                lastInspectionAt: nowISO,
                lastNotificationAt: nowISO,
                availableSlotCount: 2,
                availableSlots: [
                    CourtSlot(eventKey: "t1", venueId: "tyzx", courtName: "1号场", bookingDate: today, startTime: "18:00", endTime: "20:00", firstObservedAt: nowISO, lastObservedAt: nowISO),
                    CourtSlot(eventKey: "t2", venueId: "tyzx", courtName: "3号场", bookingDate: today, startTime: "14:00", endTime: "16:00", firstObservedAt: nowISO, lastObservedAt: nowISO),
                ],
                bookingChannel: BookingChannel(
                    programId: "tyzx",
                    miniProgramName: "i深体",
                    miniProgramLink: "#小程序://i深体/GA0nZbyQSAq9iSa",
                    copyHint: "复制口令后打开微信即可进入「i深体」订场。"
                )
            ),
        ]

        let demoPrefs = UserPreferences(
            quietHoursStart: 23,
            quietHoursEnd: 7,
            weatherGateEnabled: true,
            soundPreference: "tennis_pop",
            timeSensitiveEnabled: true
        )

        store.bootstrap = IosBootstrapResponse(
            generatedAt: nowISO,
            service: ServiceMeta(pushEnabled: true, minimumIosVersion: "17.0"),
            inspectionWindow: InspectionWindow(
                isOffHours: false,
                timezone: "Asia/Shanghai",
                localTimeLabel: "17:40",
                title: "实时巡检运行中",
                message: "31 家深圳网球场馆正在按分钟级频率自动监测空位。",
                nextResumeLabel: nil
            ),
            lulu: LuluStatus(state: .celebrating, label: "实时监测中", detail: "发现 17 个可订空位"),
            metrics: BootstrapMetrics(totalVenues: 31, healthyVenues: 31, venuesWithSlots: 24, totalAvailableSlots: 17),
            tierPolicy: TierPolicyMap(
                free: TierPolicy(maxSubscriptions: 2, dailyPushLimit: 10, terms: ["7d", "14d"], timeSensitiveEnabled: false, widgetsEnabled: false),
                pro: TierPolicy(maxSubscriptions: 20, dailyPushLimit: 200, terms: ["7d", "14d", "pro_ongoing"], timeSensitiveEnabled: true, widgetsEnabled: true)
            ),
            subscriptionCatalog: SubscriptionCatalog(
                subscriptionGroup: "Zacks Pro",
                products: [
                    SubscriptionProduct(productId: "com.zacks.tennisalerts.pro.monthly", billingPeriod: "monthly", displayName: "月度 Pro", referencePriceCny: 15, trialDays: 7, recommended: false),
                    SubscriptionProduct(productId: "com.zacks.tennisalerts.pro.quarterly", billingPeriod: "quarterly", displayName: "季度 Pro", referencePriceCny: 38, trialDays: 7, recommended: false),
                    SubscriptionProduct(productId: "com.zacks.tennisalerts.pro.yearly", billingPeriod: "yearly", displayName: "年度 Pro", referencePriceCny: 108, trialDays: 7, recommended: true),
                ]
            ),
            identity: IdentitySummary(
                authenticated: true,
                userId: "demo-user",
                shortId: "A8F2",
                tier: "free",
                activeSubscriptions: 2,
                pushesToday: 3,
                preferences: demoPrefs,
                entitlement: nil
            ),
            venues: venues
        )

        store.selectedDateISO = today
        store.favoriteVenueIDs = ["dsh", "szw"]
        store.isAuthenticated = true
        store.isShowingCachedSnapshot = false
        store.preferences = demoPrefs
        store.notificationAuthStatus = .authorized
        store.subscriptionsData = SubscriptionsListResponse(
            tier: "free",
            maxSubscriptions: 2,
            serverDate: today,
            pausedDates: [tomorrow],
            subscriptions: [
                IosSubscriptionItem(
                    id: "sub-1",
                    venueIds: ["dsh", "swjj"],
                    venueNames: ["大沙河国际网球中心", "深湾竞界"],
                    startTime: "18:00",
                    endTime: "22:00",
                    weekdays: [1, 2, 3, 4, 5],
                    preferencePreset: "weekday_evening",
                    preferenceLabel: "工作日晚间",
                    termCode: "14d",
                    durationDays: 14,
                    autoRenew: false,
                    pausedByDowngrade: false,
                    eligible: true,
                    active: true,
                    activeUntil: nil,
                    createdAt: nowISO
                ),
                IosSubscriptionItem(
                    id: "sub-2",
                    venueIds: ["szw", "ppba"],
                    venueNames: ["深圳湾", "PICKLE POP宝安"],
                    startTime: "08:00",
                    endTime: "12:00",
                    weekdays: [6, 7],
                    preferencePreset: "weekend_morning",
                    preferenceLabel: "周末上午",
                    termCode: "14d",
                    durationDays: 14,
                    autoRenew: false,
                    pausedByDowngrade: false,
                    eligible: true,
                    active: true,
                    activeUntil: nil,
                    createdAt: nowISO
                ),
            ]
        )
        let todayLabel = VenueSummary.formatBookingDate(today)
        store.alertHistory = [
            AlertHistoryItem(
                id: "al-1",
                venueId: "dsh",
                venueName: "大沙河国际网球中心",
                bookingDate: today,
                title: "大沙河国际网球中心 · \(todayLabel) 有空场",
                body: "19:00-21:00 1号风雨场、20:00-22:00 2号风雨场",
                submittedAt: nowISO
            ),
            AlertHistoryItem(
                id: "al-2",
                venueId: "szw",
                venueName: "深圳湾",
                bookingDate: today,
                title: "深圳湾 · \(todayLabel) 有空场",
                body: "19:30-21:30 风雨网球1号",
                submittedAt: nowISO
            ),
        ]

        switch scene {
        case "courts":
            store.selectedTab = .courts
        case "detail":
            store.selectedTab = .courts
            store.selectedVenue = venues.first
        case "alerts":
            store.selectedTab = .alerts
        case "account":
            store.selectedTab = .account
        case "paywall":
            store.selectedTab = .account
            store.showingPaywall = true
        default:
            store.selectedTab = .courts
        }
        return true
    }
}
#endif
