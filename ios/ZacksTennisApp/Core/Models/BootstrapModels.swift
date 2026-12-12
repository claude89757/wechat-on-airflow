import Foundation

struct IosBootstrapResponse: Codable, Equatable, Sendable {
    let generatedAt: String
    let service: ServiceMeta
    let inspectionWindow: InspectionWindow
    let lulu: LuluStatus
    let metrics: BootstrapMetrics
    let tierPolicy: TierPolicyMap
    let subscriptionCatalog: SubscriptionCatalog
    let activeSelection: ActiveCatalogEntry?
    let catalog: CatalogPayload?
    let identity: IdentitySummary
    let venues: [VenueSummary]

    init(
        generatedAt: String,
        service: ServiceMeta,
        inspectionWindow: InspectionWindow,
        lulu: LuluStatus,
        metrics: BootstrapMetrics,
        tierPolicy: TierPolicyMap,
        subscriptionCatalog: SubscriptionCatalog,
        activeSelection: ActiveCatalogEntry? = nil,
        catalog: CatalogPayload? = nil,
        identity: IdentitySummary,
        venues: [VenueSummary]
    ) {
        self.generatedAt = generatedAt
        self.service = service
        self.inspectionWindow = inspectionWindow
        self.lulu = lulu
        self.metrics = metrics
        self.tierPolicy = tierPolicy
        self.subscriptionCatalog = subscriptionCatalog
        self.activeSelection = activeSelection
        self.catalog = catalog
        self.identity = identity
        self.venues = venues
    }
}

struct ServiceMeta: Codable, Equatable, Sendable {
    let pushEnabled: Bool
    let minimumIosVersion: String
}

struct InspectionWindow: Codable, Equatable, Sendable {
    let isOffHours: Bool
    let timezone: String
    let localTimeLabel: String
    let title: String
    let message: String
    let nextResumeLabel: String?
}

enum LuluState: String, Codable, Equatable, Sendable, CaseIterable {
    case welcoming
    case idle
    case watching
    case happy
    case celebrating
    case concerned

    var sfSymbol: String {
        switch self {
        case .welcoming: return "hand.wave.fill"
        case .idle: return "tennisball.fill"
        case .watching: return "eye.circle.fill"
        case .happy: return "checkmark.seal.fill"
        case .celebrating: return "sparkles"
        case .concerned: return "exclamationmark.triangle.fill"
        }
    }
}

struct LuluStatus: Codable, Equatable, Sendable {
    let state: LuluState
    let label: String
    let detail: String
}

struct BootstrapMetrics: Codable, Equatable, Sendable {
    let totalVenues: Int
    let healthyVenues: Int
    let venuesWithSlots: Int
    let totalAvailableSlots: Int
}

struct TierPolicyMap: Codable, Equatable, Sendable {
    let free: TierPolicy
    let pro: TierPolicy
}

struct TierPolicy: Codable, Equatable, Sendable {
    let maxSubscriptions: Int
    let dailyPushLimit: Int
    let terms: [String]
    let timeSensitiveEnabled: Bool
    let widgetsEnabled: Bool
}

struct SubscriptionCatalog: Codable, Equatable, Sendable {
    let subscriptionGroup: String
    let products: [SubscriptionProduct]
}

struct SubscriptionProduct: Codable, Equatable, Sendable, Identifiable {
    var id: String { productId }
    let productId: String
    let billingPeriod: String
    let displayName: String
    let referencePriceCny: Int
    let trialDays: Int
    let recommended: Bool
}

struct IdentitySummary: Codable, Equatable, Sendable {
    let authenticated: Bool
    let userId: String?
    let shortId: String?
    let tier: String
    let isAdmin: Bool?
    let adminSummary: AdminPendingSummary?
    let activeSubscriptions: Int
    let pushesToday: Int
    let preferences: UserPreferences?
    let entitlement: EntitlementSummary?

    init(
        authenticated: Bool,
        userId: String?,
        shortId: String? = nil,
        tier: String,
        isAdmin: Bool? = nil,
        adminSummary: AdminPendingSummary? = nil,
        activeSubscriptions: Int,
        pushesToday: Int,
        preferences: UserPreferences? = nil,
        entitlement: EntitlementSummary? = nil
    ) {
        self.authenticated = authenticated
        self.userId = userId
        self.shortId = shortId
        self.tier = tier
        self.isAdmin = isAdmin
        self.adminSummary = adminSummary
        self.activeSubscriptions = activeSubscriptions
        self.pushesToday = pushesToday
        self.preferences = preferences
        self.entitlement = entitlement
    }
}

struct BookingChannel: Codable, Equatable, Sendable {
    let programId: String?
    let miniProgramName: String?
    let miniProgramLink: String?
    let copyHint: String

    var copyablePayload: String? {
        if let link = miniProgramLink, !link.isEmpty {
            return link
        }
        if let name = miniProgramName, !name.isEmpty {
            return name
        }
        return nil
    }
}

struct CourtSlot: Codable, Equatable, Sendable, Identifiable {
    var id: String { eventKey }
    let eventKey: String
    let venueId: String
    let courtName: String
    let bookingDate: String
    let startTime: String
    let endTime: String
    let firstObservedAt: String?
    let lastObservedAt: String?

    var timeRangeLabel: String {
        "\(startTime)-\(endTime)"
    }
}

struct SlotDateGroup: Equatable, Sendable, Identifiable {
    var id: String { bookingDate }
    let bookingDate: String
    let displayHeader: String
    let slots: [CourtSlot]
}

struct VenueSummary: Codable, Equatable, Sendable, Identifiable {
    let id: String
    let name: String
    let healthy: Bool
    let lastInspectionAt: String?
    let lastNotificationAt: String?
    let availableSlotCount: Int
    let availableSlots: [CourtSlot]
    let bookingChannel: BookingChannel

    var groupedSlotsByDate: [SlotDateGroup] {
        let grouped = Dictionary(grouping: availableSlots, by: \.bookingDate)
        return grouped.keys.sorted().map { bookingDate in
            let sortedSlots = (grouped[bookingDate] ?? []).sorted { lhs, rhs in
                if lhs.startTime != rhs.startTime {
                    return lhs.startTime < rhs.startTime
                }
                return lhs.courtName < rhs.courtName
            }
            return SlotDateGroup(
                bookingDate: bookingDate,
                displayHeader: Self.formatBookingDate(bookingDate),
                slots: sortedSlots
            )
        }
    }

    static func formatBookingDate(_ isoDate: String) -> String {
        let parts = isoDate.split(separator: "-")
        guard parts.count == 3,
              let year = Int(parts[0]),
              let month = Int(parts[1]),
              let day = Int(parts[2]) else {
            return isoDate
        }
        let shanghai = TimeZone(identifier: "Asia/Shanghai") ?? .gmt
        var components = DateComponents()
        components.year = year
        components.month = month
        components.day = day
        components.timeZone = shanghai
        var calendar = Calendar(identifier: .gregorian)
        calendar.timeZone = shanghai
        guard let date = calendar.date(from: components) else {
            return isoDate
        }
        let weekdayIndex = calendar.component(.weekday, from: date)
        let weekdays = ["", "周日", "周一", "周二", "周三", "周四", "周五", "周六"]
        let weekdayLabel = (weekdayIndex >= 1 && weekdayIndex < weekdays.count) ? weekdays[weekdayIndex] : ""
        return String(format: "%02d-%02d %@", month, day, weekdayLabel)
    }

    static func formatFullDateWithWeekday(_ isoDate: String) -> String {
        let trimmed = String(isoDate.prefix(10))
        let parts = trimmed.split(separator: "-")
        guard parts.count == 3,
              let year = Int(parts[0]),
              let month = Int(parts[1]),
              let day = Int(parts[2]) else {
            return trimmed
        }
        let shanghai = TimeZone(identifier: "Asia/Shanghai") ?? .gmt
        var components = DateComponents()
        components.year = year
        components.month = month
        components.day = day
        components.timeZone = shanghai
        var calendar = Calendar(identifier: .gregorian)
        calendar.timeZone = shanghai
        guard let date = calendar.date(from: components) else {
            return trimmed
        }
        let weekdayIndex = calendar.component(.weekday, from: date)
        let weekdays = ["", "周日", "周一", "周二", "周三", "周四", "周五", "周六"]
        let weekdayLabel = (weekdayIndex >= 1 && weekdayIndex < weekdays.count) ? weekdays[weekdayIndex] : ""
        return String(format: "%04d-%02d-%02d %@", year, month, day, weekdayLabel)
    }
}

struct VenueSlotsResponse: Codable, Equatable, Sendable {
    let generatedAt: String
    let venue: VenueSummary
}

enum TimestampFormatter {
    static func relativeTimeLabel(
        from isoString: String?,
        suffix: String,
        emptyLabel: String,
        now: Date = Date()
    ) -> String {
        guard let isoString, let date = parseISO8601(isoString) else {
            return emptyLabel
        }
        let elapsed = max(0, Int(now.timeIntervalSince(date)))
        if elapsed < 60 {
            return "刚刚\(suffix)"
        }
        if elapsed < 3600 {
            return "\(elapsed / 60) 分钟前\(suffix)"
        }
        if elapsed < 86400 {
            return "\(elapsed / 3600) 小时前\(suffix)"
        }
        return "\(elapsed / 86400) 天前\(suffix)"
    }

    static func relativeInspectionLabel(from isoString: String?, now: Date = Date()) -> String {
        relativeTimeLabel(from: isoString, suffix: "巡检", emptyLabel: "尚未巡检", now: now)
    }

    static func relativePushLabel(from isoString: String?, now: Date = Date()) -> String {
        relativeTimeLabel(from: isoString, suffix: "推送", emptyLabel: "刚刚推送", now: now)
    }

    static func parseISO8601(_ value: String) -> Date? {
        let withFraction = ISO8601DateFormatter()
        withFraction.formatOptions = [.withInternetDateTime, .withFractionalSeconds]
        if let date = withFraction.date(from: value) {
            return date
        }
        let basic = ISO8601DateFormatter()
        basic.formatOptions = [.withInternetDateTime]
        return basic.date(from: value)
    }
}
