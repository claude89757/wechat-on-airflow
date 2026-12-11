import StoreKit
import SwiftUI
import UIKit

struct AccountTabView: View {
    @ObservedObject var store: AppStore
    @State private var showingDeleteConfirm = false
    @State private var showingActiveSubWarning = false
    @State private var showingManageSubscriptions = false
    @State private var showingOfferCodeSheet = false
    @State private var quietHoursEnabled = false
    @State private var quietStartHour = 23
    @State private var quietEndHour = 7

    var body: some View {
        NavigationStack {
            List {
                if let banner = store.statusBanner {
                    Section {
                        Label(banner, systemImage: "checkmark.circle.fill")
                            .font(.caption)
                            .foregroundStyle(Color("AccentColor"))
                    }
                }

                accountSection

                if store.isAuthenticated {
                    pushPreferencesSection
                }

                proCatalogSection
                legalSection
                appInfoSection

                if store.isAuthenticated {
                    dangerZoneSection
                }
            }
            .navigationTitle("我的")
            .onAppear {
                syncQuietHoursState()
            }
            .onChange(of: store.preferences) { _, _ in
                syncQuietHoursState()
            }
            .manageSubscriptionsSheet(isPresented: $showingManageSubscriptions)
            .offerCodeRedemption(isPresented: $showingOfferCodeSheet) { result in
                if case .success = result {
                    Task { _ = try? await store.restoreProPurchases() }
                }
            }
            .alert("删除账号前请先检查自动续费", isPresented: $showingActiveSubWarning) {
                Button("打开苹果订阅管理") {
                    if let url = URL(string: "https://apps.apple.com/account/subscriptions") {
                        UIApplication.shared.open(url)
                    }
                }
                Button("仍要继续删除账号", role: .destructive) {
                    showingDeleteConfirm = true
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

    @ViewBuilder
    private var accountSection: some View {
        Section("Apple 账号") {
            if store.isAuthenticated {
                let idSummary = store.bootstrap?.identity
                HStack(spacing: 12) {
                    Image(systemName: "apple.logo")
                        .font(.title2)
                        .frame(width: 44, height: 44)
                        .background(Color("AccentColor").opacity(0.14), in: Circle())
                        .foregroundStyle(Color("AccentColor"))
                    VStack(alignment: .leading, spacing: 4) {
                        HStack(spacing: 6) {
                            Text("Apple 账号 #\(idSummary?.shortId ?? "USER")")
                                .font(.headline)
                            Text(store.isPro ? "Pro" : "免费版")
                                .font(.caption2.weight(.semibold))
                                .padding(.horizontal, 6)
                                .padding(.vertical, 2)
                                .background(
                                    store.isPro ? Color("AccentColor").opacity(0.18) : Color.secondary.opacity(0.14),
                                    in: Capsule()
                                )
                                .foregroundStyle(store.isPro ? Color("AccentColor") : .secondary)
                        }
                        Text("活跃规则 \(idSummary?.activeSubscriptions ?? 0) 条 · 今日已推送 \(idSummary?.pushesToday ?? 0) 次")
                            .font(.caption)
                            .foregroundStyle(.secondary)
                    }
                }
                .padding(.vertical, 4)
            } else {
                AppleSignInCard(store: store)
            }
        }
    }

    private var pushPreferencesSection: some View {
        Section("APNs 原生推送与提醒偏好") {
            HStack {
                Label("系统通知权限", systemImage: "bell.badge")
                Spacer()
                switch store.notificationAuthStatus {
                case .authorized, .provisional, .ephemeral:
                    Text("已开启")
                        .font(.caption.weight(.semibold))
                        .foregroundStyle(.green)
                case .denied:
                    Button("前往系统设置") {
                        if let url = URL(string: UIApplication.openSettingsURLString) {
                            UIApplication.shared.open(url)
                        }
                    }
                    .font(.caption)
                default:
                    Button("开启通知") {
                        Task { await store.requestPushPermission() }
                    }
                    .buttonStyle(.borderedProminent)
                    .controlSize(.small)
                }
            }

            Picker("提示音", selection: Binding(
                get: { store.preferences.soundPreference },
                set: { newValue in
                    var updated = store.preferences
                    updated.soundPreference = newValue
                    Task { await store.savePreferences(updated) }
                }
            )) {
                Text("清脆网球击球音").tag("tennis_pop")
                Text("系统默认提示音").tag("default")
            }

            Toggle("降雨天气静默（按打球日预报）", isOn: Binding(
                get: { store.preferences.weatherGateEnabled },
                set: { newValue in
                    var updated = store.preferences
                    updated.weatherGateEnabled = newValue
                    Task { await store.savePreferences(updated) }
                }
            ))

            Toggle("穿透专注模式（Time Sensitive · Pro）", isOn: Binding(
                get: { store.preferences.timeSensitiveEnabled },
                set: { newValue in
                    var updated = store.preferences
                    updated.timeSensitiveEnabled = newValue
                    Task { await store.savePreferences(updated) }
                }
            ))
            .disabled(!store.isPro)

            Toggle("自定义勿扰时段", isOn: $quietHoursEnabled)
                .onChange(of: quietHoursEnabled) { _, enabled in
                    var updated = store.preferences
                    updated.quietHoursStart = enabled ? quietStartHour : nil
                    updated.quietHoursEnd = enabled ? quietEndHour : nil
                    Task { await store.savePreferences(updated) }
                }

            if quietHoursEnabled {
                Picker("勿扰开始", selection: $quietStartHour) {
                    ForEach(0 ..< 24, id: \.self) { h in
                        Text(String(format: "%02d:00", h)).tag(h)
                    }
                }
                .onChange(of: quietStartHour) { _, _ in persistQuietHours() }

                Picker("勿扰结束", selection: $quietEndHour) {
                    ForEach(0 ..< 24, id: \.self) { h in
                        Text(String(format: "%02d:00", h)).tag(h)
                    }
                }
                .onChange(of: quietEndHour) { _, _ in persistQuietHours() }
            }

            Button {
                Task { await store.triggerSelfTestPush() }
            } label: {
                HStack {
                    Image(systemName: "paperplane.fill")
                    Text("给自己发一条测试推送")
                    Spacer()
                    if store.isSendingTestPush {
                        ProgressView()
                    }
                }
            }
            .disabled(store.isSendingTestPush)
        }
    }

    @ViewBuilder
    private var proCatalogSection: some View {
        Section("Zacks Pro 会员订阅") {
            if store.isPro {
                VStack(alignment: .leading, spacing: 6) {
                    Label("Zacks Pro 生效中", systemImage: "checkmark.seal.fill")
                        .font(.headline)
                        .foregroundStyle(Color("AccentColor"))
                    if let expires = store.bootstrap?.identity.entitlement?.expiresAt {
                        Text(
                            store.hasActiveAutoRenewingSubscription
                                ? "自动续期中 · 当前周期至 \(expires.prefix(10))"
                                : "已关闭自动续费 · 有效期至 \(expires.prefix(10))"
                        )
                        .font(.caption)
                        .foregroundStyle(.secondary)
                    }
                }
                .padding(.vertical, 2)

                Button("管理苹果订阅") {
                    showingManageSubscriptions = true
                }
                Button("兑换苹果优惠码") {
                    showingOfferCodeSheet = true
                }
                Button("恢复购买") {
                    Task { _ = try? await store.restoreProPurchases() }
                }
            } else {
                Button {
                    store.showingPaywall = true
                } label: {
                    HStack {
                        VStack(alignment: .leading, spacing: 4) {
                            Text("升级 Zacks Pro（7 天免费试用）")
                                .font(.headline)
                                .foregroundStyle(Color("AccentColor"))
                            Text("20 条长期规则 · 专注模式穿透 · 主屏与锁屏小组件")
                                .font(.caption)
                                .foregroundStyle(.secondary)
                        }
                        Spacer()
                        Image(systemName: "chevron.right")
                            .foregroundStyle(.tertiary)
                    }
                    .padding(.vertical, 4)
                }
                .buttonStyle(.plain)

                if store.isAuthenticated {
                    Button("兑换苹果优惠码") {
                        showingOfferCodeSheet = true
                    }
                    Button("恢复购买") {
                        Task { _ = try? await store.restoreProPurchases() }
                    }
                }
            }
        }
    }

    private var legalSection: some View {
        Section("隐私、条款与免责声明") {
            Link(destination: store.config.privacyPolicyURL) {
                Label("隐私政策", systemImage: "hand.raised.fill")
            }
            Link(destination: store.config.termsOfServiceURL) {
                Label("服务条款与自动续期说明", systemImage: "doc.text.fill")
            }
            Link(destination: store.config.supportURL) {
                Label("技术支持与反馈", systemImage: "questionmark.circle.fill")
            }
            Text("本应用定位为个人网球日程与空场提醒效率工具，与各场馆方无官方隶属关系。空位信息仅供参考，实际预订与交易请前往对应场馆官方小程序完成。")
                .font(.caption)
                .foregroundStyle(.secondary)
        }
    }

    private var appInfoSection: some View {
        Section("应用信息") {
            LabeledContent("版本") {
                Text("\(store.config.appVersion) (\(store.config.buildNumber))")
                    .foregroundStyle(.secondary)
            }
            LabeledContent("服务节点") {
                Text(store.config.apiBaseURL.host() ?? store.config.apiBaseURL.absoluteString)
                    .font(.caption.monospaced())
                    .foregroundStyle(.secondary)
            }
        }
    }

    private var dangerZoneSection: some View {
        Section("账号安全") {
            Button("退出当前设备登录") {
                Task { await store.signOutCurrentDevice() }
            }

            Button(role: .destructive) {
                if store.hasActiveAutoRenewingSubscription {
                    showingActiveSubWarning = true
                } else {
                    showingDeleteConfirm = true
                }
            } label: {
                HStack {
                    Text("删除账号并清除数据")
                    Spacer()
                    if store.isDeletingAccount {
                        ProgressView()
                    }
                }
            }
            .disabled(store.isDeletingAccount)
        }
    }

    private func syncQuietHoursState() {
        if let start = store.preferences.quietHoursStart,
           let end = store.preferences.quietHoursEnd {
            quietHoursEnabled = true
            quietStartHour = start
            quietEndHour = end
        } else {
            quietHoursEnabled = false
        }
    }

    private func persistQuietHours() {
        guard quietHoursEnabled else { return }
        var updated = store.preferences
        updated.quietHoursStart = quietStartHour
        updated.quietHoursEnd = quietEndHour
        Task { await store.savePreferences(updated) }
    }
}
