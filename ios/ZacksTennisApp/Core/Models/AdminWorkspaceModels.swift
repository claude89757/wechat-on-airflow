import Foundation

struct AdminPendingSummary: Codable, Equatable, Sendable {
    let pendingRequests: Int
    let openReports: Int

    var totalActionable: Int {
        pendingRequests + openReports
    }
}

struct AdminOverviewResponse: Codable, Equatable, Sendable {
    let generatedAt: String
    let totalActiveUsers: Int
    let proUsers: Int
    let activeSubscriptions: Int
    let pushesSubmittedToday: Int
    let pushesFailedToday: Int
    let pendingRequests: Int
    let approvedRequests: Int
    let developingRequests: Int
    let openReports: Int
    let pushEnabled: Bool
    let commentsMode: String
}

struct AdminPrivateNoteItem: Codable, Equatable, Sendable, Identifiable {
    let id: String
    let submitterShortId: String?
    let noteText: String
    let createdAt: String?
}

struct AdminVenueRequestItem: Codable, Equatable, Sendable, Identifiable {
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
    let submitterShortId: String?
    let privateBookingNotes: String?
    let privateNotes: [AdminPrivateNoteItem]
    let latestUpdate: String
    let timeline: [VenueRequestTimelineItem]
    let voteCount: Int
    let tagCounts: [String: Int]
    let isSeed: Bool
    let createdAt: String?
    let updatedAt: String?

    var statusLabel: String {
        switch status {
        case "developing": return "开发中"
        case "evaluating": return "评估中"
        case "launched": return "已上线"
        case "declined": return "暂不接入"
        default: return "已收录"
        }
    }

    var moderationLabel: String {
        switch moderationStatus {
        case "pending_review": return "待审核"
        case "approved": return "已公示"
        case "merged": return "已合并"
        case "rejected": return "已驳回"
        default: return moderationStatus
        }
    }
}

struct AdminRequestsResponse: Codable, Equatable, Sendable {
    let items: [AdminVenueRequestItem]
}

struct AdminReportItem: Codable, Equatable, Sendable, Identifiable {
    let id: String
    let targetType: String
    let targetId: String
    let targetTitle: String
    let targetModerationStatus: String?
    let reporterShortId: String?
    let reason: String
    let detail: String?
    let status: String
    let createdAt: String?

    var reasonLabel: String {
        switch reason {
        case "spam_ad": return "垃圾广告/推广"
        case "duplicate": return "重复需求单"
        case "inappropriate": return "不当/违规内容"
        case "incorrect_info": return "场馆信息不实"
        default: return "其他原因"
        }
    }
}

struct AdminReportsResponse: Codable, Equatable, Sendable {
    let items: [AdminReportItem]
}

struct AdminIosUserItem: Codable, Equatable, Sendable, Identifiable {
    var id: String { userId }
    let userId: String
    let shortId: String
    let tier: String
    let entitlementSource: String
    let expiresAt: String?
    let autoRenewStatus: Bool
    let isAdmin: Bool
    let activeSubscriptions: Int
    let activeDevices: Int
    let pushesToday: Int
    let soundPreference: String
    let createdAt: String?
    let lastActiveAt: String?

    var isPaidAppleIAP: Bool {
        tier == "pro" && entitlementSource == "apple_iap"
    }

    var isOwnerCompPro: Bool {
        tier == "pro" && entitlementSource == "owner_comp"
    }

    var expirySummary: String {
        guard let expiresAt, !expiresAt.isEmpty else { return "—" }
        if expiresAt.hasPrefix("2099") { return "长期有效" }
        return "至 \(String(expiresAt.prefix(10)))"
    }
}

struct AdminUsersResponse: Codable, Equatable, Sendable {
    let users: [AdminIosUserItem]
}

struct AdminCompProResponse: Codable, Equatable, Sendable {
    let userId: String
    let shortId: String
    let tier: String
    let source: String
    let expiresAt: String?
    let message: String
}
