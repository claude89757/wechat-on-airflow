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
}

struct CourtWidgetProvider: TimelineProvider {
    func placeholder(in context: Context) -> CourtWidgetEntry {
        CourtWidgetEntry(
            date: Date(),
            state: .live(
                WidgetSummaryResponse(
                    generatedAt: "2026-12-11T06:00:00Z",
                    proActive: true,
                    isOffHours: false,
                    luluState: "celebrating",
                    luluLabel: "噜噜发现了新空场",
                    totalOpenSlots: 3,
                    lastInspectionAt: nil,
                    venues: [
                        WidgetVenueItem(id: "szw", name: "深圳湾", healthy: true, openSlots: 2, nextSlotLabel: "12-12 19:00"),
                        WidgetVenueItem(id: "tops", name: "TOPS 科技园", healthy: true, openSlots: 1, nextSlotLabel: "12-12 20:00"),
                    ]
                )
            )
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
        let client = WidgetAPIClient()
        let result = await client.fetchSummary()
        let state: CourtWidgetState
        switch result {
        case .signedOut:
            state = .signedOut
        case .unavailable:
            state = .unavailable
        case .loaded(let summary):
            state = summary.proActive ? .live(summary) : .upgradeRequired
        }
        return CourtWidgetEntry(date: Date(), state: state)
    }
}

struct CourtWidgetEntryView: View {
    @Environment(\.widgetFamily) private var family
    let entry: CourtWidgetEntry

    var body: some View {
        switch entry.state {
        case .signedOut:
            lockedView(
                title: "登录开启盯场",
                subtitle: "打开 Zacks 网球使用 Apple 登录",
                url: ZacksDeepLink.paywallURL
            )
        case .upgradeRequired:
            lockedView(
                title: "Zacks Pro 实时小组件",
                subtitle: "升级 Pro 解锁桌面与锁屏盯场同步",
                url: ZacksDeepLink.paywallURL
            )
        case .unavailable:
            lockedView(
                title: "暂未同步空位",
                subtitle: "网络恢复后将自动刷新",
                url: URL(string: "\(ZacksDeepLink.scheme)://courts")!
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
                    Image(systemName: "tennisball.fill")
                        .font(.caption2)
                    Text("\(summary.totalOpenSlots)")
                        .font(.headline.monospacedDigit())
                }
            }
            .widgetURL(primaryURL(for: summary))

        case .accessoryRectangular:
            VStack(alignment: .leading, spacing: 2) {
                Label(
                    summary.totalOpenSlots > 0 ? "深圳 \(summary.totalOpenSlots) 个空位" : summary.luluLabel,
                    systemImage: "tennisball.fill"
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
            .widgetURL(primaryURL(for: summary))

        case .systemMedium:
            VStack(alignment: .leading, spacing: 8) {
                HStack {
                    Label(summary.luluLabel, systemImage: "tennisball.fill")
                        .font(.caption.weight(.semibold))
                        .foregroundStyle(.green)
                        .lineLimit(1)
                    Spacer()
                    Text("\(summary.totalOpenSlots) 空位")
                        .font(.caption.weight(.bold).monospacedDigit())
                        .padding(.horizontal, 8)
                        .padding(.vertical, 3)
                        .background(.green.opacity(0.16), in: Capsule())
                        .foregroundStyle(.green)
                }

                if summary.venues.isEmpty {
                    Spacer()
                    Text(summary.isOffHours ? "深圳场馆夜间休馆，08:00 恢复巡检" : "持续分钟级监测空位中…")
                        .font(.caption)
                        .foregroundStyle(.secondary)
                    Spacer()
                } else {
                    ForEach(summary.venues.prefix(3)) { venue in
                        Link(destination: ZacksDeepLink.url(for: venue.id)) {
                            HStack(spacing: 6) {
                                Circle()
                                    .fill(venue.openSlots > 0 ? Color.green : Color.secondary.opacity(0.4))
                                    .frame(width: 6, height: 6)
                                Text(venue.name)
                                    .font(.caption.weight(.medium))
                                    .lineLimit(1)
                                Spacer()
                                if let next = venue.nextSlotLabel, venue.openSlots > 0 {
                                    Text("\(next) · \(venue.openSlots)场")
                                        .font(.caption2.monospacedDigit())
                                        .foregroundStyle(.green)
                                } else {
                                    Text("暂无")
                                        .font(.caption2)
                                        .foregroundStyle(.secondary)
                                }
                            }
                        }
                    }
                }
            }
            .padding(2)
            .containerBackground(.fill.tertiary, for: .widget)

        default:
            VStack(alignment: .leading, spacing: 6) {
                HStack {
                    Image(systemName: "tennisball.fill")
                        .foregroundStyle(.green)
                    Spacer()
                    Text(summary.isOffHours ? "休馆" : "盯场中")
                        .font(.caption2)
                        .foregroundStyle(.secondary)
                }
                Spacer()
                Text("\(summary.totalOpenSlots)")
                    .font(.largeTitle.weight(.bold).monospacedDigit())
                    .foregroundStyle(summary.totalOpenSlots > 0 ? .green : .primary)
                Text(summary.venues.first?.name ?? summary.luluLabel)
                    .font(.caption.weight(.medium))
                    .lineLimit(1)
                if let next = summary.venues.first?.nextSlotLabel {
                    Text(next)
                        .font(.caption2.monospacedDigit())
                        .foregroundStyle(.secondary)
                }
            }
            .padding(2)
            .containerBackground(.fill.tertiary, for: .widget)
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
            .widgetURL(url)
        case .accessoryRectangular:
            VStack(alignment: .leading, spacing: 2) {
                Label(title, systemImage: "tennisball.fill")
                    .font(.caption.weight(.semibold))
                    .lineLimit(1)
                Text(subtitle)
                    .font(.caption2)
                    .foregroundStyle(.secondary)
                    .lineLimit(2)
            }
            .widgetURL(url)
        default:
            VStack(alignment: .leading, spacing: 6) {
                Image(systemName: "tennisball.fill")
                    .foregroundStyle(.green)
                Spacer()
                Text(title)
                    .font(.subheadline.weight(.semibold))
                    .lineLimit(2)
                Text(subtitle)
                    .font(.caption2)
                    .foregroundStyle(.secondary)
                    .lineLimit(2)
            }
            .padding(2)
            .containerBackground(.fill.tertiary, for: .widget)
            .widgetURL(url)
        }
    }

    private func primaryURL(for summary: WidgetSummaryResponse) -> URL {
        if let first = summary.venues.first {
            return ZacksDeepLink.url(for: first.id)
        }
        return URL(string: "\(ZacksDeepLink.scheme)://courts")!
    }
}

struct CourtStatusWidget: Widget {
    let kind = "CourtStatusWidget"

    var body: some WidgetConfiguration {
        StaticConfiguration(kind: kind, provider: CourtWidgetProvider()) { entry in
            CourtWidgetEntryView(entry: entry)
        }
        .configurationDisplayName("深圳网球空场")
        .description("随时查看你关注的深圳网球场实时空位状态（Zacks Pro 解锁实时同步）。")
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
