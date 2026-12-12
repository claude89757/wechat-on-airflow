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
    private let legacyAccessGroup: String?
    private let sessionAccount = "zacks.ios.auth.session"
    private let deviceAccount = "zacks.ios.device.id"

    init(
        service: String = "com.zacks.tennisalerts.auth",
        accessGroup: String? = nil,
        legacyAccessGroup: String? = nil
    ) {
        self.service = service
        self.accessGroup = accessGroup
        if let legacyAccessGroup, legacyAccessGroup != accessGroup {
            self.legacyAccessGroup = legacyAccessGroup
        } else {
            self.legacyAccessGroup = nil
        }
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

    private func baseQuery(account: String, group: String?) -> [String: Any] {
        var query: [String: Any] = [
            kSecClass as String: kSecClassGenericPassword,
            kSecAttrService as String: service,
            kSecAttrAccount as String: account,
        ]
        if let group, !group.isEmpty {
            query[kSecAttrAccessGroup as String] = group
        }
        return query
    }

    private func read(account: String) -> Data? {
        if let accessGroup, !accessGroup.isEmpty,
           let data = readInternal(account: account, group: accessGroup) {
            return data
        }
        // Seamless upgrade migration from earlier builds using App Group or default Keychain bucket.
        if let legacyAccessGroup, !legacyAccessGroup.isEmpty,
           let data = readInternal(account: account, group: legacyAccessGroup) {
            migrateToPrimary(data, account: account)
            return data
        }
        if let data = readInternal(account: account, group: nil) {
            migrateToPrimary(data, account: account)
            return data
        }
        return nil
    }

    private func migrateToPrimary(_ data: Data, account: String) {
        guard let accessGroup, !accessGroup.isEmpty else { return }
        if upsertInternal(data, account: account, group: accessGroup) {
            deleteFromOtherGroups(account: account, keeping: accessGroup)
        }
    }

    private func readInternal(account: String, group: String?) -> Data? {
        var query = baseQuery(account: account, group: group)
        query[kSecReturnData as String] = true
        query[kSecMatchLimit as String] = kSecMatchLimitOne
        var result: AnyObject?
        let status = SecItemCopyMatching(query as CFDictionary, &result)
        guard status == errSecSuccess else { return nil }
        return result as? Data
    }

    private func write(_ data: Data, account: String) {
        if let accessGroup, !accessGroup.isEmpty,
           upsertInternal(data, account: account, group: accessGroup) {
            // Remove older duplicates ONLY in non-primary groups so we never wipe accessGroup itself.
            deleteFromOtherGroups(account: account, keeping: accessGroup)
            return
        }
        // Unsigned simulator builds without Keychain Sharing entitlement fall back cleanly
        // and remove stale primary/legacy items if any existed.
        if let accessGroup, !accessGroup.isEmpty {
            SecItemDelete(baseQuery(account: account, group: accessGroup) as CFDictionary)
        }
        if let legacyAccessGroup, !legacyAccessGroup.isEmpty {
            SecItemDelete(baseQuery(account: account, group: legacyAccessGroup) as CFDictionary)
        }
        _ = upsertInternal(data, account: account, group: nil)
    }

    /// Deletes stale copies of `account` in every keychain access group EXCEPT `primaryGroup`.
    /// Never calls `SecItemDelete` without `kSecAttrAccessGroup`, which would also delete `primaryGroup`.
    private func deleteFromOtherGroups(account: String, keeping primaryGroup: String) {
        var query = baseQuery(account: account, group: nil)
        query[kSecReturnAttributes as String] = true
        query[kSecMatchLimit as String] = kSecMatchLimitAll
        var result: AnyObject?
        let status = SecItemCopyMatching(query as CFDictionary, &result)
        guard status == errSecSuccess, let items = result as? [[String: Any]] else {
            return
        }
        var groupsToDelete: Set<String> = []
        for item in items {
            if let group = item[kSecAttrAccessGroup as String] as? String,
               !group.isEmpty,
               group != primaryGroup {
                groupsToDelete.insert(group)
            }
        }
        for otherGroup in groupsToDelete {
            SecItemDelete(baseQuery(account: account, group: otherGroup) as CFDictionary)
        }
    }

    private func upsertInternal(_ data: Data, account: String, group: String?) -> Bool {
        let query = baseQuery(account: account, group: group)
        let updateFields: [String: Any] = [
            kSecValueData as String: data,
            kSecAttrAccessible as String: kSecAttrAccessibleAfterFirstUnlockThisDeviceOnly,
        ]
        let updateStatus = SecItemUpdate(query as CFDictionary, updateFields as CFDictionary)
        if updateStatus == errSecSuccess {
            return true
        }
        if updateStatus != errSecItemNotFound {
            return false
        }
        var attributes = query
        attributes[kSecValueData as String] = data
        attributes[kSecAttrAccessible as String] = kSecAttrAccessibleAfterFirstUnlockThisDeviceOnly
        return SecItemAdd(attributes as CFDictionary, nil) == errSecSuccess
    }

    private func delete(account: String) {
        if let accessGroup, !accessGroup.isEmpty {
            SecItemDelete(baseQuery(account: account, group: accessGroup) as CFDictionary)
        }
        if let legacyAccessGroup, !legacyAccessGroup.isEmpty {
            SecItemDelete(baseQuery(account: account, group: legacyAccessGroup) as CFDictionary)
        }
        SecItemDelete(baseQuery(account: account, group: nil) as CFDictionary)
    }
}
