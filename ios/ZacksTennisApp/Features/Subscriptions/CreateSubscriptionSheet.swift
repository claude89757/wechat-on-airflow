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
        case .weekdayEvening: return "18:00–22:00 · 周一至周五"
        case .weekendMorning: return "08:00–12:00 · 周六、周日"
        case .allWeekIndoor: return "18:00–22:00 · 每天室内场"
        }
    }

    var icon: String {
        switch self {
        case .weekdayEvening: return "moon.stars"
        case .weekendMorning: return "sun.max"
        case .allWeekIndoor: return "cloud.rain"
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
    @State private var startHour = 18
    @State private var endHour = 22
    @State private var selectedWeekdays: Set<Int> = [1, 2, 3, 4, 5]
    @State private var termCode = "14d"
    @State private var isSubmitting = false
    @State private var localError: String?

    private let weekdayOptions: [(day: Int, short: String, full: String)] = [
        (1, "周一", "星期一"),
        (2, "周二", "星期二"),
        (3, "周三", "星期三"),
        (4, "周四", "星期四"),
        (5, "周五", "星期五"),
        (6, "周六", "星期六"),
        (7, "周日", "星期日"),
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
                ("pro_ongoing", "长期有效", "Pro 订阅期内免续期"),
                ("14d", "14 天", "短期盯场"),
                ("7d", "7 天", "单周盯场"),
            ]
        }
        return [
            ("14d", "14 天", "免费版最长"),
            ("7d", "7 天", "单周盯场"),
        ]
    }

    private var allVenues: [VenueSummary] {
        store.bootstrap?.venues ?? []
    }

    private var selectedVenueNamesSummary: String {
        let names = allVenues
            .filter { selectedVenueIDs.contains($0.id) }
            .map(\.name)
        if names.isEmpty { return "未选择" }
        if names.count <= 3 { return names.joined(separator: "、") }
        return "\(names.prefix(2).joined(separator: "、")) 等 \(names.count) 家"
    }

    private var canSubmit: Bool {
        !selectedVenueIDs.isEmpty && !selectedWeekdays.isEmpty && startHour < endHour && !isSubmitting
    }

    var body: some View {
        let palette = themeManager.palette(for: colorScheme)

        NavigationStack {
            Form {
                if let localError {
                    Section {
                        HStack(alignment: .top, spacing: 8) {
                            Image(systemName: "exclamationmark.triangle.fill")
                                .foregroundStyle(palette.warning)
                                .accessibilityHidden(true)
                            Text(localError)
                                .font(.subheadline)
                                .foregroundStyle(palette.textPrimary)
                                .fixedSize(horizontal: false, vertical: true)
                            Spacer(minLength: 8)
                            Button {
                                self.localError = nil
                            } label: {
                                Image(systemName: "xmark")
                                    .font(.footnote.weight(.semibold))
                                    .foregroundStyle(palette.textSecondary)
                                    .frame(minWidth: 44, minHeight: 44)
                            }
                            .buttonStyle(.plain)
                            .accessibilityLabel("关闭错误提示")
                        }
                    }
                }

                presetSection(palette: palette)
                venueSection(palette: palette)
                timeWindowSection(palette: palette)
                weekdaysSection(palette: palette)
                durationSection(palette: palette)
            }
            .navigationTitle("新建盯场")
            .navigationBarTitleDisplayMode(.inline)
            .onAppear {
                termCode = store.isPro ? "pro_ongoing" : "14d"
            }
            .toolbar {
                ToolbarItem(placement: .topBarLeading) {
                    Button("取消") { dismiss() }
                }
                ToolbarItem(placement: .topBarTrailing) {
                    if isSubmitting {
                        ProgressView()
                    } else {
                        Button("保存") {
                            Haptics.medium()
                            Task { await submit() }
                        }
                        .fontWeight(.semibold)
                        .disabled(!canSubmit)
                    }
                }
            }
        }
        .tint(palette.accent)
        .presentationDetents([.large])
        .presentationDragIndicator(.visible)
    }

    // MARK: - Sections

    private func presetSection(palette: ThemePalette) -> some View {
        Section("快捷模板") {
            ForEach(AlertRulePreset.allCases) { preset in
                let isSelected = selectedPreset == preset
                Button {
                    Haptics.light()
                    applyPreset(preset)
                } label: {
                    HStack(spacing: 12) {
                        Image(systemName: preset.icon)
                            .font(.body)
                            .foregroundStyle(isSelected ? palette.accent : palette.textSecondary)
                            .frame(minWidth: 24)
                            .accessibilityHidden(true)
                        VStack(alignment: .leading, spacing: 2) {
                            Text(preset.title)
                                .font(.body)
                                .foregroundStyle(palette.textPrimary)
                            Text(preset.subtitle)
                                .font(.footnote)
                                .foregroundStyle(palette.textSecondary)
                                .fixedSize(horizontal: false, vertical: true)
                        }
                        Spacer(minLength: 8)
                        if isSelected {
                            Image(systemName: "checkmark")
                                .font(.body.weight(.semibold))
                                .foregroundStyle(palette.accent)
                                .accessibilityHidden(true)
                        }
                    }
                    .contentShape(Rectangle())
                }
                .buttonStyle(.plain)
                .accessibilityAddTraits(isSelected ? [.isButton, .isSelected] : .isButton)
            }
        }
    }

    private func venueSection(palette: ThemePalette) -> some View {
        Section {
            if allVenues.count > 8 {
                NavigationLink {
                    VenueMultiPickerView(
                        venues: allVenues,
                        favoriteVenueIDs: store.favoriteVenueIDs,
                        selectedVenueIDs: $selectedVenueIDs,
                        palette: palette
                    )
                } label: {
                    VStack(alignment: .leading, spacing: 4) {
                        HStack {
                            Text("选择场馆")
                                .foregroundStyle(palette.textPrimary)
                            Spacer(minLength: 8)
                            Text(selectedVenueIDs.isEmpty ? "必选" : "已选 \(selectedVenueIDs.count) 家")
                                .font(.subheadline.monospacedDigit())
                                .foregroundStyle(selectedVenueIDs.isEmpty ? palette.warning : palette.accent)
                        }
                        if !selectedVenueIDs.isEmpty {
                            Text(selectedVenueNamesSummary)
                                .font(.footnote)
                                .foregroundStyle(palette.textSecondary)
                                .fixedSize(horizontal: false, vertical: true)
                        }
                    }
                    .padding(.vertical, 2)
                }

                if selectedVenueIDs.isEmpty, !store.favoriteVenueIDs.isEmpty {
                    Button {
                        Haptics.light()
                        selectedVenueIDs = store.favoriteVenueIDs
                    } label: {
                        Label("一键选中全部常去场馆（\(store.favoriteVenueIDs.count) 家）", systemImage: "star")
                    }
                }
            } else {
                ForEach(allVenues) { venue in
                    venueToggleRow(venue: venue, palette: palette)
                }
            }
        } header: {
            Text("场馆")
        } footer: {
            Text("请至少选择 1 家场馆，出现匹配空位时立即发送空场提醒。")
        }
    }

    private func venueToggleRow(venue: VenueSummary, palette: ThemePalette) -> some View {
        let isSelected = selectedVenueIDs.contains(venue.id)
        let meta = VenueDirectory.metadata(for: venue)
        return Button {
            Haptics.light()
            toggleVenue(venue.id)
        } label: {
            HStack(spacing: 10) {
                VStack(alignment: .leading, spacing: 2) {
                    Text(venue.name)
                        .font(.body)
                        .foregroundStyle(palette.textPrimary)
                        .fixedSize(horizontal: false, vertical: true)
                    Text("\(meta.district.rawValue) · \(meta.surfaceBadge)")
                        .font(.footnote)
                        .foregroundStyle(palette.textSecondary)
                }
                Spacer(minLength: 8)
                if isSelected {
                    Image(systemName: "checkmark")
                        .font(.body.weight(.semibold))
                        .foregroundStyle(palette.accent)
                        .accessibilityHidden(true)
                }
            }
            .frame(minHeight: 44)
            .contentShape(Rectangle())
        }
        .buttonStyle(.plain)
        .accessibilityAddTraits(isSelected ? [.isButton, .isSelected] : .isButton)
    }

    private func timeWindowSection(palette: ThemePalette) -> some View {
        Section("时间段") {
            AvailabilityTimelineBar(
                blocks: [CourtTimeBlock(startMinutes: startHour * 60, endMinutes: endHour * 60)],
                palette: palette,
                height: 8,
                showsAxis: true,
                accessibilitySummary: String(format: "监控时段 %02d:00 至 %02d:00", startHour, endHour)
            )
            .padding(.vertical, 4)

            Picker("开始时间", selection: Binding(
                get: { startHour },
                set: { newValue in
                    startHour = newValue
                    if endHour <= newValue {
                        endHour = min(23, newValue + 1)
                    }
                    selectedPreset = nil
                }
            )) {
                ForEach(7 ... 22, id: \.self) { hour in
                    Text(String(format: "%02d:00", hour))
                        .monospacedDigit()
                        .tag(hour)
                }
            }

            Picker("结束时间", selection: Binding(
                get: { endHour },
                set: { newValue in
                    endHour = newValue
                    if startHour >= newValue {
                        startHour = max(7, newValue - 1)
                    }
                    selectedPreset = nil
                }
            )) {
                ForEach(8 ... 23, id: \.self) { hour in
                    Text(String(format: "%02d:00", hour))
                        .monospacedDigit()
                        .tag(hour)
                }
            }
        }
    }

    private func weekdaysSection(palette: ThemePalette) -> some View {
        Section {
            HStack(spacing: 8) {
                weekdayShortcut("每天", days: [1, 2, 3, 4, 5, 6, 7], palette: palette)
                weekdayShortcut("工作日", days: [1, 2, 3, 4, 5], palette: palette)
                weekdayShortcut("周末", days: [6, 7], palette: palette)
            }
            .padding(.vertical, 2)

            LazyVGrid(
                columns: [GridItem(.adaptive(minimum: 56), spacing: 8)],
                alignment: .leading,
                spacing: 8
            ) {
                ForEach(weekdayOptions, id: \.day) { item in
                    let isOn = selectedWeekdays.contains(item.day)
                    Button {
                        Haptics.light()
                        selectedPreset = nil
                        if isOn {
                            selectedWeekdays.remove(item.day)
                        } else {
                            selectedWeekdays.insert(item.day)
                        }
                    } label: {
                        Text(item.short)
                            .font(.subheadline.weight(.semibold))
                            .frame(maxWidth: .infinity, minHeight: 44)
                            .background(
                                isOn ? palette.accent : Color(uiColor: .tertiarySystemFill),
                                in: RoundedRectangle(cornerRadius: 10, style: .continuous)
                            )
                            .foregroundStyle(isOn ? palette.accentForeground : palette.textPrimary)
                    }
                    .buttonStyle(.plain)
                    .accessibilityLabel(item.full)
                    .accessibilityAddTraits(isOn ? [.isButton, .isSelected] : .isButton)
                }
            }
            .padding(.vertical, 4)
        } header: {
            Text("生效日期")
        } footer: {
            Text("当所选场馆在指定星期与时间段内出现可订空位时，将发送空场提醒。")
        }
    }

    private func weekdayShortcut(_ title: String, days: Set<Int>, palette: ThemePalette) -> some View {
        let active = selectedWeekdays == days
        return Button {
            Haptics.light()
            selectedPreset = nil
            selectedWeekdays = days
        } label: {
            Text(title)
                .font(.subheadline.weight(.semibold))
                .padding(.horizontal, 12)
                .frame(minHeight: 36)
                .background(
                    active ? palette.accentSoft : Color(uiColor: .tertiarySystemFill),
                    in: Capsule()
                )
                .foregroundStyle(active ? palette.accent : palette.textSecondary)
        }
        .buttonStyle(.plain)
        .accessibilityAddTraits(active ? [.isButton, .isSelected] : .isButton)
    }

    private func durationSection(palette: ThemePalette) -> some View {
        Section {
            ForEach(availableTerms, id: \.code) { item in
                let isSelected = termCode == item.code
                Button {
                    Haptics.light()
                    termCode = item.code
                } label: {
                    HStack(spacing: 10) {
                        VStack(alignment: .leading, spacing: 2) {
                            Text(item.title)
                                .font(.body)
                                .foregroundStyle(palette.textPrimary)
                            Text(item.subtitle)
                                .font(.footnote)
                                .foregroundStyle(palette.textSecondary)
                        }
                        Spacer(minLength: 8)
                        if isSelected {
                            Image(systemName: "checkmark")
                                .font(.body.weight(.semibold))
                                .foregroundStyle(palette.accent)
                                .accessibilityHidden(true)
                        }
                    }
                    .frame(minHeight: 44)
                    .contentShape(Rectangle())
                }
                .buttonStyle(.plain)
                .accessibilityAddTraits(isSelected ? [.isButton, .isSelected] : .isButton)
            }

            if !store.isPro {
                Button {
                    Haptics.light()
                    store.requestPaywallAfterCreateSheetDismiss()
                    dismiss()
                } label: {
                    Label("升级 Pro 解锁长期有效规则", systemImage: "sparkles")
                }
            }
        } header: {
            Text("规则有效期")
        }
    }

    // MARK: - Actions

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

/// Searchable multi-select venue list pushed from `CreateSubscriptionSheet`.
private struct VenueMultiPickerView: View {
    let venues: [VenueSummary]
    let favoriteVenueIDs: Set<String>
    @Binding var selectedVenueIDs: Set<String>
    let palette: ThemePalette

    @State private var searchText = ""

    private var filteredVenues: [VenueSummary] {
        let query = searchText.trimmingCharacters(in: .whitespacesAndNewlines)
        let matching = venues.filter { venue in
            guard !query.isEmpty else { return true }
            let meta = VenueDirectory.metadata(for: venue)
            return venue.name.localizedCaseInsensitiveContains(query)
                || meta.district.rawValue.localizedCaseInsensitiveContains(query)
        }
        return matching.sorted { lhs, rhs in
            let lFav = favoriteVenueIDs.contains(lhs.id)
            let rFav = favoriteVenueIDs.contains(rhs.id)
            if lFav != rFav { return lFav && !rFav }
            return lhs.availableSlotCount > rhs.availableSlotCount
        }
    }

    var body: some View {
        List {
            if !selectedVenueIDs.isEmpty {
                Section {
                    Button("清空已选（\(selectedVenueIDs.count) 家）", role: .destructive) {
                        Haptics.light()
                        selectedVenueIDs.removeAll()
                    }
                }
            }

            Section {
                ForEach(filteredVenues) { venue in
                    let isSelected = selectedVenueIDs.contains(venue.id)
                    let isFavorite = favoriteVenueIDs.contains(venue.id)
                    let meta = VenueDirectory.metadata(for: venue)

                    Button {
                        Haptics.light()
                        if isSelected {
                            selectedVenueIDs.remove(venue.id)
                        } else {
                            selectedVenueIDs.insert(venue.id)
                        }
                    } label: {
                        HStack(spacing: 10) {
                            VStack(alignment: .leading, spacing: 2) {
                                HStack(spacing: 6) {
                                    Text(venue.name)
                                        .font(.body)
                                        .foregroundStyle(palette.textPrimary)
                                        .fixedSize(horizontal: false, vertical: true)
                                    if isFavorite {
                                        Image(systemName: "star.fill")
                                            .font(.caption)
                                            .foregroundStyle(palette.accent)
                                            .accessibilityLabel("常去场馆")
                                    }
                                }
                                Text("\(meta.district.rawValue) · \(meta.surfaceBadge)")
                                    .font(.footnote)
                                    .foregroundStyle(palette.textSecondary)
                            }
                            Spacer(minLength: 8)
                            if isSelected {
                                Image(systemName: "checkmark")
                                    .font(.body.weight(.semibold))
                                    .foregroundStyle(palette.accent)
                                    .accessibilityHidden(true)
                            }
                        }
                        .frame(minHeight: 44)
                        .contentShape(Rectangle())
                    }
                    .buttonStyle(.plain)
                    .accessibilityAddTraits(isSelected ? [.isButton, .isSelected] : .isButton)
                }
            } header: {
                Text("全部场馆（已选 \(selectedVenueIDs.count) 家）")
                    .monospacedDigit()
            }
        }
        .listStyle(.insetGrouped)
        .searchable(text: $searchText, prompt: "搜索场馆名或行政区")
        .navigationTitle("选择场馆")
        .navigationBarTitleDisplayMode(.inline)
    }
}
