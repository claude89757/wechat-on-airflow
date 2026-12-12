import SwiftUI
import UIKit

struct VenueDetailSheet: View {
    let venue: VenueSummary
    @ObservedObject var store: AppStore
    @ObservedObject var themeManager: ThemeManager
    @Environment(\.colorScheme) private var colorScheme
    @Environment(\.dismiss) private var dismiss

    @State private var selectedDateISO: String
    @State private var eveningOnly = false
    @State private var copiedBanner = false

    init(
        venue: VenueSummary,
        store: AppStore,
        themeManager: ThemeManager,
        initialDateISO: String? = nil
    ) {
        self.venue = venue
        self.store = store
        self.themeManager = themeManager
        let defaultDate = initialDateISO
            ?? venue.availableSlots.map(\.bookingDate).sorted().first
            ?? SlotTimelineEngine.upcomingDateOptions(count: 1).first?.isoDate
            ?? ""
        _selectedDateISO = State(initialValue: defaultDate)
    }

    private var currentVenue: VenueSummary {
        if let updated = store.selectedVenue, updated.id == venue.id {
            return updated
        }
        if let fromList = store.bootstrap?.venues.first(where: { $0.id == venue.id }) {
            return fromList
        }
        return venue
    }

    private var availableDateTabs: [BookingDateOption] {
        var options = SlotTimelineEngine.upcomingDateOptions(count: 4)
        let known = Set(options.map(\.isoDate))
        let extraDates = Set(currentVenue.availableSlots.map(\.bookingDate))
            .subtracting(known)
            .sorted()
        for iso in extraDates {
            let formatted = VenueSummary.formatBookingDate(iso)
            let parts = formatted.split(separator: " ")
            let short = (parts.first.map(String.init) ?? iso).replacingOccurrences(of: "-", with: "/")
            let wd = parts.count > 1 ? String(parts[1]) : ""
            options.append(BookingDateOption(isoDate: iso, primaryLabel: wd.isEmpty ? short : wd, shortDate: short, weekdayLabel: wd))
        }
        return options
    }

    var body: some View {
        let palette = themeManager.palette(for: colorScheme)
        let meta = VenueDirectory.metadata(for: currentVenue)
        let snapshot = SlotTimelineEngine.snapshot(for: currentVenue, on: selectedDateISO)
        let filteredCourts = eveningOnly
            ? snapshot.courts.filter(\.hasPrimeEvening)
            : snapshot.courts
        let isFavorite = store.favoriteVenueIDs.contains(currentVenue.id)

        NavigationStack {
            List {
                if let error = store.errorMessage {
                    Section {
                        HStack(alignment: .top, spacing: 8) {
                            Image(systemName: "exclamationmark.triangle.fill")
                                .foregroundStyle(palette.warning)
                                .accessibilityHidden(true)
                            Text(error)
                                .font(.subheadline)
                                .foregroundStyle(palette.textPrimary)
                                .fixedSize(horizontal: false, vertical: true)
                            Spacer(minLength: 8)
                            Button {
                                store.errorMessage = nil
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

                if copiedBanner {
                    Section {
                        HStack(alignment: .top, spacing: 8) {
                            Image(systemName: "checkmark.circle.fill")
                                .foregroundStyle(palette.openSlot)
                                .accessibilityHidden(true)
                            Text("已复制「\(currentVenue.bookingChannel.miniProgramName ?? currentVenue.name)」口令，打开微信粘贴即可订场。")
                                .font(.subheadline)
                                .foregroundStyle(palette.textPrimary)
                                .fixedSize(horizontal: false, vertical: true)
                            Spacer(minLength: 8)
                            Button {
                                copiedBanner = false
                            } label: {
                                Image(systemName: "xmark")
                                    .font(.footnote.weight(.semibold))
                                    .foregroundStyle(palette.textSecondary)
                                    .frame(minWidth: 44, minHeight: 44)
                            }
                            .buttonStyle(.plain)
                            .accessibilityLabel("关闭复制提示")
                        }
                    }
                }

                summarySection(meta: meta, snapshot: snapshot, palette: palette)
                filterSection(palette: palette)

                if filteredCourts.isEmpty {
                    Section {
                        emptyTimelineState(palette: palette)
                            .listRowBackground(Color.clear)
                    }
                } else {
                    Section {
                        ForEach(filteredCourts) { row in
                            courtTimelineRow(row: row, palette: palette)
                        }
                    } header: {
                        Text("各球场可订时间轴")
                    } footer: {
                        Text("绿色 = 可订 · ★ = 晚间黄金时段（18:00–22:00）。已自动合并相邻时段，轻点时段即可复制订场口令。")
                    }
                }
            }
            .listStyle(.insetGrouped)
            .refreshable {
                await store.refreshVenueDetail(venueID: currentVenue.id)
            }
            .navigationTitle(currentVenue.name)
            .navigationBarTitleDisplayMode(.inline)
            .toolbar {
                ToolbarItem(placement: .topBarLeading) {
                    Button("关闭") { dismiss() }
                }
                ToolbarItemGroup(placement: .topBarTrailing) {
                    Button {
                        Haptics.light()
                        store.toggleFavorite(venueID: currentVenue.id)
                    } label: {
                        Image(systemName: isFavorite ? "star.fill" : "star")
                    }
                    .accessibilityLabel(isFavorite ? "取消常去" : "设为常去")

                    Button {
                        Haptics.medium()
                        store.requestCreateAlertAfterVenueDismiss(venueID: currentVenue.id)
                        dismiss()
                    } label: {
                        Label("盯场", systemImage: "bell.badge")
                    }
                    .accessibilityLabel("为该场馆设置空场提醒")
                }
            }
            .safeAreaInset(edge: .bottom) {
                bookingBar(palette: palette)
            }
            .onChange(of: store.selectedVenueInitialDateISO) { _, newDate in
                if let newDate, !newDate.isEmpty {
                    selectedDateISO = newDate
                }
            }
        }
        .tint(palette.accent)
        .presentationDetents([.large])
        .presentationDragIndicator(.visible)
    }

    // MARK: - Sections

    private func summarySection(
        meta: VenueMetadata,
        snapshot: VenueDaySnapshot,
        palette: ThemePalette
    ) -> some View {
        Section {
            VStack(alignment: .leading, spacing: 8) {
                ViewThatFits(in: .horizontal) {
                    HStack(alignment: .firstTextBaseline, spacing: 8) {
                        Text("\(meta.district.rawValue) · \(meta.surfaceBadge)")
                            .font(.subheadline)
                            .foregroundStyle(palette.textSecondary)
                        Spacer(minLength: 8)
                        availabilityBadge(count: snapshot.totalBlockCount, palette: palette)
                    }
                    VStack(alignment: .leading, spacing: 4) {
                        Text("\(meta.district.rawValue) · \(meta.surfaceBadge)")
                            .font(.subheadline)
                            .foregroundStyle(palette.textSecondary)
                        availabilityBadge(count: snapshot.totalBlockCount, palette: palette)
                    }
                }

                HStack(spacing: 6) {
                    Image(systemName: "clock")
                        .font(.footnote)
                        .foregroundStyle(palette.textTertiary)
                        .accessibilityHidden(true)
                    Text(TimestampFormatter.relativeInspectionLabel(from: currentVenue.lastInspectionAt))
                        .font(.footnote)
                        .foregroundStyle(palette.textSecondary)
                }

                if let mini = currentVenue.bookingChannel.miniProgramName, !mini.isEmpty {
                    Label("微信订场小程序：\(mini)", systemImage: "arrow.up.right.square")
                        .font(.footnote)
                        .foregroundStyle(palette.textSecondary)
                }
            }
            .padding(.vertical, 2)
        }
    }

    @ViewBuilder
    private func availabilityBadge(count: Int, palette: ThemePalette) -> some View {
        if count > 0 {
            Label("\(count) 段可订", systemImage: "checkmark.circle.fill")
                .font(.subheadline.weight(.semibold).monospacedDigit())
                .foregroundStyle(palette.openSlot)
        } else {
            Text("暂无可订空位")
                .font(.subheadline)
                .foregroundStyle(palette.textSecondary)
        }
    }

    private func filterSection(palette: ThemePalette) -> some View {
        Section {
            ScrollView(.horizontal, showsIndicators: false) {
                HStack(spacing: 8) {
                    ForEach(availableDateTabs) { option in
                        let isSelected = selectedDateISO == option.isoDate
                        let daySnap = SlotTimelineEngine.snapshot(for: currentVenue, on: option.isoDate)
                        Button {
                            Haptics.light()
                            withAnimation(.easeInOut(duration: 0.2)) {
                                selectedDateISO = option.isoDate
                            }
                        } label: {
                            HStack(spacing: 5) {
                                Text(option.fullDisplayLabel)
                                    .font(.subheadline.weight(.semibold).monospacedDigit())
                                if daySnap.totalBlockCount > 0 {
                                    Text("\(daySnap.totalBlockCount)")
                                        .font(.caption.weight(.semibold).monospacedDigit())
                                        .padding(.horizontal, 6)
                                        .padding(.vertical, 2)
                                        .background(
                                            isSelected ? Color.black.opacity(0.18) : palette.openSlotSoft,
                                            in: Capsule()
                                        )
                                        .foregroundStyle(isSelected ? palette.accentForeground : palette.openSlot)
                                }
                            }
                            .fixedSize(horizontal: true, vertical: false)
                            .padding(.horizontal, 12)
                            .padding(.vertical, 8)
                            .frame(minHeight: 44)
                            .background(
                                isSelected ? palette.accent : Color(uiColor: .tertiarySystemFill),
                                in: RoundedRectangle(cornerRadius: 12, style: .continuous)
                            )
                            .foregroundStyle(isSelected ? palette.accentForeground : palette.textPrimary)
                        }
                        .buttonStyle(.plain)
                        .accessibilityLabel(
                            daySnap.totalBlockCount > 0
                                ? "\(option.fullDisplayLabel)，\(daySnap.totalBlockCount) 段可订"
                                : "\(option.fullDisplayLabel)，暂无空位"
                        )
                        .accessibilityAddTraits(isSelected ? .isSelected : [])
                    }
                }
            }
            .listRowInsets(EdgeInsets(top: 8, leading: 16, bottom: 8, trailing: 16))

            Toggle("仅看晚间黄金时段（18:00–22:00）", isOn: $eveningOnly)
        }
    }

    private func courtTimelineRow(row: CourtTimelineRow, palette: ThemePalette) -> some View {
        let blocksToShow = eveningOnly ? row.blocks.filter(\.isPrimeEvening) : row.blocks

        return VStack(alignment: .leading, spacing: 10) {
            ViewThatFits(in: .horizontal) {
                HStack(alignment: .firstTextBaseline, spacing: 8) {
                    courtTitleCluster(row: row, palette: palette)
                    Spacer(minLength: 8)
                    Text("\(blocksToShow.count) 段可订")
                        .font(.subheadline.weight(.semibold).monospacedDigit())
                        .foregroundStyle(palette.openSlot)
                }
                VStack(alignment: .leading, spacing: 4) {
                    courtTitleCluster(row: row, palette: palette)
                    Text("\(blocksToShow.count) 段可订")
                        .font(.subheadline.weight(.semibold).monospacedDigit())
                        .foregroundStyle(palette.openSlot)
                }
            }

            AvailabilityTimelineBar(
                blocks: blocksToShow,
                palette: palette,
                height: 10,
                showsAxis: true,
                accessibilitySummary: "\(row.courtName) 可订时段：" + blocksToShow.map(\.rangeLabel).joined(separator: "、")
            )

            // Tappable merged block chips: bookable is always green; prime evening adds a star + text label.
            LazyVGrid(
                columns: [GridItem(.adaptive(minimum: 150), spacing: 8)],
                alignment: .leading,
                spacing: 8
            ) {
                ForEach(blocksToShow) { block in
                    Button {
                        copyBookingChannel()
                    } label: {
                        HStack(spacing: 4) {
                            if block.isPrimeEvening {
                                Image(systemName: "star.fill")
                                    .font(.caption.weight(.semibold))
                                    .foregroundStyle(palette.accent)
                                    .accessibilityHidden(true)
                            }
                            Text(block.rangeLabel)
                                .font(.footnote.weight(.semibold).monospacedDigit())
                            Text("(\(block.durationLabel))")
                                .font(.caption.monospacedDigit())
                                .opacity(0.85)
                        }
                        .frame(maxWidth: .infinity, minHeight: 44)
                        .padding(.horizontal, 10)
                        .background(
                            palette.openSlotSoft,
                            in: RoundedRectangle(cornerRadius: 10, style: .continuous)
                        )
                        .foregroundStyle(palette.openSlot)
                        .overlay(
                            RoundedRectangle(cornerRadius: 10, style: .continuous)
                                .stroke(
                                    block.isPrimeEvening ? palette.accent : Color.clear,
                                    lineWidth: 1.5
                                )
                        )
                    }
                    .buttonStyle(.plain)
                    .accessibilityLabel(
                        block.isPrimeEvening
                            ? "\(block.rangeLabel)，\(block.durationLabel)，晚间黄金时段"
                            : "\(block.rangeLabel)，\(block.durationLabel)"
                    )
                    .accessibilityHint("轻点复制微信订场口令")
                }
            }
        }
        .padding(.vertical, 4)
    }

    private func courtTitleCluster(row: CourtTimelineRow, palette: ThemePalette) -> some View {
        HStack(alignment: .firstTextBaseline, spacing: 6) {
            Text(row.courtName)
                .font(.headline)
                .foregroundStyle(palette.textPrimary)
                .fixedSize(horizontal: false, vertical: true)
            Text(row.courtTag)
                .font(.caption.weight(.medium))
                .padding(.horizontal, 7)
                .padding(.vertical, 2)
                .background(Color(uiColor: .tertiarySystemFill), in: Capsule())
                .foregroundStyle(palette.textSecondary)
        }
    }

    private func emptyTimelineState(palette: ThemePalette) -> some View {
        let isOffHours = store.bootstrap?.inspectionWindow.isOffHours == true
        let resumeTime = (currentVenue.id == "xmty" || currentVenue.id == "hmg" || currentVenue.id == "lhty") ? "09:00" : "08:00"

        return ContentUnavailableView {
            Label(
                isOffHours
                    ? "当前凌晨休巡中（\(resumeTime) 恢复）"
                    : (eveningOnly ? "该日晚间 18:00–22:00 暂无空位" : "该日暂无可订空位"),
                systemImage: isOffHours ? "moon.stars" : "calendar.badge.clock"
            )
        } description: {
            Text(
                isOffHours
                    ? "深圳场馆每日 00:00–\(resumeTime) 暂停巡检，可点右上角铃铛提前设好盯场规则，恢复巡检有空位立即推送提醒。"
                    : "点右上角铃铛设置盯场规则，一旦有人退场，手机将立即推送空场提醒。"
            )
        } actions: {
            if eveningOnly {
                Button("查看全天时段") {
                    eveningOnly = false
                }
                .buttonStyle(.bordered)
            }
            Button("设置空场提醒") {
                Haptics.medium()
                store.requestCreateAlertAfterVenueDismiss(venueID: currentVenue.id)
                dismiss()
            }
            .buttonStyle(.borderedProminent)
        }
    }

    // MARK: - Bottom Action Bar

    private func bookingBar(palette: ThemePalette) -> some View {
        let miniName = currentVenue.bookingChannel.miniProgramName
        let footnoteText: String = {
            if let miniName, !miniName.isEmpty {
                return "点击复制「\(miniName)」口令，在微信中粘贴即可前往订场。"
            }
            return currentVenue.bookingChannel.copyHint
        }()

        let hasPayload = currentVenue.bookingChannel.copyablePayload != nil

        return VStack(spacing: 8) {
            Button {
                copyBookingChannel()
            } label: {
                Label(
                    copiedBanner ? "已复制，去微信粘贴即可" : "去微信订场",
                    systemImage: copiedBanner ? "checkmark.circle.fill" : "arrow.up.right.square"
                )
                .font(.headline)
                .frame(maxWidth: .infinity, minHeight: 28)
            }
            .buttonStyle(.borderedProminent)
            .controlSize(.large)
            .tint(copiedBanner ? palette.openSlot : palette.accent)
            .foregroundStyle(hasPayload ? palette.accentForeground : Color.secondary)
            .disabled(!hasPayload)

            if !footnoteText.isEmpty {
                Text(footnoteText)
                    .font(.footnote)
                    .foregroundStyle(palette.textSecondary)
                    .multilineTextAlignment(.center)
                    .fixedSize(horizontal: false, vertical: true)
            }
        }
        .padding(.horizontal, 16)
        .padding(.vertical, 12)
        .background(.bar)
    }

    private func copyBookingChannel() {
        guard let payload = currentVenue.bookingChannel.copyablePayload else { return }
        UIPasteboard.general.string = payload
        Haptics.success()
        withAnimation(.easeInOut(duration: 0.2)) {
            copiedBanner = true
        }
    }
}
