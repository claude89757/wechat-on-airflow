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
    case courts

    static let scheme = "zackstennis"

    static func url(for venueID: String) -> URL {
        URL(string: "\(scheme)://venue/\(venueID)")!
    }

    static var paywallURL: URL {
        URL(string: "\(scheme)://paywall")!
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
        default:
            return .courts
        }
    }
}
