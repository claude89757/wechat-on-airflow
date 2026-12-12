import SwiftUI
import UIKit

/// 「盯场」tab: the user's alert rules, today's push quota, muted dates and recent pushes.
/// Built on a system inset-grouped `List` so spacing, Dynamic Type and Liquid Glass behave natively.
struct SubscriptionsTabView: View {
    @ObservedObject var store: AppStore
    @ObservedObject var themeManager: ThemeManager
    @Environment(\.colorScheme) private var colorScheme
    @State private var ruleToDelete: IosSubscriptionItem?

    private static let weekdayNames = ["周一", "周二", "周三", "周四", "周五", "周六", "周日"]

    private var upcomingThreeDays: [(iso: String, shortLabel: String, datePart: String, weekdayLabel: String)] {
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
        let weekdays = ["", "周日", "周一", "周二", "周三", "周四", "周五", "周六"]
        return (0 ..< 3).compactMap { offset in
            guard let target = shanghaiCal.date(byAdding: .day, value: offset, to: baseDate) else {
                return nil
            }
            let comps = shanghaiCal.dateComponents([.year, .month, .day, .weekday], from: target)
            guard let y = comps.year, let m = comps.month, let d = comps.day else { return nil }
            let iso = String(format: "%04d-%02d-%02d", y, m, d)
            let datePart = String(format: "%02d/%02d", m, d)
            let wdIdx = comps.weekday ?? 0
            let wd = (wdIdx >= 1 && wdIdx < weekdays.count) ? weekdays[wdIdx] : ""
            return (iso, titles[offset], datePart, wd)
        }
    }

    private var maxRuleCount: Int {
        store.subscriptionsData?.maxSubscriptions ?? (store.isPro ? 20 : 2)
    }

    var body: some View {
        let palette = themeManager.palette(for: colorScheme)

        NavigationStack {
            Group {
                if store.isAuthenticated {
                    rulesList(palette: palette)
                } else {
                    guestView(palette: palette)
                }
            }
            .navigationTitle("盯场")
            .navigationBarTitleDisplayMode(.large)
            .toolbar {
                if store.isAuthenticated {
                    ToolbarItem(placement: .topBarTrailing) {
                        Button {
                            Haptics.light()
                            createRule()
                        } label: {
                            Label("新建规则", systemImage: "plus")
                        }
                        .accessibilityLabel("新建规则")
                    }
                }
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
                    Text("\(target.venueNames.joined(separator: "、"))（\(target.startTime)–\(target.endTime)）将不再发送空场提醒。")
                }
            }
        }
        .tint(palette.accent)
    }

    /// Plus button: free users who already filled their quota go straight to the paywall;
    /// everyone else opens the editor (the server still enforces the quota on save).
    private func createRule() {
        let atQuota = !store.isPro && store.eligibleSubscriptionCount >= maxRuleCount
        if atQuota {
            store.showingPaywall = true
        } else {
            store.openCreateAlert()
        }
    }

    // MARK: - Not signed in

    private func guestView(palette: ThemePalette) -> some View {
        ScrollView {
            ContentUnavailableView {
                Label("登录后开启盯场", systemImage: "bell.badge")
            } description: {
                Text("选好常去的场馆和时段，有人退场时第一时间推送「空场提醒」到你的手机。免费版支持 2 条规则，仅使用 Apple 匿名标识，不索要手机号。")
            } actions: {
                AppleSignInCard(
                    store: store,
                    title: "登录开启盯场",
                    subtitle: "",
                    palette: palette,
                    compact: true
                )
                .frame(maxWidth: 320)

                Button("查看 Pro 会员权益") {
                    Haptics.light()
                    store.showingPaywall = true
                }
                .buttonStyle(.borderless)
            }
            .padding(.top, 24)
        }
        .background(palette.canvas)
    }

    // MARK: - Signed in

    private func rulesList(palette: ThemePalette) -> some View {
        let items = store.subscriptionsData?.subscriptions ?? []
        let eligibleCount = store.eligibleSubscriptionCount
        let notificationsOff = store.notificationAuthStatus != .authorized
            && store.notificationAuthStatus != .provisional

        return List {
            if notificationsOff {
                notificationBannerSection(palette: palette)
            }

            if items.isEmpty {
                Section {
                    ContentUnavailableView {
                        Label("还没有盯场规则", systemImage: "bell.badge")
                    } description: {
                        Text("选好常去的场馆和时段，有人退场时立刻推送空场提醒。")
                    } actions: {
                        Button {
                            Haptics.medium()
                            createRule()
                        } label: {
                            Text("新建盯场规则")
                                .padding(.horizontal, 8)
                        }
                        .buttonStyle(.borderedProminent)
                        .controlSize(.large)
                    }
                    .listRowBackground(Color.clear)
                }
            } else {
                Section {
                    if store.bootstrap?.inspectionWindow.isOffHours == true {
                        Label {
                            Text("当前为深圳凌晨休巡时段（00:00–08:00），08:00 起恢复巡检，匹配到空位会自动推送。")
                                .font(.footnote)
                                .foregroundStyle(palette.textSecondary)
                        } icon: {
                            Image(systemName: "moon.stars")
                                .foregroundStyle(palette.textSecondary)
                        }
                    }
                    ForEach(items) { item in
                        ruleRow(item: item, palette: palette)
                            .swipeActions(edge: .trailing, allowsFullSwipe: false) {
                                Button(role: .destructive) {
                                    Haptics.light()
                                    ruleToDelete = item
                                } label: {
                                    Label("删除", systemImage: "trash")
                                }
                            }
                            .accessibilityAction(named: "删除") {
                                ruleToDelete = item
                            }
                    }
                } header: {
                    Text("我的规则 (\(eligibleCount)/\(maxRuleCount))")
                        .monospacedDigit()
                }

                if !store.isPro {
                    Section {
                        Button {
                            Haptics.light()
                            store.showingPaywall = true
                        } label: {
                            HStack {
                                Text("免费版最多 \(maxRuleCount) 条规则 · 升级 Pro 可创建 20 条")
                                    .font(.subheadline)
                                    .foregroundStyle(palette.textPrimary)
                                    .multilineTextAlignment(.leading)
                                Spacer(minLength: 8)
                                Image(systemName: "chevron.right")
                                    .font(.footnote.weight(.semibold))
                                    .foregroundStyle(palette.textTertiary)
                                    .accessibilityHidden(true)
                            }
                        }
                    }
                }

                pushQuotaSection(palette: palette)
                muteDatesSection(palette: palette)
            }

            recentPushSection(palette: palette)
        }
        .listStyle(.insetGrouped)
        .refreshable {
            await store.refresh()
        }
    }

    // MARK: Notification permission

    private func notificationBannerSection(palette: ThemePalette) -> some View {
        let isDenied = store.notificationAuthStatus == .denied
        return Section {
            VStack(alignment: .leading, spacing: 8) {
                Label {
                    VStack(alignment: .leading, spacing: 2) {
                        Text(isDenied ? "系统通知权限已关闭" : "系统通知尚未开启")
                            .font(.subheadline.weight(.semibold))
                            .foregroundStyle(palette.textPrimary)
                        Text(isDenied ? "请在 iOS 设置中允许通知，否则无法收到空场提醒。" : "开启通知后，空场提醒才能第一时间弹到锁屏。")
                            .font(.footnote)
                            .foregroundStyle(palette.textSecondary)
                    }
                } icon: {
                    Image(systemName: "bell.slash")
                        .foregroundStyle(palette.warning)
                }
                Button("去开启通知") {
                    Haptics.medium()
                    if isDenied {
                        if let url = URL(string: UIApplication.openSettingsURLString) {
                            UIApplication.shared.open(url)
                        }
                    } else {
                        Task { await store.requestPushPermission() }
                    }
                }
                .buttonStyle(.borderedProminent)
            }
            .padding(.vertical, 4)
        }
    }

    // MARK: Rule row

    private func ruleRow(item: IosSubscriptionItem, palette: ThemePalette) -> some View {
        let isRunning = item.active && item.eligible
        let termText: String = {
            if item.pausedByDowngrade { return "降级暂停" }
            if !item.eligible { return "已过期" }
            return item.autoRenew ? "长期有效" : "\(item.durationDays) 天"
        }()
        let statusText = isRunning ? "盯场中 · \(termText)" : "已暂停 · \(termText)"
        let window = Self.timeWindow(start: item.startTime, end: item.endTime)

        return VStack(alignment: .leading, spacing: 6) {
            Text(Self.ruleTitle(item))
                .font(.headline)
                .foregroundStyle(palette.textPrimary)
                .fixedSize(horizontal: false, vertical: true)

            Label {
                Text(statusText)
                    .font(.footnote)
            } icon: {
                Image(systemName: isRunning ? "checkmark.circle" : "pause.circle")
            }
            .foregroundStyle(isRunning ? palette.textSecondary : palette.warning)

            Text("\(Self.weekdaySummary(item.weekdays)) · \(item.startTime)–\(item.endTime)")
                .font(.subheadline.monospacedDigit())
                .foregroundStyle(palette.textSecondary)
                .fixedSize(horizontal: false, vertical: true)

            Text(item.venueNames.joined(separator: "、"))
                .font(.subheadline)
                .foregroundStyle(palette.textSecondary)
                .fixedSize(horizontal: false, vertical: true)

            if let window {
                AvailabilityTimelineBar(
                    blocks: [window],
                    palette: palette,
                    height: 6,
                    showsAxis: false,
                    accessibilitySummary: "盯场时段 \(item.startTime) 至 \(item.endTime)"
                )
                .padding(.top, 2)
            }
        }
        .padding(.vertical, 4)
        .opacity(isRunning ? 1.0 : 0.75)
        .accessibilityElement(children: .combine)
    }

    // MARK: Daily push quota

    private func pushQuotaSection(palette: ThemePalette) -> some View {
        let pushesToday = store.pushesToday
        let dailyLimit = store.dailyPushLimit
        let exhausted = store.isDailyPushQuotaExhausted

        return Section("今日推送额度") {
            VStack(alignment: .leading, spacing: 8) {
                HStack {
                    if exhausted {
                        Label("今日额度已用完", systemImage: "exclamationmark.triangle")
                            .foregroundStyle(palette.warning)
                    } else {
                        Text("已推送")
                            .foregroundStyle(palette.textPrimary)
                    }
                    Spacer()
                    Text("\(pushesToday) / \(dailyLimit) 次")
                        .monospacedDigit()
                        .foregroundStyle(palette.textSecondary)
                }
                .font(.subheadline)

                ProgressView(value: Double(min(pushesToday, max(dailyLimit, 1))), total: Double(max(dailyLimit, 1)))
                    .tint(exhausted ? palette.warning : palette.accent)
                    .accessibilityHidden(true)

                if exhausted {
                    Text(
                        store.isPro
                            ? "已达今日 \(dailyLimit) 次推送上限，明日 00:00 自动重置。可缩小规则时段以减少非目标通知。"
                            : "免费版每日限推 \(dailyLimit) 次，今日额度已满，新空位将暂缓推送，明日 00:00 自动重置。"
                    )
                    .font(.footnote)
                    .foregroundStyle(palette.textSecondary)
                    .fixedSize(horizontal: false, vertical: true)

                    if !store.isPro {
                        Button("升级 Pro 每天 200 次") {
                            Haptics.medium()
                            store.showingPaywall = true
                        }
                        .buttonStyle(.borderedProminent)
                    }
                }
            }
            .padding(.vertical, 4)
            .accessibilityElement(children: .combine)
        }
    }

    // MARK: Muted dates

    private func muteDatesSection(palette: ThemePalette) -> some View {
        Section {
            ForEach(upcomingThreeDays, id: \.iso) { item in
                let isPaused = store.subscriptionsData?.pausedDates.contains(item.iso) == true
                let isUpdating = store.inFlightDatePauses.contains(item.iso)
                Toggle(isOn: Binding(
                    get: { isPaused },
                    set: { _ in
                        Haptics.light()
                        Task { await store.toggleDatePause(dateString: item.iso) }
                    }
                )) {
                    HStack(spacing: 8) {
                        VStack(alignment: .leading, spacing: 2) {
                            Text("\(item.shortLabel) · \(item.datePart) \(item.weekdayLabel)")
                                .font(.body.monospacedDigit())
                                .foregroundStyle(palette.textPrimary)
                            Text(isPaused ? "已静音空场提醒" : "正常提醒")
                                .font(.footnote)
                                .foregroundStyle(isPaused ? palette.warning : palette.textSecondary)
                        }
                        if isUpdating {
                            ProgressView()
                        }
                    }
                }
                .disabled(isUpdating)
            }
        } header: {
            Text("静音日期")
        } footer: {
            Text("已订好场？打开开关即可静音当天的空场提醒；锁屏通知长按也支持。")
        }
    }

    // MARK: Recent pushes

    private func recentPushSection(palette: ThemePalette) -> some View {
        Section {
            if store.alertHistory.isEmpty {
                Text("暂无命中记录，场馆出现匹配空位后会自动记录在这里。")
                    .font(.subheadline)
                    .foregroundStyle(palette.textSecondary)
            } else {
                ForEach(store.alertHistory) { alert in
                    Button {
                        Haptics.light()
                        store.openVenue(venueID: alert.venueId, bookingDate: alert.bookingDate)
                    } label: {
                        HStack(alignment: .top, spacing: 8) {
                            VStack(alignment: .leading, spacing: 3) {
                                Text(alert.title.isEmpty ? alert.venueName : alert.title)
                                    .font(.subheadline.weight(.semibold))
                                    .foregroundStyle(palette.textPrimary)
                                    .multilineTextAlignment(.leading)
                                    .fixedSize(horizontal: false, vertical: true)
                                Text(
                                    alert.body.isEmpty
                                        ? "\(VenueSummary.formatBookingDate(alert.bookingDate)) 匹配到可订空场"
                                        : alert.body
                                )
                                .font(.footnote)
                                .foregroundStyle(palette.textSecondary)
                                .multilineTextAlignment(.leading)
                                .fixedSize(horizontal: false, vertical: true)
                                Text("订场日 \(VenueSummary.formatBookingDate(alert.bookingDate)) · \(TimestampFormatter.relativePushLabel(from: alert.submittedAt))")
                                    .font(.caption.monospacedDigit())
                                    .foregroundStyle(palette.textSecondary)
                                    .fixedSize(horizontal: false, vertical: true)
                            }
                            Spacer(minLength: 8)
                            Image(systemName: "chevron.right")
                                .font(.footnote.weight(.semibold))
                                .foregroundStyle(palette.textTertiary)
                                .accessibilityHidden(true)
                        }
                    }
                }
            }
        } header: {
            Text("最近推送")
        } footer: {
            Text("显示最近 7 天的空场提醒记录。")
        }
    }

    // MARK: - Helpers

    private static func minutes(of hhmm: String) -> Int? {
        let parts = hhmm.split(separator: ":")
        guard parts.count >= 2, let h = Int(parts[0]), let m = Int(parts[1]) else { return nil }
        return h * 60 + m
    }

    private static func timeWindow(start: String, end: String) -> CourtTimeBlock? {
        guard let s = minutes(of: start), let e = minutes(of: end), e > s else { return nil }
        return CourtTimeBlock(startMinutes: s, endMinutes: e)
    }

    /// "周末晚间 · 大沙河" style title derived from weekdays, start time and venues.
    private static func ruleTitle(_ item: IosSubscriptionItem) -> String {
        let days = Set(item.weekdays)
        let dayPart: String
        if days.count == 7 {
            dayPart = "每天"
        } else if days == [1, 2, 3, 4, 5] {
            dayPart = "工作日"
        } else if days == [6, 7] {
            dayPart = "周末"
        } else if days.count <= 3 {
            dayPart = days.sorted().compactMap { weekdayNames[safe: $0 - 1] }.joined(separator: "、")
        } else {
            dayPart = "每周 \(days.count) 天"
        }

        let startHour = (minutes(of: item.startTime) ?? 18 * 60) / 60
        let periodPart = startHour < 12 ? "上午" : (startHour < 18 ? "下午" : "晚间")

        let venuePart: String
        if let first = item.venueNames.first {
            venuePart = item.venueNames.count > 1 ? "\(first) 等 \(item.venueNames.count) 家" : first
        } else {
            venuePart = "未选场馆"
        }
        return "\(dayPart)\(periodPart) · \(venuePart)"
    }

    private static func weekdaySummary(_ weekdays: [Int]) -> String {
        let days = Set(weekdays)
        if days.count == 7 { return "每天" }
        if days == [1, 2, 3, 4, 5] { return "工作日（周一至周五）" }
        if days == [6, 7] { return "周末（周六、周日）" }
        let names = days.sorted().compactMap { weekdayNames[safe: $0 - 1] }
        return names.isEmpty ? "未选日期" : names.joined(separator: "、")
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

private extension Array {
    subscript(safe index: Int) -> Element? {
        indices.contains(index) ? self[index] : nil
    }
}
