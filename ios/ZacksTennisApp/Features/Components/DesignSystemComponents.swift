import SwiftUI
import UIKit

enum Haptics {
    @MainActor
    static func light() {
        UIImpactFeedbackGenerator(style: .light).impactOccurred()
    }

    @MainActor
    static func medium() {
        UIImpactFeedbackGenerator(style: .medium).impactOccurred()
    }

    @MainActor
    static func success() {
        UINotificationFeedbackGenerator().notificationOccurred(.success)
    }
}

struct SlamCardModifier: ViewModifier {
    let palette: ThemePalette
    var cornerRadius: CGFloat = 20
    var highlighted: Bool = false

    /// Grouped-list style container: system fill, no shadow, no decorative stroke
    /// (Apple HIG `lists-and-tables.md`). `highlighted` adds a single accent outline.
    func body(content: Content) -> some View {
        content
            .background(
                RoundedRectangle(cornerRadius: min(cornerRadius, 20), style: .continuous)
                    .fill(palette.surface)
            )
            .overlay {
                if highlighted {
                    RoundedRectangle(cornerRadius: min(cornerRadius, 20), style: .continuous)
                        .stroke(palette.accent, lineWidth: 2)
                }
            }
    }
}

extension View {
    func slamCard(palette: ThemePalette, cornerRadius: CGFloat = 20, highlighted: Bool = false) -> some View {
        modifier(SlamCardModifier(palette: palette, cornerRadius: cornerRadius, highlighted: highlighted))
    }
}

/// Custom vector court emblem rendered in the selected Grand Slam's court colors.
struct GrandSlamCourtEmblem: View {
    let theme: GrandSlamTheme
    var size: CGFloat = 34

    var body: some View {
        let primary = Color(hex: theme.previewHexes[0])
        let secondary = Color(hex: theme.previewHexes[1])
        let highlight = Color(hex: theme.previewHexes[2])

        ZStack {
            RoundedRectangle(cornerRadius: size * 0.28, style: .continuous)
                .fill(primary)

            // Crisp miniature tennis court lines
            RoundedRectangle(cornerRadius: size * 0.12, style: .continuous)
                .stroke(Color.white.opacity(0.82), lineWidth: max(1, size * 0.045))
                .padding(size * 0.20)

            Rectangle()
                .fill(Color.white.opacity(0.85))
                .frame(width: max(1, size * 0.045))
                .padding(.vertical, size * 0.20)

            Circle()
                .fill(highlight)
                .frame(width: size * 0.20, height: size * 0.20)
                .overlay(Circle().stroke(secondary.opacity(0.6), lineWidth: 1))
                .offset(x: size * 0.14, y: -size * 0.10)
        }
        .frame(width: size, height: size)
    }
}

/// Compact live status pill (icon + text, never color alone). The pulse only runs
/// when Reduce Motion is off.
struct LiveStatusPill: View {
    let healthyCount: Int
    let totalCount: Int
    let isOffHours: Bool
    let isOffline: Bool
    let palette: ThemePalette
    let onTap: () -> Void

    @Environment(\.accessibilityReduceMotion) private var reduceMotion
    @State private var pulsing = false

    private var statusColor: Color {
        if isOffline { return palette.warning }
        if healthyCount < totalCount { return palette.warning }
        return palette.openSlot
    }

    private var labelText: String {
        if isOffline { return "离线快照" }
        if isOffHours { return "夜间 · \(healthyCount)/\(totalCount)馆" }
        return "实时 · \(totalCount)馆"
    }

    var body: some View {
        Button(action: onTap) {
            HStack(spacing: 6) {
                Circle()
                    .fill(statusColor)
                    .frame(width: 8, height: 8)
                    .scaleEffect(pulsing && !reduceMotion ? 1.18 : 0.9)
                    .opacity(pulsing && !reduceMotion ? 1.0 : 0.8)
                    .animation(
                        reduceMotion ? nil : .easeInOut(duration: 1.6).repeatForever(autoreverses: true),
                        value: pulsing
                    )

                Text(labelText)
                    .font(.caption.weight(.semibold).monospacedDigit())
                    .foregroundStyle(statusColor)
                    .fixedSize(horizontal: false, vertical: true)
            }
            .padding(.horizontal, 11)
            .padding(.vertical, 6)
            .frame(minHeight: 44)
            .background(statusColor.opacity(0.13), in: Capsule())
            .contentShape(Capsule())
        }
        .buttonStyle(.plain)
        .accessibilityLabel(labelText)
        .accessibilityHint("查看各场馆同步状态")
        .onAppear { pulsing = !reduceMotion }
        .onChange(of: reduceMotion) { _, newValue in pulsing = !newValue }
    }
}

/// Feedback banner used by `RootTabView`. Errors stay until dismissed; success banners auto-dismiss upstream.
struct FloatingToastView: View {
    let message: String
    let isError: Bool
    let palette: ThemePalette
    let onDismiss: () -> Void

    var body: some View {
        HStack(alignment: .top, spacing: 8) {
            Image(systemName: isError ? "exclamationmark.triangle.fill" : "checkmark.circle.fill")
                .font(.subheadline.weight(.semibold))
                .foregroundStyle(isError ? palette.warning : palette.accent)
                .accessibilityHidden(true)
            Text(message)
                .font(.subheadline)
                .foregroundStyle(palette.textPrimary)
                .fixedSize(horizontal: false, vertical: true)
                .frame(maxWidth: .infinity, alignment: .leading)
            Button(action: onDismiss) {
                Image(systemName: "xmark")
                    .font(.footnote.weight(.semibold))
                    .foregroundStyle(palette.textSecondary)
                    .frame(minWidth: 44, minHeight: 44)
                    .contentShape(Rectangle())
            }
            .buttonStyle(.plain)
            .accessibilityLabel("关闭提示")
        }
        .padding(.leading, 14)
        .padding(.vertical, 4)
        .background(.regularMaterial, in: RoundedRectangle(cornerRadius: 20, style: .continuous))
        .accessibilityElement(children: .contain)
    }
}

/// Optional status drawer opened ONLY when the user taps the top LiveStatusPill.
struct SyncStatusSheet: View {
    @ObservedObject var store: AppStore
    @ObservedObject var themeManager: ThemeManager
    @Environment(\.colorScheme) private var colorScheme
    @Environment(\.dismiss) private var dismiss

    var body: some View {
        let palette = themeManager.palette(for: colorScheme)
        let metrics = store.bootstrap?.metrics
        let window = store.bootstrap?.inspectionWindow
        let venues = store.bootstrap?.venues ?? []

        NavigationStack {
            List {
                Section {
                    Label(
                        window?.isOffHours == true ? "部分场馆夜间休馆" : "全城实时巡检运行中",
                        systemImage: window?.isOffHours == true ? "moon.stars.fill" : "waveform.path.ecg"
                    )
                    .font(.headline)
                    .foregroundStyle(palette.textPrimary)

                    if let localTime = window?.localTimeLabel {
                        LabeledContent("深圳时间") {
                            Text(localTime)
                                .monospacedDigit()
                        }
                    }

                    if let msg = window?.message {
                        Text(msg)
                            .font(.footnote)
                            .foregroundStyle(palette.textSecondary)
                    }
                }

                Section {
                    LabeledContent("监测场馆", value: "\(metrics?.totalVenues ?? venues.count)")
                    LabeledContent("巡检健康", value: "\(metrics?.healthyVenues ?? 0)")
                    LabeledContent("当前有空", value: "\(metrics?.venuesWithSlots ?? 0)")
                } header: {
                    Text("概览")
                }
                .monospacedDigit()

                Section {
                    ForEach(venues, id: \.id) { venue in
                        HStack(spacing: 10) {
                            Image(systemName: venue.healthy ? "checkmark.circle.fill" : "exclamationmark.triangle.fill")
                                .foregroundStyle(venue.healthy ? palette.openSlot : palette.warning)
                                .accessibilityHidden(true)
                            Text(venue.name)
                                .font(.body)
                                .foregroundStyle(palette.textPrimary)
                            Spacer(minLength: 8)
                            Text(TimestampFormatter.relativeInspectionLabel(from: venue.lastInspectionAt))
                                .font(.footnote)
                                .foregroundStyle(palette.textSecondary)
                                .multilineTextAlignment(.trailing)
                        }
                        .accessibilityElement(children: .combine)
                        .accessibilityValue(venue.healthy ? "同步正常" : "同步异常")
                    }
                } header: {
                    Text("各场馆同步状态")
                }
            }
            .listStyle(.insetGrouped)
            .navigationTitle("全城同步健康")
            .navigationBarTitleDisplayMode(.inline)
            .toolbar {
                ToolbarItem(placement: .topBarLeading) {
                    Button("关闭") { dismiss() }
                }
                ToolbarItem(placement: .topBarTrailing) {
                    Button {
                        Task { await store.refresh() }
                    } label: {
                        Image(systemName: "arrow.clockwise")
                    }
                    .accessibilityLabel("刷新")
                }
            }
        }
        .tint(palette.accent)
        .presentationDetents([.medium, .large])
        .presentationDragIndicator(.visible)
    }
}
