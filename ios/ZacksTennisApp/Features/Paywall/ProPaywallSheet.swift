import StoreKit
import SwiftUI

/// One selectable subscription plan. All price text comes from StoreKit `Product`
/// (the only exception is the DEBUG screenshot scene, which has no App Store connection).
private struct PaywallPlanOption: Identifiable {
    let id: String
    let title: String
    /// `Product.displayPrice`, e.g. "¥108".
    let priceLabel: String
    /// Billing period suffix without slash, e.g. "年".
    let periodSuffix: String
    /// Per-month equivalent for multi-month plans, nil for the monthly plan.
    let monthlyEquivalent: String?
    /// Text savings badge, e.g. "省 40%".
    let savingsBadge: String?
    /// Localized free-trial length such as "7 天", nil when the plan has no free trial.
    let trialLength: String?
    let storeProduct: Product?
}

struct ProPaywallSheet: View {
    @ObservedObject var store: AppStore
    @ObservedObject var storeKit: StoreKitManager
    @ObservedObject var themeManager: ThemeManager
    @Environment(\.colorScheme) private var colorScheme
    @Environment(\.dismiss) private var dismiss

    @State private var selectedProductID = "com.zacks.tennisalerts.pro.yearly"
    @State private var showingOfferCodeSheet = false
    @State private var localMessage: String?
    @State private var eligibleForIntroOffer = false

    private static let planSpecs: [(id: String, title: String, months: Decimal, badge: String?, suffix: String)] = [
        ("com.zacks.tennisalerts.pro.monthly", "月度", 1, nil, "月"),
        ("com.zacks.tennisalerts.pro.quarterly", "季度", 3, "省 16%", "季"),
        ("com.zacks.tennisalerts.pro.yearly", "年度", 12, "省 40%", "年"),
    ]

    private var planOptions: [PaywallPlanOption] {
        let productsByID = Dictionary(storeKit.products.map { ($0.id, $0) }, uniquingKeysWith: { first, _ in first })

        var options: [PaywallPlanOption] = []
        for spec in Self.planSpecs {
            guard let product = productsByID[spec.id] else { continue }
            let monthly: String?
            if spec.months > 1 {
                let perMonth = product.price / spec.months
                monthly = "折合 \(perMonth.formatted(product.priceFormatStyle))/月"
            } else {
                monthly = nil
            }
            options.append(
                PaywallPlanOption(
                    id: spec.id,
                    title: spec.title,
                    priceLabel: product.displayPrice,
                    periodSuffix: spec.suffix,
                    monthlyEquivalent: monthly,
                    savingsBadge: spec.badge,
                    trialLength: Self.freeTrialLength(of: product),
                    storeProduct: product
                )
            )
        }

        #if DEBUG
        // Screenshot scenes never reach the App Store; show representative rows so the layout can be captured.
        if options.isEmpty, ScreenshotDemoSupport.requestedScene != nil {
            let demo: [(String, String, String?, String?)] = [
                ("¥15", "月", nil, nil),
                ("¥38", "季", "折合 ¥12.7/月", "省 16%"),
                ("¥108", "年", "折合 ¥9/月", "省 40%"),
            ]
            for (spec, item) in zip(Self.planSpecs, demo) {
                options.append(
                    PaywallPlanOption(
                        id: spec.id,
                        title: spec.title,
                        priceLabel: item.0,
                        periodSuffix: item.1,
                        monthlyEquivalent: item.2,
                        savingsBadge: item.3,
                        trialLength: "7 天",
                        storeProduct: nil
                    )
                )
            }
        }
        #endif
        return options
    }

    /// The selected plan, falling back to the last (longest) available plan when the preferred one is missing.
    private var selectedPlan: PaywallPlanOption? {
        let options = planOptions
        return options.first(where: { $0.id == selectedProductID }) ?? options.last
    }

    private var effectiveProductID: String {
        selectedPlan?.id ?? selectedProductID
    }

    /// Product loading finished without usable prices.
    private var productsUnavailable: Bool {
        planOptions.isEmpty && !storeKit.isLoadingProducts
    }

    private var errorText: String? {
        localMessage ?? storeKit.lastErrorMessage ?? store.errorMessage
    }

    var body: some View {
        let palette = themeManager.palette(for: colorScheme)

        NavigationStack {
            List {
                headerSection(palette: palette)
                benefitsSection(palette: palette)
                plansSection(palette: palette)

                if !store.isAuthenticated {
                    Section {
                        AppleSignInCard(
                            store: store,
                            title: eligibleForIntroOffer
                                ? "先登录 Apple 账号即可开启 7 天免费试用"
                                : "先登录 Apple 账号即可开通 Zacks Pro",
                            subtitle: "用于同步你的 Pro 权益与 20 条长期盯场规则。",
                            palette: palette
                        )
                    }
                }

                if let message = errorText, !productsUnavailable {
                    Section {
                        messageRow(message, palette: palette)
                    }
                }

                legalSection(palette: palette)
            }
            .listStyle(.insetGrouped)
            .navigationTitle("Zacks Pro")
            .navigationBarTitleDisplayMode(.inline)
            .toolbar {
                ToolbarItem(placement: .topBarLeading) {
                    Button("关闭") { dismiss() }
                }
                ToolbarItem(placement: .topBarTrailing) {
                    Button("恢复购买") {
                        Task { await handleRestore() }
                    }
                    .disabled(storeKit.isRestoring)
                }
            }
            .safeAreaInset(edge: .bottom) {
                if store.isAuthenticated {
                    purchaseBar(palette: palette)
                }
            }
            .task(id: effectiveProductID) {
                #if DEBUG
                if ScreenshotDemoSupport.requestedScene != nil {
                    return
                }
                #endif
                if storeKit.products.isEmpty {
                    await storeKit.loadProducts()
                }
                await refreshIntroOfferEligibility()
            }
            .onChange(of: store.isPro) { _, nowPro in
                if nowPro {
                    dismiss()
                }
            }
            .offerCodeRedemption(isPresented: $showingOfferCodeSheet) { result in
                switch result {
                case .success:
                    Task { await handleRestore() }
                case .failure(let error):
                    localMessage = "优惠码兑换未完成：\(error.localizedDescription)"
                }
            }
        }
        .tint(palette.accent)
        .presentationDetents([.large])
        .presentationDragIndicator(.visible)
    }

    // MARK: - Sections

    private func headerSection(palette: ThemePalette) -> some View {
        Section {
            VStack(spacing: 6) {
                Image(systemName: "checkmark.seal.fill")
                    .font(.title)
                    .foregroundStyle(palette.accent)
                    .accessibilityHidden(true)
                Text("Zacks Pro")
                    .font(.title2.weight(.bold))
                    .foregroundStyle(palette.textPrimary)
                Text("空位一出现就提醒你，一局球费换全年省心盯场。")
                    .font(.subheadline)
                    .foregroundStyle(palette.textSecondary)
                    .multilineTextAlignment(.center)
                    .fixedSize(horizontal: false, vertical: true)
            }
            .frame(maxWidth: .infinity)
            .padding(.vertical, 2)
            .listRowBackground(Color.clear)
            .accessibilityElement(children: .combine)
            .accessibilityAddTraits(.isHeader)
        }
    }

    private func benefitsSection(palette: ThemePalette) -> some View {
        Section {
            benefitRow(
                icon: "bell.badge.fill",
                title: "20 条长期盯场规则",
                detail: "订阅期内无需每 7 天续期",
                palette: palette
            )
            benefitRow(
                icon: "bolt.shield.fill",
                title: "穿透专注模式",
                detail: "每日 200 次优先空场提醒",
                palette: palette
            )
            benefitRow(
                icon: "square.grid.2x2.fill",
                title: "锁屏与桌面组件",
                detail: "不打开 App 一眼看空场",
                palette: palette
            )
            benefitRow(
                icon: "arrow.triangle.2.circlepath",
                title: "到期暂停，规则不丢",
                detail: "重新订阅后随开随用",
                palette: palette
            )
        } header: {
            Text("Pro 权益")
        }
    }

    private func benefitRow(icon: String, title: String, detail: String, palette: ThemePalette) -> some View {
        Label {
            VStack(alignment: .leading, spacing: 2) {
                Text(title)
                    .font(.body)
                    .foregroundStyle(palette.textPrimary)
                Text(detail)
                    .font(.subheadline)
                    .foregroundStyle(palette.textSecondary)
                    .fixedSize(horizontal: false, vertical: true)
            }
        } icon: {
            Image(systemName: icon)
                .foregroundStyle(palette.accent)
        }
        .accessibilityElement(children: .combine)
    }

    private func plansSection(palette: ThemePalette) -> some View {
        Section {
            if storeKit.isLoadingProducts && planOptions.isEmpty {
                HStack(spacing: 12) {
                    ProgressView()
                    Text("正在获取订阅价格…")
                        .font(.subheadline)
                        .foregroundStyle(palette.textSecondary)
                }
                .accessibilityElement(children: .combine)
            } else if productsUnavailable {
                VStack(alignment: .leading, spacing: 10) {
                    messageRow(errorText ?? "暂未能从 App Store 获取订阅价格，请检查网络后重试。", palette: palette)
                    Button("重试") {
                        Task { await retryLoadingProducts() }
                    }
                    .buttonStyle(.bordered)
                    .frame(minHeight: 44)
                }
            } else {
                ForEach(planOptions) { plan in
                    planRow(plan, isSelected: plan.id == effectiveProductID, palette: palette)
                }
            }
        } header: {
            Text("选择订阅方案")
        }
    }

    private func planRow(_ plan: PaywallPlanOption, isSelected: Bool, palette: ThemePalette) -> some View {
        Button {
            Haptics.light()
            selectedProductID = plan.id
        } label: {
            HStack(alignment: .top, spacing: 12) {
                Image(systemName: isSelected ? "checkmark.circle.fill" : "circle")
                    .font(.title3)
                    .foregroundStyle(isSelected ? palette.accent : palette.textTertiary)
                    .accessibilityHidden(true)

                VStack(alignment: .leading, spacing: 4) {
                    HStack(spacing: 8) {
                        Text(plan.title)
                            .font(.headline)
                            .foregroundStyle(palette.textPrimary)
                        if let badge = plan.savingsBadge {
                            Text(badge)
                                .font(.caption.weight(.semibold))
                                .foregroundStyle(palette.textPrimary)
                                .padding(.horizontal, 8)
                                .padding(.vertical, 2)
                                .background(Color(.tertiarySystemFill), in: Capsule())
                        }
                    }
                    if isSelected, eligibleForIntroOffer, let trial = plan.trialLength {
                        Text("\(trial)免费试用，之后 \(plan.priceLabel)/\(plan.periodSuffix)")
                            .font(.footnote)
                            .foregroundStyle(palette.textSecondary)
                            .fixedSize(horizontal: false, vertical: true)
                    }
                }

                Spacer(minLength: 8)

                VStack(alignment: .trailing, spacing: 2) {
                    Text("\(plan.priceLabel)/\(plan.periodSuffix)")
                        .font(.headline.monospacedDigit())
                        .foregroundStyle(palette.textPrimary)
                    if let monthly = plan.monthlyEquivalent {
                        Text(monthly)
                            .font(.footnote.monospacedDigit())
                            .foregroundStyle(palette.textSecondary)
                    }
                }
                .multilineTextAlignment(.trailing)
            }
            .frame(minHeight: 44)
            .contentShape(Rectangle())
        }
        .buttonStyle(.plain)
        .accessibilityElement(children: .combine)
        .accessibilityAddTraits(isSelected ? [.isButton, .isSelected] : .isButton)
    }

    private func messageRow(_ message: String, palette: ThemePalette) -> some View {
        Label {
            Text(message)
                .font(.subheadline)
                .foregroundStyle(palette.textPrimary)
                .fixedSize(horizontal: false, vertical: true)
        } icon: {
            Image(systemName: "exclamationmark.triangle.fill")
                .foregroundStyle(palette.warning)
        }
        .accessibilityElement(children: .combine)
    }

    private func legalSection(palette: ThemePalette) -> some View {
        Section {
            Button("兑换优惠码") { showingOfferCodeSheet = true }
            Link("隐私政策", destination: store.config.privacyPolicyURL)
            Link("服务条款 (EULA)", destination: store.config.termsOfServiceURL)
        } footer: {
            Text("自动续期订阅说明：确认购买后将通过你的 Apple ID 账户扣款。免费试用期结束前至少 24 小时未关闭自动续订，将按所选周期自动续费。你可随时在 iPhone「设置 → Apple ID → 订阅」中管理或取消订阅。")
                .font(.footnote)
                .foregroundStyle(palette.textSecondary)
                .fixedSize(horizontal: false, vertical: true)
        }
    }

    private func purchaseBar(palette: ThemePalette) -> some View {
        let plan = selectedPlan
        let canPurchase = plan?.storeProduct != nil && !storeKit.isPurchasing

        return VStack(spacing: 8) {
            Button {
                Haptics.medium()
                Task { await handlePurchase() }
            } label: {
                Group {
                    if storeKit.isPurchasing {
                        ProgressView()
                    } else if let plan {
                        if eligibleForIntroOffer, let trial = plan.trialLength {
                            Text("开始 \(trial)免费试用")
                        } else {
                            Text("订阅 Zacks Pro · \(plan.priceLabel)/\(plan.periodSuffix)")
                        }
                    } else {
                        Text("订阅 Zacks Pro")
                    }
                }
                .font(.headline)
                .frame(maxWidth: .infinity, minHeight: 28)
            }
            .buttonStyle(.borderedProminent)
            .controlSize(.large)
            .tint(palette.accent)
            .foregroundStyle(canPurchase ? palette.accentForeground : Color.secondary)
            .disabled(!canPurchase)
            .accessibilityIdentifier("paywall.purchaseButton")

            if eligibleForIntroOffer, let plan, plan.trialLength != nil {
                Text("试用结束后 \(plan.priceLabel)/\(plan.periodSuffix) 自动续费，可随时取消")
                    .font(.footnote)
                    .foregroundStyle(palette.textSecondary)
                    .multilineTextAlignment(.center)
                    .fixedSize(horizontal: false, vertical: true)
            }
        }
        .padding(.horizontal, 16)
        .padding(.vertical, 12)
        .background(.bar)
    }

    // MARK: - Logic

    /// "7 天" style label when the product has a free-trial introductory offer.
    private static func freeTrialLength(of product: Product) -> String? {
        guard let offer = product.subscription?.introductoryOffer,
              offer.paymentMode == .freeTrial else { return nil }
        let value = offer.period.value
        switch offer.period.unit {
        case .day: return "\(value) 天"
        case .week: return "\(value * 7) 天"
        case .month: return "\(value) 个月"
        case .year: return "\(value) 年"
        @unknown default: return nil
        }
    }

    private func retryLoadingProducts() async {
        localMessage = nil
        storeKit.lastErrorMessage = nil
        store.errorMessage = nil
        await storeKit.loadProducts()
        await refreshIntroOfferEligibility()
    }

    private func refreshIntroOfferEligibility() async {
        guard let product = storeKit.products.first(where: { $0.id == effectiveProductID }),
              let subscription = product.subscription,
              subscription.introductoryOffer != nil else {
            eligibleForIntroOffer = false
            return
        }
        eligibleForIntroOffer = await subscription.isEligibleForIntroOffer
    }

    private func handlePurchase() async {
        localMessage = nil
        storeKit.lastErrorMessage = nil
        let productID = effectiveProductID
        if storeKit.products.first(where: { $0.id == productID }) == nil {
            await storeKit.loadProducts()
        }
        guard let product = storeKit.products.first(where: { $0.id == productID }) else {
            localMessage = "暂未能从 App Store 获取订阅价格，请检查网络后重试。"
            return
        }
        do {
            let outcome = try await store.purchasePro(product: product)
            switch outcome {
            case .verified:
                Haptics.success()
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
        guard store.isAuthenticated else {
            localMessage = "请先登录 Apple 账号，再恢复你的 Zacks Pro 订阅。"
            return
        }
        localMessage = nil
        storeKit.lastErrorMessage = nil
        do {
            let restored = try await store.restoreProPurchases()
            if restored {
                Haptics.success()
                dismiss()
            } else {
                localMessage = "未检测到当前 Apple ID 下有效的 Zacks Pro 订阅。"
            }
        } catch {
            localMessage = error.localizedDescription
        }
    }
}
