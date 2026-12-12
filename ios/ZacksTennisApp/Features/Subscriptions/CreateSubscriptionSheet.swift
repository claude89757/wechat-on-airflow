import SwiftUI

private enum AlertRulePreset: String, CaseIterable, Identifiable {
    case weekdayEvening
    case weekendMorning
    case allWeekIndoor

    var id: String { rawValue }

    var title: String {
        switch self {
        case .weekdayEvening: return "工作日夜场"
        case .weekendMorning: return "周末上午场"
        case .allWeekIndoor: return "雨天风雨馆"
        }
    }

    var subtitle: String {
        switch self {
        case .weekdayEvening: return "18:00–22:00 · 周一至五"
        case .weekendMorning: return "08:00–12:00 · 周六日"
        case .allWeekIndoor: return "18:00–22:00 · 全周室内"
        }
    }

    var icon: String {
        switch self {
        case .weekdayEvening: return "moon.stars.fill"
        case .weekendMorning: return "sun.max.fill"
        case .allWeekIndoor: return "cloud.rain.fill"
        }
    }
}

struct CreateSubscriptionSheet: View {
    @ObservedObject var store: AppStore
    @ObservedObject var themeManager: ThemeManager
    @Environment(\.colorScheme) private var colorScheme
    @Environment(\.dismiss) private var dismiss

    @State private var selectedPreset: AlertRulePreset? = .weekdayEvening
    @State private var selectedVenueIDs: Set<String>
    @State private var venueSearchText = ""
    @State private var startHour = 18
    @State private var endHour = 22
    @State private var selectedWeekdays: Set<Int> = [1, 2, 3, 4, 5]
    @State private var termCode = "7d"
    @State private var isSubmitting = false
    @State private var localError: String?

    private let weekdayOptions: [(Int, String)] = [
        (1, "一"), (2, "二"), (3, "三"), (4, "四"), (5, "五"), (6, "六"), (7, "日"),
    ]

    init(
        store: AppStore,
        themeManager: ThemeManager,
        initialVenueIDs: Set<String> = []
    ) {
        self.store = store
        self.themeManager = themeManager
        _selectedVenueIDs = State(initialValue: initialVenueIDs)
    }

    private var availableTerms: [(code: String, title: String, subtitle: String)] {
        if store.isPro {
            return [
                ("pro_ongoing", "长期有效", "Pro 订阅期免续"),
                ("14d", "14 天", "短期盯场"),
                ("7d", "7 天", "单周盯场"),
            ]
        }
        return [
            ("14d", "14 天", "免费最长"),
            ("7d", "7 天", "单周盯场"),
        ]
    }

    private var orderedVenues: [VenueSummary] {
        let all = store.bootstrap?.venues ?? []
        let query = venueSearchText.trimmingCharacters(in: .whitespacesAndNewlines)
        let filtered = all.filter { venue in
            guard !query.isEmpty else { return true }
            let meta = VenueDirectory.metadata(for: venue)
            return venue.name.localizedCaseInsensitiveContains(query)
                || meta.district.rawValue.localizedCaseInsensitiveContains(query)
        }
        return filtered.sorted { lhs, rhs in
            let lSel = selectedVenueIDs.contains(lhs.id)
            let rSel = selectedVenueIDs.contains(rhs.id)
            if lSel != rSel { return lSel && !rSel }
            let lFav = store.favoriteVenueIDs.contains(lhs.id)
            let rFav = store.favoriteVenueIDs.contains(rhs.id)
            if lFav != rFav { return lFav && !rFav }
            return lhs.availableSlotCount > rhs.availableSlotCount
        }
    }

    private var canSubmit: Bool {
        !selectedVenueIDs.isEmpty && !selectedWeekdays.isEmpty && startHour < endHour && !isSubmitting
    }

    var body: some View {
        let palette = themeManager.palette(for: colorScheme)

        NavigationStack {
            ScrollView {
                VStack(alignment: .leading, spacing: 18) {
                    if let localError {
                        FloatingToastView(message: localError, isError: true, palette: palette) {
                            withAnimation { self.localError = nil }
                        }
                    }
                    presetSection(palette: palette)
                    venueSelectionSection(palette: palette)
                    timeWindowSection(palette: palette)
                    durationSection(palette: palette)
                }
                .padding(.horizontal, 16)
                .padding(.top, 12)
                .padding(.bottom, 28)
            }
            .background(palette.canvas.ignoresSafeArea())
            .scrollDismissesKeyboard(.interactively)
            .navigationTitle("3 秒新建盯场")
            .navigationBarTitleDisplayMode(.inline)
            .onAppear {
                if store.isPro {
                    termCode = "pro_ongoing"
                } else {
                    termCode = "14d"
                }
            }
            .toolbar {
                ToolbarItem(placement: .topBarLeading) {
                    Button("取消") { dismiss() }
                        .foregroundStyle(palette.textSecondary)
                }
            }
            .safeAreaInset(edge: .bottom) {
                stickySubmitBar(palette: palette)
            }
        }
    }

    private func presetSection(palette: ThemePalette) -> some View {
        VStack(alignment: .leading, spacing: 10) {
            Text("① 选择常用场景（一键填好时段）")
                .font(.caption.weight(.bold))
                .foregroundStyle(palette.textSecondary)

            HStack(spacing: 8) {
                ForEach(AlertRulePreset.allCases) { preset in
                    let isSelected = selectedPreset == preset
                    Button {
                        Haptics.light()
                        applyPreset(preset)
                    } label: {
                        VStack(alignment: .leading, spacing: 6) {
                            Image(systemName: preset.icon)
                                .font(.subheadline.weight(.bold))
                                .foregroundStyle(isSelected ? palette.accent : palette.textSecondary)
                            Text(preset.title)
                                .font(.caption.weight(.bold))
                                .foregroundStyle(palette.textPrimary)
                            Text(preset.subtitle)
                                .font(.system(size: 10))
                                .foregroundStyle(palette.textTertiary)
                                .lineLimit(2)
                        }
                        .frame(maxWidth: .infinity, alignment: .leading)
                        .padding(11)
                        .background(
                            isSelected ? palette.accentSoft : palette.surface,
                            in: RoundedRectangle(cornerRadius: 16, style: .continuous)
                        )
                        .overlay(
                            RoundedRectangle(cornerRadius: 16, style: .continuous)
                                .stroke(isSelected ? palette.accent : palette.border, lineWidth: isSelected ? 1.6 : 1)
                        )
                    }
                    .buttonStyle(.plain)
                }
            }
        }
    }

    private func venueSelectionSection(palette: ThemePalette) -> some View {
        VStack(alignment: .leading, spacing: 10) {
            HStack {
                Text("② 选择盯梢场馆")
                    .font(.caption.weight(.bold))
                    .foregroundStyle(palette.textSecondary)
                Spacer()
                Text("已选 \(selectedVenueIDs.count) 家")
                    .font(.caption.weight(.bold).monospacedDigit())
                    .foregroundStyle(selectedVenueIDs.isEmpty ? palette.textTertiary : palette.accent)
            }

            HStack(spacing: 8) {
                Image(systemName: "magnifyingglass")
                    .font(.caption)
                    .foregroundStyle(palette.textTertiary)
                TextField("快速筛选场馆名或行政区（如：南山、大沙河）", text: $venueSearchText)
                    .font(.caption)
                    .foregroundStyle(palette.textPrimary)
                if !venueSearchText.isEmpty {
                    Button {
                        venueSearchText = ""
                    } label: {
                        Image(systemName: "xmark.circle.fill")
                            .font(.caption)
                            .foregroundStyle(palette.textTertiary)
                    }
                    .buttonStyle(.plain)
                }
            }
            .padding(.horizontal, 12)
            .padding(.vertical, 9)
            .background(palette.surface, in: RoundedRectangle(cornerRadius: 13, style: .continuous))
            .overlay(RoundedRectangle(cornerRadius: 13, style: .continuous).stroke(palette.border, lineWidth: 1))

            LazyVGrid(
                columns: [GridItem(.adaptive(minimum: 140), spacing: 8)],
                alignment: .leading,
                spacing: 8
            ) {
                ForEach(orderedVenues) { venue in
                    let isSelected = selectedVenueIDs.contains(venue.id)
                    let meta = VenueDirectory.metadata(for: venue)
                    Button {
                        Haptics.light()
                        toggleVenue(venue.id)
                    } label: {
                        HStack(spacing: 6) {
                            Image(systemName: isSelected ? "checkmark.circle.fill" : "circle")
                                .font(.caption)
                                .foregroundStyle(isSelected ? palette.accentForeground : palette.textTertiary)
                            VStack(alignment: .leading, spacing: 1) {
                                Text(venue.name)
                                    .font(.caption.weight(.semibold))
                                    .lineLimit(1)
                                Text("\(meta.district.rawValue) · \(meta.surfaceBadge)")
                                    .font(.system(size: 9.5))
                                    .opacity(isSelected ? 0.85 : 0.65)
                                    .lineLimit(1)
                            }
                            Spacer(minLength: 0)
                        }
                        .padding(.horizontal, 10)
                        .padding(.vertical, 9)
                        .background(
                            isSelected ? palette.accent : palette.surface,
                            in: RoundedRectangle(cornerRadius: 13, style: .continuous)
                        )
                        .foregroundStyle(isSelected ? palette.accentForeground : palette.textPrimary)
                        .overlay(
                            RoundedRectangle(cornerRadius: 13, style: .continuous)
                                .stroke(isSelected ? Color.clear : palette.border, lineWidth: 1)
                        )
                    }
                    .buttonStyle(.plain)
                }
            }
        }
    }

    private func timeWindowSection(palette: ThemePalette) -> some View {
        VStack(alignment: .leading, spacing: 14) {
            HStack {
                Text("③ 目标时段与生效日")
                    .font(.caption.weight(.bold))
                    .foregroundStyle(palette.textSecondary)
                Spacer()
                Text(String(format: "%02d:00 – %02d:00", startHour, endHour))
                    .font(.headline.weight(.heavy).monospacedDigit())
                    .foregroundStyle(palette.accent)
                    .lineLimit(1)
                    .fixedSize(horizontal: true, vertical: false)
            }

            // Visual range bar 07:00 - 23:00
            VStack(spacing: 5) {
                GeometryReader { geo in
                    let startFrac = Double(max(0, startHour - 7)) / 16.0
                    let endFrac = Double(min(16, max(startHour - 7 + 1, endHour - 7))) / 16.0
                    ZStack(alignment: .leading) {
                        Capsule()
                            .fill(palette.surfaceSecondary)
                            .frame(height: 10)
                        Capsule()
                            .fill(palette.accent)
                            .frame(width: max(12, geo.size.width * (endFrac - startFrac)), height: 10)
                            .offset(x: geo.size.width * startFrac)
                    }
                }
                .frame(height: 10)

                HStack {
                    Text("07:00")
                    Spacer()
                    Text("12:00")
                    Spacer()
                    Text("18:00")
                    Spacer()
                    Text("23:00")
                }
                .font(.system(size: 10).monospacedDigit())
                .foregroundStyle(palette.textTertiary)
            }

            HStack(spacing: 10) {
                hourStepper(title: "开始", hour: $startHour, range: 7 ... 22, palette: palette) {
                    if endHour <= startHour {
                        endHour = min(23, startHour + 1)
                    }
                    selectedPreset = nil
                }
                hourStepper(title: "结束", hour: $endHour, range: 8 ... 23, palette: palette) {
                    if startHour >= endHour {
                        startHour = max(7, endHour - 1)
                    }
                    selectedPreset = nil
                }
            }

            // Quick weekday presets + 7 circular buttons
            HStack(spacing: 8) {
                weekdayShortcut("每天", days: [1, 2, 3, 4, 5, 6, 7], palette: palette)
                weekdayShortcut("工作日", days: [1, 2, 3, 4, 5], palette: palette)
                weekdayShortcut("周末", days: [6, 7], palette: palette)
            }

            HStack(spacing: 6) {
                ForEach(weekdayOptions, id: \.0) { day, label in
                    let on = selectedWeekdays.contains(day)
                    Button {
                        Haptics.light()
                        selectedPreset = nil
                        if on {
                            selectedWeekdays.remove(day)
                        } else {
                            selectedWeekdays.insert(day)
                        }
                    } label: {
                        Text(label)
                            .font(.caption.weight(.bold))
                            .frame(maxWidth: .infinity)
                            .padding(.vertical, 10)
                            .background(
                                on ? palette.accent : palette.surfaceSecondary,
                                in: RoundedRectangle(cornerRadius: 11, style: .continuous)
                            )
                            .foregroundStyle(on ? palette.accentForeground : palette.textSecondary)
                    }
                    .buttonStyle(.plain)
                }
            }
        }
        .padding(14)
        .slamCard(palette: palette)
    }

    private func hourStepper(
        title: String,
        hour: Binding<Int>,
        range: ClosedRange<Int>,
        palette: ThemePalette,
        onChange: @escaping () -> Void
    ) -> some View {
        HStack {
            Text(title)
                .font(.caption.weight(.semibold))
                .foregroundStyle(palette.textSecondary)
            Spacer()
            Button {
                if hour.wrappedValue > range.lowerBound {
                    Haptics.light()
                    hour.wrappedValue -= 1
                    onChange()
                }
            } label: {
                Image(systemName: "minus")
                    .font(.caption.weight(.bold))
                    .frame(width: 28, height: 28)
                    .background(palette.surface, in: Circle())
                    .foregroundStyle(palette.textPrimary)
            }
            .buttonStyle(.plain)

            Text(String(format: "%02d:00", hour.wrappedValue))
                .font(.subheadline.weight(.bold).monospacedDigit())
                .foregroundStyle(palette.textPrimary)
                .lineLimit(1)
                .fixedSize(horizontal: true, vertical: false)
                .frame(minWidth: 46)

            Button {
                if hour.wrappedValue < range.upperBound {
                    Haptics.light()
                    hour.wrappedValue += 1
                    onChange()
                }
            } label: {
                Image(systemName: "plus")
                    .font(.caption.weight(.bold))
                    .frame(width: 28, height: 28)
                    .background(palette.surface, in: Circle())
                    .foregroundStyle(palette.textPrimary)
            }
            .buttonStyle(.plain)
        }
        .padding(.horizontal, 10)
        .padding(.vertical, 8)
        .background(palette.surfaceSecondary, in: RoundedRectangle(cornerRadius: 13, style: .continuous))
    }

    private func weekdayShortcut(_ title: String, days: Set<Int>, palette: ThemePalette) -> some View {
        let active = selectedWeekdays == days
        return Button {
            Haptics.light()
            selectedPreset = nil
            selectedWeekdays = days
        } label: {
            Text(title)
                .font(.caption.weight(.semibold))
                .padding(.horizontal, 12)
                .padding(.vertical, 6)
                .background(active ? palette.accentSoft : palette.surfaceSecondary, in: Capsule())
                .foregroundStyle(active ? palette.accent : palette.textSecondary)
        }
        .buttonStyle(.plain)
    }

    private func durationSection(palette: ThemePalette) -> some View {
        VStack(alignment: .leading, spacing: 10) {
            HStack {
                Text("④ 规则有效期")
                    .font(.caption.weight(.bold))
                    .foregroundStyle(palette.textSecondary)
                Spacer()
                if !store.isPro {
                    Button("Pro 解锁长期有效") {
                        Haptics.light()
                        store.requestPaywallAfterCreateSheetDismiss()
                        dismiss()
                    }
                    .font(.caption2.weight(.bold))
                    .foregroundStyle(palette.accent)
                    .buttonStyle(.plain)
                }
            }

            HStack(spacing: 8) {
                ForEach(availableTerms, id: \.code) { item in
                    let isSelected = termCode == item.code
                    Button {
                        Haptics.light()
                        termCode = item.code
                    } label: {
                        VStack(spacing: 3) {
                            Text(item.title)
                                .font(.subheadline.weight(.bold))
                            Text(item.subtitle)
                                .font(.caption2)
                                .opacity(0.75)
                        }
                        .frame(maxWidth: .infinity)
                        .padding(.vertical, 11)
                        .background(
                            isSelected ? palette.accentSoft : palette.surface,
                            in: RoundedRectangle(cornerRadius: 15, style: .continuous)
                        )
                        .foregroundStyle(isSelected ? palette.accent : palette.textPrimary)
                        .overlay(
                            RoundedRectangle(cornerRadius: 15, style: .continuous)
                                .stroke(isSelected ? palette.accent : palette.border, lineWidth: isSelected ? 1.6 : 1)
                        )
                    }
                    .buttonStyle(.plain)
                }
            }
        }
    }

    private func stickySubmitBar(palette: ThemePalette) -> some View {
        VStack(spacing: 0) {
            Button {
                Haptics.medium()
                Task { await submit() }
            } label: {
                HStack(spacing: 8) {
                    if isSubmitting {
                        ProgressView().tint(palette.accentForeground)
                    } else {
                        Image(systemName: "bell.badge.fill")
                            .font(.subheadline.weight(.bold))
                        Text(selectedVenueIDs.isEmpty ? "请先选择至少 1 家场馆" : "开启盯场推送（已选 \(selectedVenueIDs.count) 家）")
                            .font(.subheadline.weight(.bold))
                    }
                }
                .frame(maxWidth: .infinity)
                .padding(.vertical, 15)
                .background(
                    canSubmit ? palette.accent : palette.surfaceSecondary,
                    in: RoundedRectangle(cornerRadius: 16, style: .continuous)
                )
                .foregroundStyle(canSubmit ? palette.accentForeground : palette.textTertiary)
            }
            .buttonStyle(.plain)
            .disabled(!canSubmit)
        }
        .padding(.horizontal, 16)
        .padding(.top, 12)
        .padding(.bottom, 10)
        .background(.ultraThinMaterial)
        .overlay(alignment: .top) {
            Divider().overlay(palette.border)
        }
    }

    private func applyPreset(_ preset: AlertRulePreset) {
        selectedPreset = preset
        switch preset {
        case .weekdayEvening:
            startHour = 18
            endHour = 22
            selectedWeekdays = [1, 2, 3, 4, 5]
        case .weekendMorning:
            startHour = 8
            endHour = 12
            selectedWeekdays = [6, 7]
        case .allWeekIndoor:
            startHour = 18
            endHour = 22
            selectedWeekdays = [1, 2, 3, 4, 5, 6, 7]
            if let venues = store.bootstrap?.venues {
                let indoorIDs = venues
                    .filter { VenueDirectory.metadata(for: $0).hasIndoorCourts }
                    .prefix(4)
                    .map(\.id)
                if !indoorIDs.isEmpty {
                    selectedVenueIDs = Set(indoorIDs)
                }
            }
        }
    }

    private func toggleVenue(_ id: String) {
        if selectedVenueIDs.contains(id) {
            selectedVenueIDs.remove(id)
        } else {
            selectedVenueIDs.insert(id)
        }
    }

    private func submit() async {
        isSubmitting = true
        localError = nil
        defer { isSubmitting = false }
        let payload = CreateSubscriptionPayload(
            venueIds: selectedVenueIDs.sorted(),
            startTime: String(format: "%02d:00", startHour),
            endTime: String(format: "%02d:00", endHour),
            weekdays: selectedWeekdays.sorted(),
            termCode: termCode
        )
        if await store.createSubscription(payload) {
            Haptics.success()
            dismiss()
        } else {
            localError = store.errorMessage ?? "创建盯场规则失败，请稍后重试。"
            store.errorMessage = nil
        }
    }
}
