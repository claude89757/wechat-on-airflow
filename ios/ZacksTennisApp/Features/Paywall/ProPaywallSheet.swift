import StoreKit
import SwiftUI

private struct PaywallPlanOption: Identifiable {
    let id: String
    let title: String
    let priceLabel: String
    let monthlyEquivalent: String
    let badge: String?
    let suffix: String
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

    private let benefitColumns = [
        GridItem(.flexible(), spacing: 10),
        GridItem(.flexible(), spacing: 10),
    ]

    private var planOptions: [PaywallPlanOption] {
        let productsByID = Dictionary(uniqueKeysWithValues: storeKit.products.map { ($0.id, $0) })
        let catalogByID = Dictionary(uniqueKeysWithValues: (store.bootstrap?.subscriptionCatalog.products ?? []).map { ($0.productId, $0) })

        let specs: [(id: String, title: String, months: Decimal, fallbackPrice: String, monthlyEq: String, badge: String?, suffix: String)] = [
            ("com.zacks.tennisalerts.pro.monthly", "月度", 1, "¥15", "¥15 / 月", nil, "月"),
            ("com.zacks.tennisalerts.pro.quarterly", "季度", 3, "¥38", "¥12.6 / 月", "省16%", "季"),
            ("com.zacks.tennisalerts.pro.yearly", "年度", 12, "¥108", "仅 ¥9 / 月", "省40% · 主推", "年"),
        ]

        return specs.map { spec in
            let storeProd = productsByID[spec.id]
            let catalogProd = catalogByID[spec.id]
            let displayPrice = storeProd?.displayPrice ?? catalogProd.map { "¥\($0.referencePriceCny)" } ?? spec.fallbackPrice
            let monthlyLabel: String
            if let storeProd {
                let perMonth = storeProd.price / spec.months
                let formatted = perMonth.formatted(storeProd.priceFormatStyle)
                monthlyLabel = spec.months == 12 ? "仅 \(formatted) / 月" : "\(formatted) / 月"
            } else {
                monthlyLabel = spec.monthlyEq
            }
            return PaywallPlanOption(
                id: spec.id,
                title: spec.title,
                priceLabel: displayPrice,
                monthlyEquivalent: monthlyLabel,
                badge: spec.badge,
                suffix: spec.suffix,
                storeProduct: storeProd
            )
        }
    }

    private var selectedPlan: PaywallPlanOption {
        planOptions.first(where: { $0.id == selectedProductID }) ?? planOptions[2]
    }

    var body: some View {
        let palette = themeManager.palette(for: colorScheme)

        NavigationStack {
            ScrollView {
                VStack(alignment: .leading, spacing: 18) {
                    heroBanner(palette: palette)
                    benefitsGrid(palette: palette)
                    plansRow(palette: palette)

                    if let msg = localMessage ?? storeKit.lastErrorMessage ?? store.errorMessage {
                        FloatingToastView(message: msg, isError: true, palette: palette) {
                            localMessage = nil
                            storeKit.lastErrorMessage = nil
                            store.errorMessage = nil
                        }
                    }

                    if !store.isAuthenticated {
                        AppleSignInCard(
                            store: store,
                            title: eligibleForIntroOffer
                                ? "先登录 Apple 账号即可开启 7 天免费试用"
                                : "先登录 Apple 账号即可开通 Zacks Pro",
                            subtitle: "用于同步你的 Pro 权益与 20 条长期盯场规则。",
                            palette: palette
                        )
                        .padding(14)
                        .slamCard(palette: palette)
                    }

                    legalDisclosure(palette: palette)
                }
                .padding(.horizontal, 16)
                .padding(.top, 10)
                .padding(.bottom, 24)
            }
            .background(palette.canvas.ignoresSafeArea())
            .navigationBarTitleDisplayMode(.inline)
            .toolbar {
                ToolbarItem(placement: .topBarLeading) {
                    Button("关闭") { dismiss() }
                        .foregroundStyle(palette.textSecondary)
                }
                ToolbarItem(placement: .topBarTrailing) {
                    Button("恢复购买") {
                        Task { await handleRestore() }
                    }
                    .font(.caption.weight(.semibold))
                    .foregroundStyle(palette.accent)
                    .disabled(storeKit.isRestoring)
                }
            }
            .safeAreaInset(edge: .bottom) {
                if store.isAuthenticated {
                    stickyPurchaseBar(palette: palette)
                }
            }
            .task(id: selectedProductID) {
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
    }

    private func heroBanner(palette: ThemePalette) -> some View {
        VStack(spacing: 10) {
            HStack(spacing: 6) {
                Image(systemName: "sparkles")
                    .font(.caption2.weight(.bold))
                Text(eligibleForIntroOffer ? "ZACKS PRO · 新用户 7 天免费试用" : "ZACKS PRO · 黄金时段秒级抢场")
                    .font(.caption2.weight(.bold))
                    .tracking(0.4)
            }
            .padding(.horizontal, 12)
            .padding(.vertical, 5)
            .background(Color.white.opacity(0.16), in: Capsule())
            .foregroundStyle(palette.heroHighlight)

            Text("快人一步抢下\n深圳黄金时段网球场")
                .font(.title2.weight(.heavy))
                .multilineTextAlignment(.center)
                .foregroundStyle(.white)

            Text("比手刷小程序快 10 倍，一局球费换全年省心盯场")
                .font(.caption)
                .foregroundStyle(Color.white.opacity(0.78))
                .multilineTextAlignment(.center)
        }
        .frame(maxWidth: .infinity)
        .padding(.vertical, 22)
        .padding(.horizontal, 16)
        .background(
            LinearGradient(
                colors: palette.proColors,
                startPoint: .topLeading,
                endPoint: .bottomTrailing
            ),
            in: RoundedRectangle(cornerRadius: 24, style: .continuous)
        )
        .overlay(
            RoundedRectangle(cornerRadius: 24, style: .continuous)
                .stroke(Color.white.opacity(0.14), lineWidth: 1)
        )
        .shadow(color: palette.cardShadow.opacity(1.5), radius: 18, x: 0, y: 8)
    }

    private func benefitsGrid(palette: ThemePalette) -> some View {
        LazyVGrid(columns: benefitColumns, spacing: 10) {
            benefitTile(
                icon: "dot.radiowaves.left.and.right",
                title: "20 条长期规则",
                detail: "订阅期内免每 7 天续期",
                palette: palette
            )
            benefitTile(
                icon: "bolt.shield.fill",
                title: "穿透专注模式",
                detail: "每日 200 次优先秒推",
                palette: palette
            )
            benefitTile(
                icon: "square.grid.2x2.fill",
                title: "锁屏 & 桌面组件",
                detail: "不打开 App 一眼看空场",
                palette: palette
            )
            benefitTile(
                icon: "arrow.triangle.2.circlepath",
                title: "断续无损保留",
                detail: "到期暂停不丢规则随开随用",
                palette: palette
            )
        }
    }

    private func benefitTile(icon: String, title: String, detail: String, palette: ThemePalette) -> some View {
        VStack(alignment: .leading, spacing: 8) {
            Image(systemName: icon)
                .font(.subheadline.weight(.bold))
                .foregroundStyle(palette.accent)
                .frame(width: 32, height: 32)
                .background(palette.accentSoft, in: RoundedRectangle(cornerRadius: 10, style: .continuous))

            Text(title)
                .font(.subheadline.weight(.bold))
                .foregroundStyle(palette.textPrimary)

            Text(detail)
                .font(.caption2)
                .foregroundStyle(palette.textSecondary)
                .fixedSize(horizontal: false, vertical: true)
        }
        .frame(maxWidth: .infinity, alignment: .leading)
        .padding(13)
        .slamCard(palette: palette, cornerRadius: 18)
    }

    private func plansRow(palette: ThemePalette) -> some View {
        VStack(alignment: .leading, spacing: 10) {
            HStack {
                Text("选择订阅方案")
                    .font(.subheadline.weight(.bold))
                    .foregroundStyle(palette.textPrimary)
                Spacer()
                if storeKit.isLoadingProducts {
                    ProgressView().scaleEffect(0.8)
                }
            }

            HStack(spacing: 8) {
                ForEach(planOptions) { plan in
                    let isSelected = selectedProductID == plan.id
                    Button {
                        Haptics.light()
                        withAnimation(.spring(response: 0.25, dampingFraction: 0.85)) {
                            selectedProductID = plan.id
                        }
                    } label: {
                        VStack(spacing: 6) {
                            Text(plan.title)
                                .font(.caption.weight(.semibold))
                                .foregroundStyle(palette.textSecondary)

                            Text(plan.priceLabel)
                                .font(.title3.weight(.black).monospacedDigit())
                                .foregroundStyle(palette.textPrimary)
                                .lineLimit(1)
                                .minimumScaleFactor(0.8)

                            Text(plan.monthlyEquivalent)
                                .font(.system(size: 10, weight: .bold).monospacedDigit())
                                .foregroundStyle(isSelected ? palette.accent : palette.textTertiary)
                                .lineLimit(1)
                                .minimumScaleFactor(0.8)
                        }
                        .frame(maxWidth: .infinity)
                        .padding(.top, 18)
                        .padding(.bottom, 14)
                        .padding(.horizontal, 6)
                        .background(
                            isSelected ? palette.accentSoft : palette.surface,
                            in: RoundedRectangle(cornerRadius: 18, style: .continuous)
                        )
                        .overlay(
                            RoundedRectangle(cornerRadius: 18, style: .continuous)
                                .stroke(isSelected ? palette.accent : palette.border, lineWidth: isSelected ? 2 : 1)
                        )
                        .overlay(alignment: .top) {
                            if let badge = plan.badge {
                                Text(badge)
                                    .font(.system(size: 9.5, weight: .bold))
                                    .lineLimit(1)
                                    .fixedSize(horizontal: true, vertical: false)
                                    .padding(.horizontal, 8)
                                    .padding(.vertical, 3)
                                    .background(isSelected ? palette.accent : palette.openSlot, in: Capsule())
                                    .foregroundStyle(palette.accentForeground)
                                    .offset(y: -9)
                            }
                        }
                    }
                    .buttonStyle(.plain)
                }
            }
            .padding(.top, 6)
        }
    }

    private func stickyPurchaseBar(palette: ThemePalette) -> some View {
        let plan = selectedPlan
        return VStack(spacing: 8) {
            Button {
                Haptics.medium()
                Task { await handlePurchase() }
            } label: {
                HStack(spacing: 8) {
                    if storeKit.isPurchasing {
                        ProgressView().tint(palette.accentForeground)
                    } else {
                        Text(
                            eligibleForIntroOffer
                                ? "开始 7 天免费试用（之后 \(plan.priceLabel)/\(plan.suffix)）"
                                : "立即开通 Zacks Pro（\(plan.priceLabel)/\(plan.suffix)）"
                        )
                            .font(.subheadline.weight(.heavy))
                    }
                }
                .frame(maxWidth: .infinity)
                .padding(.vertical, 15)
                .background(palette.accent, in: RoundedRectangle(cornerRadius: 16, style: .continuous))
                .foregroundStyle(palette.accentForeground)
            }
            .buttonStyle(.plain)
            .disabled(storeKit.isPurchasing)

            HStack(spacing: 16) {
                Button("兑换优惠码") { showingOfferCodeSheet = true }
                Link("隐私政策", destination: store.config.privacyPolicyURL)
                Link("服务条款 (EULA)", destination: store.config.termsOfServiceURL)
            }
            .font(.caption2.weight(.medium))
            .foregroundStyle(palette.textTertiary)
        }
        .padding(.horizontal, 16)
        .padding(.top, 12)
        .padding(.bottom, 10)
        .background(.ultraThinMaterial)
        .overlay(alignment: .top) {
            Divider().overlay(palette.border)
        }
    }

    private func legalDisclosure(palette: ThemePalette) -> some View {
        Text("自动续期订阅说明：确认购买后将通过你的 Apple ID 账户扣款。免费试用期结束前至少 24 小时未关闭自动续订，将按所选周期自动续费。你可随时在 iPhone「设置 → Apple ID → 订阅」中管理或取消订阅。")
            .font(.caption2)
            .foregroundStyle(palette.textTertiary)
            .fixedSize(horizontal: false, vertical: true)
    }

    private func refreshIntroOfferEligibility() async {
        guard let product = storeKit.products.first(where: { $0.id == selectedProductID }),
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
        if storeKit.products.first(where: { $0.id == selectedProductID }) == nil {
            await storeKit.loadProducts()
        }
        guard let product = storeKit.products.first(where: { $0.id == selectedProductID }) else {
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
