import SwiftUI

struct SubscriptionsTabView: View {
    @ObservedObject var store: AppStore
    @State private var showingCreateSheet = false

    private var upcomingThreeDays: [(iso: String, label: String)] {
        let baseISO = store.subscriptionsData?.serverDate
        let calendar = Calendar(identifier: .gregorian)
        var shanghaiCal = calendar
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
            let label = "\(titles[offset]) \(String(format: "%02d-%02d", m, d))"
            return (iso, label)
        }
    }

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

                if !store.isAuthenticated {
                    Section {
                        AppleSignInCard(store: store)
                    }
                    tierComparisonSection
                } else {
                    quickDatePauseSection
                    activeSubscriptionsSection
                    recentAlertsSection
                }
            }
            .navigationTitle("我的订阅")
            .refreshable {
                await store.refresh()
            }
            .toolbar {
                if store.isAuthenticated {
                    ToolbarItem(placement: .topBarTrailing) {
                        Button {
                            showingCreateSheet = true
                        } label: {
                            Image(systemName: "plus.circle.fill")
                        }
                    }
                }
            }
            .sheet(isPresented: $showingCreateSheet) {
                CreateSubscriptionSheet(store: store)
            }
        }
    }

    private var quickDatePauseSection: some View {
        Section {
            VStack(alignment: .leading, spacing: 10) {
                Text("已有场地？点一下即可暂停该日推送（锁屏长按通知同样支持）。")
                    .font(.caption)
                    .foregroundStyle(.secondary)
                HStack(spacing: 8) {
                    ForEach(upcomingThreeDays, id: \.iso) { item in
                        let isPaused = store.subscriptionsData?.pausedDates.contains(item.iso) == true
                        Button {
                            Task { await store.toggleDatePause(dateString: item.iso) }
                        } label: {
                            HStack(spacing: 4) {
                                Image(systemName: isPaused ? "bell.slash.fill" : "bell.fill")
                                    .font(.caption2)
                                Text(item.label)
                                    .font(.caption.weight(.semibold))
                            }
                            .frame(maxWidth: .infinity)
                            .padding(.vertical, 8)
                            .background(
                                isPaused ? Color.orange.opacity(0.18) : Color.secondary.opacity(0.12),
                                in: RoundedRectangle(cornerRadius: 10, style: .continuous)
                            )
                            .foregroundStyle(isPaused ? .orange : .primary)
                        }
                        .buttonStyle(.plain)
                    }
                }
            }
            .padding(.vertical, 4)
        } header: {
            Text("打球日快捷静音")
        }
    }

    private var activeSubscriptionsSection: some View {
        let items = store.subscriptionsData?.subscriptions ?? []
        let maxCount = store.subscriptionsData?.maxSubscriptions ?? (store.isPro ? 20 : 2)
        return Section {
            if items.isEmpty {
                ContentUnavailableView {
                    Label("还没有盯场规则", systemImage: "bell.badge.plus")
                } description: {
                    Text("点右上角「+」选择常去的深圳网球场与晚间时段，有空场立即原生推送。")
                } actions: {
                    Button("新建盯场规则") {
                        showingCreateSheet = true
                    }
                    .buttonStyle(.borderedProminent)
                }
                .listRowBackground(Color.clear)
            } else {
                ForEach(items) { item in
                    VStack(alignment: .leading, spacing: 6) {
                        HStack {
                            Text(item.venueNames.joined(separator: "、"))
                                .font(.body.weight(.semibold))
                                .lineLimit(2)
                            Spacer()
                            if item.pausedByDowngrade {
                                Text("已降级暂停")
                                    .font(.caption2.weight(.semibold))
                                    .padding(.horizontal, 6)
                                    .padding(.vertical, 2)
                                    .background(.orange.opacity(0.18), in: Capsule())
                                    .foregroundStyle(.orange)
                            }
                        }
                        HStack(spacing: 10) {
                            Label("\(item.startTime)-\(item.endTime)", systemImage: "clock")
                                .font(.caption)
                                .foregroundStyle(.secondary)
                            Text(item.preferenceLabel)
                                .font(.caption)
                                .foregroundStyle(.secondary)
                            Spacer()
                            Text(item.autoRenew ? "长期有效" : "\(item.durationDays) 天")
                                .font(.caption2)
                                .foregroundStyle(Color("AccentColor"))
                        }
                    }
                    .padding(.vertical, 4)
                    .swipeActions(edge: .trailing, allowsFullSwipe: true) {
                        Button(role: .destructive) {
                            Task { await store.deleteSubscription(id: item.id) }
                        } label: {
                            Label("删除", systemImage: "trash")
                        }
                    }
                }
            }
        } header: {
            Text("我的盯场规则（\(items.count)/\(maxCount)）")
        }
    }

    private var recentAlertsSection: some View {
        Section("最近 7 天空场推送记录") {
            if store.alertHistory.isEmpty {
                Text("暂无推送记录，匹配到退场放号后会自动显示在这里。")
                    .font(.caption)
                    .foregroundStyle(.secondary)
            } else {
                ForEach(store.alertHistory) { alert in
                    VStack(alignment: .leading, spacing: 4) {
                        HStack {
                            Text(alert.title.isEmpty ? alert.venueName : alert.title)
                                .font(.subheadline.weight(.semibold))
                            Spacer()
                            Text(TimestampFormatter.relativeInspectionLabel(from: alert.submittedAt))
                                .font(.caption2)
                                .foregroundStyle(.tertiary)
                        }
                        if !alert.body.isEmpty {
                            Text(alert.body)
                                .font(.caption)
                                .foregroundStyle(.secondary)
                        }
                    }
                    .padding(.vertical, 2)
                }
            }
        }
    }

    @ViewBuilder
    private var tierComparisonSection: some View {
        if let policy = store.bootstrap?.tierPolicy {
            Section("免费版与 Pro 订阅额度对比") {
                comparisonRow("同时盯场规则数", free: "\(policy.free.maxSubscriptions) 条", pro: "\(policy.pro.maxSubscriptions) 条")
                comparisonRow("每日 APNs 推送额度", free: "\(policy.free.dailyPushLimit) 次/天", pro: "\(policy.pro.dailyPushLimit) 次/天")
                comparisonRow("规则有效期", free: "7–14 天", pro: "订阅期长期有效")
                comparisonRow("专注模式穿透", free: "普通推送", pro: "Time Sensitive")
                comparisonRow("主屏 & 锁屏小组件", free: "预览模式", pro: "完整解锁")
            }
        }
    }

    private func comparisonRow(_ title: String, free: String, pro: String) -> some View {
        HStack {
            Text(title).font(.subheadline)
            Spacer()
            Text(free).font(.caption).foregroundStyle(.secondary)
            Text("→").font(.caption2).foregroundStyle(.tertiary)
            Text(pro).font(.caption.weight(.semibold)).foregroundStyle(Color("AccentColor"))
        }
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
