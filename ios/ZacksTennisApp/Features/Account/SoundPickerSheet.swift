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
            List {
                Section {
                    ForEach(NotificationSoundCatalog.allOptions) { option in
                        soundRow(option: option, palette: palette)
                    }
                } header: {
                    Text("点击即可试听并设为默认提示音")
                } footer: {
                    Text("共收录 6 款立体声网球主题提示音与系统默认音。实际收到空场提醒时将播放所选提示音（请在未开启静音模式下试听）。")
                }
            }
            .listStyle(.insetGrouped)
            .navigationTitle("空场提醒音")
            .navigationBarTitleDisplayMode(.inline)
            .toolbar {
                ToolbarItem(placement: .topBarTrailing) {
                    Button("完成") {
                        previewPlayer.stop()
                        dismiss()
                    }
                    .fontWeight(.semibold)
                }
            }
            .onDisappear {
                previewPlayer.stop()
            }
        }
        .tint(palette.accent)
        .presentationDetents([.medium, .large])
        .presentationDragIndicator(.visible)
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
            HStack(alignment: .center, spacing: 12) {
                Image(systemName: isPlaying ? "waveform" : option.sfSymbol)
                    .font(.title3)
                    .foregroundStyle(isSelected || isPlaying ? palette.accent : palette.textSecondary)
                    .symbolEffect(.variableColor.iterative, isActive: isPlaying)
                    .frame(minWidth: 28)
                    .accessibilityHidden(true)

                VStack(alignment: .leading, spacing: 3) {
                    HStack(alignment: .firstTextBaseline, spacing: 6) {
                        Text(option.displayName)
                            .font(.body.weight(isSelected ? .semibold : .regular))
                            .foregroundStyle(palette.textPrimary)
                            .fixedSize(horizontal: false, vertical: true)

                        if let badge = option.badge {
                            Text(badge)
                                .font(.caption.weight(.medium))
                                .padding(.horizontal, 7)
                                .padding(.vertical, 2)
                                .background(Color(uiColor: .tertiarySystemFill), in: Capsule())
                                .foregroundStyle(palette.textSecondary)
                        }
                    }

                    Text("\(option.subtitle) · \(option.durationLabel)")
                        .font(.footnote.monospacedDigit())
                        .foregroundStyle(palette.textSecondary)
                        .fixedSize(horizontal: false, vertical: true)
                }

                Spacer(minLength: 8)

                if isSelected {
                    Image(systemName: "checkmark")
                        .font(.body.weight(.semibold))
                        .foregroundStyle(palette.accent)
                        .accessibilityHidden(true)
                } else {
                    Image(systemName: isPlaying ? "speaker.wave.3.fill" : "play.circle")
                        .font(.title3)
                        .foregroundStyle(isPlaying ? palette.accent : palette.textTertiary)
                        .accessibilityHidden(true)
                }
            }
            .frame(minHeight: 44)
            .contentShape(Rectangle())
        }
        .buttonStyle(.plain)
        .accessibilityElement(children: .combine)
        .accessibilityAddTraits(isSelected ? [.isButton, .isSelected] : .isButton)
        .accessibilityHint("轻点试听并选择此提醒音")
    }
}
