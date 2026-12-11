import StoreKit
import SwiftUI

struct ProPaywallSheet: View {
    @ObservedObject var store: AppStore
    @ObservedObject var storeKit: StoreKitManager
    @Environment(\.dismiss) private var dismiss

    @State private var selectedProductID = "com.zacks.tennisalerts.pro.yearly"
    @State private var showingOfferCodeSheet = false
    @State private var localMessage: String?

    var body: some View {
        NavigationStack {
            ScrollView {
                VStack(alignment: .leading, spacing: 20) {
                    headerCard
                    benefitsSection
                    planPickerSection
                    actionButtonsSection
                    legalDisclosureSection
                }
                .padding(16)
            }
            .navigationTitle("升级 Zacks Pro")
            .navigationBarTitleDisplayMode(.inline)
            .toolbar {
                ToolbarItem(placement: .topBarLeading) {
                    Button("关闭") { dismiss() }
                }
            }
            .task {
                await storeKit.loadProducts()
            }
            .offerCodeRedemption(isPresented: $showingOfferCodeSheet) { result in
                if case .success = result {
                    Task { await handleRestore() }
                }
            }
        }
    }

    private var headerCard: some View {
        VStack(alignment: .leading, spacing: 8) {
            Label("新用户享 7 天免费试用", systemImage: "sparkles")
                .font(.caption.weight(.semibold))
                .padding(.horizontal, 10)
                .padding(.vertical, 5)
                .background(Color("AccentColor").opacity(0.16), in: Capsule())
                .foregroundStyle(Color("AccentColor"))
            Text("更快抢到深圳黄金时段网球场")
                .font(.title2.weight(.bold))
            Text("解锁 20 条长期盯场规则、专注模式穿透提醒与主屏/锁屏实时小组件。")
                .font(.subheadline)
                .foregroundStyle(.secondary)
        }
    }

    private var benefitsSection: some View {
        VStack(alignment: .leading, spacing: 12) {
            benefitRow(icon: "list.bullet.rectangle.portrait", title: "最多 20 条订阅规则 · 长期有效", detail: "免费版 2 条且每 7–14 天需手动续期；Pro 订阅期内免手动续。")
            benefitRow(icon: "bolt.badge.clock.fill", title: "优先推送 + Time Sensitive 穿透专注模式", detail: "每日最高 200 次 APNs 推送额度，放号瞬间穿透静音/专注提醒。")
            benefitRow(icon: "square.grid.2x2.fill", title: "主屏幕 & 锁屏实时盯场小组件", detail: "无需打开 App，在锁屏和桌面一眼看到你关注场馆的实时空位。")
            benefitRow(icon: "slider.horizontal.3", title: "多日组合筛选 & 断续无损保留", detail: "订阅到期后超额规则自动柔和暂停不丢失，续费即刻恢复。")
        }
        .padding(14)
        .background(.background.secondary, in: RoundedRectangle(cornerRadius: 16, style: .continuous))
    }

    private func benefitRow(icon: String, title: String, detail: String) -> some View {
        HStack(alignment: .top, spacing: 12) {
            Image(systemName: icon)
                .font(.title3)
                .foregroundStyle(Color("AccentColor"))
                .frame(width: 28)
            VStack(alignment: .leading, spacing: 2) {
                Text(title).font(.subheadline.weight(.semibold))
                Text(detail).font(.caption).foregroundStyle(.secondary)
            }
        }
    }

    @ViewBuilder
    private var planPickerSection: some View {
        VStack(alignment: .leading, spacing: 10) {
            Text("选择订阅周期").font(.headline)

            if !storeKit.products.isEmpty {
                ForEach(storeKit.products, id: \.id) { product in
                    let isSelected = selectedProductID == product.id
                    let isYearly = product.id.hasSuffix(".yearly")
                    Button {
                        selectedProductID = product.id
                    } label: {
                        HStack {
                            VStack(alignment: .leading, spacing: 4) {
                                HStack(spacing: 6) {
                                    Text(product.displayName).font(.body.weight(.semibold))
                                    if isYearly {
                                        Text("最划算")
                                            .font(.caption2.weight(.semibold))
                                            .padding(.horizontal, 6)
                                            .padding(.vertical, 2)
                                            .background(Color("AccentColor"), in: Capsule())
                                            .foregroundStyle(.white)
                                    }
                                }
                                Text(product.description.isEmpty ? "含 7 天免费试用，期满自动续费" : product.description)
                                    .font(.caption)
                                    .foregroundStyle(.secondary)
                            }
                            Spacer()
                            Text(product.displayPrice)
                                .font(.headline.monospacedDigit())
                                .foregroundStyle(Color("AccentColor"))
                        }
                        .padding(14)
                        .background(
                            isSelected ? Color("AccentColor").opacity(0.12) : Color.secondary.opacity(0.08),
                            in: RoundedRectangle(cornerRadius: 14, style: .continuous)
                        )
                        .overlay(
                            RoundedRectangle(cornerRadius: 14, style: .continuous)
                                .stroke(isSelected ? Color("AccentColor") : Color.clear, lineWidth: 2)
                        )
                    }
                    .buttonStyle(.plain)
                }
            } else if let catalog = store.bootstrap?.subscriptionCatalog {
                ForEach(catalog.products) { item in
                    HStack {
                        VStack(alignment: .leading, spacing: 2) {
                            Text(item.displayName).font(.body.weight(.semibold))
                            Text("新用户含 \(item.trialDays) 天免费试用")
                                .font(.caption)
                                .foregroundStyle(.secondary)
                        }
                        Spacer()
                        Text("¥\(item.referencePriceCny)")
                            .font(.headline.monospacedDigit())
                            .foregroundStyle(Color("AccentColor"))
                    }
                    .padding(14)
                    .background(Color.secondary.opacity(0.08), in: RoundedRectangle(cornerRadius: 14, style: .continuous))
                }
                if storeKit.isLoadingProducts {
                    ProgressView("正在同步 App Store 商品价格…")
                        .font(.caption)
                }
            }
        }
    }

    private var actionButtonsSection: some View {
        VStack(spacing: 12) {
            if let msg = localMessage ?? storeKit.lastErrorMessage {
                Text(msg)
                    .font(.caption)
                    .foregroundStyle(.orange)
                    .frame(maxWidth: .infinity, alignment: .leading)
            }

            if !store.isAuthenticated {
                AppleSignInCard(store: store)
            } else {
                Button {
                    Task { await handlePurchase() }
                } label: {
                    HStack {
                        if storeKit.isPurchasing {
                            ProgressView().tint(.white)
                        } else {
                            Text("开始 7 天免费试用并订阅")
                                .font(.headline)
                        }
                    }
                    .frame(maxWidth: .infinity)
                    .padding(.vertical, 14)
                    .background(Color("AccentColor"), in: RoundedRectangle(cornerRadius: 14, style: .continuous))
                    .foregroundStyle(.white)
                }
                .disabled(storeKit.isPurchasing || storeKit.products.isEmpty)

                HStack(spacing: 20) {
                    Button("恢复购买") {
                        Task { await handleRestore() }
                    }
                    .disabled(storeKit.isRestoring)

                    Button("兑换苹果优惠码") {
                        showingOfferCodeSheet = true
                    }
                }
                .font(.subheadline)
                .padding(.top, 4)
            }
        }
    }

    private var legalDisclosureSection: some View {
        VStack(alignment: .leading, spacing: 8) {
            Text("自动续期订阅说明：确认购买后将通过你的 Apple ID 账户扣款。免费试用期结束前至少 24 小时未关闭自动续订，将按所选周期自动续费。你可随时在 iPhone「设置 → Apple ID → 订阅」中管理或取消订阅。")
                .font(.caption2)
                .foregroundStyle(.secondary)
            HStack(spacing: 16) {
                Link("隐私政策", destination: store.config.privacyPolicyURL)
                Link("服务条款 (EULA)", destination: store.config.termsOfServiceURL)
            }
            .font(.caption2)
        }
        .padding(.top, 6)
    }

    private func handlePurchase() async {
        guard let product = storeKit.products.first(where: { $0.id == selectedProductID }) else {
            localMessage = "请稍候商品加载完成后重试。"
            return
        }
        localMessage = nil
        do {
            let outcome = try await store.purchasePro(product: product)
            switch outcome {
            case .verified:
                dismiss()
            case .pending:
                localMessage = "购买正在等待审批，审批通过后将自动解锁 Pro。"
            case .cancelled:
                break
            }
        } catch {
            localMessage = error.localizedDescription
        }
    }

    private func handleRestore() async {
        localMessage = nil
        do {
            let restored = try await store.restoreProPurchases()
            if restored {
                dismiss()
            } else {
                localMessage = "未检测到当前 Apple ID 下有效的 Zacks Pro 订阅。"
            }
        } catch {
            localMessage = error.localizedDescription
        }
    }
}
