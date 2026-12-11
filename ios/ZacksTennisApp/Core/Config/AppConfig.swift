import Foundation

struct AppConfig: Sendable, Equatable {
    let apiBaseURL: URL
    let appGroupID: String
    let legalBaseURL: URL
    let appVersion: String
    let buildNumber: String

    var privacyPolicyURL: URL {
        legalBaseURL.appending(path: "legal/privacy")
    }

    var termsOfServiceURL: URL {
        legalBaseURL.appending(path: "legal/terms")
    }

    var supportURL: URL {
        legalBaseURL.appending(path: "legal/support")
    }

    static func load(from bundle: Bundle = .main) -> AppConfig {
        let rawAPI = (bundle.object(forInfoDictionaryKey: "API_BASE_URL") as? String)?
            .trimmingCharacters(in: .whitespacesAndNewlines)
        let rawLegal = (bundle.object(forInfoDictionaryKey: "LEGAL_BASE_URL") as? String)?
            .trimmingCharacters(in: .whitespacesAndNewlines)
        let groupID = (bundle.object(forInfoDictionaryKey: "APP_GROUP_ID") as? String)?
            .trimmingCharacters(in: .whitespacesAndNewlines)
        let version = (bundle.object(forInfoDictionaryKey: "CFBundleShortVersionString") as? String) ?? "1.0.0"
        let build = (bundle.object(forInfoDictionaryKey: "CFBundleVersion") as? String) ?? "1"

        let fallbackURL = URL(string: "https://courts.zacks.vision")!
        let apiURL = Self.normalizedURL(from: rawAPI) ?? fallbackURL
        let legalURL = Self.normalizedURL(from: rawLegal) ?? fallbackURL

        return AppConfig(
            apiBaseURL: apiURL,
            appGroupID: (groupID?.isEmpty == false ? groupID! : "group.com.zacks.tennisalerts"),
            legalBaseURL: legalURL,
            appVersion: version,
            buildNumber: build
        )
    }

    static func normalizedURL(from raw: String?) -> URL? {
        guard let raw, !raw.isEmpty else { return nil }
        let trimmed = raw.hasSuffix("/") ? String(raw.dropLast()) : raw
        guard let url = URL(string: trimmed), url.scheme == "https" || url.scheme == "http" else {
            return nil
        }
        return url
    }
}
