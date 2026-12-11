import SwiftUI

struct SubscriptionsTabView: View {
    @ObservedObject var store: AppStore
    @ObservedObject var themeManager: ThemeManager
    @Environment(\.colorScheme) private var colorScheme
    @State private var ruleToDelete: IosSubscriptionItem?

    private let weekdayLabels = ["一", "二", "三", "四", "五", "六", "日"]

    private var upcomingThreeDays: [(iso: String, shortLabel: String, datePart: String)] {
        let baseISO = store.subscriptionsData?.serverDate
        var shanghaiCal = Calendar(identifier: .gregorian)
        shanghaiCal.timeZone = TimeZone(identifier: "Asia/Shanghai") ?? .current

        let baseDate: Date
        if let baseISO, let parsed = Self.parseISODate(baseISO, calendar: shanghaiCal) {
            baseDate = parsed
        } else {
            baseDate = Date()
        }

        let titles = ["今天", "明天", "后天"]
        return (0 ..< 3).compactMap { offset in
            guard let target = shanghaiCal.date(byAdding: .day, value: offset, to: baseDate) else {
                return nil
            }
            let comps = shanghaiCal.dateComponents([.year, .month, .day], from: target)
            guard let y = comps.year, let m = comps.month, let d = comps.day else { return nil }
            let iso = String(format: "%04d-%02d-%02d", y, m, d)
            let datePart = String(format: "%02d/%02d", m, d)
            return (iso, titles[offset], datePart)
        }
    }

    var body: some View {
        let palette = themeManager.palette(for: colorScheme)

        NavigationStack {
            ScrollView {
                VStack(alignment: .leading, spacing: 16) {
                    headerBar(palette: palette)

                    if let error = store.errorMessage {
                        FloatingToastView(message: error, isError: true, palette: palette) {
                            withAnimation { store.errorMessage = nil }
                        }
                    }

                    if !store.isAuthenticated {
                        guestOnboardingView(palette: palette)
                    } else {
                        authenticatedRadarView(palette: palette)
                    }
                }
                .padding(.horizontal, 16)
                .padding(.top, 8)
                .padding(.bottom, 64)
            }
            .background(palette.canvas.ignoresSafeArea())
            .toolbar(.hidden, for: .navigationBar)
            .refreshable {
                await store.refresh()
            }
            .confirmationDialog(
                "确认删除这条盯场规则？",
                isPresented: Binding(
                    get: { ruleToDelete != nil },
                    set: { if !$0 { ruleToDelete = nil } }
                ),
                titleVisibility: .visible
            ) {
                Button("删除规则", role: .destructive) {
                    if let target = ruleToDelete {
                        ruleToDelete = nil
                        Task { await store.deleteSubscription(id: target.id) }
                    }
                }
                Button("取消", role: .cancel) {
                    ruleToDelete = nil
                }
            } message: {
                if let target = ruleToDelete {
                    Text("\(target.venueNames.joined(separator: "、"))（\(target.startTime)–\(target.endTime)）将不再发送空场推送。")
                }
            }
        }
    }

    private func headerBar(palette: ThemePalette) -> some View {
        HStack(alignment: .center) {
            VStack(alignment: .leading, spacing: 2) {
                Text("RADAR · 退场秒推")
                    .font(.caption2.weight(.bold))
                    .tracking(0.8)
                    .foregroundStyle(palette.textTertiary)
                Text("盯场")
                    .font(.system(size: 30, weight: .bold, design: .rounded))
                    .foregroundStyle(palette.textPrimary)
            }

            Spacer()

            if store.isAuthenticated {
                Button {
                    Haptics.medium()
                    store.openCreateAlert()
                } label: {
                    HStack(spacing: 5) {
                        Image(systemName: "plus")
                            .font(.caption.weight(.bold))
                        Text("新建规则")
                            .font(.caption.weight(.bold))
                    }
                    .padding(.horizontal, 14)
                    .padding(.vertical, 9)
                    .background(palette.accent, in: Capsule())
                    .foregroundStyle(palette.accentForeground)
                }
                .buttonStyle(.plain)
            }
        }
    }

    // MARK: - Guest Onboarding (Lock-screen Push Preview!)

    private func guestOnboardingView(palette: ThemePalette) -> some View {
        VStack(alignment: .leading, spacing: 16) {
            // Lock-screen preview hero
            VStack(alignment: .leading, spacing: 14) {
                HStack {
                    Label("锁屏秒推实景效果", systemImage: "bell.badge.fill")
                        .font(.caption.weight(.bold))
                        .foregroundStyle(palette.heroHighlight)
                    Spacer()
                    Text("穿透专注模式")
                        .font(.caption2.weight(.bold))
                        .padding(.horizontal, 9)
                        .padding(.vertical, 4)
                        .background(Color.white.opacity(0.16), in: Capsule())
                        .foregroundStyle(.white)
                }

                // Simulated iOS Lock-screen notification card
                HStack(alignment: .top, spacing: 11) {
                    GrandSlamCourtEmblem(theme: themeManager.theme, size: 38)

                    VStack(alignment: .leading, spacing: 3) {
                        HStack {
                            Text("深圳湾 · 今晚放出 1 片风雨场")
                                .font(.caption.weight(.bold))
                                .foregroundStyle(Color(hex: 0x0F172A))
                            Spacer()
                            Text("刚刚")
                                .font(.caption2)
                                .foregroundStyle(Color(hex: 0x64748B))
                        }
                        Text("19:30–21:30 风雨网球1号 · 轻点复制口令去微信订场")
                            .font(.caption2)
                            .foregroundStyle(Color(hex: 0x475569))
                            .fixedSize(horizontal: false, vertical: true)
                    }
                }
                .padding(12)
                .background(Color.white.opacity(0.95), in: RoundedRectangle(cornerRadius: 18, style: .continuous))
                .shadow(color: Color.black.opacity(0.18), radius: 12, x: 0, y: 6)

                Text("31 个深圳场馆全天候自动盯梢，有人退场 30 秒内原生推送到你手机，再也不用手动狂刷小程序。")
                    .font(.caption)
                    .foregroundStyle(palette.heroSecondaryText)
                    .fixedSize(horizontal: false, vertical: true)
            }
            .padding(16)
            .background(
                LinearGradient(
                    colors: palette.heroColors,
                    startPoint: .topLeading,
                    endPoint: .bottomTrailing
                ),
                in: RoundedRectangle(cornerRadius: 24, style: .continuous)
            )
            .shadow(color: palette.cardShadow.opacity(1.5), radius: 18, x: 0, y: 8)

            // 3 concise value tiles
            HStack(spacing: 10) {
                valueTile(value: "2 条免费", label: "开箱即用", palette: palette)
                valueTile(value: "免手机号", label: "Apple 匿名", palette: palette)
                valueTile(value: "一键静音", label: "订好即停", palette: palette)
            }

            // Sign in CTA card
            AppleSignInCard(
                store: store,
                title: "登录开启专属盯场雷达",
                subtitle: "免费版支持 2 条盯场规则与每日 10 次推送；随时可升级 Pro 解锁 20 条长期规则与桌面小组件。",
                palette: palette
            )
            .padding(16)
            .slamCard(palette: palette)

            // Subtle Pro preview link
            Button {
                Haptics.light()
                store.showingPaywall = true
            } label: {
                HStack {
                    VStack(alignment: .leading, spacing: 2) {
                        Text("查看 Zacks Pro 会员权益")
                            .font(.subheadline.weight(.bold))
                            .foregroundStyle(palette.textPrimary)
                        Text("20 条长期规则 · 专注模式穿透 · 7 天免费试用")
                            .font(.caption2)
                            .foregroundStyle(palette.textSecondary)
                    }
                    Spacer()
                    Image(systemName: "chevron.right")
                        .font(.caption.weight(.bold))
                        .foregroundStyle(palette.accent)
                }
                .padding(14)
                .slamCard(palette: palette, cornerRadius: 18)
            }
            .buttonStyle(.plain)
        }
    }

    private func valueTile(value: String, label: String, palette: ThemePalette) -> some View {
        VStack(spacing: 3) {
            Text(value)
                .font(.subheadline.weight(.bold))
                .foregroundStyle(palette.accent)
            Text(label)
                .font(.caption2)
                .foregroundStyle(palette.textTertiary)
        }
        .frame(maxWidth: .infinity)
        .padding(.vertical, 12)
        .slamCard(palette: palette, cornerRadius: 16)
    }

    // MARK: - Authenticated Radar View

    private func authenticatedRadarView(palette: ThemePalette) -> some View {
        let items = store.subscriptionsData?.subscriptions ?? []
        let maxCount = store.subscriptionsData?.maxSubscriptions ?? (store.isPro ? 20 : 2)

        return VStack(alignment: .leading, spacing: 16) {
            // Quick notification permission nudge if not authorized
            if store.notificationAuthStatus != .authorized && store.notificationAuthStatus != .provisional {
                HStack(spacing: 12) {
                    Image(systemName: "bell.slash.circle.fill")
                        .font(.title2)
                        .foregroundStyle(palette.warning)
                    VStack(alignment: .leading, spacing: 2) {
                        Text("系统推送尚未开启")
                            .font(.subheadline.weight(.bold))
                            .foregroundStyle(palette.textPrimary)
                        Text("开启通知权限后，放号才能第一时间弹到锁屏。")
                            .font(.caption2)
                            .foregroundStyle(palette.textSecondary)
                    }
                    Spacer()
                    Button("开启") {
                        Haptics.medium()
                        Task { await store.requestPushPermission() }
                    }
                    .font(.caption.weight(.bold))
                    .padding(.horizontal, 12)
                    .padding(.vertical, 7)
                    .background(palette.accent, in: Capsule())
                    .foregroundStyle(palette.accentForeground)
                    .buttonStyle(.plain)
                }
                .padding(14)
                .slamCard(palette: palette, cornerRadius: 18, highlighted: true)
            }

            // Quick Play-Day Mute Card
            VStack(alignment: .leading, spacing: 10) {
                HStack {
                    Text("已订好场？一键静音当天推送")
                        .font(.subheadline.weight(.bold))
                        .foregroundStyle(palette.textPrimary)
                    Spacer()
                    Text("锁屏长按也支持")
                        .font(.caption2)
                        .foregroundStyle(palette.textTertiary)
                }

                HStack(spacing: 8) {
                    ForEach(upcomingThreeDays, id: \.iso) { item in
                        let isPaused = store.subscriptionsData?.pausedDates.contains(item.iso) == true
                        Button {
                            Haptics.light()
                            Task { await store.toggleDatePause(dateString: item.iso) }
                        } label: {
                            VStack(spacing: 3) {
                                HStack(spacing: 4) {
                                    Image(systemName: isPaused ? "bell.slash.fill" : "bell.fill")
                                        .font(.caption2)
                                    Text(item.shortLabel)
                                        .font(.caption.weight(.bold))
                                }
                                Text(isPaused ? "已静音" : item.datePart)
                                    .font(.caption2.monospacedDigit())
                                    .opacity(0.8)
                            }
                            .frame(maxWidth: .infinity)
                            .padding(.vertical, 10)
                            .background(
                                isPaused ? palette.warningSoft : palette.surfaceSecondary,
                                in: RoundedRectangle(cornerRadius: 14, style: .continuous)
                            )
                            .foregroundStyle(isPaused ? palette.warning : palette.textPrimary)
                            .overlay(
                                RoundedRectangle(cornerRadius: 14, style: .continuous)
                                    .stroke(isPaused ? palette.warning.opacity(0.45) : Color.clear, lineWidth: 1)
                            )
                        }
                        .buttonStyle(.plain)
                    }
                }
            }
            .padding(14)
            .slamCard(palette: palette)

            // Active Rules Header + Quota Progress
            VStack(alignment: .leading, spacing: 10) {
                HStack {
                    Text("我的盯场规则")
                        .font(.subheadline.weight(.bold))
                        .foregroundStyle(palette.textPrimary)
                    Text("\(items.count) / \(maxCount)")
                        .font(.caption.weight(.bold).monospacedDigit())
                        .padding(.horizontal, 8)
                        .padding(.vertical, 3)
                        .background(palette.accentSoft, in: Capsule())
                        .foregroundStyle(palette.accent)
                    Spacer()
                    if !store.isPro && items.count >= maxCount {
                        Button("升级解锁 20 条") {
                            store.showingPaywall = true
                        }
                        .font(.caption.weight(.bold))
                        .foregroundStyle(palette.accent)
                        .buttonStyle(.plain)
                    }
                }

                if items.isEmpty {
                    emptyRulesCard(palette: palette)
                } else {
                    if store.bootstrap?.inspectionWindow.isOffHours == true {
                        HStack(spacing: 10) {
                            Image(systemName: "moon.stars.fill")
                                .font(.subheadline)
                                .foregroundStyle(palette.accent)
                            Text("当前为深圳凌晨休巡时段（00:00–08:00），巡检暂停；08:00 起发现匹配空位会自动推送。可在「我的」发测试推送验证本机通道。")
                                .font(.caption)
                                .foregroundStyle(palette.textSecondary)
                        }
                        .padding(12)
                        .slamCard(palette: palette, cornerRadius: 16)
                    }
                    ForEach(items) { item in
                        ruleCard(item: item, palette: palette)
                    }
                }
            }

            // Recent Alert History
            VStack(alignment: .leading, spacing: 10) {
                Text("最近 7 天放场推送记录")
                    .font(.subheadline.weight(.bold))
                    .foregroundStyle(palette.textPrimary)

                if store.alertHistory.isEmpty {
                    HStack(spacing: 10) {
                        Image(systemName: "waveform.path.ecg")
                            .font(.title3)
                            .foregroundStyle(palette.textTertiary)
                        Text("暂无命中记录，场馆放出匹配空位后会自动记录在这里。")
                            .font(.caption)
                            .foregroundStyle(palette.textSecondary)
                    }
                    .frame(maxWidth: .infinity, alignment: .leading)
                    .padding(14)
                    .slamCard(palette: palette, cornerRadius: 18)
                } else {
                    VStack(spacing: 10) {
                        ForEach(store.alertHistory) { alert in
                            Button {
                                if let venue = store.bootstrap?.venues.first(where: { $0.id == alert.venueId }) {
                                    store.selectedVenue = venue
                                    store.selectedTab = .courts
                                }
                            } label: {
                                HStack(alignment: .top, spacing: 12) {
                                    Image(systemName: "bolt.fill")
                                        .font(.caption.weight(.bold))
                                        .foregroundStyle(palette.accent)
                                        .frame(width: 32, height: 32)
                                        .background(palette.accentSoft, in: RoundedRectangle(cornerRadius: 10, style: .continuous))

                                    VStack(alignment: .leading, spacing: 3) {
                                        HStack {
                                            Text(alert.title.isEmpty ? alert.venueName : alert.title)
                                                .font(.subheadline.weight(.bold))
                                                .foregroundStyle(palette.textPrimary)
                                                .lineLimit(1)
                                            Spacer()
                                            Text(TimestampFormatter.relativeInspectionLabel(from: alert.submittedAt))
                                                .font(.caption2)
                                                .foregroundStyle(palette.textTertiary)
                                        }
                                        if !alert.body.isEmpty {
                                            Text(alert.body)
                                                .font(.caption)
                                                .foregroundStyle(palette.textSecondary)
                                                .multilineTextAlignment(.leading)
                                        }
                                    }
                                }
                                .padding(13)
                                .slamCard(palette: palette, cornerRadius: 18)
                            }
                            .buttonStyle(.plain)
                        }
                    }
                }
            }
        }
    }

    private func ruleCard(item: IosSubscriptionItem, palette: ThemePalette) -> some View {
        let isRunning = item.active && !item.pausedByDowngrade
        let daySet = Set(item.weekdays)

        return VStack(alignment: .leading, spacing: 12) {
            HStack(alignment: .top, spacing: 10) {
                VStack(alignment: .leading, spacing: 5) {
                    HStack(spacing: 8) {
                        Text("\(item.startTime)–\(item.endTime)")
                            .font(.title3.weight(.heavy).monospacedDigit())
                            .foregroundStyle(palette.textPrimary)
                            .lineLimit(1)
                            .fixedSize(horizontal: true, vertical: false)

                        Text(item.pausedByDowngrade ? "降级暂停" : (item.autoRenew ? "长期有效" : "\(item.durationDays)天"))
                            .font(.caption2.weight(.bold))
                            .lineLimit(1)
                            .fixedSize(horizontal: true, vertical: false)
                            .padding(.horizontal, 8)
                            .padding(.vertical, 3)
                            .background(
                                item.pausedByDowngrade ? palette.warningSoft : palette.openSlotSoft,
                                in: Capsule()
                            )
                            .foregroundStyle(item.pausedByDowngrade ? palette.warning : palette.openSlot)
                    }

                    Text(item.venueNames.joined(separator: " · "))
                        .font(.subheadline.weight(.medium))
                        .foregroundStyle(palette.textSecondary)
                        .lineLimit(2)
                }

                Spacer()

                Button {
                    Haptics.light()
                    ruleToDelete = item
                } label: {
                    Image(systemName: "trash")
                        .font(.caption.weight(.semibold))
                        .foregroundStyle(palette.textTertiary)
                        .frame(width: 32, height: 32)
                        .background(palette.surfaceSecondary, in: Circle())
                }
                .buttonStyle(.plain)
                .accessibilityLabel("删除规则")
            }

            Divider().overlay(palette.border)

            HStack {
                HStack(spacing: 5) {
                    ForEach(1 ... 7, id: \.self) { day in
                        let on = daySet.contains(day)
                        Text(weekdayLabels[day - 1])
                            .font(.system(size: 11, weight: .bold))
                            .frame(width: 24, height: 24)
                            .background(
                                on ? palette.accentSoft : Color.clear,
                                in: Circle()
                            )
                            .foregroundStyle(on ? palette.accent : palette.textTertiary)
                            .overlay(
                                Circle().stroke(on ? Color.clear : palette.border, lineWidth: 1)
                            )
                    }
                }

                Spacer()

                HStack(spacing: 4) {
                    Circle()
                        .fill(isRunning ? palette.openSlot : palette.warning)
                        .frame(width: 6, height: 6)
                    Text(isRunning ? "盯梢中" : "已暂停")
                        .font(.caption2.weight(.semibold))
                        .foregroundStyle(isRunning ? palette.openSlot : palette.warning)
                }
            }
        }
        .padding(14)
        .opacity(isRunning ? 1.0 : 0.72)
        .slamCard(palette: palette, cornerRadius: 20, highlighted: isRunning)
    }

    private func emptyRulesCard(palette: ThemePalette) -> some View {
        VStack(spacing: 12) {
            Image(systemName: "dot.radiowaves.left.and.right")
                .font(.largeTitle)
                .foregroundStyle(palette.accent)
            Text("还没有盯场规则")
                .font(.headline)
                .foregroundStyle(palette.textPrimary)
            Text("3 秒选好常去球场与晚间时段，有人退场立刻推送到你锁屏。")
                .font(.caption)
                .foregroundStyle(palette.textSecondary)
                .multilineTextAlignment(.center)

            Button {
                Haptics.medium()
                store.openCreateAlert()
            } label: {
                Text("新建第一条盯场规则")
                    .font(.subheadline.weight(.bold))
                    .padding(.horizontal, 20)
                    .padding(.vertical, 12)
                    .background(palette.accent, in: Capsule())
                    .foregroundStyle(palette.accentForeground)
            }
            .buttonStyle(.plain)
            .padding(.top, 4)
        }
        .frame(maxWidth: .infinity)
        .padding(24)
        .slamCard(palette: palette)
    }

    private static func parseISODate(_ value: String, calendar: Calendar) -> Date? {
        let parts = value.split(separator: "-")
        guard parts.count == 3,
              let y = Int(parts[0]),
              let m = Int(parts[1]),
              let d = Int(parts[2]) else { return nil }
        return calendar.date(from: DateComponents(year: y, month: m, day: d))
    }
}
