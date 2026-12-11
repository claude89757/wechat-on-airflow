import Foundation
import Security

protocol SessionStoring: Sendable {
    func loadSession() -> StoredAuthSession?
    func saveSession(_ session: StoredAuthSession)
    func clearSession()
    func loadOrCreateDeviceID() -> String
}

final class KeychainSessionStore: SessionStoring, Sendable {
    private let service: String
    private let accessGroup: String?
    private let sessionAccount = "zacks.ios.auth.session"
    private let deviceAccount = "zacks.ios.device.id"

    init(service: String = "com.zacks.tennisalerts.auth", accessGroup: String? = nil) {
        self.service = service
        self.accessGroup = accessGroup
    }

    func loadSession() -> StoredAuthSession? {
        guard let data = read(account: sessionAccount) else { return nil }
        return try? JSONDecoder().decode(StoredAuthSession.self, from: data)
    }

    func saveSession(_ session: StoredAuthSession) {
        guard let data = try? JSONEncoder().encode(session) else { return }
        write(data, account: sessionAccount)
    }

    func clearSession() {
        delete(account: sessionAccount)
    }

    func loadOrCreateDeviceID() -> String {
        if let data = read(account: deviceAccount),
           let existing = String(data: data, encoding: .utf8),
           UUID(uuidString: existing) != nil {
            return existing.lowercased()
        }
        let fresh = UUID().uuidString.lowercased()
        if let data = fresh.data(using: .utf8) {
            write(data, account: deviceAccount)
        }
        return fresh
    }

    private func baseQuery(account: String, includeAccessGroup: Bool) -> [String: Any] {
        var query: [String: Any] = [
            kSecClass as String: kSecClassGenericPassword,
            kSecAttrService as String: service,
            kSecAttrAccount as String: account,
        ]
        if includeAccessGroup, let accessGroup, !accessGroup.isEmpty {
            query[kSecAttrAccessGroup as String] = accessGroup
        }
        return query
    }

    private func read(account: String) -> Data? {
        if let data = readInternal(account: account, includeAccessGroup: true) {
            return data
        }
        return readInternal(account: account, includeAccessGroup: false)
    }

    private func readInternal(account: String, includeAccessGroup: Bool) -> Data? {
        var query = baseQuery(account: account, includeAccessGroup: includeAccessGroup)
        query[kSecReturnData as String] = true
        query[kSecMatchLimit as String] = kSecMatchLimitOne
        var result: AnyObject?
        let status = SecItemCopyMatching(query as CFDictionary, &result)
        guard status == errSecSuccess else { return nil }
        return result as? Data
    }

    private func write(_ data: Data, account: String) {
        if writeInternal(data, account: account, includeAccessGroup: true) {
            return
        }
        // Unsigned simulator builds without Keychain Sharing entitlement fall back cleanly.
        _ = writeInternal(data, account: account, includeAccessGroup: false)
    }

    private func writeInternal(_ data: Data, account: String, includeAccessGroup: Bool) -> Bool {
        let query = baseQuery(account: account, includeAccessGroup: includeAccessGroup)
        SecItemDelete(query as CFDictionary)
        var attributes = query
        attributes[kSecValueData as String] = data
        attributes[kSecAttrAccessible as String] = kSecAttrAccessibleAfterFirstUnlockThisDeviceOnly
        return SecItemAdd(attributes as CFDictionary, nil) == errSecSuccess
    }

    private func delete(account: String) {
        SecItemDelete(baseQuery(account: account, includeAccessGroup: true) as CFDictionary)
        SecItemDelete(baseQuery(account: account, includeAccessGroup: false) as CFDictionary)
    }
}
