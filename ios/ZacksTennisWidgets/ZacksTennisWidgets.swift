import SwiftUI
@preconcurrency import WidgetKit

enum CourtWidgetState: Equatable, Sendable {
    case signedOut
    case upgradeRequired
    case live(WidgetSummaryResponse)
    case unavailable
}

struct CourtWidgetEntry: TimelineEntry, Sendable {
    let date: Date
    let state: CourtWidgetState
    let theme: GrandSlamTheme
    let appearance: AppAppearanceMode
}

struct CourtWidgetProvider: TimelineProvider {
    private let apiClient = WidgetAPIClient()

    func placeholder(in context: Context) -> CourtWidgetEntry {
        let groupID = AppConfig.load().appGroupID
        return CourtWidgetEntry(
            date: Date(),
            state: .live(
                WidgetSummaryResponse(
                    generatedAt: "2026-12-11T06:00:00Z",
                    proActive: true,
                    isOffHours: false,
                    luluState: "celebrating",
                    luluLabel: "发现新空场",
                    totalOpenSlots: 3,
                    lastInspectionAt: nil,
                    venues: [
                        WidgetVenueItem(id: "dsh", name: "大沙河国际网球中心", healthy: true, openSlots: 2, nextSlotLabel: "12-13 周日 19:00"),
                        WidgetVenueItem(id: "szw", name: "深圳湾", healthy: true, openSlots: 1, nextSlotLabel: "12-13 周日 20:00"),
                    ]
                )
            ),
            theme: ThemeStorageKeys.loadTheme(appGroupID: groupID),
            appearance: ThemeStorageKeys.loadAppearance(appGroupID: groupID)
        )
    }

    func getSnapshot(in context: Context, completion: @escaping (CourtWidgetEntry) -> Void) {
        if context.isPreview {
            completion(placeholder(in: context))
            return
        }
        nonisolated(unsafe) let finish = completion
        Task {
            let entry = await loadEntry()
            finish(entry)
        }
    }

    func getTimeline(in context: Context, completion: @escaping (Timeline<CourtWidgetEntry>) -> Void) {
        nonisolated(unsafe) let finish = completion
        Task {
            let entry = await loadEntry()
            let nextRefresh = Calendar.current.date(byAdding: .minute, value: 15, to: Date()) ?? Date()
            finish(Timeline(entries: [entry], policy: .after(nextRefresh)))
        }
    }

    private func loadEntry() async -> CourtWidgetEntry {
        let config = AppConfig.load()
        let theme = ThemeStorageKeys.loadTheme(appGroupID: config.appGroupID)
        let appearance = ThemeStorageKeys.loadAppearance(appGroupID: config.appGroupID)
        let result = await apiClient.fetchSummary()
        let state: CourtWidgetState
        switch result {
        case .signedOut:
            state = .signedOut
        case .unavailable:
            state = .unavailable
        case .loaded(let summary):
            state = summary.proActive ? .live(summary) : .upgradeRequired
        }
        return CourtWidgetEntry(date: Date(), state: state, theme: theme, appearance: appearance)
    }
}

struct CourtWidgetEntryView: View {
    @Environment(\.widgetFamily) private var family
    @Environment(\.colorScheme) private var colorScheme
    let entry: CourtWidgetEntry

    private var palette: ThemePalette {
        let resolved: ColorScheme = entry.appearance.preferredColorScheme ?? colorScheme
        return entry.theme.palette(for: resolved)
    }

    var body: some View {
        switch entry.state {
        case .signedOut:
            lockedView(
                title: "登录开启盯场",
                subtitle: "打开 Zacks网球助手 登录",
                url: ZacksDeepLink.alertsURL
            )
        case .upgradeRequired:
            lockedView(
                title: "Zacks Pro 小组件",
                subtitle: "升级解锁锁屏与桌面实时盯场",
                url: ZacksDeepLink.paywallURL
            )
        case .unavailable:
            lockedView(
                title: "暂未同步空位",
                subtitle: "网络恢复后将自动刷新",
                url: ZacksDeepLink.courtsURL
            )
        case .live(let summary):
            liveView(summary: summary)
        }
    }

    @ViewBuilder
    private func liveView(summary: WidgetSummaryResponse) -> some View {
        switch family {
        case .accessoryCircular:
            ZStack {
                AccessoryWidgetBackground()
                VStack(spacing: 1) {
                    Image(systemName: "sportscourt.fill")
                        .font(.caption2)
                    Text("\(summary.totalOpenSlots)")
                        .font(.headline.monospacedDigit())
                }
            }
            .containerBackground(for: .widget) { Color.clear }
            .widgetURL(primaryURL(for: summary))

        case .accessoryRectangular:
            VStack(alignment: .leading, spacing: 2) {
                Label(
                    summary.totalOpenSlots > 0 ? "深圳 \(summary.totalOpenSlots) 个空位" : "深圳网球盯场中",
                    systemImage: "sportscourt.fill"
                )
                .font(.caption.weight(.semibold))
                .lineLimit(1)
                if let top = summary.venues.first {
                    Text(top.openSlots > 0 ? "\(top.name) \(top.nextSlotLabel ?? "")" : "\(top.name) 监测中")
                        .font(.caption2)
                        .foregroundStyle(.secondary)
                        .lineLimit(1)
                }
            }
            .containerBackground(for: .widget) { Color.clear }
            .widgetURL(primaryURL(for: summary))

        case .systemMedium:
            VStack(alignment: .leading, spacing: 8) {
                HStack {
                    HStack(spacing: 5) {
                        Circle()
                            .fill(palette.openSlot)
                            .frame(width: 7, height: 7)
                        Text("深圳网球空场 · \(entry.theme.displayName)")
                            .font(.caption.weight(.bold))
                            .foregroundStyle(palette.textPrimary)
                            .lineLimit(1)
                    }
                    Spacer()
                    Text("\(summary.totalOpenSlots) 空位")
                        .font(.caption2.weight(.bold).monospacedDigit())
                        .padding(.horizontal, 8)
                        .padding(.vertical, 3)
                        .background(palette.accentSoft, in: Capsule())
                        .foregroundStyle(palette.accent)
                }

                if summary.venues.isEmpty {
                    Spacer()
                    Text(summary.isOffHours ? "深圳部分场馆夜间休馆，08:00 自动恢复巡检" : "持续分钟级监测空位中…")
                        .font(.caption)
                        .foregroundStyle(palette.textSecondary)
                    Spacer()
                } else {
                    ForEach(summary.venues.prefix(3)) { venue in
                        Link(destination: ZacksDeepLink.url(for: venue.id)) {
                            HStack(spacing: 6) {
                                Circle()
                                    .fill(venue.openSlots > 0 ? palette.accent : palette.textTertiary.opacity(0.4))
                                    .frame(width: 6, height: 6)
                                Text(venue.name)
                                    .font(.caption.weight(.semibold))
                                    .foregroundStyle(palette.textPrimary)
                                    .lineLimit(1)
                                Spacer()
                                if let next = venue.nextSlotLabel, venue.openSlots > 0 {
                                    Text("\(next) · \(venue.openSlots)场")
                                        .font(.caption2.weight(.semibold).monospacedDigit())
                                        .foregroundStyle(palette.accent)
                                } else {
                                    Text("暂无")
                                        .font(.caption2)
                                        .foregroundStyle(palette.textTertiary)
                                }
                            }
                        }
                    }
                }
            }
            .padding(2)
            .containerBackground(palette.canvas, for: .widget)
            .widgetURL(primaryURL(for: summary))

        default:
            VStack(alignment: .leading, spacing: 6) {
                HStack {
                    Image(systemName: "sportscourt.fill")
                        .foregroundStyle(palette.heroHighlight)
                    Spacer()
                    Text(summary.isOffHours ? "夜间" : "实时")
                        .font(.caption2.weight(.semibold))
                        .foregroundStyle(palette.heroSecondaryText)
                }
                Spacer()
                Text("\(summary.totalOpenSlots)")
                    .font(.system(size: 36, weight: .heavy, design: .rounded).monospacedDigit())
                    .foregroundStyle(palette.heroHighlight)
                Text(summary.venues.first?.name ?? "深圳网球空场")
                    .font(.caption.weight(.bold))
                    .foregroundStyle(palette.heroPrimaryText)
                    .lineLimit(1)
                if let next = summary.venues.first?.nextSlotLabel {
                    Text(next)
                        .font(.caption2.monospacedDigit())
                        .foregroundStyle(palette.heroSecondaryText)
                }
            }
            .padding(2)
            .containerBackground(
                LinearGradient(colors: palette.heroColors, startPoint: .topLeading, endPoint: .bottomTrailing),
                for: .widget
            )
            .widgetURL(primaryURL(for: summary))
        }
    }

    @ViewBuilder
    private func lockedView(title: String, subtitle: String, url: URL) -> some View {
        switch family {
        case .accessoryCircular:
            ZStack {
                AccessoryWidgetBackground()
                Image(systemName: "lock.fill")
                    .font(.caption)
            }
            .containerBackground(for: .widget) { Color.clear }
            .widgetURL(url)
        case .accessoryRectangular:
            VStack(alignment: .leading, spacing: 2) {
                Label(title, systemImage: "sportscourt.fill")
                    .font(.caption.weight(.semibold))
                    .lineLimit(1)
                Text(subtitle)
                    .font(.caption2)
                    .foregroundStyle(.secondary)
                    .lineLimit(2)
            }
            .containerBackground(for: .widget) { Color.clear }
            .widgetURL(url)
        default:
            VStack(alignment: .leading, spacing: 6) {
                Image(systemName: "sportscourt.fill")
                    .foregroundStyle(palette.heroHighlight)
                Spacer()
                Text(title)
                    .font(.subheadline.weight(.bold))
                    .foregroundStyle(palette.heroPrimaryText)
                    .lineLimit(2)
                Text(subtitle)
                    .font(.caption2)
                    .foregroundStyle(palette.heroSecondaryText)
                    .lineLimit(2)
            }
            .padding(2)
            .containerBackground(
                LinearGradient(colors: palette.heroColors, startPoint: .topLeading, endPoint: .bottomTrailing),
                for: .widget
            )
            .widgetURL(url)
        }
    }

    private func primaryURL(for summary: WidgetSummaryResponse) -> URL {
        if let first = summary.venues.first {
            return ZacksDeepLink.url(for: first.id)
        }
        return ZacksDeepLink.courtsURL
    }
}

struct CourtStatusWidget: Widget {
    let kind = "CourtStatusWidget"

    var body: some WidgetConfiguration {
        StaticConfiguration(kind: kind, provider: CourtWidgetProvider()) { entry in
            CourtWidgetEntryView(entry: entry)
        }
        .configurationDisplayName("深圳网球空场")
        .description("随时查看深圳网球场实时空位，自动同步你选择的四大满贯主题色。")
        .supportedFamilies([
            .systemSmall,
            .systemMedium,
            .accessoryCircular,
            .accessoryRectangular,
        ])
    }
}

@main
struct ZacksTennisWidgetsBundle: WidgetBundle {
    var body: some Widget {
        CourtStatusWidget()
    }
}
