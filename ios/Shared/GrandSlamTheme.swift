import SwiftUI
import UIKit
import WidgetKit

enum GrandSlamTheme: String, CaseIterable, Identifiable, Codable, Sendable {
    case wimbledon
    case rolandGarros
    case australianOpen
    case usOpen

    var id: String { rawValue }

    var displayName: String {
        switch self {
        case .wimbledon: return "温网草地"
        case .rolandGarros: return "法网红土"
        case .australianOpen: return "澳网晴空"
        case .usOpen: return "美网夜场"
        }
    }

    var cityTag: String {
        switch self {
        case .wimbledon: return "WIMBLEDON"
        case .rolandGarros: return "ROLAND-GARROS"
        case .australianOpen: return "MELBOURNE"
        case .usOpen: return "US OPEN"
        }
    }

    var subtitle: String {
        switch self {
        case .wimbledon: return "深林草地绿 · 皇家紫"
        case .rolandGarros: return "巴黎陶土橙 · 松石绿"
        case .australianOpen: return "墨尔本硬地蓝 · 天青"
        case .usOpen: return "法拉盛夜蓝 · 荧光黄"
        }
    }

    var previewHexes: [UInt32] {
        switch self {
        case .wimbledon: return [0x134E3A, 0x6B3FA0, 0xC6F632]
        case .rolandGarros: return [0xC85A32, 0x176B52, 0xF3ECE2]
        case .australianOpen: return [0x0071C5, 0x0EA5A4, 0x38BDF8]
        case .usOpen: return [0x1E3A8A, 0xE2F93C, 0x0D1429]
        }
    }

    /// Semantic palette: neutrals come from the system (Apple HIG `color.md`, `dark-mode.md`),
    /// only the accent and the Pro hero gradient are theme-specific.
    func palette(for colorScheme: ColorScheme) -> ThemePalette {
        let raw = brandPalette(for: colorScheme)
        let isDark = colorScheme == .dark
        return ThemePalette(
            isDark: isDark,
            canvas: SemanticColors.canvas,
            surface: SemanticColors.surface,
            surfaceSecondary: SemanticColors.surfaceSecondary,
            border: SemanticColors.separator,
            textPrimary: Color(uiColor: .label),
            textSecondary: SemanticColors.textSecondary,
            textTertiary: SemanticColors.textTertiary,
            accent: raw.accent,
            accentSecondary: raw.accentSecondary,
            accentForeground: raw.accentForeground,
            accentSoft: raw.accent.opacity(isDark ? 0.18 : 0.12),
            openSlot: SemanticColors.available,
            openSlotSoft: SemanticColors.available.opacity(isDark ? 0.18 : 0.12),
            warning: SemanticColors.attention,
            warningSoft: SemanticColors.attention.opacity(isDark ? 0.18 : 0.12),
            heroColors: raw.heroColors,
            proColors: raw.proColors,
            heroPrimaryText: raw.heroPrimaryText,
            heroSecondaryText: raw.heroSecondaryText,
            heroHighlight: raw.heroHighlight,
            cardShadow: .clear
        )
    }

    private func brandPalette(for colorScheme: ColorScheme) -> ThemePalette {
        let isDark = colorScheme == .dark
        switch (self, isDark) {
        case (.wimbledon, false):
            return ThemePalette(
                isDark: false,
                canvas: Color(hex: 0xF5F6F2),
                surface: Color(hex: 0xFFFFFF),
                surfaceSecondary: Color(hex: 0xEDF1EA),
                border: Color(hex: 0x134E3A).opacity(0.10),
                textPrimary: Color(hex: 0x101915),
                textSecondary: Color(hex: 0x52615A),
                textTertiary: Color(hex: 0x86948D),
                accent: Color(hex: 0x1B6E2B),
                accentSecondary: Color(hex: 0x6B3FA0),
                accentForeground: Color.white,
                accentSoft: Color(hex: 0x134E3A).opacity(0.10),
                openSlot: Color(hex: 0x15803D),
                openSlotSoft: Color(hex: 0x15803D).opacity(0.11),
                warning: Color(hex: 0xC26D0A),
                warningSoft: Color(hex: 0xD97706).opacity(0.12),
                heroColors: [Color(hex: 0x14533D), Color(hex: 0x0C3426)],
                proColors: [Color(hex: 0x134E3A), Color(hex: 0x263459), Color(hex: 0x502C7A)],
                heroPrimaryText: .white,
                heroSecondaryText: Color.white.opacity(0.78),
                heroHighlight: Color(hex: 0xD4F857),
                cardShadow: Color(hex: 0x0F3325).opacity(0.06)
            )
        case (.wimbledon, true):
            return ThemePalette(
                isDark: true,
                canvas: Color(hex: 0x0A0E0C),
                surface: Color(hex: 0x131917),
                surfaceSecondary: Color(hex: 0x1C2521),
                border: Color.white.opacity(0.09),
                textPrimary: Color(hex: 0xF4F7F5),
                textSecondary: Color(hex: 0x9AA8A1),
                textTertiary: Color(hex: 0x67756E),
                accent: Color(hex: 0xC6F632),
                accentSecondary: Color(hex: 0xA78BFA),
                accentForeground: Color(hex: 0x0A100D),
                accentSoft: Color(hex: 0xC6F632).opacity(0.15),
                openSlot: Color(hex: 0x34D399),
                openSlotSoft: Color(hex: 0x34D399).opacity(0.15),
                warning: Color(hex: 0xFBBF24),
                warningSoft: Color(hex: 0xFBBF24).opacity(0.16),
                heroColors: [Color(hex: 0x1A2E22), Color(hex: 0x101714)],
                proColors: [Color(hex: 0x1F2E16), Color(hex: 0x13181C), Color(hex: 0x291E40)],
                heroPrimaryText: Color(hex: 0xF5F8F6),
                heroSecondaryText: Color(hex: 0xA5B4AC),
                heroHighlight: Color(hex: 0xC6F632),
                cardShadow: Color.black.opacity(0.35)
            )
        case (.rolandGarros, false):
            return ThemePalette(
                isDark: false,
                canvas: Color(hex: 0xFAF6F0),
                surface: Color(hex: 0xFFFFFF),
                surfaceSecondary: Color(hex: 0xF2EBE1),
                border: Color(hex: 0x3B2316).opacity(0.09),
                textPrimary: Color(hex: 0x1F1A17),
                textSecondary: Color(hex: 0x635952),
                textTertiary: Color(hex: 0x998D84),
                accent: Color(hex: 0xB34A20),
                accentSecondary: Color(hex: 0x176B52),
                accentForeground: Color.white,
                accentSoft: Color(hex: 0xC85A32).opacity(0.11),
                openSlot: Color(hex: 0x176B52),
                openSlotSoft: Color(hex: 0x176B52).opacity(0.11),
                warning: Color(hex: 0xC26D0A),
                warningSoft: Color(hex: 0xD97706).opacity(0.12),
                heroColors: [Color(hex: 0xCC5B33), Color(hex: 0x9A3C1C)],
                proColors: [Color(hex: 0x261E1A), Color(hex: 0x4A2619), Color(hex: 0xB84E28)],
                heroPrimaryText: .white,
                heroSecondaryText: Color.white.opacity(0.80),
                heroHighlight: Color(hex: 0xFDE68A),
                cardShadow: Color(hex: 0x4A2616).opacity(0.07)
            )
        case (.rolandGarros, true):
            return ThemePalette(
                isDark: true,
                canvas: Color(hex: 0x120E0C),
                surface: Color(hex: 0x1C1613),
                surfaceSecondary: Color(hex: 0x271F1B),
                border: Color.white.opacity(0.09),
                textPrimary: Color(hex: 0xFAF5F0),
                textSecondary: Color(hex: 0xB0A298),
                textTertiary: Color(hex: 0x7A6D64),
                accent: Color(hex: 0xF27D52),
                accentSecondary: Color(hex: 0x34D399),
                accentForeground: Color(hex: 0x1B0D07),
                accentSoft: Color(hex: 0xF27D52).opacity(0.16),
                openSlot: Color(hex: 0x34D399),
                openSlotSoft: Color(hex: 0x34D399).opacity(0.15),
                warning: Color(hex: 0xFBBF24),
                warningSoft: Color(hex: 0xFBBF24).opacity(0.16),
                heroColors: [Color(hex: 0x3B1F16), Color(hex: 0x1C1411)],
                proColors: [Color(hex: 0x402116), Color(hex: 0x1D1613), Color(hex: 0x162E25)],
                heroPrimaryText: Color(hex: 0xFFF8F4),
                heroSecondaryText: Color(hex: 0xC4B4A9),
                heroHighlight: Color(hex: 0xFCA584),
                cardShadow: Color.black.opacity(0.38)
            )
        case (.australianOpen, false):
            return ThemePalette(
                isDark: false,
                canvas: Color(hex: 0xF3F7FC),
                surface: Color(hex: 0xFFFFFF),
                surfaceSecondary: Color(hex: 0xE8F1FA),
                border: Color(hex: 0x005FA8).opacity(0.10),
                textPrimary: Color(hex: 0x0D1B2A),
                textSecondary: Color(hex: 0x4D637A),
                textTertiary: Color(hex: 0x8297AD),
                accent: Color(hex: 0x0066B3),
                accentSecondary: Color(hex: 0x0D9488),
                accentForeground: Color.white,
                accentSoft: Color(hex: 0x0071C5).opacity(0.10),
                openSlot: Color(hex: 0x0D9488),
                openSlotSoft: Color(hex: 0x0D9488).opacity(0.11),
                warning: Color(hex: 0xC26D0A),
                warningSoft: Color(hex: 0xD97706).opacity(0.12),
                heroColors: [Color(hex: 0x0074C9), Color(hex: 0x004B8D)],
                proColors: [Color(hex: 0x062E54), Color(hex: 0x0065B5), Color(hex: 0x0D8A8F)],
                heroPrimaryText: .white,
                heroSecondaryText: Color.white.opacity(0.80),
                heroHighlight: Color(hex: 0x7DD3FC),
                cardShadow: Color(hex: 0x003D73).opacity(0.07)
            )
        case (.australianOpen, true):
            return ThemePalette(
                isDark: true,
                canvas: Color(hex: 0x08131E),
                surface: Color(hex: 0x102030),
                surfaceSecondary: Color(hex: 0x172D42),
                border: Color(hex: 0x7DD3FC).opacity(0.13),
                textPrimary: Color(hex: 0xF2F8FE),
                textSecondary: Color(hex: 0x97B3CC),
                textTertiary: Color(hex: 0x62809C),
                accent: Color(hex: 0x38BDF8),
                accentSecondary: Color(hex: 0x5EEAD4),
                accentForeground: Color(hex: 0x051827),
                accentSoft: Color(hex: 0x38BDF8).opacity(0.16),
                openSlot: Color(hex: 0x5EEAD4),
                openSlotSoft: Color(hex: 0x5EEAD4).opacity(0.15),
                warning: Color(hex: 0xFCD34D),
                warningSoft: Color(hex: 0xFCD34D).opacity(0.16),
                heroColors: [Color(hex: 0x113B60), Color(hex: 0x0B1E30)],
                proColors: [Color(hex: 0x0E3B61), Color(hex: 0x0D2236), Color(hex: 0x124B4A)],
                heroPrimaryText: Color(hex: 0xF4FAFF),
                heroSecondaryText: Color(hex: 0xA8C5DE),
                heroHighlight: Color(hex: 0x5EEAD4),
                cardShadow: Color.black.opacity(0.38)
            )
        case (.usOpen, false):
            return ThemePalette(
                isDark: false,
                canvas: Color(hex: 0xF4F6FB),
                surface: Color(hex: 0xFFFFFF),
                surfaceSecondary: Color(hex: 0xE9EEF8),
                border: Color(hex: 0x1E3A8A).opacity(0.10),
                textPrimary: Color(hex: 0x0F172A),
                textSecondary: Color(hex: 0x505E7A),
                textTertiary: Color(hex: 0x8794AD),
                accent: Color(hex: 0x1E3A8A),
                accentSecondary: Color(hex: 0xB48600),
                accentForeground: Color.white,
                accentSoft: Color(hex: 0x1E3A8A).opacity(0.10),
                openSlot: Color(hex: 0x15803D),
                openSlotSoft: Color(hex: 0x15803D).opacity(0.11),
                warning: Color(hex: 0xC26D0A),
                warningSoft: Color(hex: 0xD97706).opacity(0.12),
                heroColors: [Color(hex: 0x1D3784), Color(hex: 0x0F1D4A)],
                proColors: [Color(hex: 0x111E4A), Color(hex: 0x1E3A8A), Color(hex: 0x312E81)],
                heroPrimaryText: .white,
                heroSecondaryText: Color.white.opacity(0.80),
                heroHighlight: Color(hex: 0xE2F93C),
                cardShadow: Color(hex: 0x122254).opacity(0.07)
            )
        case (.usOpen, true):
            return ThemePalette(
                isDark: true,
                canvas: Color(hex: 0x080C17),
                surface: Color(hex: 0x11182B),
                surfaceSecondary: Color(hex: 0x19233D),
                border: Color(hex: 0x93C5FD).opacity(0.12),
                textPrimary: Color(hex: 0xF4F7FF),
                textSecondary: Color(hex: 0x98A8C9),
                textTertiary: Color(hex: 0x627396),
                accent: Color(hex: 0xE2F93C),
                accentSecondary: Color(hex: 0x60A5FA),
                accentForeground: Color(hex: 0x090E1B),
                accentSoft: Color(hex: 0xE2F93C).opacity(0.16),
                openSlot: Color(hex: 0x4ADE80),
                openSlotSoft: Color(hex: 0x4ADE80).opacity(0.15),
                warning: Color(hex: 0xFBBF24),
                warningSoft: Color(hex: 0xFBBF24).opacity(0.16),
                heroColors: [Color(hex: 0x1A2C5E), Color(hex: 0x0D1429)],
                proColors: [Color(hex: 0x1B2B5C), Color(hex: 0x10172B), Color(hex: 0x263016)],
                heroPrimaryText: Color(hex: 0xF6F8FF),
                heroSecondaryText: Color(hex: 0xA8B7D6),
                heroHighlight: Color(hex: 0xE2F93C),
                cardShadow: Color.black.opacity(0.42)
            )
        }
    }
}

/// System-backed colors. Secondary/tertiary text are tuned to stay ≥ 4.5:1 on grouped backgrounds
/// (iOS' stock `secondaryLabel` is ~3.3:1 on white).
enum SemanticColors {
    private static func dynamic(light: UInt32, dark: UInt32) -> Color {
        Color(uiColor: UIColor { traits in
            let hex = traits.userInterfaceStyle == .dark ? dark : light
            return UIColor(
                red: CGFloat((hex >> 16) & 0xFF) / 255,
                green: CGFloat((hex >> 8) & 0xFF) / 255,
                blue: CGFloat(hex & 0xFF) / 255,
                alpha: 1
            )
        })
    }

    static let canvas = Color(uiColor: .systemGroupedBackground)
    static let surface = Color(uiColor: .secondarySystemGroupedBackground)
    static let surfaceSecondary = Color(uiColor: .tertiarySystemGroupedBackground)
    static let separator = Color(uiColor: .separator)
    static let textSecondary = dynamic(light: 0x4A4A4F, dark: 0xB0B0B6)
    static let textTertiary = dynamic(light: 0x6B6B70, dark: 0x9A9AA0)
    /// "Bookable" — one color, one meaning, in every theme.
    static let available = dynamic(light: 0x167035, dark: 0x34D399)
    static let attention = dynamic(light: 0xB45309, dark: 0xFBBF24)
}

struct ThemePalette: Sendable {
    let isDark: Bool
    let canvas: Color
    let surface: Color
    let surfaceSecondary: Color
    let border: Color
    let textPrimary: Color
    let textSecondary: Color
    let textTertiary: Color
    let accent: Color
    let accentSecondary: Color
    let accentForeground: Color
    let accentSoft: Color
    let openSlot: Color
    let openSlotSoft: Color
    let warning: Color
    let warningSoft: Color
    let heroColors: [Color]
    let proColors: [Color]
    let heroPrimaryText: Color
    let heroSecondaryText: Color
    let heroHighlight: Color
    let cardShadow: Color
}

enum ThemeStorageKeys {
    static var defaultAppGroupID: String {
        if let configured = (Bundle.main.object(forInfoDictionaryKey: "APP_GROUP_ID") as? String)?
            .trimmingCharacters(in: .whitespacesAndNewlines),
           !configured.isEmpty,
           !configured.contains("$(") {
            return configured
        }
        return "group.com.zacks.tennisalerts"
    }
    static let themeKey = "zacks.grandSlamTheme.v1"
    static let appearanceKey = "zacks.appearanceMode.v1"

    static func sharedDefaults(appGroupID: String = defaultAppGroupID) -> UserDefaults {
        UserDefaults(suiteName: appGroupID) ?? .standard
    }

    static func loadTheme(appGroupID: String = defaultAppGroupID) -> GrandSlamTheme {
        let raw = sharedDefaults(appGroupID: appGroupID).string(forKey: themeKey)
        return raw.flatMap(GrandSlamTheme.init(rawValue:)) ?? .wimbledon
    }

}

@MainActor
final class ThemeManager: ObservableObject {
    private let defaults: UserDefaults

    @Published var theme: GrandSlamTheme {
        didSet {
            defaults.set(theme.rawValue, forKey: ThemeStorageKeys.themeKey)
            WidgetCenter.shared.reloadAllTimelines()
        }
    }

    init(appGroupID: String = ThemeStorageKeys.defaultAppGroupID) {
        let defaults = ThemeStorageKeys.sharedDefaults(appGroupID: appGroupID)
        self.defaults = defaults
        self.theme = defaults.string(forKey: ThemeStorageKeys.themeKey)
            .flatMap(GrandSlamTheme.init(rawValue:)) ?? .wimbledon
        // The in-app Light/Dark override was removed (HIG: follow the system appearance).
        defaults.removeObject(forKey: ThemeStorageKeys.appearanceKey)
    }

    func palette(for colorScheme: ColorScheme) -> ThemePalette {
        theme.palette(for: colorScheme)
    }
}

extension Color {
    init(hex: UInt32, opacity: Double = 1.0) {
        let r = Double((hex >> 16) & 0xFF) / 255.0
        let g = Double((hex >> 8) & 0xFF) / 255.0
        let b = Double(hex & 0xFF) / 255.0
        self.init(.sRGB, red: r, green: g, blue: b, opacity: opacity)
    }
}
