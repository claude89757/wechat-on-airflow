import Foundation

struct ActiveCatalogEntry: Codable, Equatable, Sendable, Identifiable {
    var id: String { "\(cityCode):\(sportType)" }
    let cityCode: String
    let cityName: String
    let sportType: String
    let sportName: String
    let emoji: String
    let subtitle: String
    let venueCount: Int
    let active: Bool

    static let shenzhenTennis = ActiveCatalogEntry(
        cityCode: "shenzhen",
        cityName: "深圳",
        sportType: "tennis",
        sportName: "网球",
        emoji: "🎾",
        subtitle: "实时空位巡检 · 支持风雨场过滤",
        venueCount: 16,
        active: true
    )

    var pillLabel: String {
        "\(cityName) · \(sportName)"
    }
}

struct UpcomingCatalogEntry: Codable, Equatable, Sendable, Identifiable {
    var id: String { "\(cityCode):\(sportType)" }
    let cityCode: String
    let cityName: String
    let sportType: String
    let sportName: String
    let emoji: String
    let status: String
    let requestCount: Int
    let totalVotes: Int
}

struct DemandSummary: Codable, Equatable, Sendable {
    let totalApproved: Int
    let developingCount: Int
    let evaluatingCount: Int
    let collectedCount: Int
    let launchedCount: Int
}

struct SupportedSport: Codable, Equatable, Sendable, Identifiable {
    var id: String { code }
    let code: String
    let name: String
    let emoji: String
}

struct PopularCity: Codable, Equatable, Sendable, Identifiable {
    var id: String { code }
    let code: String
    let name: String
}

struct QuickReactionTag: Codable, Equatable, Sendable, Identifiable {
    var id: String { code }
    let code: String
    let label: String
    let sfSymbol: String

    static let defaults: [QuickReactionTag] = [
        QuickReactionTag(code: "evening", label: "急需晚场提醒", sfSymbol: "moon.stars.fill"),
        QuickReactionTag(code: "weekend", label: "周末常去", sfSymbol: "sun.max.fill"),
        QuickReactionTag(code: "indoor", label: "希望支持室内/风雨场", sfSymbol: "house.fill"),
        QuickReactionTag(code: "hard_to_book", label: "这家特别难抢", sfSymbol: "bolt.fill"),
    ]
}

struct DemandFeatureFlags: Codable, Equatable, Sendable {
    let commentsMode: String
    let commentsEnabled: Bool

    static let disabled = DemandFeatureFlags(commentsMode: "disabled", commentsEnabled: false)
}

struct CatalogPayload: Codable, Equatable, Sendable {
    let defaultCityCode: String
    let defaultSportType: String
    let activeEntries: [ActiveCatalogEntry]
    let upcomingEntries: [UpcomingCatalogEntry]
    let demandSummary: DemandSummary
    let supportedSports: [SupportedSport]
    let popularCities: [PopularCity]
    let quickTags: [QuickReactionTag]
    let featureFlags: DemandFeatureFlags
}

struct VenueRequestTimelineItem: Codable, Equatable, Sendable, Identifiable {
    var id: String { "\(date)|\(text)" }
    let date: String
    let text: String
}

struct VenueRequestItem: Codable, Equatable, Sendable, Identifiable {
    let id: String
    let cityCode: String
    let cityName: String
    let sportType: String
    let sportName: String
    let sportEmoji: String
    let venueName: String
    let status: String
    let moderationStatus: String
    let mergedIntoId: String?
    let latestUpdate: String
    let voteCount: Int
    let myVoted: Bool
    let isMine: Bool
    let isSeed: Bool
    let canBlockSubmitter: Bool
    let submitterRef: String?
    let tagCounts: [String: Int]
    let myTags: [String]
    let createdAt: String?
    let updatedAt: String?
    let timeline: [VenueRequestTimelineItem]?
    let privateBookingNotes: String?

    var statusDisplayLabel: String {
        switch status {
        case "developing": return "开发中"
        case "evaluating": return "评估中"
        case "launched": return "已上线"
        case "declined": return "暂不接入"
        default: return "已收录"
        }
    }

    var progressStageIndex: Int {
        switch status {
        case "launched": return 4
        case "developing": return 3
        case "evaluating": return 2
        default: return 1
        }
    }

    var isPendingReview: Bool {
        moderationStatus == "pending_review"
    }

    func updatingVote(myVoted: Bool, voteCount: Int) -> VenueRequestItem {
        VenueRequestItem(
            id: id,
            cityCode: cityCode,
            cityName: cityName,
            sportType: sportType,
            sportName: sportName,
            sportEmoji: sportEmoji,
            venueName: venueName,
            status: status,
            moderationStatus: moderationStatus,
            mergedIntoId: mergedIntoId,
            latestUpdate: latestUpdate,
            voteCount: voteCount,
            myVoted: myVoted,
            isMine: isMine,
            isSeed: isSeed,
            canBlockSubmitter: canBlockSubmitter,
            submitterRef: submitterRef,
            tagCounts: tagCounts,
            myTags: myTags,
            createdAt: createdAt,
            updatedAt: updatedAt,
            timeline: timeline,
            privateBookingNotes: privateBookingNotes
        )
    }

    func updatingTags(tagCounts: [String: Int], myTags: [String]) -> VenueRequestItem {
        VenueRequestItem(
            id: id,
            cityCode: cityCode,
            cityName: cityName,
            sportType: sportType,
            sportName: sportName,
            sportEmoji: sportEmoji,
            venueName: venueName,
            status: status,
            moderationStatus: moderationStatus,
            mergedIntoId: mergedIntoId,
            latestUpdate: latestUpdate,
            voteCount: voteCount,
            myVoted: myVoted,
            isMine: isMine,
            isSeed: isSeed,
            canBlockSubmitter: canBlockSubmitter,
            submitterRef: submitterRef,
            tagCounts: tagCounts,
            myTags: myTags,
            createdAt: createdAt,
            updatedAt: updatedAt,
            timeline: timeline,
            privateBookingNotes: privateBookingNotes
        )
    }
}

struct SimilarVenueRequestMatch: Codable, Equatable, Sendable, Identifiable {
    let id: String
    let cityName: String
    let sportName: String
    let sportEmoji: String
    let venueName: String
    let status: String
    let voteCount: Int
}

struct SimilarVenueRequestsResponse: Codable, Equatable, Sendable {
    let matches: [SimilarVenueRequestMatch]
}

struct VenueRequestsResponse: Codable, Equatable, Sendable {
    let items: [VenueRequestItem]
    let summary: DemandSummary
    let featureFlags: DemandFeatureFlags
}

struct VenueRequestDetailResponse: Codable, Equatable, Sendable {
    let request: VenueRequestItem
    let featureFlags: DemandFeatureFlags
}

struct CreateVenueRequestPayload: Encodable, Sendable {
    let cityCode: String?
    let cityName: String
    let sportType: String
    let venueName: String
    let privateBookingNotes: String?
}

struct CreateVenueRequestResponse: Codable, Equatable, Sendable {
    let request: VenueRequestItem
    let message: String
}

struct ToggleVoteResponse: Codable, Equatable, Sendable {
    let requestId: String
    let myVoted: Bool
    let voteCount: Int
}

struct ToggleTagResponse: Codable, Equatable, Sendable {
    let requestId: String
    let tagCode: String
    let active: Bool
    let tagCounts: [String: Int]
    let myTags: [String]
}

struct PrivateNoteResponse: Codable, Equatable, Sendable {
    let id: String
    let requestId: String
    let saved: Bool
    let message: String
}

struct ReportContentResponse: Codable, Equatable, Sendable {
    let id: String
    let reported: Bool
    let message: String
}

struct BlockUserResponse: Codable, Equatable, Sendable {
    let blocked: Bool
    let message: String
}
