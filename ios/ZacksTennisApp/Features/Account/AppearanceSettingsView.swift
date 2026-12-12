import SwiftUI

extension GrandSlamTheme {
    /// Accent-colour name shown in Settings. Light/Dark follows the system; the theme only picks the accent.
    var accentColorName: String {
        switch self {
        case .wimbledon: return "温网草地绿"
        case .rolandGarros: return "法网红土橙"
        case .australianOpen: return "澳网天蓝"
        case .usOpen: return "美网荧光夜蓝"
        }
    }
}

/// Pushed from 「我的 → 通用 → 外观」. Only the accent colour is selectable (appearance follows the system).
struct AppearanceSettingsView: View {
    @ObservedObject var themeManager: ThemeManager
    @Environment(\.colorScheme) private var colorScheme
    @ScaledMetric(relativeTo: .body) private var swatchSize: CGFloat = 28

    /// Sample evening window used only for the live preview.
    private let previewBlocks = [CourtTimeBlock(startMinutes: 19 * 60, endMinutes: 22 * 60)]

    var body: some View {
        let palette = themeManager.palette(for: colorScheme)

        List {
            Section {
                ForEach(GrandSlamTheme.allCases) { theme in
                    themeRow(theme, palette: palette)
                }
            } header: {
                Text("强调色")
            } footer: {
                Text("外观（浅色/深色）跟随系统设置，这里仅选择强调色，同步到桌面小组件")
            }

            Section("预览") {
                VStack(alignment: .leading, spacing: 10) {
                    HStack(alignment: .firstTextBaseline) {
                        Text("今晚 19:00–22:00 有空位")
                            .font(.subheadline)
                            .monospacedDigit()
                        Spacer(minLength: 8)
                        Text("去订场")
                            .font(.subheadline.weight(.semibold))
                            .foregroundStyle(palette.accent)
                    }
                    AvailabilityTimelineBar(
                        blocks: previewBlocks,
                        palette: palette,
                        accessibilitySummary: "预览：今晚 19:00 到 22:00 有空位"
                    )
                }
                .padding(.vertical, 4)
                .accessibilityElement(children: .combine)
            }
        }
        .listStyle(.insetGrouped)
        .navigationTitle("外观")
        .navigationBarTitleDisplayMode(.inline)
        .tint(palette.accent)
    }

    private func themeRow(_ theme: GrandSlamTheme, palette: ThemePalette) -> some View {
        let isSelected = themeManager.theme == theme
        let swatch = theme.palette(for: colorScheme).accent

        return Button {
            Haptics.light()
            themeManager.theme = theme
        } label: {
            HStack(spacing: 12) {
                Circle()
                    .fill(swatch)
                    .frame(width: swatchSize, height: swatchSize)
                    .overlay(Circle().strokeBorder(Color.primary.opacity(0.15), lineWidth: 1))
                    .accessibilityHidden(true)

                Text(theme.accentColorName)
                    .font(.body)
                    .foregroundStyle(palette.textPrimary)
                    .fixedSize(horizontal: false, vertical: true)

                Spacer(minLength: 8)

                if isSelected {
                    Image(systemName: "checkmark")
                        .font(.body.weight(.semibold))
                        .foregroundStyle(.tint)
                        .accessibilityHidden(true)
                }
            }
            .frame(minHeight: 44)
            .contentShape(Rectangle())
        }
        .buttonStyle(.plain)
        .accessibilityAddTraits(isSelected ? .isSelected : [])
    }
}
