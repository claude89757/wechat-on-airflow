import Foundation

struct EntitlementSummary: Codable, Equatable, Sendable {
    let tier: String
    let active: Bool
    let source: String
    let productId: String?
    let expiresAt: String?
    let autoRenewStatus: Bool
}

struct UserPreferences: Codable, Equatable, Sendable {
    var quietHoursStart: Int?
    var quietHoursEnd: Int?
    var weatherGateEnabled: Bool
    var soundPreference: String
    var timeSensitiveEnabled: Bool

    private enum CodingKeys: String, CodingKey {
        case quietHoursStart
        case quietHoursEnd
        case weatherGateEnabled
        case soundPreference
        case timeSensitiveEnabled
    }

    // Explicitly encode nil quiet hours as JSON `null` so backend partial PATCH clears them cleanly.
    func encode(to encoder: Encoder) throws {
        var container = encoder.container(keyedBy: CodingKeys.self)
        try container.encode(quietHoursStart, forKey: .quietHoursStart)
        try container.encode(quietHoursEnd, forKey: .quietHoursEnd)
        try container.encode(weatherGateEnabled, forKey: .weatherGateEnabled)
        try container.encode(soundPreference, forKey: .soundPreference)
        try container.encode(timeSensitiveEnabled, forKey: .timeSensitiveEnabled)
    }

    static let defaultValue = UserPreferences(
        quietHoursStart: nil,
        quietHoursEnd: nil,
        weatherGateEnabled: true,
        soundPreference: "pure_rally",
        timeSensitiveEnabled: true
    )
}

struct UserProfileDTO: Codable, Equatable, Sendable {
    let userId: String
    let shortId: String
    let tier: String
    let entitlement: EntitlementSummary
    let preferences: UserPreferences
    let createdAt: String?
}

struct AuthSessionResponse: Codable, Equatable, Sendable {
    let accessToken: String
    let expiresIn: Int
    let refreshToken: String
    let refreshExpiresAt: String
    let user: UserProfileDTO
}

struct StoredAuthSession: Codable, Equatable, Sendable {
    let accessToken: String
    let refreshToken: String
    let userId: String
    let deviceId: String
}

struct IosSubscriptionItem: Codable, Equatable, Sendable, Identifiable {
    let id: String
    let venueIds: [String]
    let venueNames: [String]
    let startTime: String
    let endTime: String
    let weekdays: [Int]
    let preferencePreset: String
    let preferenceLabel: String
    let termCode: String
    let durationDays: Int
    let autoRenew: Bool
    let pausedByDowngrade: Bool
    let eligible: Bool
    let active: Bool
    let activeUntil: String?
    let createdAt: String?
}

struct SubscriptionsListResponse: Codable, Equatable, Sendable {
    let tier: String
    let maxSubscriptions: Int
    let serverDate: String
    let pausedDates: [String]
    let subscriptions: [IosSubscriptionItem]
}

struct CreateSubscriptionResponse: Codable, Equatable, Sendable {
    let subscription: IosSubscriptionItem
}

struct CreateSubscriptionPayload: Encodable, Sendable {
    let venueIds: [String]
    let startTime: String
    let endTime: String
    let weekdays: [Int]
    let termCode: String
}

struct DatePausesResponse: Codable, Equatable, Sendable {
    let action: String
    let serverDate: String
    let changedDates: [String]
    let pausedDates: [String]
}

struct SelfTestPushResponse: Codable, Equatable, Sendable {
    let queued: Bool
    let outboxId: String
    let deviceId: String
}

struct DeleteAccountResponse: Codable, Equatable, Sendable {
    let success: Bool
    let deletedAt: String
    let appleTokenRevoked: Bool
}

struct AlertHistoryItem: Codable, Equatable, Sendable, Identifiable {
    let id: String
    let venueId: String
    let venueName: String
    let bookingDate: String
    let title: String
    let body: String
    let submittedAt: String?
}

struct AlertHistoryResponse: Codable, Equatable, Sendable {
    let generatedAt: String
    let alerts: [AlertHistoryItem]
}
