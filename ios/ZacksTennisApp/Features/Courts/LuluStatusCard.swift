import SwiftUI

struct LuluStatusCard: View {
    let lulu: LuluStatus
    let metrics: BootstrapMetrics
    let generatedAt: String
    let isShowingCachedSnapshot: Bool

    private var accentColor: Color {
        switch lulu.state {
        case .concerned: return .orange
        case .celebrating, .happy: return Color("AccentColor")
        case .watching, .welcoming, .idle: return .teal
        }
    }

    var body: some View {
        VStack(alignment: .leading, spacing: 12) {
            HStack(alignment: .top, spacing: 12) {
                ZStack {
                    Circle()
                        .fill(accentColor.opacity(0.16))
                        .frame(width: 44, height: 44)
                    Image(systemName: lulu.state.sfSymbol)
                        .font(.title3)
                        .foregroundStyle(accentColor)
                }

                VStack(alignment: .leading, spacing: 4) {
                    HStack(spacing: 6) {
                        Text(lulu.label)
                            .font(.headline)
                        if isShowingCachedSnapshot {
                            Text("缓存快照")
                                .font(.caption2.weight(.medium))
                                .padding(.horizontal, 6)
                                .padding(.vertical, 2)
                                .background(.orange.opacity(0.18), in: Capsule())
                                .foregroundStyle(.orange)
                        }
                    }
                    Text(lulu.detail)
                        .font(.subheadline)
                        .foregroundStyle(.secondary)
                        .fixedSize(horizontal: false, vertical: true)
                }
            }

            Divider()

            HStack(spacing: 16) {
                metricPill(
                    title: "可订空位",
                    value: "\(metrics.totalAvailableSlots)",
                    highlight: metrics.totalAvailableSlots > 0
                )
                metricPill(
                    title: "有空场馆",
                    value: "\(metrics.venuesWithSlots)/\(metrics.totalVenues)",
                    highlight: false
                )
                metricPill(
                    title: "巡检健康",
                    value: "\(metrics.healthyVenues)/\(metrics.totalVenues)",
                    highlight: false
                )
            }

            Text("数据同步：\(TimestampFormatter.relativeInspectionLabel(from: generatedAt))")
                .font(.caption2)
                .foregroundStyle(.tertiary)
        }
        .padding(16)
        .background(.background.secondary, in: RoundedRectangle(cornerRadius: 16, style: .continuous))
    }

    private func metricPill(title: String, value: String, highlight: Bool) -> some View {
        VStack(alignment: .leading, spacing: 2) {
            Text(value)
                .font(.title3.weight(.semibold).monospacedDigit())
                .foregroundStyle(highlight ? Color("AccentColor") : .primary)
            Text(title)
                .font(.caption2)
                .foregroundStyle(.secondary)
        }
        .frame(maxWidth: .infinity, alignment: .leading)
    }
}
