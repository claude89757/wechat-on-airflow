import AudioToolbox
import AVFoundation
import Foundation

struct NotificationSoundOption: Identifiable, Equatable, Sendable {
    let id: String
    let displayName: String
    let badge: String?
    let subtitle: String
    let durationLabel: String
    let sfSymbol: String
    let resourceFilename: String?
}

enum NotificationSoundCatalog {
    static let defaultSoundID = "pure_rally"

    static let allOptions: [NotificationSoundOption] = [
        NotificationSoundOption(
            id: "pure_rally",
            displayName: "纯粹网球对拉",
            badge: "默认推荐",
            subtitle: "极简纯球声 · 左→中→右立体声三连击",
            durationLabel: "1.1s",
            sfSymbol: "tennisball.fill",
            resourceFilename: "pure_rally"
        ),
        NotificationSoundOption(
            id: "wimbledon_strike",
            displayName: "温网甜区清击",
            badge: "清爽高级",
            subtitle: "甜区清脆击球 + 皇家水晶五度泛音",
            durationLabel: "1.4s",
            sfSymbol: "sparkles",
            resourceFilename: "wimbledon_strike"
        ),
        NotificationSoundOption(
            id: "court_bounce",
            displayName: "硬地双弹轻铃",
            badge: "球友秒懂",
            subtitle: "发球前两下硬地弹球 + 柔和颤音琴",
            durationLabel: "1.5s",
            sfSymbol: "waveform.path.ecg",
            resourceFilename: "court_bounce"
        ),
        NotificationSoundOption(
            id: "ace_chime",
            displayName: "Ace 得分连音",
            badge: "抢场必听",
            subtitle: "干脆发球 + 明快上行马林巴和弦",
            durationLabel: "1.5s",
            sfSymbol: "bolt.fill",
            resourceFilename: "ace_chime"
        ),
        NotificationSoundOption(
            id: "clay_marimba",
            displayName: "法网红土暖木",
            badge: "办公耐听",
            subtitle: "温润红土触球 + 玫瑰木舒缓双音",
            durationLabel: "1.4s",
            sfSymbol: "leaf.fill",
            resourceFilename: "clay_marimba"
        ),
        NotificationSoundOption(
            id: "usopen_pulse",
            displayName: "美网夜场琉璃",
            badge: "苹果原生风",
            subtitle: "轻巧触球瞬态 + 现代 FM 琉璃拨弦",
            durationLabel: "1.4s",
            sfSymbol: "moon.stars.fill",
            resourceFilename: "usopen_pulse"
        ),
        NotificationSoundOption(
            id: "default",
            displayName: "系统默认提示音",
            badge: nil,
            subtitle: "跟随 iPhone 系统通知音效",
            durationLabel: "系统",
            sfSymbol: "bell.fill",
            resourceFilename: nil
        ),
    ]

    static let validIDs: Set<String> = Set(allOptions.map(\.id))

    /// Normalize legacy `"tennis_pop"` or unknown keys onto the canonical `"pure_rally"` default.
    static func normalize(_ raw: String?) -> String {
        let trimmed = (raw ?? "").trimmingCharacters(in: .whitespacesAndNewlines)
        if trimmed == "tennis_pop" || trimmed.isEmpty {
            return defaultSoundID
        }
        if validIDs.contains(trimmed) {
            return trimmed
        }
        return defaultSoundID
    }

    static func option(for raw: String?) -> NotificationSoundOption {
        let normalized = normalize(raw)
        return allOptions.first { $0.id == normalized } ?? allOptions[0]
    }

    static func displayName(for raw: String?) -> String {
        option(for: raw).displayName
    }
}

@MainActor
final class SoundPreviewPlayer: NSObject, ObservableObject, AVAudioPlayerDelegate {
    @Published private(set) var playingSoundID: String?

    private var audioPlayer: AVAudioPlayer?
    private var clearTask: Task<Void, Never>?

    func play(option: NotificationSoundOption) {
        stop()

        guard let filename = option.resourceFilename else {
            playingSoundID = option.id
            AudioServicesPlaySystemSound(1007)
            clearTask = Task { @MainActor [weak self] in
                try? await Task.sleep(for: .milliseconds(700))
                if self?.playingSoundID == option.id {
                    self?.playingSoundID = nil
                }
            }
            return
        }

        guard let url = Bundle.main.url(forResource: filename, withExtension: "caf") else {
            AudioServicesPlaySystemSound(1007)
            return
        }

        do {
            let session = AVAudioSession.sharedInstance()
            try session.setCategory(.playback, mode: .default, options: [.mixWithOthers])
            try session.setActive(true)
            let player = try AVAudioPlayer(contentsOf: url)
            player.delegate = self
            player.prepareToPlay()
            player.play()
            audioPlayer = player
            playingSoundID = option.id
        } catch {
            playingSoundID = nil
            AudioServicesPlaySystemSound(1007)
        }
    }

    func stop() {
        clearTask?.cancel()
        clearTask = nil
        audioPlayer?.stop()
        audioPlayer = nil
        playingSoundID = nil
    }

    nonisolated func audioPlayerDidFinishPlaying(_ player: AVAudioPlayer, successfully flag: Bool) {
        let finishedID = ObjectIdentifier(player)
        Task { @MainActor [weak self] in
            guard let self else { return }
            if let active = self.audioPlayer, ObjectIdentifier(active) == finishedID {
                self.playingSoundID = nil
                self.audioPlayer = nil
            }
        }
    }
}
