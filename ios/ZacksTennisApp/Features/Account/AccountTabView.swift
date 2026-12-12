import StoreKit
import SwiftUI
import UIKit

struct AccountTabView: View {
    @ObservedObject var store: AppStore
    @ObservedObject var themeManager: ThemeManager
    @Environment(\.colorScheme) private var colorScheme

    @State private var showingDeleteConfirm = false
    @State private var showingActiveSubWarning = false
    @State private var showingManageSubscriptions = false
    @State private var showingOfferCodeSheet = false
    @State private var showingSoundPicker = false
    @State private var showingCityDemandSheet = false
    @State private var showingAdminWorkspace = false
    @State private var quietStartHour = 23
    @State private var quietEndHour = 7

    private var quietHoursEnabled: Bool {
        store.preferences.quietHoursStart != nil && store.preferences.quietHoursEnd != nil
    }

    var body: some View {
        let palette = themeManager.palette(for: colorScheme)

        NavigationStack {
            ScrollView {
                VStack(alignment: .leading, spacing: 16) {
                    headerBar(palette: palette)

                    identityAndProCard(palette: palette)

                    if store.isAdmin {
                        adminWorkspaceEntryCard(palette: palette)
                    }

                    GrandSlamThemePickerSection(themeManager: themeManager, palette: palette)

                    if store.isAuthenticated {
                        pushExperienceCard(palette: palette)
                    }

                    legalAndAboutCard(palette: palette)

                    if store.isAuthenticated {
                        accountSafetyCard(palette: palette)
                    }

                    Text("Zacks网球助手 v\(store.config.appVersion) (\(store.config.buildNumber)) · 个人网球日程与空场提醒效率工具")
                        .font(.caption2)
                        .foregroundStyle(palette.textTertiary)
                        .frame(maxWidth: .infinity, alignment: .center)
                        .padding(.top, 4)
                }
                .padding(.horizontal, 16)
                .padding(.top, 8)
                .padding(.bottom, 96)
            }
            .background(palette.canvas.ignoresSafeArea())
            .toolbar(.hidden, for: .navigationBar)
            .onAppear {
                syncQuietHoursState()
            }
            .onChange(of: store.preferences) { _, _ in
                syncQuietHoursState()
            }
            .manageSubscriptionsSheet(isPresented: $showingManageSubscriptions)
            .sheet(isPresented: $showingSoundPicker) {
                SoundPickerSheet(store: store, themeManager: themeManager)
                    .preferredColorScheme(themeManager.appearance.preferredColorScheme)
            }
            .sheet(isPresented: $showingCityDemandSheet) {
                CityDemandSheet(
                    store: store,
                    themeManager: themeManager,
                    initialSegment: .board
                )
                .preferredColorScheme(themeManager.appearance.preferredColorScheme)
            }
            .sheet(isPresented: $showingAdminWorkspace) {
                AdminWorkspaceSheet(store: store, themeManager: themeManager)
                    .preferredColorScheme(themeManager.appearance.preferredColorScheme)
            }
            .offerCodeRedemption(isPresented: $showingOfferCodeSheet) { result in
                switch result {
                case .success:
                    Task { await runRestoreFromAccount() }
                case .failure(let error):
                    store.errorMessage = "优惠码兑换未完成：\(error.localizedDescription)"
                }
            }
            .alert("删除账号前请先检查自动续费", isPresented: $showingActiveSubWarning) {
                Button("打开苹果订阅管理") {
                    if let url = URL(string: "https://apps.apple.com/account/subscriptions") {
                        UIApplication.shared.open(url)
                    }
                }
                Button("仍要继续删除账号", role: .destructive) {
                    Task { @MainActor in
                        try? await Task.sleep(for: .milliseconds(350))
                        showingDeleteConfirm = true
                    }
                }
                Button("取消", role: .cancel) {}
            } message: {
                Text("删除应用账号不会自动取消你在 Apple ID 下的 Zacks Pro 自动续费订阅。建议先前往系统「订阅管理」取消续费，再删除账号。")
            }
            .confirmationDialog(
                "确认永久删除账号？",
                isPresented: $showingDeleteConfirm,
                titleVisibility: .visible
            ) {
                Button("确认即时删除账号", role: .destructive) {
                    Task { _ = await store.deleteAccountPermanently() }
                }
                Button("取消", role: .cancel) {}
            } message: {
                Text("删除后将立即吊销 Apple 登录令牌、解绑所有设备推送、取消全部盯场规则并匿名化个人数据，该操作不可撤销。")
            }
        }
    }

    private func headerBar(palette: ThemePalette) -> some View {
        VStack(alignment: .leading, spacing: 2) {
            Text("PROFILE · 主题与推送")
                .font(.caption2.weight(.bold))
                .tracking(0.8)
                .foregroundStyle(palette.textTertiary)
            Text("我的")
                .font(.system(size: 30, weight: .bold, design: .rounded))
                .foregroundStyle(palette.textPrimary)
        }
    }

    private func identityAndProCard(palette: ThemePalette) -> some View {
        let idSummary = store.bootstrap?.identity
        let maxRules = store.isPro
            ? (store.bootstrap?.tierPolicy.pro.maxSubscriptions ?? 20)
            : (store.bootstrap?.tierPolicy.free.maxSubscriptions ?? 2)
        let dailyLimit = store.isPro
            ? (store.bootstrap?.tierPolicy.pro.dailyPushLimit ?? 200)
            : (store.bootstrap?.tierPolicy.free.dailyPushLimit ?? 10)
        let activeRules = idSummary?.activeSubscriptions ?? 0
        let pushesToday = idSummary?.pushesToday ?? 0

        return VStack(alignment: .leading, spacing: 14) {
            if store.isAuthenticated {
                HStack(spacing: 12) {
                    GrandSlamCourtEmblem(theme: themeManager.theme, size: 46)
                        .overlay(
                            RoundedRectangle(cornerRadius: 13, style: .continuous)
                                .stroke(Color.white.opacity(0.25), lineWidth: 1)
                        )

                    VStack(alignment: .leading, spacing: 4) {
                        HStack(spacing: 7) {
                            Text("球友 #\(idSummary?.shortId ?? "ZACKS")")
                                .font(.headline.weight(.bold))
                                .foregroundStyle(.white)

                            Text(store.isPro ? "Zacks Pro" : "免费版")
                                .font(.caption2.weight(.bold))
                                .padding(.horizontal, 8)
                                .padding(.vertical, 3)
                                .background(
                                    store.isPro ? palette.heroHighlight : Color.white.opacity(0.18),
                                    in: Capsule()
                                )
                                .foregroundStyle(store.isPro ? Color(hex: 0x0B110D) : .white)
                        }

                        Text("活跃规则 \(activeRules)/\(maxRules) 条 · 今日已推 \(pushesToday)/\(dailyLimit) 次")
                            .font(.caption.monospacedDigit())
                            .foregroundStyle(Color.white.opacity(0.78))
                    }
                    Spacer()
                }

                if store.isPro {
                    if let entitlement = store.bootstrap?.identity.entitlement {
                        if entitlement.source == "owner_comp" {
                            Text("内部体验会员 · 长期有效")
                                .font(.caption2)
                                .foregroundStyle(Color.white.opacity(0.75))
                        } else if let expires = entitlement.expiresAt {
                            let formattedDate = VenueSummary.formatFullDateWithWeekday(String(expires.prefix(10)))
                            Text(
                                store.hasActiveAutoRenewingSubscription
                                    ? "自动续期中 · 当前周期至 \(formattedDate)"
                                    : "已关闭自动续费 · 有效期至 \(formattedDate)"
                            )
                            .font(.caption2)
                            .foregroundStyle(Color.white.opacity(0.75))
                        }
                    }

                    HStack(spacing: 8) {
                        proActionPill("管理订阅") { showingManageSubscriptions = true }
                        proActionPill("兑换优惠码") { showingOfferCodeSheet = true }
                        proActionPill("恢复购买") {
                            Task { await runRestoreFromAccount() }
                        }
                    }
                } else {
                    Button {
                        Haptics.medium()
                        store.showingPaywall = true
                    } label: {
                        HStack {
                            VStack(alignment: .leading, spacing: 2) {
                                Text("升级 Zacks Pro · 7 天免费试用")
                                    .font(.subheadline.weight(.bold))
                                Text("20 条长期规则 · 专注模式穿透 · 锁屏与桌面小组件")
                                    .font(.caption2)
                                    .opacity(0.80)
                            }
                            Spacer()
                            Image(systemName: "chevron.right")
                                .font(.caption.weight(.bold))
                        }
                        .padding(.horizontal, 14)
                        .padding(.vertical, 12)
                        .background(
                            palette.isDark ? palette.accent : Color.white,
                            in: RoundedRectangle(cornerRadius: 16, style: .continuous)
                        )
                        .foregroundStyle(palette.isDark ? palette.accentForeground : Color(hex: 0x101915))
                    }
                    .buttonStyle(.plain)

                    HStack(spacing: 14) {
                        Button("恢复购买") {
                            Task { await runRestoreFromAccount() }
                        }
                        Button("兑换苹果优惠码") {
                            showingOfferCodeSheet = true
                        }
                    }
                    .font(.caption.weight(.semibold))
                    .foregroundStyle(Color.white.opacity(0.82))
                    .buttonStyle(.plain)
                }
            } else {
                HStack(spacing: 12) {
                    GrandSlamCourtEmblem(theme: themeManager.theme, size: 46)
                    VStack(alignment: .leading, spacing: 3) {
                        Text("登录同步你的盯场空间")
                            .font(.headline.weight(.bold))
                            .foregroundStyle(.white)
                        Text("使用 Apple 匿名账号，免手机号开启推送与多设备同步")
                            .font(.caption2)
                            .foregroundStyle(Color.white.opacity(0.78))
                    }
                }

                AppleSignInCard(
                    store: store,
                    palette: palette,
                    compact: true,
                    forceLightButton: true
                )

                Button {
                    Haptics.light()
                    store.showingPaywall = true
                } label: {
                    HStack {
                        Label("了解 Zacks Pro（7 天免费试用）", systemImage: "sparkles")
                            .font(.caption.weight(.bold))
                        Spacer()
                        Image(systemName: "chevron.right")
                            .font(.caption2.weight(.bold))
                    }
                    .foregroundStyle(palette.heroHighlight)
                    .padding(.top, 2)
                }
                .buttonStyle(.plain)
            }
        }
        .padding(16)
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

    private func adminWorkspaceEntryCard(palette: ThemePalette) -> some View {
        let pendingReq = store.adminPendingSummary?.pendingRequests ?? 0
        let openRep = store.adminPendingSummary?.openReports ?? 0

        return Button {
            Haptics.medium()
            showingAdminWorkspace = true
        } label: {
            HStack(spacing: 12) {
                Image(systemName: "shield.checkered")
                    .font(.headline.weight(.bold))
                    .foregroundStyle(palette.accent)
                    .frame(width: 40, height: 40)
                    .background(palette.accentSoft, in: RoundedRectangle(cornerRadius: 12, style: .continuous))

                VStack(alignment: .leading, spacing: 3) {
                    HStack(spacing: 6) {
                        Text("运营工作台")
                            .font(.subheadline.weight(.bold))
                            .foregroundStyle(palette.textPrimary)
                        Text("Admin")
                            .font(.caption2.weight(.bold))
                            .padding(.horizontal, 6)
                            .padding(.vertical, 2)
                            .background(palette.accentSoft, in: Capsule())
                            .foregroundStyle(palette.accent)
                    }
                    Text("审批场馆需求、处理举报与管理内部体验 Pro")
                        .font(.caption2)
                        .foregroundStyle(palette.textSecondary)
                        .lineLimit(1)
                }

                Spacer(minLength: 6)

                if pendingReq + openRep > 0 {
                    Text("待办 \(pendingReq + openRep)")
                        .font(.caption2.weight(.bold).monospacedDigit())
                        .padding(.horizontal, 8)
                        .padding(.vertical, 4)
                        .background(palette.warning.opacity(0.18), in: Capsule())
                        .foregroundStyle(palette.warning)
                }

                Image(systemName: "chevron.right")
                    .font(.caption.weight(.bold))
                    .foregroundStyle(palette.textTertiary)
            }
            .padding(14)
            .slamCard(palette: palette, cornerRadius: 20)
        }
        .buttonStyle(.plain)
    }

    private func proActionPill(_ title: String, action: @escaping () -> Void) -> some View {
        Button(action: action) {
            Text(title)
                .font(.caption.weight(.semibold))
                .frame(maxWidth: .infinity)
                .padding(.vertical, 8)
                .background(Color.white.opacity(0.15), in: RoundedRectangle(cornerRadius: 11, style: .continuous))
                .foregroundStyle(.white)
        }
        .buttonStyle(.plain)
    }

    private func pushExperienceCard(palette: ThemePalette) -> some View {
        let isPushReady = store.notificationAuthStatus == .authorized || store.notificationAuthStatus == .provisional

        return VStack(alignment: .leading, spacing: 14) {
            HStack {
                Text("推送与提醒体验")
                    .font(.subheadline.weight(.bold))
                    .foregroundStyle(palette.textPrimary)
                Spacer()
                if isPushReady {
                    Text("通知已就绪")
                        .font(.caption2.weight(.bold))
                        .padding(.horizontal, 9)
                        .padding(.vertical, 4)
                        .background(palette.openSlotSoft, in: Capsule())
                        .foregroundStyle(palette.openSlot)
                } else if store.notificationAuthStatus == .denied {
                    Button("前往系统设置") {
                        if let url = URL(string: UIApplication.openSettingsURLString) {
                            UIApplication.shared.open(url)
                        }
                    }
                    .font(.caption2.weight(.bold))
                    .foregroundStyle(palette.warning)
                } else {
                    Button("开启通知") {
                        Task { await store.requestPushPermission() }
                    }
                    .font(.caption2.weight(.bold))
                    .padding(.horizontal, 10)
                    .padding(.vertical, 4)
                    .background(palette.accent, in: Capsule())
                    .foregroundStyle(palette.accentForeground)
                    .buttonStyle(.plain)
                }
            }

            // Sound picker row (opens dedicated sheet with instant audio audition)
            Button {
                Haptics.light()
                showingSoundPicker = true
            } label: {
                HStack(spacing: 10) {
                    prefIcon("speaker.wave.2.fill", palette: palette)
                    VStack(alignment: .leading, spacing: 2) {
                        Text("放场提示音")
                            .font(.subheadline.weight(.semibold))
                            .foregroundStyle(palette.textPrimary)
                        Text("点击可试听 6 款网球主题立体声提示音")
                            .font(.caption2)
                            .foregroundStyle(palette.textTertiary)
                    }
                    Spacer(minLength: 8)
                    HStack(spacing: 4) {
                        Text(NotificationSoundCatalog.displayName(for: store.preferences.soundPreference))
                            .font(.subheadline.weight(.semibold))
                            .lineLimit(1)
                            .fixedSize(horizontal: true, vertical: false)
                        Image(systemName: "chevron.right")
                            .font(.caption2.weight(.bold))
                    }
                    .foregroundStyle(palette.accent)
                    .padding(.horizontal, 10)
                    .padding(.vertical, 6)
                    .background(palette.surfaceSecondary, in: RoundedRectangle(cornerRadius: 10, style: .continuous))
                }
            }
            .buttonStyle(.plain)

            Divider().overlay(palette.border)

            // Rain weather gate
            HStack(spacing: 10) {
                prefIcon("cloud.rain.fill", palette: palette)
                VStack(alignment: .leading, spacing: 2) {
                    Text("降雨天气自动静默")
                        .font(.subheadline.weight(.semibold))
                        .foregroundStyle(palette.textPrimary)
                    Text("按打球日预报过滤暴雨时段")
                        .font(.caption2)
                        .foregroundStyle(palette.textTertiary)
                }
                Spacer()
                Toggle("", isOn: Binding(
                    get: { store.preferences.weatherGateEnabled },
                    set: { newValue in
                        var updated = store.preferences
                        updated.weatherGateEnabled = newValue
                        Task { await store.savePreferences(updated) }
                    }
                ))
                .labelsHidden()
                .tint(palette.accent)
            }

            Divider().overlay(palette.border)

            // Time Sensitive (Pro)
            HStack(spacing: 10) {
                prefIcon("bolt.shield.fill", palette: palette)
                VStack(alignment: .leading, spacing: 2) {
                    HStack(spacing: 5) {
                        Text("穿透专注模式")
                            .font(.subheadline.weight(.semibold))
                            .foregroundStyle(palette.textPrimary)
                        if !store.isPro {
                            Text("Pro")
                                .font(.system(size: 10, weight: .bold))
                                .padding(.horizontal, 6)
                                .padding(.vertical, 2)
                                .background(palette.accentSoft, in: Capsule())
                                .foregroundStyle(palette.accent)
                        }
                    }
                    Text("放场瞬间穿透静音与工作专注")
                        .font(.caption2)
                        .foregroundStyle(palette.textTertiary)
                }
                Spacer()
                if store.isPro {
                    Toggle("", isOn: Binding(
                        get: { store.preferences.timeSensitiveEnabled },
                        set: { newValue in
                            var updated = store.preferences
                            updated.timeSensitiveEnabled = newValue
                            Task { await store.savePreferences(updated) }
                        }
                    ))
                    .labelsHidden()
                    .tint(palette.accent)
                } else {
                    Button("升级解锁") {
                        Haptics.light()
                        store.showingPaywall = true
                    }
                    .font(.caption2.weight(.bold))
                    .padding(.horizontal, 10)
                    .padding(.vertical, 5)
                    .background(palette.accentSoft, in: Capsule())
                    .foregroundStyle(palette.accent)
                    .buttonStyle(.plain)
                }
            }

            Divider().overlay(palette.border)

            // Quiet hours
            VStack(spacing: 10) {
                HStack(spacing: 10) {
                    prefIcon("moon.fill", palette: palette)
                    VStack(alignment: .leading, spacing: 2) {
                        Text("自定义夜间勿扰")
                            .font(.subheadline.weight(.semibold))
                            .foregroundStyle(palette.textPrimary)
                        Text(quietHoursEnabled ? String(format: "%02d:00 – %02d:00 暂不推送", quietStartHour, quietEndHour) : "未开启，全天候接收")
                            .font(.caption2.monospacedDigit())
                            .foregroundStyle(palette.textTertiary)
                    }
                    Spacer()
                    Toggle("", isOn: Binding(
                        get: { quietHoursEnabled },
                        set: { enabled in
                            Haptics.light()
                            var updated = store.preferences
                            updated.quietHoursStart = enabled ? quietStartHour : nil
                            updated.quietHoursEnd = enabled ? quietEndHour : nil
                            Task { await store.savePreferences(updated) }
                        }
                    ))
                    .labelsHidden()
                    .tint(palette.accent)
                }

                if quietHoursEnabled {
                    HStack(spacing: 10) {
                        quietHourMenu(
                            label: "开始",
                            selectedHour: $quietStartHour,
                            disallowedHour: quietEndHour,
                            palette: palette
                        )
                        quietHourMenu(
                            label: "结束",
                            selectedHour: $quietEndHour,
                            disallowedHour: quietStartHour,
                            palette: palette
                        )
                    }
                }
            }

            // Self-test push CTA
            Button {
                Haptics.medium()
                Task { await store.triggerSelfTestPush() }
            } label: {
                HStack(spacing: 8) {
                    if store.isSendingTestPush {
                        ProgressView().tint(palette.accent)
                    } else {
                        Image(systemName: "paperplane.fill")
                            .font(.caption.weight(.bold))
                        Text("给自己发一条测试推送")
                            .font(.subheadline.weight(.bold))
                    }
                }
                .frame(maxWidth: .infinity)
                .padding(.vertical, 12)
                .background(palette.accentSoft, in: RoundedRectangle(cornerRadius: 14, style: .continuous))
                .foregroundStyle(palette.accent)
                .overlay(
                    RoundedRectangle(cornerRadius: 14, style: .continuous)
                        .stroke(palette.accent.opacity(0.38), lineWidth: 1)
                )
            }
            .buttonStyle(.plain)
            .disabled(store.isSendingTestPush)
        }
        .padding(16)
        .slamCard(palette: palette)
    }

    private func prefIcon(_ systemName: String, palette: ThemePalette) -> some View {
        Image(systemName: systemName)
            .font(.subheadline.weight(.semibold))
            .foregroundStyle(palette.accent)
            .frame(width: 32, height: 32)
            .background(palette.surfaceSecondary, in: RoundedRectangle(cornerRadius: 10, style: .continuous))
    }

    private func legalAndAboutCard(palette: ThemePalette) -> some View {
        VStack(alignment: .leading, spacing: 0) {
            Button {
                Haptics.light()
                showingCityDemandSheet = true
            } label: {
                HStack(spacing: 12) {
                    Image(systemName: "map.fill")
                        .font(.subheadline)
                        .foregroundStyle(palette.accent)
                        .frame(width: 24)
                    Text("城市与场馆开通进度")
                        .font(.subheadline.weight(.medium))
                        .foregroundStyle(palette.textPrimary)
                    Spacer()
                    if store.developingDemandCount > 0 {
                        Text("\(store.developingDemandCount) 项开发中")
                            .font(.caption2.weight(.bold))
                            .padding(.horizontal, 8)
                            .padding(.vertical, 3)
                            .background(palette.accentSoft, in: Capsule())
                            .foregroundStyle(palette.accent)
                    }
                    Image(systemName: "chevron.right")
                        .font(.caption2.weight(.semibold))
                        .foregroundStyle(palette.textTertiary)
                }
                .padding(.horizontal, 14)
                .padding(.vertical, 13)
            }
            .buttonStyle(.plain)
            Divider().overlay(palette.border).padding(.leading, 46)
            legalLinkRow(title: "隐私政策", icon: "hand.raised.fill", url: store.config.privacyPolicyURL, palette: palette)
            Divider().overlay(palette.border).padding(.leading, 46)
            legalLinkRow(title: "服务条款与自动续期说明", icon: "doc.text.fill", url: store.config.termsOfServiceURL, palette: palette)
            Divider().overlay(palette.border).padding(.leading, 46)
            legalLinkRow(title: "技术支持与反馈", icon: "questionmark.circle.fill", url: store.config.supportURL, palette: palette)

            Divider().overlay(palette.border)

            Text("本应用定位为个人网球日程与空场提醒效率工具，与各场馆方无官方隶属关系。空位信息仅供参考，实际预订与交易请前往对应场馆官方小程序完成。")
                .font(.caption2)
                .foregroundStyle(palette.textTertiary)
                .padding(14)
        }
        .slamCard(palette: palette, cornerRadius: 20)
    }

    private func legalLinkRow(title: String, icon: String, url: URL, palette: ThemePalette) -> some View {
        Link(destination: url) {
            HStack(spacing: 12) {
                Image(systemName: icon)
                    .font(.subheadline)
                    .foregroundStyle(palette.accent)
                    .frame(width: 24)
                Text(title)
                    .font(.subheadline.weight(.medium))
                    .foregroundStyle(palette.textPrimary)
                Spacer()
                Image(systemName: "chevron.right")
                    .font(.caption2.weight(.semibold))
                    .foregroundStyle(palette.textTertiary)
            }
            .padding(.horizontal, 14)
            .padding(.vertical, 13)
        }
    }

    private func accountSafetyCard(palette: ThemePalette) -> some View {
        VStack(spacing: 0) {
            Button {
                Haptics.light()
                Task { await store.signOutCurrentDevice() }
            } label: {
                HStack {
                    Text("退出当前设备登录")
                        .font(.subheadline.weight(.medium))
                        .foregroundStyle(palette.textPrimary)
                    Spacer()
                }
                .padding(.horizontal, 14)
                .padding(.vertical, 13)
            }
            .buttonStyle(.plain)

            Divider().overlay(palette.border)

            Button {
                Haptics.medium()
                if store.hasActiveAutoRenewingSubscription {
                    showingActiveSubWarning = true
                } else {
                    showingDeleteConfirm = true
                }
            } label: {
                HStack {
                    Text("删除账号并清除数据")
                        .font(.subheadline.weight(.semibold))
                        .foregroundStyle(.red)
                    Spacer()
                    if store.isDeletingAccount {
                        ProgressView()
                    }
                }
                .padding(.horizontal, 14)
                .padding(.vertical, 13)
            }
            .buttonStyle(.plain)
            .disabled(store.isDeletingAccount)
        }
        .slamCard(palette: palette, cornerRadius: 20)
    }

    private func quietHourMenu(
        label: String,
        selectedHour: Binding<Int>,
        disallowedHour: Int,
        palette: ThemePalette
    ) -> some View {
        Menu {
            ForEach(0 ..< 24, id: \.self) { hour in
                Button {
                    Haptics.light()
                    selectedHour.wrappedValue = hour
                    persistQuietHours()
                } label: {
                    let formatted = String(format: "%02d:00", hour)
                    if selectedHour.wrappedValue == hour {
                        Label(formatted, systemImage: "checkmark")
                    } else {
                        Text(formatted)
                    }
                }
                .disabled(hour == disallowedHour)
            }
        } label: {
            HStack(spacing: 6) {
                Text(label)
                    .font(.caption.weight(.medium))
                    .foregroundStyle(palette.textSecondary)
                    .lineLimit(1)
                    .fixedSize(horizontal: true, vertical: false)
                Spacer(minLength: 4)
                Text(String(format: "%02d:00", selectedHour.wrappedValue))
                    .font(.subheadline.weight(.bold).monospacedDigit())
                    .foregroundStyle(palette.accent)
                    .lineLimit(1)
                    .fixedSize(horizontal: true, vertical: false)
                Image(systemName: "chevron.up.chevron.down")
                    .font(.caption2.weight(.bold))
                    .foregroundStyle(palette.accent)
            }
            .padding(.horizontal, 12)
            .padding(.vertical, 10)
            .frame(maxWidth: .infinity)
            .background(palette.surfaceSecondary, in: RoundedRectangle(cornerRadius: 12, style: .continuous))
        }
    }

    private func runRestoreFromAccount() async {
        do {
            let restored = try await store.restoreProPurchases()
            if !restored {
                store.statusBanner = "未检测到当前 Apple ID 下有效的 Zacks Pro 订阅"
            }
        } catch {
            store.errorMessage = error.localizedDescription
        }
    }

    private func syncQuietHoursState() {
        if let start = store.preferences.quietHoursStart,
           let end = store.preferences.quietHoursEnd {
            quietStartHour = start
            quietEndHour = end
        }
    }

    private func persistQuietHours() {
        guard quietHoursEnabled else { return }
        if quietStartHour == quietEndHour {
            store.errorMessage = "勿扰开始时间与结束时间不能相同。"
            return
        }
        var updated = store.preferences
        updated.quietHoursStart = quietStartHour
        updated.quietHoursEnd = quietEndHour
        Task { await store.savePreferences(updated) }
    }
}
