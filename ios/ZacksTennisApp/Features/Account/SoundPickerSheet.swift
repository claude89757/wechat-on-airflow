import SwiftUI

struct SoundPickerSheet: View {
    @ObservedObject var store: AppStore
    @ObservedObject var themeManager: ThemeManager
    @Environment(\.colorScheme) private var colorScheme
    @Environment(\.dismiss) private var dismiss

    @StateObject private var previewPlayer = SoundPreviewPlayer()

    private var selectedSoundID: String {
        NotificationSoundCatalog.normalize(store.preferences.soundPreference)
    }

    var body: some View {
        let palette = themeManager.palette(for: colorScheme)

        NavigationStack {
            ScrollView {
                VStack(alignment: .leading, spacing: 14) {
                    Text("点击任意音效即可现场试听并设为放场推送提示音。共收录 6 款立体声网球主题精调提示音与 iOS 系统默认音。")
                        .font(.caption)
                        .foregroundStyle(palette.textSecondary)
                        .padding(.horizontal, 2)

                    VStack(spacing: 10) {
                        ForEach(NotificationSoundCatalog.allOptions) { option in
                            soundRow(option: option, palette: palette)
                        }
                    }

                    Text("提示：实际收到锁屏/横幅空场推送时，将播放你所选的提示音（请在手机侧边未静音或已开启响铃时测试）。")
                        .font(.caption2)
                        .foregroundStyle(palette.textTertiary)
                        .padding(.horizontal, 4)
                        .padding(.top, 2)
                }
                .padding(.horizontal, 16)
                .padding(.vertical, 12)
            }
            .background(palette.canvas.ignoresSafeArea())
            .navigationTitle("放场提示音")
            .navigationBarTitleDisplayMode(.inline)
            .toolbar {
                ToolbarItem(placement: .topBarTrailing) {
                    Button("完成") {
                        previewPlayer.stop()
                        dismiss()
                    }
                    .font(.subheadline.weight(.semibold))
                    .foregroundStyle(palette.accent)
                }
            }
            .onDisappear {
                previewPlayer.stop()
            }
        }
    }

    private func soundRow(option: NotificationSoundOption, palette: ThemePalette) -> some View {
        let isSelected = selectedSoundID == option.id
        let isPlaying = previewPlayer.playingSoundID == option.id

        return Button {
            Haptics.light()
            previewPlayer.play(option: option)
            if selectedSoundID != option.id {
                var updated = store.preferences
                updated.soundPreference = option.id
                Task { await store.savePreferences(updated) }
            }
        } label: {
            HStack(spacing: 12) {
                ZStack {
                    RoundedRectangle(cornerRadius: 12, style: .continuous)
                        .fill(isSelected ? palette.accent : palette.surfaceSecondary)
                        .frame(width: 40, height: 40)

                    Image(systemName: isPlaying ? "waveform" : option.sfSymbol)
                        .font(.subheadline.weight(.bold))
                        .foregroundStyle(isSelected ? palette.accentForeground : palette.accent)
                        .symbolEffect(.variableColor.iterative, isActive: isPlaying)
                }

                VStack(alignment: .leading, spacing: 3) {
                    HStack(spacing: 6) {
                        Text(option.displayName)
                            .font(.subheadline.weight(.bold))
                            .foregroundStyle(palette.textPrimary)
                            .lineLimit(1)

                        if let badge = option.badge {
                            Text(badge)
                                .font(.caption2.weight(.semibold))
                                .padding(.horizontal, 7)
                                .padding(.vertical, 2)
                                .background(
                                    isSelected ? palette.accentSoft : palette.surfaceSecondary,
                                    in: Capsule()
                                )
                                .foregroundStyle(isSelected ? palette.accent : palette.textSecondary)
                                .lineLimit(1)
                        }
                    }

                    Text(option.subtitle)
                        .font(.caption2)
                        .foregroundStyle(palette.textSecondary)
                        .lineLimit(1)
                }

                Spacer(minLength: 6)

                VStack(alignment: .trailing, spacing: 4) {
                    if isSelected {
                        Image(systemName: "checkmark.circle.fill")
                            .font(.title3)
                            .foregroundStyle(palette.accent)
                    } else {
                        Image(systemName: isPlaying ? "speaker.wave.3.fill" : "play.circle")
                            .font(.title3)
                            .foregroundStyle(isPlaying ? palette.accent : palette.textTertiary)
                    }

                    Text(option.durationLabel)
                        .font(.caption2.monospacedDigit())
                        .foregroundStyle(palette.textTertiary)
                }
            }
            .padding(13)
            .background(palette.surface, in: RoundedRectangle(cornerRadius: 18, style: .continuous))
            .overlay(
                RoundedRectangle(cornerRadius: 18, style: .continuous)
                    .stroke(isSelected ? palette.accent : palette.border, lineWidth: isSelected ? 1.5 : 1)
            )
        }
        .buttonStyle(.plain)
    }
}
