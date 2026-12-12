import Combine
import Foundation
import StoreKit

struct VerifyIapResponse: Codable, Equatable, Sendable {
    let verified: Bool
    let entitlement: EntitlementSummary
    let restoredSubscriptions: Int
    let pausedExcessSubscriptions: Int
}

enum StorePurchaseOutcome: Equatable, Sendable {
    case verified(VerifyIapResponse)
    case pending
    case cancelled
}

@MainActor
final class StoreKitManager: ObservableObject {
    nonisolated static let productIDs: [String] = [
        "com.zacks.tennisalerts.pro.monthly",
        "com.zacks.tennisalerts.pro.quarterly",
        "com.zacks.tennisalerts.pro.yearly",
    ]

    @Published var products: [Product] = []
    @Published var isLoadingProducts = false
    @Published var isPurchasing = false
    @Published var isRestoring = false
    @Published var lastErrorMessage: String?

    private var updatesTask: Task<Void, Never>?

    deinit {
        updatesTask?.cancel()
    }

    func startObservingTransactions(
        verifyHandler: @escaping @Sendable (String) async throws -> VerifyIapResponse,
        onVerified: @escaping @MainActor (VerifyIapResponse) -> Void
    ) {
        guard updatesTask == nil else { return }
        updatesTask = Task.detached(priority: .background) {
            for await result in Transaction.updates {
                guard case .verified(let transaction) = result else {
                    continue
                }
                do {
                    let verified = try await verifyHandler(result.jwsRepresentation)
                    await transaction.finish()
                    await onVerified(verified)
                } catch {
                    // Leave unfinished so StoreKit retries on next launch once network recovers.
                }
            }
        }
    }

    func loadProducts() async {
        guard !isLoadingProducts else { return }
        isLoadingProducts = true
        defer { isLoadingProducts = false }
        do {
            let loaded = try await Product.products(for: Self.productIDs)
            let order = Dictionary(uniqueKeysWithValues: Self.productIDs.enumerated().map { ($1, $0) })
            products = loaded.sorted { (order[$0.id] ?? 99) < (order[$1.id] ?? 99) }
            lastErrorMessage = nil
        } catch {
            lastErrorMessage = "无法从 App Store 拉取订阅价格，请稍后重试。"
        }
    }

    func purchase(
        _ product: Product,
        userID: String,
        verifyHandler: @escaping @Sendable (String) async throws -> VerifyIapResponse
    ) async throws -> StorePurchaseOutcome {
        guard !isPurchasing else { return .cancelled }
        isPurchasing = true
        defer { isPurchasing = false }

        var options: Set<Product.PurchaseOption> = []
        if let accountUUID = UUID(uuidString: userID) {
            options.insert(.appAccountToken(accountUUID))
        }

        let result = try await product.purchase(options: options)
        switch result {
        case .success(let verification):
            switch verification {
            case .verified(let transaction):
                let response = try await verifyHandler(verification.jwsRepresentation)
                await transaction.finish()
                return .verified(response)
            case .unverified:
                throw APIError.serverError(statusCode: 400, message: "苹果交易本地签名校验未通过。")
            }
        case .pending:
            return .pending
        case .userCancelled:
            return .cancelled
        @unknown default:
            return .cancelled
        }
    }

    func syncUnfinishedTransactions(
        verifyHandler: @escaping @Sendable (String) async throws -> VerifyIapResponse,
        onVerified: @escaping @MainActor (VerifyIapResponse) -> Void
    ) async {
        for await result in Transaction.unfinished {
            guard case .verified(let transaction) = result else { continue }
            guard Self.productIDs.contains(transaction.productID) else { continue }
            do {
                let verified = try await verifyHandler(result.jwsRepresentation)
                await transaction.finish()
                onVerified(verified)
            } catch {
                // Keep unfinished so next launch/sign-in can retry.
            }
        }
    }

    func restorePurchases(
        verifyHandler: @escaping @Sendable (String) async throws -> VerifyIapResponse
    ) async throws -> VerifyIapResponse? {
        guard !isRestoring else { return nil }
        isRestoring = true
        defer { isRestoring = false }

        try await StoreKit.AppStore.sync()
        var latestVerified: VerifyIapResponse?
        var lastError: Error?
        for await result in Transaction.currentEntitlements {
            guard case .verified(let transaction) = result else { continue }
            guard Self.productIDs.contains(transaction.productID) else { continue }
            do {
                let verified = try await verifyHandler(result.jwsRepresentation)
                await transaction.finish()
                latestVerified = verified
            } catch {
                lastError = error
            }
        }
        if latestVerified == nil, let lastError {
            throw lastError
        }
        return latestVerified
    }
}
