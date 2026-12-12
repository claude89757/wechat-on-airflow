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
            List {
                accountSection(palette: palette)

                if store.isAuthenticated {
                    notificationSection(palette: palette)
                }

                generalSection(palette: palette)
                legalSection(palette: palette)

                if store.isAuthenticated {
                    Section {
                        Button("退出登录") {
                            Haptics.light()
                            Task { await store.signOutCurrentDevice() }
                        }
                    }

                    Section {
                        Button(role: .destructive) {
                            Haptics.medium()
                            if store.hasActiveAutoRenewingSubscription {
                                showingActiveSubWarning = true
                            } else {
                                showingDeleteConfirm = true
                            }
                        } label: {
                            HStack {
                                Text("删除账号并清除数据")
                                Spacer(minLength: 8)
                                if store.isDeletingAccount {
                                    ProgressView()
                                }
                            }
                        }
                        .disabled(store.isDeletingAccount)
                    }
                }

                Section {
                    Text("Zacks网球助手 v\(store.config.appVersion) (\(store.config.buildNumber)) · 个人网球日程与空场提醒效率工具")
                        .font(.footnote)
                        .foregroundStyle(.secondary)
                        .multilineTextAlignment(.center)
                        .frame(maxWidth: .infinity, alignment: .center)
                        .listRowBackground(Color.clear)
                }
            }
            .listStyle(.insetGrouped)
            .navigationTitle("我的")
            .tint(palette.accent)
            .onAppear {
                syncQuietHoursState()
            }
            .onChange(of: store.preferences) { _, _ in
                syncQuietHoursState()
            }
            .manageSubscriptionsSheet(isPresented: $showingManageSubscriptions)
            .sheet(isPresented: $showingSoundPicker) {
                SoundPickerSheet(store: store, themeManager: themeManager)
            }
            .sheet(isPresented: $showingCityDemandSheet) {
                CityDemandSheet(
                    store: store,
                    themeManager: themeManager,
                    initialSegment: .board
                )
            }
            .sheet(isPresented: $showingAdminWorkspace) {
                AdminWorkspaceSheet(store: store, themeManager: themeManager)
                    .presentationDragIndicator(.visible)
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

    // MARK: - Account

    private func accountSection(palette: ThemePalette) -> some View {
        Section {
            if store.isAuthenticated {
                accountHeaderRow(palette: palette)
            } else {
                signedOutHeaderRow()
                AppleSignInCard(
                    store: store,
                    palette: palette,
                    compact: true
                )
                .listRowSeparator(.hidden)
            }

            proRow(palette: palette)

            if store.isAuthenticated {
                Button("恢复购买") {
                    Task { await runRestoreFromAccount() }
                }
                Button("兑换优惠码") {
                    showingOfferCodeSheet = true
                }
            }
        }
    }

    private func accountHeaderRow(palette: ThemePalette) -> some View {
        let idSummary = store.bootstrap?.identity
        let maxRules = store.isPro
            ? (store.bootstrap?.tierPolicy.pro.maxSubscriptions ?? 20)
            : (store.bootstrap?.tierPolicy.free.maxSubscriptions ?? 2)
        let dailyLimit = store.isPro
            ? (store.bootstrap?.tierPolicy.pro.dailyPushLimit ?? 200)
            : (store.bootstrap?.tierPolicy.free.dailyPushLimit ?? 10)
        let activeRules = idSummary?.activeSubscriptions ?? 0
        let pushesToday = idSummary?.pushesToday ?? 0

        return HStack(alignment: .top, spacing: 12) {
            Image(systemName: "person.crop.circle.fill")
                .font(.largeTitle)
                .foregroundStyle(palette.accent)
                .accessibilityHidden(true)

            VStack(alignment: .leading, spacing: 4) {
                let titleText = Text("球友 #\(idSummary?.shortId ?? "ZACKS")")
                    .font(.headline)
                    .fixedSize(horizontal: false, vertical: true)
                let tierPill = Text(store.isPro ? "Zacks Pro" : "免费版")
                    .font(.caption2.weight(.semibold))
                    .fixedSize(horizontal: true, vertical: false)
                    .padding(.horizontal, 8)
                    .padding(.vertical, 3)
                    .background(
                        store.isPro ? palette.accentSoft : Color(uiColor: .tertiarySystemFill),
                        in: Capsule()
                    )
                    .foregroundStyle(store.isPro ? palette.accent : Color.secondary)

                ViewThatFits(in: .horizontal) {
                    HStack(spacing: 8) {
                        titleText
                        tierPill
                    }
                    VStack(alignment: .leading, spacing: 4) {
                        titleText
                        tierPill
                    }
                }

                Text("活跃规则 \(activeRules)/\(maxRules) 条 · 今日已推 \(pushesToday)/\(dailyLimit) 次")
                    .font(.subheadline.monospacedDigit())
                    .foregroundStyle(.secondary)

                if store.isPro, let entitlement = idSummary?.entitlement {
                    if entitlement.source == "owner_comp" {
                        Text("内部体验会员 · 长期有效")
                            .font(.footnote)
                            .foregroundStyle(.secondary)
                    } else if let expires = entitlement.expiresAt {
                        let formattedDate = VenueSummary.formatFullDateWithWeekday(String(expires.prefix(10)))
                        Text(
                            store.hasActiveAutoRenewingSubscription
                                ? "自动续期中 · 当前周期至 \(formattedDate)"
                                : "已关闭自动续费 · 有效期至 \(formattedDate)"
                        )
                        .font(.footnote)
                        .foregroundStyle(.secondary)
                    }
                }
            }
            Spacer(minLength: 0)
        }
        .padding(.vertical, 4)
        .accessibilityElement(children: .combine)
    }

    private func signedOutHeaderRow() -> some View {
        HStack(alignment: .top, spacing: 12) {
            Image(systemName: "person.crop.circle")
                .font(.largeTitle)
                .foregroundStyle(.secondary)
                .accessibilityHidden(true)

            VStack(alignment: .leading, spacing: 4) {
                Text("登录同步你的盯场空间")
                    .font(.headline)
                Text("使用 Apple 匿名账号，免手机号开启推送与多设备同步")
                    .font(.subheadline)
                    .foregroundStyle(.secondary)
            }
        }
        .padding(.vertical, 4)
        .accessibilityElement(children: .combine)
    }

    @ViewBuilder
    private func proRow(palette: ThemePalette) -> some View {
        if store.isPro {
            Button {
                Haptics.light()
                showingManageSubscriptions = true
            } label: {
                disclosureLabel(palette: palette) {
                    Label {
                        Text("管理订阅")
                            .foregroundStyle(palette.textPrimary)
                    } icon: {
                        Image(systemName: "creditcard")
                            .foregroundStyle(palette.accent)
                    }
                }
            }
        } else {
            Button {
                Haptics.medium()
                store.showingPaywall = true
            } label: {
                HStack(spacing: 12) {
                    Image(systemName: "sparkles")
                        .font(.title3)
                        .foregroundStyle(palette.accent)
                        .accessibilityHidden(true)
                    VStack(alignment: .leading, spacing: 2) {
                        Text(store.isAuthenticated ? "升级 Zacks Pro · 7 天免费试用" : "了解 Zacks Pro · 7 天免费试用")
                            .font(.body.weight(.semibold))
                            .foregroundStyle(palette.textPrimary)
                        Text("20 条长期规则 · 专注模式穿透 · 锁屏与桌面小组件")
                            .font(.footnote)
                            .foregroundStyle(palette.textSecondary)
                    }
                    Spacer(minLength: 8)
                    Image(systemName: "chevron.right")
                        .font(.footnote.weight(.semibold))
                        .foregroundStyle(palette.textTertiary)
                        .accessibilityHidden(true)
                }
                .contentShape(Rectangle())
            }
        }
    }

    // MARK: - Notifications

    private func notificationSection(palette: ThemePalette) -> some View {
        Section {
            pushPermissionRow(palette: palette)

            Button {
                Haptics.light()
                showingSoundPicker = true
            } label: {
                HStack(spacing: 8) {
                    Label {
                        Text("空场提醒音")
                            .foregroundStyle(palette.textPrimary)
                    } icon: {
                        Image(systemName: "speaker.wave.2")
                            .foregroundStyle(palette.accent)
                    }
                    Spacer(minLength: 8)
                    Text(NotificationSoundCatalog.displayName(for: store.preferences.soundPreference))
                        .foregroundStyle(palette.textSecondary)
                        .multilineTextAlignment(.trailing)
                    Image(systemName: "chevron.right")
                        .font(.footnote.weight(.semibold))
                        .foregroundStyle(palette.textTertiary)
                        .accessibilityHidden(true)
                }
                .contentShape(Rectangle())
            }

            Toggle(isOn: Binding(
                get: { store.preferences.weatherGateEnabled },
                set: { newValue in
                    var updated = store.preferences
                    updated.weatherGateEnabled = newValue
                    Task { await store.savePreferences(updated) }
                }
            )) {
                settingLabel("降雨自动静默", subtitle: "按打球日预报过滤暴雨时段", systemImage: "cloud.rain", palette: palette)
            }

            timeSensitiveRow(palette: palette)

            Toggle(isOn: Binding(
                get: { quietHoursEnabled },
                set: { enabled in
                    Haptics.light()
                    var updated = store.preferences
                    updated.quietHoursStart = enabled ? quietStartHour : nil
                    updated.quietHoursEnd = enabled ? quietEndHour : nil
                    Task { await store.savePreferences(updated) }
                }
            )) {
                settingLabel(
                    "夜间勿扰",
                    subtitle: quietHoursEnabled ? nil : "未开启，全天候接收",
                    systemImage: "moon",
                    palette: palette
                )
            }

            if quietHoursEnabled {
                DatePicker(
                    "开始",
                    selection: quietHourBinding(hour: $quietStartHour),
                    displayedComponents: .hourAndMinute
                )
                DatePicker(
                    "结束",
                    selection: quietHourBinding(hour: $quietEndHour),
                    displayedComponents: .hourAndMinute
                )
            }

            Button {
                Haptics.light()
                Task { await store.triggerSelfTestPush() }
            } label: {
                HStack {
                    Text("发送测试推送")
                    Spacer(minLength: 8)
                    if store.isSendingTestPush {
                        ProgressView()
                    }
                }
            }
            .disabled(store.isSendingTestPush)
        } header: {
            Text("通知")
        } footer: {
            if quietHoursEnabled {
                Text("勿扰时段内不推送空场提醒，按整点生效。")
            }
        }
    }

    @ViewBuilder
    private func pushPermissionRow(palette: ThemePalette) -> some View {
        let isPushReady = store.notificationAuthStatus == .authorized || store.notificationAuthStatus == .provisional

        if isPushReady {
            HStack {
                Label("系统通知", systemImage: "bell")
                Spacer(minLength: 8)
                Text("已开启")
                    .foregroundStyle(.secondary)
            }
            .accessibilityElement(children: .combine)
        } else if store.notificationAuthStatus == .denied {
            Button {
                if let url = URL(string: UIApplication.openSettingsURLString) {
                    UIApplication.shared.open(url)
                }
            } label: {
                HStack {
                    Label("系统通知已关闭", systemImage: "bell.slash")
                        .foregroundStyle(palette.warning)
                    Spacer(minLength: 8)
                    Text("前往系统设置")
                        .foregroundStyle(.secondary)
                    Image(systemName: "chevron.right")
                        .font(.footnote.weight(.semibold))
                        .foregroundStyle(.tertiary)
                        .accessibilityHidden(true)
                }
                .contentShape(Rectangle())
            }
        } else {
            Button {
                Task { await store.requestPushPermission() }
            } label: {
                Label("开启系统通知", systemImage: "bell.badge")
            }
        }
    }

    @ViewBuilder
    private func timeSensitiveRow(palette: ThemePalette) -> some View {
        if store.isPro {
            Toggle(isOn: Binding(
                get: { store.preferences.timeSensitiveEnabled },
                set: { newValue in
                    var updated = store.preferences
                    updated.timeSensitiveEnabled = newValue
                    Task { await store.savePreferences(updated) }
                }
            )) {
                settingLabel("穿透专注模式", subtitle: "空场提醒瞬间穿透静音与工作专注", systemImage: "bolt.shield", palette: palette)
            }
        } else {
            Button {
                Haptics.light()
                store.showingPaywall = true
            } label: {
                HStack(spacing: 8) {
                    settingLabel("穿透专注模式", subtitle: "Pro 功能 · 空场提醒穿透静音与工作专注", systemImage: "lock", palette: palette)
                    Spacer(minLength: 8)
                    Text("升级解锁")
                        .font(.subheadline.weight(.semibold))
                        .foregroundStyle(palette.accent)
                }
                .contentShape(Rectangle())
            }
        }
    }

    private func settingLabel(_ title: String, subtitle: String?, systemImage: String, palette: ThemePalette) -> some View {
        Label {
            VStack(alignment: .leading, spacing: 2) {
                Text(title)
                    .foregroundStyle(palette.textPrimary)
                if let subtitle {
                    Text(subtitle)
                        .font(.footnote)
                        .foregroundStyle(palette.textSecondary)
                }
            }
        } icon: {
            Image(systemName: systemImage)
                .foregroundStyle(palette.accent)
        }
    }

    /// Bridges a whole-hour `Int` state to the `Date` a system time picker needs. Minutes are discarded
    /// because the backend stores quiet hours as whole hours (0–23).
    private func quietHourBinding(hour: Binding<Int>) -> Binding<Date> {
        Binding<Date>(
            get: {
                Calendar.current.date(bySettingHour: hour.wrappedValue, minute: 0, second: 0, of: Date()) ?? Date()
            },
            set: { newDate in
                let newHour = Calendar.current.component(.hour, from: newDate)
                guard newHour != hour.wrappedValue else { return }
                hour.wrappedValue = newHour
                persistQuietHours()
            }
        )
    }

    // MARK: - General

    private func generalSection(palette: ThemePalette) -> some View {
        Section("通用") {
            NavigationLink {
                AppearanceSettingsView(themeManager: themeManager)
            } label: {
                HStack {
                    Label("外观", systemImage: "paintpalette")
                    Spacer(minLength: 8)
                    Text(themeManager.theme.accentColorName)
                        .foregroundStyle(.secondary)
                        .multilineTextAlignment(.trailing)
                }
            }

            Button {
                Haptics.light()
                showingCityDemandSheet = true
            } label: {
                HStack(spacing: 8) {
                    Label {
                        Text("城市与场馆需求")
                            .foregroundStyle(palette.textPrimary)
                    } icon: {
                        Image(systemName: "map")
                            .foregroundStyle(palette.accent)
                    }
                    Spacer(minLength: 8)
                    if store.developingDemandCount > 0 {
                        Text("\(store.developingDemandCount) 项开发中")
                            .font(.subheadline.monospacedDigit())
                            .foregroundStyle(palette.textSecondary)
                    }
                    Image(systemName: "chevron.right")
                        .font(.footnote.weight(.semibold))
                        .foregroundStyle(palette.textTertiary)
                        .accessibilityHidden(true)
                }
                .contentShape(Rectangle())
            }

            if store.isAdmin {
                adminWorkspaceRow(palette: palette)
            }
        }
    }

    private func adminWorkspaceRow(palette: ThemePalette) -> some View {
        let pendingReq = store.adminPendingSummary?.pendingRequests ?? 0
        let openRep = store.adminPendingSummary?.openReports ?? 0

        return Button {
            Haptics.medium()
            showingAdminWorkspace = true
        } label: {
            HStack(spacing: 8) {
                settingLabel("运营工作台", subtitle: "审批场馆需求、处理举报与管理内部体验 Pro", systemImage: "shield.checkered", palette: palette)
                Spacer(minLength: 8)
                if pendingReq + openRep > 0 {
                    Text("待办 \(pendingReq + openRep)")
                        .font(.caption.weight(.semibold).monospacedDigit())
                        .foregroundStyle(palette.warning)
                }
                Image(systemName: "chevron.right")
                    .font(.footnote.weight(.semibold))
                    .foregroundStyle(palette.textTertiary)
                    .accessibilityHidden(true)
            }
            .contentShape(Rectangle())
        }
    }

    // MARK: - Legal

    private func legalSection(palette: ThemePalette) -> some View {
        Section {
            legalLinkRow(title: "隐私政策", systemImage: "hand.raised", url: store.config.privacyPolicyURL, palette: palette)
            legalLinkRow(title: "服务条款与自动续期说明", systemImage: "doc.text", url: store.config.termsOfServiceURL, palette: palette)
            legalLinkRow(title: "技术支持与反馈", systemImage: "questionmark.circle", url: store.config.supportURL, palette: palette)
        } footer: {
            Text("本应用定位为个人网球日程与空场提醒效率工具，与各场馆方无官方隶属关系。空位信息仅供参考，实际预订与交易请前往对应场馆官方小程序完成。")
        }
    }

    private func legalLinkRow(title: String, systemImage: String, url: URL, palette: ThemePalette) -> some View {
        Link(destination: url) {
            HStack(spacing: 8) {
                Label {
                    Text(title)
                        .foregroundStyle(palette.textPrimary)
                } icon: {
                    Image(systemName: systemImage)
                        .foregroundStyle(palette.accent)
                }
                Spacer(minLength: 8)
                Image(systemName: "arrow.up.forward")
                    .font(.footnote.weight(.semibold))
                    .foregroundStyle(palette.textTertiary)
                    .accessibilityHidden(true)
            }
            .contentShape(Rectangle())
        }
    }

    /// Standard row trailing chevron for button rows that open another screen.
    private func disclosureLabel<Content: View>(palette: ThemePalette, @ViewBuilder _ content: () -> Content) -> some View {
        HStack(spacing: 8) {
            content()
            Spacer(minLength: 8)
            Image(systemName: "chevron.right")
                .font(.footnote.weight(.semibold))
                .foregroundStyle(palette.textTertiary)
                .accessibilityHidden(true)
        }
        .contentShape(Rectangle())
    }

    // MARK: - Actions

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
