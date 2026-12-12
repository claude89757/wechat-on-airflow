import SwiftUI

struct CourtsTabView: View {
    @ObservedObject var store: AppStore
    @ObservedObject var themeManager: ThemeManager
    @Environment(\.colorScheme) private var colorScheme

    @State private var showingSyncSheet = false
    @State private var cityDemandLaunch: CityDemandLaunchContext?
    /// Venues without free courts stay collapsed so the list is not a wall of identical "no availability" rows.
    @State private var noSlotsExpanded = false

    var body: some View {
        let palette = themeManager.palette(for: colorScheme)

        NavigationStack {
            Group {
                if store.isLoading && store.bootstrap == nil {
                    ProgressView("正在加载场馆…")
                        .frame(maxWidth: .infinity, maxHeight: .infinity)
                } else if store.bootstrap == nil {
                    loadFailedState
                } else {
                    venueList(palette: palette)
                }
            }
            .background(palette.canvas)
            .navigationTitle("找场")
            .navigationBarTitleDisplayMode(.large)
            .searchable(text: $store.searchText, prompt: "搜索场馆名、行政区或订场小程序")
            .textInputAutocapitalization(.never)
            .autocorrectionDisabled()
            .toolbar { toolbarContent }
            .sheet(
                item: $store.selectedVenue,
                onDismiss: { store.handleVenueSheetDismissed() }
            ) { venue in
                VenueDetailSheet(
                    venue: venue,
                    store: store,
                    themeManager: themeManager,
                    initialDateISO: store.selectedVenueInitialDateISO ?? store.selectedDateISO
                )
            }
            .sheet(isPresented: $showingSyncSheet) {
                SyncStatusSheet(store: store, themeManager: themeManager)
            }
            .sheet(item: $cityDemandLaunch) { ctx in
                CityDemandSheet(
                    store: store,
                    themeManager: themeManager,
                    initialSegment: ctx.initialSegment,
                    openSubmitImmediately: ctx.openSubmitImmediately,
                    initialSubmitPrefill: ctx.initialSubmitPrefill
                )
            }
        }
    }

    // MARK: - Toolbar

    private var hasActiveFilters: Bool {
        store.eveningOnly
            || store.indoorOnly
            || store.filterMode == .availableOnly
            || store.selectedDistrict != nil
    }

    private var activeFilterSummary: String {
        var parts: [String] = []
        if let district = store.selectedDistrict { parts.append(district.rawValue) }
        if store.eveningOnly { parts.append("晚间 18–22") }
        if store.indoorOnly { parts.append("风雨室内") }
        if store.filterMode == .availableOnly { parts.append("仅看有空") }
        return parts.joined(separator: " · ")
    }

    private func resetFilters() {
        Haptics.light()
        withAnimation {
            store.eveningOnly = false
            store.indoorOnly = false
            store.selectedDistrict = nil
            store.filterMode = .all
            store.searchText = ""
        }
    }

    @ToolbarContentBuilder
    private var toolbarContent: some ToolbarContent {
        ToolbarItem(placement: .topBarLeading) {
            Button {
                Haptics.light()
                cityDemandLaunch = CityDemandLaunchContext(initialSegment: .switcher)
            } label: {
                HStack(spacing: 4) {
                    Text(store.activeCatalogSelection.cityName)
                    Image(systemName: "chevron.down")
                        .font(.caption.weight(.semibold))
                }
            }
            .accessibilityLabel("切换城市、运动或查看场馆开通进度")
            .accessibilityValue(store.activeCatalogSelection.pillLabel)
        }

        ToolbarItemGroup(placement: .topBarTrailing) {
            Menu {
                Toggle(isOn: $store.eveningOnly) {
                    Label("晚间 18–22", systemImage: "moon.stars")
                }
                Toggle(isOn: $store.indoorOnly) {
                    Label("仅风雨室内", systemImage: "cloud.rain")
                }
                Toggle(isOn: availableOnlyBinding) {
                    Label("仅看有空", systemImage: "checkmark.circle")
                }
                Picker("行政区", selection: $store.selectedDistrict) {
                    Text("全城").tag(ShenzhenDistrict?.none)
                    ForEach(ShenzhenDistrict.allCases) { district in
                        Text(district.rawValue).tag(Optional(district))
                    }
                }
                .pickerStyle(.menu)
                if hasActiveFilters {
                    Button {
                        resetFilters()
                    } label: {
                        Label("重置筛选", systemImage: "arrow.counterclockwise")
                    }
                }
            } label: {
                Label(
                    "筛选",
                    systemImage: hasActiveFilters
                        ? "line.3.horizontal.decrease.circle.fill"
                        : "line.3.horizontal.decrease.circle"
                )
            }
            .accessibilityLabel("筛选场馆")
            .accessibilityValue(hasActiveFilters ? activeFilterSummary : "未筛选")

            Button {
                Haptics.medium()
                store.openCreateAlert()
            } label: {
                Label("新建盯场", systemImage: "bell.badge")
            }
            .accessibilityLabel("新建盯场")
        }
    }

    private var availableOnlyBinding: Binding<Bool> {
        Binding(
            get: { store.filterMode == .availableOnly },
            set: { store.filterMode = $0 ? .availableOnly : .all }
        )
    }

    // MARK: - List

    private func venueList(palette: ThemePalette) -> some View {
        let all = store.pinnedFilteredVenues + store.unpinnedFilteredVenues
        let withSlots = all.filter { store.daySnapshot(for: $0).hasAvailableSlots }
        let withoutSlots = all.filter { !store.daySnapshot(for: $0).hasAvailableSlots }
        let isToday = store.dateOptions.first?.isoDate == store.selectedDateISO
        let noSlotsTitle = "\(isToday ? "今日" : "该日")无空位 (\(withoutSlots.count))"

        return List {
            Section {
                dateSelector(palette: palette)
                    .listRowInsets(EdgeInsets(top: 4, leading: 0, bottom: 4, trailing: 0))
                    .listRowBackground(Color.clear)
                    .listRowSeparator(.hidden)
            }

            Section {
                statusRow(palette: palette)
                if store.isShowingCachedSnapshot {
                    Button {
                        Haptics.light()
                        Task { await store.refresh() }
                    } label: {
                        Label("重试连接", systemImage: "arrow.clockwise")
                    }
                }
                if hasActiveFilters {
                    HStack {
                        Label("已筛选：\(activeFilterSummary)", systemImage: "line.3.horizontal.decrease.circle")
                            .font(.footnote)
                            .foregroundStyle(palette.textSecondary)
                        Spacer(minLength: 8)
                        Button("重置") { resetFilters() }
                            .font(.footnote.weight(.semibold))
                            .buttonStyle(.borderless)
                            .frame(minHeight: 44)
                    }
                }
            }

            if all.isEmpty {
                Section {
                    emptyState
                        .listRowBackground(Color.clear)
                }
            } else {
                if !withSlots.isEmpty {
                    Section {
                        ForEach(withSlots) { venue in
                            venueRow(venue: venue, palette: palette)
                        }
                    } header: {
                        Text("有空位 (\(withSlots.count))")
                    }
                }

                if !withoutSlots.isEmpty {
                    if withSlots.isEmpty {
                        // Nothing is bookable: show the rows directly instead of hiding everything.
                        Section {
                            ForEach(withoutSlots) { venue in
                                venueRow(venue: venue, palette: palette)
                            }
                        } header: {
                            Text(noSlotsTitle)
                        }
                    } else {
                        Section {
                            DisclosureGroup(isExpanded: $noSlotsExpanded) {
                                ForEach(withoutSlots) { venue in
                                    venueRow(venue: venue, palette: palette)
                                }
                            } label: {
                                Text(noSlotsTitle)
                                    .font(.subheadline.weight(.semibold))
                                    .foregroundStyle(palette.textSecondary)
                            }
                        }
                    }
                }

                demandDiscoverySection
            }
        }
        .listStyle(.insetGrouped)
        .scrollContentBackground(.hidden)
        .scrollDismissesKeyboard(.interactively)
        .refreshable {
            await store.refresh()
        }
    }

    // MARK: - Date selector

    private func dateSelector(palette: ThemePalette) -> some View {
        ScrollView(.horizontal, showsIndicators: false) {
            HStack(spacing: 8) {
                ForEach(store.dateOptions) { option in
                    let isSelected = store.selectedDateISO == option.isoDate
                    Button {
                        Haptics.light()
                        withAnimation(.easeInOut(duration: 0.2)) {
                            store.selectedDateISO = option.isoDate
                        }
                    } label: {
                        VStack(spacing: 2) {
                            Text(option.primaryLabel)
                                .font(.subheadline.weight(.semibold))
                            Text(option.compactSubLabel)
                                .font(.caption.monospacedDigit())
                        }
                        .fixedSize(horizontal: true, vertical: false)
                        .padding(.horizontal, 14)
                        .padding(.vertical, 8)
                        .frame(minHeight: 44)
                        .background(
                            isSelected ? palette.accent : Color(uiColor: .tertiarySystemFill),
                            in: RoundedRectangle(cornerRadius: 12, style: .continuous)
                        )
                        .foregroundStyle(isSelected ? palette.accentForeground : palette.textPrimary)
                    }
                    .buttonStyle(.plain)
                    .accessibilityLabel(option.fullDisplayLabel)
                    .accessibilityAddTraits(isSelected ? .isSelected : [])
                }
            }
        }
    }

    // MARK: - Status row

    private func statusRow(palette: ThemePalette) -> some View {
        let metrics = store.bootstrap?.metrics
        let total = metrics?.totalVenues ?? (store.bootstrap?.venues.count ?? 0)
        let healthy = metrics?.healthyVenues ?? total
        let isOffHours = store.bootstrap?.inspectionWindow.isOffHours ?? false
        let totalBlocks = store.selectedDayTotalBlocksCount
        let venuesOpen = store.selectedDayVenuesWithSlotsCount
        let latestSync = TimestampFormatter.relativeInspectionLabel(from: store.latestVenueInspectionAt)
        let isOvernightPaused = isOffHours && totalBlocks == 0

        let icon: String
        let iconColor: Color
        let title: String
        let detail: String

        if store.isShowingCachedSnapshot {
            icon = "wifi.slash"
            iconColor = palette.warning
            title = "离线缓存 · 数据可能已过期"
            detail = "上次同步 \(latestSync)"
        } else if isOvernightPaused {
            icon = "moon.stars"
            iconColor = palette.textSecondary
            title = "深圳凌晨休巡时段 · 00:00–08:00"
            detail = "08:00 恢复实时巡检（福田三馆 09:00），可先设好盯场"
        } else if healthy < total {
            icon = "exclamationmark.triangle.fill"
            iconColor = palette.warning
            title = "\(healthy)/\(total) 馆巡检正常"
            detail = "最近同步 \(latestSync) · 共 \(totalBlocks) 段可订"
        } else {
            icon = "checkmark.circle"
            iconColor = palette.textSecondary
            title = "实时巡检 · \(total) 馆"
            detail = "\(latestSync) · 共 \(totalBlocks) 段可订 · \(venuesOpen) 馆有空"
        }

        return Button {
            Haptics.light()
            showingSyncSheet = true
        } label: {
            HStack(alignment: .firstTextBaseline, spacing: 10) {
                Image(systemName: icon)
                    .foregroundStyle(iconColor)
                    .accessibilityHidden(true)
                VStack(alignment: .leading, spacing: 2) {
                    Text(title)
                        .font(.subheadline.weight(.semibold))
                        .foregroundStyle(palette.textPrimary)
                    Text(detail)
                        .font(.footnote.monospacedDigit())
                        .foregroundStyle(palette.textSecondary)
                }
                Spacer(minLength: 4)
                Image(systemName: "chevron.right")
                    .font(.footnote.weight(.semibold))
                    .foregroundStyle(palette.textTertiary)
                    .accessibilityHidden(true)
            }
            .frame(minHeight: 44)
            .contentShape(Rectangle())
        }
        .buttonStyle(.plain)
        .accessibilityHint("查看各场馆同步状态")
    }

    // MARK: - Venue row

    private func venueRow(venue: VenueSummary, palette: ThemePalette) -> some View {
        let meta = VenueDirectory.metadata(for: venue)
        let snap = store.daySnapshot(for: venue)
        let isFavorite = store.favoriteVenueIDs.contains(venue.id)
        let isOffHours = store.bootstrap?.inspectionWindow.isOffHours == true
        let merged = Self.mergedBlocks(of: snap)
        let resumeTime = (venue.id == "xmty" || venue.id == "hmg" || venue.id == "lhty") ? "09:00" : "08:00"

        let titleBlock = VStack(alignment: .leading, spacing: 2) {
            HStack(alignment: .firstTextBaseline, spacing: 6) {
                Text(venue.name)
                    .font(.headline)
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
                .font(.subheadline)
                .foregroundStyle(palette.textSecondary)
        }

        let status = slotStatusLabel(snap: snap, isOffHours: isOffHours, palette: palette)

        return Button {
            openVenue(venue)
        } label: {
            VStack(alignment: .leading, spacing: 8) {
                ViewThatFits(in: .horizontal) {
                    HStack(alignment: .firstTextBaseline, spacing: 8) {
                        titleBlock
                        Spacer(minLength: 8)
                        status
                    }
                    VStack(alignment: .leading, spacing: 4) {
                        titleBlock
                        status
                    }
                }

                if snap.hasAvailableSlots {
                    AvailabilityTimelineBar(
                        blocks: merged,
                        palette: palette,
                        height: 8,
                        showsAxis: false,
                        accessibilitySummary: "可订时段 " + merged.map(\.rangeLabel).joined(separator: "、")
                    )
                    earliestLine(snap: snap, merged: merged)
                } else if isOffHours {
                    Text("\(resumeTime) 恢复巡检")
                        .font(.footnote)
                        .foregroundStyle(palette.textSecondary)
                }
            }
            .padding(.vertical, 4)
            .frame(maxWidth: .infinity, alignment: .leading)
            .contentShape(Rectangle())
        }
        .buttonStyle(.plain)
        .accessibilityHint("查看场馆详情")
        .accessibilityAction(named: "为该场馆设置空场提醒") { createAlert(for: venue) }
        .accessibilityAction(named: isFavorite ? "取消常去" : "设为常去") { toggleFavorite(venue) }
        .swipeActions(edge: .leading, allowsFullSwipe: true) {
            Button {
                toggleFavorite(venue)
            } label: {
                Label(isFavorite ? "取消常去" : "常去", systemImage: isFavorite ? "star.slash" : "star")
            }
            .tint(.yellow)
        }
        .swipeActions(edge: .trailing, allowsFullSwipe: false) {
            Button {
                createAlert(for: venue)
            } label: {
                Label("盯场", systemImage: "bell.badge")
            }
            .tint(palette.accent)
            .accessibilityLabel("为该场馆设置空场提醒")
        }
        .contextMenu {
            Button {
                openVenue(venue)
            } label: {
                Label("查看详情", systemImage: "info.circle")
            }
            Button {
                toggleFavorite(venue)
            } label: {
                Label(isFavorite ? "取消常去" : "设为常去", systemImage: isFavorite ? "star.slash" : "star")
            }
            Button {
                createAlert(for: venue)
            } label: {
                Label("为该场馆设置空场提醒", systemImage: "bell.badge")
            }
        }
    }

    @ViewBuilder
    private func slotStatusLabel(snap: VenueDaySnapshot, isOffHours: Bool, palette: ThemePalette) -> some View {
        if snap.hasAvailableSlots {
            Label("\(snap.totalBlockCount) 段可订", systemImage: "checkmark.circle.fill")
                .font(.subheadline.weight(.semibold).monospacedDigit())
                .foregroundStyle(palette.openSlot)
        } else if isOffHours {
            Label("休巡中", systemImage: "moon.zzz")
                .font(.subheadline)
                .foregroundStyle(palette.textSecondary)
        } else {
            Text("暂无空位")
                .font(.subheadline)
                .foregroundStyle(palette.textSecondary)
        }
    }

    private func earliestLine(snap: VenueDaySnapshot, merged: [CourtTimeBlock]) -> some View {
        var line = Text("")
        if let first = merged.first {
            line = Text("最早 \(first.startLabel)")
        }
        if snap.hasPrimeEvening {
            line = line + Text(" · ") + Text(Image(systemName: "star.fill")) + Text(" 晚间黄金")
        }
        return line
            .font(.footnote.monospacedDigit())
            .foregroundStyle(.secondary)
    }

    // MARK: - Actions

    private func openVenue(_ venue: VenueSummary) {
        Haptics.light()
        store.selectedVenueInitialDateISO = nil
        store.selectedVenue = venue
        Task { await store.refreshVenueDetail(venueID: venue.id) }
    }

    private func toggleFavorite(_ venue: VenueSummary) {
        Haptics.light()
        withAnimation {
            store.toggleFavorite(venueID: venue.id)
        }
    }

    private func createAlert(for venue: VenueSummary) {
        Haptics.medium()
        store.openCreateAlert(prefillVenueID: venue.id)
    }

    /// Union of every court's free blocks, so one strip summarizes the whole venue.
    private static func mergedBlocks(of snap: VenueDaySnapshot) -> [CourtTimeBlock] {
        let sorted = snap.courts.flatMap(\.blocks).sorted { $0.startMinutes < $1.startMinutes }
        var result: [CourtTimeBlock] = []
        for block in sorted {
            if let last = result.last, block.startMinutes <= last.endMinutes {
                result[result.count - 1] = CourtTimeBlock(
                    startMinutes: last.startMinutes,
                    endMinutes: max(last.endMinutes, block.endMinutes)
                )
            } else {
                result.append(block)
            }
        }
        return result
    }

    // MARK: - Secondary sections & states

    private var demandDiscoverySection: some View {
        Section {
            Button {
                Haptics.light()
                cityDemandLaunch = CityDemandLaunchContext(initialSegment: .board)
            } label: {
                Label(
                    store.developingDemandCount > 0
                        ? "查看开通进度（\(store.developingDemandCount) 项开发中）"
                        : "查看开通进度",
                    systemImage: "list.bullet.rectangle"
                )
                .frame(minHeight: 44, alignment: .leading)
            }

            Button {
                Haptics.medium()
                cityDemandLaunch = CityDemandLaunchContext(
                    initialSegment: .board,
                    openSubmitImmediately: true
                )
            } label: {
                Label("提交新需求单", systemImage: "plus.circle")
                    .frame(minHeight: 44, alignment: .leading)
            }
        } header: {
            Text("没找到你的城市或常去球场？")
        } footer: {
            Text("支持提交其他城市网球场、羽毛球/匹克球馆接入需求，球友投票高优先排期上线。")
        }
    }

    private var loadFailedState: some View {
        ContentUnavailableView {
            Label("无法加载场馆", systemImage: "wifi.slash")
        } description: {
            Text(store.errorMessage ?? "请检查网络连接后重试。")
        } actions: {
            Button("重试") {
                Haptics.light()
                Task { await store.refresh() }
            }
            .buttonStyle(.borderedProminent)
        }
    }

    private var emptyState: some View {
        let trimmedSearch = store.searchText.trimmingCharacters(in: .whitespacesAndNewlines)
        return ContentUnavailableView {
            Label(
                trimmedSearch.isEmpty ? "没有匹配的场馆" : "暂未收录「\(trimmedSearch)」",
                systemImage: trimmedSearch.isEmpty ? "sportscourt" : "magnifyingglass"
            )
        } description: {
            Text(
                trimmedSearch.isEmpty
                    ? "可以切换日期、放宽筛选条件，或新建一条盯场规则，有空位时提醒你。"
                    : "欢迎提交该城市或场馆的接入需求单，呼声越高越快排期上线。"
            )
        } actions: {
            Button("重置筛选") { resetFilters() }
                .buttonStyle(.bordered)

            if !trimmedSearch.isEmpty {
                Button("提交该场馆需求") {
                    Haptics.medium()
                    cityDemandLaunch = CityDemandLaunchContext(
                        initialSegment: .board,
                        openSubmitImmediately: true,
                        initialSubmitPrefill: trimmedSearch
                    )
                }
                .buttonStyle(.borderedProminent)
            } else {
                Button("新建盯场") {
                    store.openCreateAlert()
                }
                .buttonStyle(.borderedProminent)
            }
        }
    }
}
