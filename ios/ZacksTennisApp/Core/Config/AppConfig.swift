import Foundation

struct AppConfig: Sendable, Equatable {
    let apiBaseURL: URL
    let appGroupID: String
    let keychainAccessGroup: String?
    let legalBaseURL: URL
    let appVersion: String
    let buildNumber: String

    init(
        apiBaseURL: URL,
        appGroupID: String,
        keychainAccessGroup: String? = nil,
        legalBaseURL: URL,
        appVersion: String,
        buildNumber: String
    ) {
        self.apiBaseURL = apiBaseURL
        self.appGroupID = appGroupID
        self.keychainAccessGroup = keychainAccessGroup
        self.legalBaseURL = legalBaseURL
        self.appVersion = appVersion
        self.buildNumber = buildNumber
    }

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
        let rawKeychainGroup = (bundle.object(forInfoDictionaryKey: "KEYCHAIN_ACCESS_GROUP") as? String)?
            .trimmingCharacters(in: .whitespacesAndNewlines)
        let version = (bundle.object(forInfoDictionaryKey: "CFBundleShortVersionString") as? String) ?? "1.0.0"
        let build = (bundle.object(forInfoDictionaryKey: "CFBundleVersion") as? String) ?? "1"

        let fallbackURL = URL(string: "https://courts.zacks.vision")!
        let apiURL = Self.normalizedURL(from: rawAPI) ?? fallbackURL
        let legalURL = Self.normalizedURL(from: rawLegal) ?? fallbackURL
        let resolvedGroup = (groupID?.isEmpty == false ? groupID! : "group.com.zacks.tennisalerts")
        let resolvedKeychainGroup: String? = {
            guard let rawKeychainGroup,
                  !rawKeychainGroup.isEmpty,
                  !rawKeychainGroup.hasPrefix("."),
                  !rawKeychainGroup.contains("$(") else {
                return nil
            }
            return rawKeychainGroup
        }()

        return AppConfig(
            apiBaseURL: apiURL,
            appGroupID: resolvedGroup,
            keychainAccessGroup: resolvedKeychainGroup,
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
