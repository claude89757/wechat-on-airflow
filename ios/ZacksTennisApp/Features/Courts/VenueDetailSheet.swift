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
            ScrollView {
                VStack(alignment: .leading, spacing: 16) {
                    heroHeader(meta: meta, snapshot: snapshot, isFavorite: isFavorite, palette: palette)

                    if let error = store.errorMessage {
                        FloatingToastView(message: error, isError: true, palette: palette) {
                            withAnimation { store.errorMessage = nil }
                        }
                    }

                    datePillsStrip(palette: palette)

                    HStack {
                        VStack(alignment: .leading, spacing: 2) {
                            Text("各球场连续可订时间轴")
                                .font(.subheadline.weight(.bold))
                                .foregroundStyle(palette.textPrimary)
                            Text("已自动合并重叠碎片时段 · 轻点时段即可复制订场口令")
                                .font(.caption2)
                                .foregroundStyle(palette.textTertiary)
                        }
                        Spacer()
                        Button {
                            Haptics.light()
                            withAnimation(.easeInOut(duration: 0.2)) {
                                eveningOnly.toggle()
                            }
                        } label: {
                            Text("仅晚间")
                                .font(.caption.weight(.bold))
                                .padding(.horizontal, 11)
                                .padding(.vertical, 6)
                                .background(eveningOnly ? palette.accentSoft : palette.surface, in: Capsule())
                                .foregroundStyle(eveningOnly ? palette.accent : palette.textSecondary)
                                .overlay(
                                    Capsule().stroke(
                                        eveningOnly ? palette.accent.opacity(0.6) : palette.border,
                                        lineWidth: 1
                                    )
                                )
                        }
                        .buttonStyle(.plain)
                    }

                    if copiedBanner {
                        FloatingToastView(
                            message: "已复制「\(currentVenue.bookingChannel.miniProgramName ?? currentVenue.name)」口令，打开微信粘贴即可订场",
                            isError: false,
                            palette: palette
                        ) {
                            withAnimation { copiedBanner = false }
                        }
                    }

                    if filteredCourts.isEmpty {
                        emptyTimelineCard(palette: palette)
                    } else {
                        ForEach(filteredCourts) { row in
                            courtTimelineCard(row: row, palette: palette)
                        }
                    }
                }
                .padding(.horizontal, 16)
                .padding(.top, 10)
                .padding(.bottom, 24)
            }
            .background(palette.canvas.ignoresSafeArea())
            .navigationTitle(currentVenue.name)
            .navigationBarTitleDisplayMode(.inline)
            .toolbar {
                ToolbarItem(placement: .topBarLeading) {
                    Button("关闭") { dismiss() }
                        .foregroundStyle(palette.accent)
                }
                ToolbarItem(placement: .topBarTrailing) {
                    Button {
                        Haptics.light()
                        Task { await store.refreshVenueDetail(venueID: currentVenue.id) }
                    } label: {
                        if store.isRefreshingVenueDetail {
                            ProgressView().tint(palette.accent)
                        } else {
                            Image(systemName: "arrow.clockwise")
                                .foregroundStyle(palette.accent)
                        }
                    }
                    .disabled(store.isRefreshingVenueDetail)
                }
            }
            .safeAreaInset(edge: .bottom) {
                stickyActionBar(palette: palette)
            }
            .onChange(of: store.selectedVenueInitialDateISO) { _, newDate in
                if let newDate, !newDate.isEmpty {
                    selectedDateISO = newDate
                }
            }
        }
    }

    private func heroHeader(
        meta: VenueMetadata,
        snapshot: VenueDaySnapshot,
        isFavorite: Bool,
        palette: ThemePalette
    ) -> some View {
        VStack(alignment: .leading, spacing: 12) {
            HStack(alignment: .top) {
                VStack(alignment: .leading, spacing: 6) {
                    HStack(spacing: 6) {
                        Text("\(meta.district.rawValue) · \(meta.surfaceBadge)")
                            .font(.caption2.weight(.bold))
                            .padding(.horizontal, 8)
                            .padding(.vertical, 3.5)
                            .background(Color.white.opacity(0.18), in: Capsule())
                            .foregroundStyle(.white)

                        Text("● \(TimestampFormatter.relativeInspectionLabel(from: currentVenue.lastInspectionAt))")
                            .font(.caption2.weight(.semibold))
                            .foregroundStyle(palette.heroHighlight)
                    }

                    Text(currentVenue.name)
                        .font(.title3.weight(.bold))
                        .foregroundStyle(palette.heroPrimaryText)

                    if let mini = currentVenue.bookingChannel.miniProgramName, !mini.isEmpty {
                        Label("微信官方小程序：\(mini)", systemImage: "arrow.up.right.square")
                            .font(.caption)
                            .foregroundStyle(palette.heroSecondaryText)
                    }
                }

                Spacer()

                VStack(alignment: .trailing, spacing: 8) {
                    Button {
                        Haptics.light()
                        store.toggleFavorite(venueID: currentVenue.id)
                    } label: {
                        Image(systemName: isFavorite ? "star.fill" : "star")
                            .font(.subheadline.weight(.bold))
                            .foregroundStyle(isFavorite ? Color(hex: 0xFCD34D) : Color.white.opacity(0.85))
                            .frame(width: 34, height: 34)
                            .background(Color.white.opacity(0.16), in: Circle())
                    }
                    .buttonStyle(.plain)

                    VStack(alignment: .trailing, spacing: 1) {
                        Text("\(snapshot.totalBlockCount)")
                            .font(.title2.weight(.heavy).monospacedDigit())
                            .foregroundStyle(palette.heroHighlight)
                        Text("合并时段")
                            .font(.caption2)
                            .foregroundStyle(palette.heroSecondaryText)
                    }
                }
            }
        }
        .padding(16)
        .background(
            LinearGradient(
                colors: palette.heroColors,
                startPoint: .topLeading,
                endPoint: .bottomTrailing
            ),
            in: RoundedRectangle(cornerRadius: 22, style: .continuous)
        )
        .shadow(color: palette.cardShadow.opacity(1.5), radius: 16, x: 0, y: 8)
    }

    private func datePillsStrip(palette: ThemePalette) -> some View {
        ScrollView(.horizontal, showsIndicators: false) {
            HStack(spacing: 8) {
                ForEach(availableDateTabs) { option in
                    let isSelected = selectedDateISO == option.isoDate
                    let daySnap = SlotTimelineEngine.snapshot(for: currentVenue, on: option.isoDate)
                    Button {
                        Haptics.light()
                        withAnimation(.spring(response: 0.25, dampingFraction: 0.85)) {
                            selectedDateISO = option.isoDate
                        }
                    } label: {
                        HStack(spacing: 5) {
                            Text(option.fullDisplayLabel)
                                .font(.caption.weight(.bold).monospacedDigit())
                            if daySnap.totalBlockCount > 0 {
                                Text("\(daySnap.totalBlockCount)")
                                    .font(.caption2.weight(.bold).monospacedDigit())
                                    .padding(.horizontal, 6)
                                    .padding(.vertical, 2)
                                    .background(
                                        isSelected ? Color.black.opacity(0.18) : palette.openSlotSoft,
                                        in: Capsule()
                                    )
                                    .foregroundStyle(isSelected ? palette.accentForeground : palette.openSlot)
                            }
                        }
                        .padding(.horizontal, 13)
                        .padding(.vertical, 9)
                        .background(isSelected ? palette.accent : palette.surface, in: Capsule())
                        .foregroundStyle(isSelected ? palette.accentForeground : palette.textPrimary)
                        .overlay(
                            Capsule().stroke(isSelected ? Color.clear : palette.border, lineWidth: 1)
                        )
                    }
                    .buttonStyle(.plain)
                }
            }
        }
    }

    private func courtTimelineCard(row: CourtTimelineRow, palette: ThemePalette) -> some View {
        let blocksToShow = eveningOnly ? row.blocks.filter(\.isPrimeEvening) : row.blocks

        return VStack(alignment: .leading, spacing: 12) {
            HStack {
                Text(row.courtName)
                    .font(.subheadline.weight(.bold))
                    .foregroundStyle(palette.textPrimary)
                Text(row.courtTag)
                    .font(.caption2.weight(.semibold))
                    .padding(.horizontal, 7)
                    .padding(.vertical, 2.5)
                    .background(
                        row.isIndoor ? palette.openSlotSoft : palette.surfaceSecondary,
                        in: RoundedRectangle(cornerRadius: 6, style: .continuous)
                    )
                    .foregroundStyle(row.isIndoor ? palette.openSlot : palette.textSecondary)
                Spacer()
                Text("\(blocksToShow.count) 段可订")
                    .font(.caption.weight(.semibold).monospacedDigit())
                    .foregroundStyle(palette.openSlot)
            }

            // Visual 07:00–23:00 timeline track
            VStack(spacing: 4) {
                GeometryReader { geo in
                    ZStack(alignment: .leading) {
                        Capsule()
                            .fill(palette.surfaceSecondary)
                            .frame(height: 10)

                        ForEach(blocksToShow.filter { $0.timelineWidthFraction > 0 }) { block in
                            let x = geo.size.width * block.timelineStartFraction
                            let w = max(10, geo.size.width * block.timelineWidthFraction)
                            Capsule()
                                .fill(block.isPrimeEvening ? palette.accent : palette.openSlot)
                                .frame(width: min(w, max(0, geo.size.width - x)), height: 10)
                                .offset(x: x)
                        }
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
                .font(.system(size: 10, weight: .medium).monospacedDigit())
                .foregroundStyle(palette.textTertiary)
            }

            // Tappable merged block chips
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
                                Image(systemName: "sparkles")
                                    .font(.system(size: 10, weight: .bold))
                            }
                            Text(block.rangeLabel)
                                .font(.caption.weight(.bold).monospacedDigit())
                                .lineLimit(1)
                                .minimumScaleFactor(0.85)
                            Text("(\(block.durationLabel))")
                                .font(.caption2.monospacedDigit())
                                .lineLimit(1)
                                .opacity(0.75)
                        }
                        .frame(maxWidth: .infinity)
                        .padding(.horizontal, 10)
                        .padding(.vertical, 9)
                        .background(
                            block.isPrimeEvening ? palette.accentSoft : palette.openSlotSoft,
                            in: RoundedRectangle(cornerRadius: 11, style: .continuous)
                        )
                        .foregroundStyle(block.isPrimeEvening ? palette.accent : palette.openSlot)
                        .overlay(
                            RoundedRectangle(cornerRadius: 11, style: .continuous)
                                .stroke(
                                    block.isPrimeEvening ? palette.accent.opacity(0.45) : Color.clear,
                                    lineWidth: 1
                                )
                        )
                    }
                    .buttonStyle(.plain)
                }
            }
        }
        .padding(14)
        .slamCard(palette: palette, cornerRadius: 18)
    }

    private func emptyTimelineCard(palette: ThemePalette) -> some View {
        let isOffHours = store.bootstrap?.inspectionWindow.isOffHours == true
        let resumeTime = (currentVenue.id == "xmty" || currentVenue.id == "hmg" || currentVenue.id == "lhty") ? "09:00" : "08:00"

        return VStack(spacing: 10) {
            Image(systemName: isOffHours ? "moon.stars.fill" : "calendar.badge.clock")
                .font(.title2)
                .foregroundStyle(palette.accent)
            Text(
                isOffHours
                    ? "当前凌晨休巡中 · \(resumeTime) 自动恢复"
                    : (eveningOnly ? "该日晚间 18:00–22:00 暂无空位" : "该日暂无可订空位")
            )
                .font(.subheadline.weight(.bold))
                .foregroundStyle(palette.textPrimary)
            Text(
                isOffHours
                    ? "深圳场馆每日 00:00–\(resumeTime) 暂停巡检，点左下角「盯场」提前设好规则，恢复巡检有空位立即秒推。"
                    : "点左下角「盯场」，一旦有人退场放号，手机将立即推送提醒。"
            )
                .font(.caption)
                .foregroundStyle(palette.textSecondary)
                .multilineTextAlignment(.center)
        }
        .frame(maxWidth: .infinity)
        .padding(24)
        .slamCard(palette: palette)
    }

    private func stickyActionBar(palette: ThemePalette) -> some View {
        let miniName = currentVenue.bookingChannel.miniProgramName
        let ctaTitle = (miniName?.isEmpty == false)
            ? "复制「\(miniName!)」去微信订场"
            : "复制订场小程序口令"

        return VStack(spacing: 6) {
            HStack(spacing: 10) {
                Button {
                    Haptics.medium()
                    store.requestCreateAlertAfterVenueDismiss(venueID: currentVenue.id)
                    dismiss()
                } label: {
                    HStack(spacing: 6) {
                        Image(systemName: "bell.badge.fill")
                            .font(.subheadline.weight(.semibold))
                        Text("盯场")
                            .font(.subheadline.weight(.bold))
                    }
                    .padding(.horizontal, 18)
                    .padding(.vertical, 14)
                    .background(palette.surfaceSecondary, in: RoundedRectangle(cornerRadius: 16, style: .continuous))
                    .foregroundStyle(palette.textPrimary)
                    .overlay(
                        RoundedRectangle(cornerRadius: 16, style: .continuous)
                            .stroke(palette.border, lineWidth: 1)
                    )
                }
                .buttonStyle(.plain)

                Button {
                    copyBookingChannel()
                } label: {
                    HStack(spacing: 6) {
                        Image(systemName: copiedBanner ? "checkmark.circle.fill" : "doc.on.doc.fill")
                            .font(.subheadline.weight(.semibold))
                        Text(copiedBanner ? "已复制，去微信粘贴即可" : ctaTitle)
                            .font(.subheadline.weight(.bold))
                            .lineLimit(1)
                    }
                    .frame(maxWidth: .infinity)
                    .padding(.vertical, 14)
                    .background(
                        copiedBanner ? palette.openSlot : palette.accent,
                        in: RoundedRectangle(cornerRadius: 16, style: .continuous)
                    )
                    .foregroundStyle(palette.accentForeground)
                }
                .buttonStyle(.plain)
                .disabled(currentVenue.bookingChannel.copyablePayload == nil)
            }

            if !currentVenue.bookingChannel.copyHint.isEmpty {
                Text(currentVenue.bookingChannel.copyHint)
                    .font(.caption2)
                    .foregroundStyle(palette.textTertiary)
                    .lineLimit(1)
            }
        }
        .padding(.horizontal, 16)
        .padding(.top, 12)
        .padding(.bottom, 10)
        .background(.ultraThinMaterial)
        .overlay(alignment: .top) {
            Divider().overlay(palette.border)
        }
    }

    private func copyBookingChannel() {
        guard let payload = currentVenue.bookingChannel.copyablePayload else { return }
        UIPasteboard.general.string = payload
        Haptics.success()
        withAnimation(.spring(response: 0.28, dampingFraction: 0.85)) {
            copiedBanner = true
        }
    }
}
