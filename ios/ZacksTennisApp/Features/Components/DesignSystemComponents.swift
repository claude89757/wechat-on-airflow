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

    func body(content: Content) -> some View {
        content
            .background(
                RoundedRectangle(cornerRadius: cornerRadius, style: .continuous)
                    .fill(palette.surface)
                    .shadow(color: palette.cardShadow, radius: 14, x: 0, y: 6)
            )
            .overlay(
                RoundedRectangle(cornerRadius: cornerRadius, style: .continuous)
                    .stroke(
                        highlighted ? palette.accent.opacity(0.65) : palette.border,
                        lineWidth: highlighted ? 1.5 : 1
                    )
            )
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
                .fill(
                    LinearGradient(
                        colors: [primary, primary.opacity(0.82)],
                        startPoint: .topLeading,
                        endPoint: .bottomTrailing
                    )
                )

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

/// Compact live pulsing status pill replacing the legacy Lulu + Off-hours wall.
struct LiveStatusPill: View {
    let healthyCount: Int
    let totalCount: Int
    let isOffHours: Bool
    let isOffline: Bool
    let palette: ThemePalette
    let onTap: () -> Void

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
                    .frame(width: 7, height: 7)
                    .scaleEffect(pulsing ? 1.18 : 0.85)
                    .opacity(pulsing ? 1.0 : 0.55)
                    .animation(.easeInOut(duration: 1.6).repeatForever(autoreverses: true), value: pulsing)

                Text(labelText)
                    .font(.caption.weight(.semibold).monospacedDigit())
                    .foregroundStyle(statusColor)
            }
            .padding(.horizontal, 11)
            .padding(.vertical, 6)
            .background(statusColor.opacity(0.13), in: Capsule())
            .overlay(Capsule().stroke(statusColor.opacity(0.24), lineWidth: 1))
        }
        .buttonStyle(.plain)
        .onAppear { pulsing = true }
    }
}

/// Sleek floating feedback toast that auto-dismisses cleanly.
struct FloatingToastView: View {
    let message: String
    let isError: Bool
    let palette: ThemePalette
    let onDismiss: () -> Void

    var body: some View {
        HStack(spacing: 8) {
            Image(systemName: isError ? "exclamationmark.circle.fill" : "checkmark.circle.fill")
                .font(.subheadline.weight(.semibold))
                .foregroundStyle(isError ? palette.warning : palette.accent)
            Text(message)
                .font(.caption.weight(.semibold))
                .foregroundStyle(palette.textPrimary)
                .lineLimit(2)
            Spacer(minLength: 4)
            Button(action: onDismiss) {
                Image(systemName: "xmark")
                    .font(.caption2.weight(.bold))
                    .foregroundStyle(palette.textTertiary)
            }
            .buttonStyle(.plain)
        }
        .padding(.horizontal, 14)
        .padding(.vertical, 11)
        .background(palette.surface, in: RoundedRectangle(cornerRadius: 16, style: .continuous))
        .overlay(
            RoundedRectangle(cornerRadius: 16, style: .continuous)
                .stroke(isError ? palette.warning.opacity(0.4) : palette.accent.opacity(0.35), lineWidth: 1)
        )
        .shadow(color: palette.cardShadow.opacity(1.6), radius: 16, x: 0, y: 8)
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
            ScrollView {
                VStack(alignment: .leading, spacing: 16) {
                    VStack(alignment: .leading, spacing: 10) {
                        HStack {
                            Label(
                                window?.isOffHours == true ? "部分场馆夜间休馆" : "全城实时巡检运行中",
                                systemImage: window?.isOffHours == true ? "moon.stars.fill" : "waveform.path.ecg"
                            )
                            .font(.headline)
                            .foregroundStyle(palette.textPrimary)
                            Spacer()
                            if let localTime = window?.localTimeLabel {
                                Text("深圳 \(localTime)")
                                    .font(.caption.monospacedDigit().weight(.semibold))
                                    .foregroundStyle(palette.textSecondary)
                            }
                        }

                        if let msg = window?.message {
                            Text(msg)
                                .font(.caption)
                                .foregroundStyle(palette.textSecondary)
                        }

                        HStack(spacing: 10) {
                            metricTile(title: "监测场馆", value: "\(metrics?.totalVenues ?? venues.count)", palette: palette)
                            metricTile(title: "巡检健康", value: "\(metrics?.healthyVenues ?? 0)", palette: palette)
                            metricTile(title: "当前有空", value: "\(metrics?.venuesWithSlots ?? 0)", palette: palette)
                        }
                    }
                    .padding(16)
                    .slamCard(palette: palette)

                    VStack(alignment: .leading, spacing: 10) {
                        Text("各场馆同步状态")
                            .font(.subheadline.weight(.bold))
                            .foregroundStyle(palette.textPrimary)

                        VStack(spacing: 0) {
                            ForEach(Array(venues.enumerated()), id: \.element.id) { idx, venue in
                                HStack(spacing: 10) {
                                    Circle()
                                        .fill(venue.healthy ? palette.openSlot : palette.warning)
                                        .frame(width: 8, height: 8)
                                    Text(venue.name)
                                        .font(.subheadline.weight(.medium))
                                        .foregroundStyle(palette.textPrimary)
                                        .lineLimit(1)
                                    Spacer()
                                    Text(TimestampFormatter.relativeInspectionLabel(from: venue.lastInspectionAt))
                                        .font(.caption2)
                                        .foregroundStyle(palette.textTertiary)
                                }
                                .padding(.horizontal, 14)
                                .padding(.vertical, 11)
                                if idx < venues.count - 1 {
                                    Divider().overlay(palette.border)
                                }
                            }
                        }
                        .slamCard(palette: palette, cornerRadius: 16)
                    }
                }
                .padding(16)
            }
            .background(palette.canvas.ignoresSafeArea())
            .navigationTitle("全城同步健康")
            .navigationBarTitleDisplayMode(.inline)
            .toolbar {
                ToolbarItem(placement: .topBarLeading) {
                    Button("关闭") { dismiss() }
                        .foregroundStyle(palette.accent)
                }
                ToolbarItem(placement: .topBarTrailing) {
                    Button {
                        Task { await store.refresh() }
                    } label: {
                        Image(systemName: "arrow.clockwise")
                            .foregroundStyle(palette.accent)
                    }
                }
            }
        }
    }

    private func metricTile(title: String, value: String, palette: ThemePalette) -> some View {
        VStack(alignment: .leading, spacing: 2) {
            Text(value)
                .font(.title3.weight(.bold).monospacedDigit())
                .foregroundStyle(palette.accent)
            Text(title)
                .font(.caption2)
                .foregroundStyle(palette.textTertiary)
        }
        .frame(maxWidth: .infinity, alignment: .leading)
        .padding(10)
        .background(palette.surfaceSecondary, in: RoundedRectangle(cornerRadius: 12, style: .continuous))
    }
}

/// Compact Grand Slam theme switcher sheet accessible directly from Tab 1 or Tab 3.
struct GrandSlamThemeSheet: View {
    @ObservedObject var themeManager: ThemeManager
    @Environment(\.colorScheme) private var colorScheme
    @Environment(\.dismiss) private var dismiss

    var body: some View {
        let palette = themeManager.palette(for: colorScheme)
        NavigationStack {
            ScrollView {
                VStack(alignment: .leading, spacing: 18) {
                    GrandSlamThemePickerSection(themeManager: themeManager, palette: palette)
                }
                .padding(16)
            }
            .background(palette.canvas.ignoresSafeArea())
            .navigationTitle("大满贯主题")
            .navigationBarTitleDisplayMode(.inline)
            .toolbar {
                ToolbarItem(placement: .topBarTrailing) {
                    Button("完成") { dismiss() }
                        .fontWeight(.semibold)
                        .foregroundStyle(palette.accent)
                }
            }
        }
    }
}

struct GrandSlamThemePickerSection: View {
    @ObservedObject var themeManager: ThemeManager
    let palette: ThemePalette

    private let columns = [
        GridItem(.flexible(), spacing: 10),
        GridItem(.flexible(), spacing: 10),
    ]

    var body: some View {
        VStack(alignment: .leading, spacing: 14) {
            HStack {
                VStack(alignment: .leading, spacing: 2) {
                    Text("四大满贯主题色")
                        .font(.subheadline.weight(.bold))
                        .foregroundStyle(palette.textPrimary)
                    Text("实时同步全站界面与桌面小组件")
                        .font(.caption2)
                        .foregroundStyle(palette.textTertiary)
                }
                Spacer()
                Text(themeManager.theme.displayName)
                    .font(.caption.weight(.bold))
                    .foregroundStyle(palette.accent)
                    .padding(.horizontal, 9)
                    .padding(.vertical, 4)
                    .background(palette.accentSoft, in: Capsule())
            }

            LazyVGrid(columns: columns, spacing: 10) {
                ForEach(GrandSlamTheme.allCases) { item in
                    let isSelected = themeManager.theme == item
                    Button {
                        Haptics.light()
                        withAnimation(.spring(response: 0.32, dampingFraction: 0.85)) {
                            themeManager.theme = item
                        }
                    } label: {
                        VStack(alignment: .leading, spacing: 10) {
                            HStack {
                                GrandSlamCourtEmblem(theme: item, size: 32)
                                Spacer()
                                if isSelected {
                                    Image(systemName: "checkmark.circle.fill")
                                        .font(.title3)
                                        .foregroundStyle(palette.accent)
                                } else {
                                    HStack(spacing: 4) {
                                        ForEach(item.previewHexes, id: \.self) { hex in
                                            Circle()
                                                .fill(Color(hex: hex))
                                                .frame(width: 9, height: 9)
                                                .overlay(Circle().stroke(Color.black.opacity(0.12), lineWidth: 0.5))
                                        }
                                    }
                                }
                            }

                            VStack(alignment: .leading, spacing: 2) {
                                Text(item.displayName)
                                    .font(.subheadline.weight(.bold))
                                    .foregroundStyle(palette.textPrimary)
                                Text(item.subtitle)
                                    .font(.caption2)
                                    .foregroundStyle(palette.textSecondary)
                                    .lineLimit(1)
                            }
                        }
                        .padding(12)
                        .frame(maxWidth: .infinity, alignment: .leading)
                        .background(
                            isSelected ? palette.accentSoft : palette.surfaceSecondary.opacity(0.75),
                            in: RoundedRectangle(cornerRadius: 16, style: .continuous)
                        )
                        .overlay(
                            RoundedRectangle(cornerRadius: 16, style: .continuous)
                                .stroke(isSelected ? palette.accent : palette.border, lineWidth: isSelected ? 1.8 : 1)
                        )
                    }
                    .buttonStyle(.plain)
                }
            }

            // Light / Dark / System segmented pill
            HStack(spacing: 6) {
                ForEach(AppAppearanceMode.allCases) { mode in
                    let active = themeManager.appearance == mode
                    Button {
                        Haptics.light()
                        withAnimation(.easeInOut(duration: 0.2)) {
                            themeManager.appearance = mode
                        }
                    } label: {
                        Text(mode.label)
                            .font(.caption.weight(.semibold))
                            .frame(maxWidth: .infinity)
                            .padding(.vertical, 8)
                            .background(
                                active ? palette.accent : palette.surfaceSecondary,
                                in: RoundedRectangle(cornerRadius: 10, style: .continuous)
                            )
                            .foregroundStyle(active ? palette.accentForeground : palette.textSecondary)
                    }
                    .buttonStyle(.plain)
                }
            }
        }
        .padding(16)
        .slamCard(palette: palette)
    }
}
