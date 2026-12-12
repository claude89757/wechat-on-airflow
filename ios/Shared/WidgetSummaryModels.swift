import Foundation

struct WidgetVenueItem: Codable, Equatable, Sendable, Identifiable {
    let id: String
    let name: String
    let healthy: Bool
    let openSlots: Int
    let nextSlotLabel: String?
}

struct WidgetSummaryResponse: Codable, Equatable, Sendable {
    let generatedAt: String
    let proActive: Bool
    let isOffHours: Bool
    let luluState: String
    let luluLabel: String
    let totalOpenSlots: Int
    let lastInspectionAt: String?
    let venues: [WidgetVenueItem]
}

enum ZacksDeepLink: Equatable, Sendable {
    case venue(String)
    case paywall
    case alerts
    case account
    case courts

    static let scheme = "zackstennis"

    static var courtsURL: URL {
        URL(string: "\(scheme)://courts")!
    }

    static func url(for venueID: String) -> URL {
        let trimmed = venueID.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !trimmed.isEmpty,
              let encoded = trimmed.addingPercentEncoding(withAllowedCharacters: .urlPathAllowed),
              let url = URL(string: "\(scheme)://venue/\(encoded)") else {
            return courtsURL
        }
        return url
    }

    static var paywallURL: URL {
        URL(string: "\(scheme)://paywall")!
    }

    static var alertsURL: URL {
        URL(string: "\(scheme)://alerts")!
    }

    static var accountURL: URL {
        URL(string: "\(scheme)://account")!
    }

    static func parse(_ url: URL) -> ZacksDeepLink? {
        guard url.scheme?.lowercased() == scheme else { return nil }
        let host = (url.host() ?? "").lowercased()
        switch host {
        case "venue":
            let venueID = url.pathComponents.dropFirst().first?.trimmingCharacters(in: .whitespacesAndNewlines)
            if let venueID, !venueID.isEmpty {
                return .venue(venueID)
            }
            return .courts
        case "paywall":
            return .paywall
        case "alerts":
            return .alerts
        case "account":
            return .account
        default:
            return .courts
        }
    }
}
