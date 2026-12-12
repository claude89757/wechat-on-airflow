import SwiftUI

struct CourtsTabView: View {
    @ObservedObject var store: AppStore
    @ObservedObject var themeManager: ThemeManager
    @Environment(\.colorScheme) private var colorScheme

    @State private var showingSyncSheet = false
    @State private var showingThemeSheet = false
    @State private var cityDemandLaunch: CityDemandLaunchContext?

    var body: some View {
        let palette = themeManager.palette(for: colorScheme)
        let pinned = store.pinnedFilteredVenues
        let others = store.unpinnedFilteredVenues

        NavigationStack {
            ScrollView {
                LazyVStack(alignment: .leading, spacing: 14) {
                    headerBar(palette: palette)

                    heroSummaryCard(palette: palette)
                    dateSelectorStrip(palette: palette)
                    searchBar(palette: palette)
                    filterChipsStrip(palette: palette)

                    if store.isLoading && store.bootstrap == nil {
                        loadingSkeleton(palette: palette)
                    } else if pinned.isEmpty && others.isEmpty {
                        emptyStateCard(palette: palette)
                    } else {
                        if !pinned.isEmpty {
                            sectionHeader(
                                title: "常去置顶",
                                count: pinned.count,
                                systemImage: "star.fill",
                                palette: palette
                            )
                            ForEach(pinned) { venue in
                                venueCard(venue: venue, palette: palette)
                            }
                        }

                        if !others.isEmpty {
                            sectionHeader(
                                title: pinned.isEmpty ? "\(store.activeCatalogSelection.cityName)监测场馆" : "更多场馆",
                                count: others.count,
                                systemImage: "sportscourt",
                                palette: palette
                            )
                            ForEach(others) { venue in
                                venueCard(venue: venue, palette: palette)
                            }
                        }

                        demandDiscoveryFooterCard(palette: palette)
                    }
                }
                .padding(.horizontal, 16)
                .padding(.top, 8)
                .padding(.bottom, 84)
            }
            .background(palette.canvas.ignoresSafeArea())
            .scrollDismissesKeyboard(.interactively)
            .toolbar(.hidden, for: .navigationBar)
            .refreshable {
                await store.refresh()
            }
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
                .preferredColorScheme(themeManager.appearance.preferredColorScheme)
            }
            .sheet(isPresented: $showingSyncSheet) {
                SyncStatusSheet(store: store, themeManager: themeManager)
                    .preferredColorScheme(themeManager.appearance.preferredColorScheme)
            }
            .sheet(isPresented: $showingThemeSheet) {
                GrandSlamThemeSheet(themeManager: themeManager)
                    .preferredColorScheme(themeManager.appearance.preferredColorScheme)
            }
            .sheet(item: $cityDemandLaunch) { ctx in
                CityDemandSheet(
                    store: store,
                    themeManager: themeManager,
                    initialSegment: ctx.initialSegment,
                    openSubmitImmediately: ctx.openSubmitImmediately,
                    initialSubmitPrefill: ctx.initialSubmitPrefill
                )
                .preferredColorScheme(themeManager.appearance.preferredColorScheme)
            }
        }
    }

    private func headerBar(palette: ThemePalette) -> some View {
        let metrics = store.bootstrap?.metrics
        let total = metrics?.totalVenues ?? (store.bootstrap?.venues.count ?? 0)
        let healthy = metrics?.healthyVenues ?? total
        let isOffHours = store.bootstrap?.inspectionWindow.isOffHours ?? false

        return HStack(alignment: .center, spacing: 10) {
            VStack(alignment: .leading, spacing: 4) {
                Button {
                    Haptics.light()
                    cityDemandLaunch = CityDemandLaunchContext(initialSegment: .switcher)
                } label: {
                    HStack(spacing: 4) {
                        Image(systemName: "mappin.and.ellipse")
                            .font(.caption2.weight(.bold))
                            .foregroundStyle(palette.accent)
                        Text(store.activeCatalogSelection.pillLabel)
                            .font(.caption.weight(.bold))
                            .foregroundStyle(palette.textPrimary)
                            .lineLimit(1)
                        Image(systemName: "chevron.down")
                            .font(.system(size: 9, weight: .bold))
                            .foregroundStyle(palette.textTertiary)
                    }
                    .padding(.horizontal, 10)
                    .padding(.vertical, 5)
                    .background(palette.surface, in: Capsule())
                    .overlay(
                        Capsule().stroke(palette.accent.opacity(0.45), lineWidth: 1)
                    )
                }
                .buttonStyle(.plain)
                .accessibilityLabel("切换城市、运动或查看场馆开通进度")

                Text("找场")
                    .font(.system(size: 30, weight: .bold, design: .rounded))
                    .foregroundStyle(palette.textPrimary)
            }

            Spacer()

            LiveStatusPill(
                healthyCount: healthy,
                totalCount: total,
                isOffHours: isOffHours,
                isOffline: store.isShowingCachedSnapshot,
                palette: palette
            ) {
                Haptics.light()
                showingSyncSheet = true
            }

            Button {
                Haptics.light()
                showingThemeSheet = true
            } label: {
                GrandSlamCourtEmblem(theme: themeManager.theme, size: 32)
                    .overlay(
                        RoundedRectangle(cornerRadius: 9, style: .continuous)
                            .stroke(palette.border, lineWidth: 1)
                    )
            }
            .buttonStyle(.plain)
            .accessibilityLabel("切换四大满贯主题")
        }
    }

    private func heroSummaryCard(palette: ThemePalette) -> some View {
        let selectedOption = store.dateOptions.first { $0.isoDate == store.selectedDateISO }
        let dayLabel = selectedOption?.fullDisplayLabel ?? VenueSummary.formatBookingDate(store.selectedDateISO)
        let primeCount = store.selectedDayPrimeEveningCount
        let totalBlocks = store.selectedDayTotalBlocksCount
        let venuesOpen = store.selectedDayVenuesWithSlotsCount
        let totalVenues = store.bootstrap?.venues.count ?? 0
        let latestSync = TimestampFormatter.relativeInspectionLabel(from: store.latestVenueInspectionAt)

        let isOffHours = store.bootstrap?.inspectionWindow.isOffHours == true
        let isOvernightPaused = isOffHours && totalBlocks == 0

        return ZStack(alignment: .topTrailing) {
            // Subtle tennis court line watermark
            GeometryReader { geo in
                Path { path in
                    let w = geo.size.width
                    let h = geo.size.height
                    path.addRoundedRect(in: CGRect(x: w * 0.56, y: -14, width: w * 0.52, height: h + 28), cornerSize: CGSize(width: 10, height: 10))
                    path.move(to: CGPoint(x: w * 0.82, y: -14))
                    path.addLine(to: CGPoint(x: w * 0.82, y: h + 14))
                    path.move(to: CGPoint(x: w * 0.56, y: h * 0.50))
                    path.addLine(to: CGPoint(x: w * 1.08, y: h * 0.50))
                }
                .stroke(Color.white.opacity(0.08), lineWidth: 1.2)
            }
            .allowsHitTesting(false)

            VStack(alignment: .leading, spacing: 14) {
                HStack(alignment: .bottom, spacing: 12) {
                    VStack(alignment: .leading, spacing: 4) {
                        if isOvernightPaused {
                            HStack(spacing: 5) {
                                Image(systemName: "moon.stars.fill")
                                    .font(.caption.weight(.bold))
                                    .foregroundStyle(palette.heroHighlight)
                                Text("深圳凌晨休巡时段 · 00:00–08:00")
                                    .font(.caption.weight(.semibold))
                                    .foregroundStyle(palette.heroSecondaryText)
                                    .lineLimit(1)
                            }
                            Text("08:00 恢复实时巡检")
                                .font(.title3.weight(.heavy))
                                .foregroundStyle(palette.heroPrimaryText)
                                .lineLimit(1)
                                .minimumScaleFactor(0.85)
                        } else {
                            Text("\(dayLabel) · 黄金晚间 18:00–22:00")
                                .font(.caption.weight(.semibold))
                                .foregroundStyle(palette.heroSecondaryText)
                                .lineLimit(1)

                            HStack(alignment: .firstTextBaseline, spacing: 6) {
                                Text("\(primeCount)")
                                    .font(.system(size: 36, weight: .heavy, design: .rounded).monospacedDigit())
                                    .foregroundStyle(palette.heroHighlight)
                                    .lineLimit(1)
                                    .fixedSize(horizontal: true, vertical: false)
                                Text("个晚间空段")
                                    .font(.subheadline.weight(.semibold))
                                    .foregroundStyle(palette.heroPrimaryText)
                                    .lineLimit(1)
                            }
                        }
                    }

                    Spacer(minLength: 6)

                    Button {
                        Haptics.medium()
                        store.openCreateAlert()
                    } label: {
                        HStack(spacing: 5) {
                            Image(systemName: "bell.badge.fill")
                                .font(.caption.weight(.bold))
                            Text(isOvernightPaused ? "提前设盯场" : "帮我盯场")
                                .font(.caption.weight(.bold))
                                .lineLimit(1)
                                .fixedSize(horizontal: true, vertical: false)
                        }
                        .padding(.horizontal, 13)
                        .padding(.vertical, 9)
                        .background(
                            palette.isDark ? palette.accent : Color.white.opacity(0.18),
                            in: Capsule()
                        )
                        .foregroundStyle(palette.isDark ? palette.accentForeground : Color.white)
                        .overlay(
                            Capsule().stroke(
                                palette.isDark ? Color.clear : Color.white.opacity(0.28),
                                lineWidth: 1
                            )
                        )
                    }
                    .buttonStyle(.plain)
                }

                Rectangle()
                    .fill(Color.white.opacity(0.12))
                    .frame(height: 1)

                HStack {
                    Text(
                        isOvernightPaused
                            ? "现可先设好盯场规则，08:00 放场秒推（福田三馆 09:00）"
                            : "全天合并 \(totalBlocks) 段可订 · \(venuesOpen)/\(totalVenues) 馆有空"
                    )
                        .font(.caption2.weight(.medium).monospacedDigit())
                        .foregroundStyle(palette.heroSecondaryText)
                        .lineLimit(1)
                        .minimumScaleFactor(0.85)
                    Spacer(minLength: 6)
                    Text(store.isShowingCachedSnapshot ? "离线缓存" : latestSync)
                        .font(.caption2.weight(.medium))
                        .foregroundStyle(palette.heroSecondaryText)
                        .lineLimit(1)
                        .fixedSize(horizontal: true, vertical: false)
                }
            }
            .padding(16)
        }
        .background(
            LinearGradient(
                colors: palette.heroColors,
                startPoint: .topLeading,
                endPoint: .bottomTrailing
            ),
            in: RoundedRectangle(cornerRadius: 24, style: .continuous)
        )
        .overlay(
            RoundedRectangle(cornerRadius: 24, style: .continuous)
                .stroke(Color.white.opacity(palette.isDark ? 0.10 : 0.14), lineWidth: 1)
        )
        .shadow(color: palette.cardShadow.opacity(1.5), radius: 18, x: 0, y: 8)
    }

    private func dateSelectorStrip(palette: ThemePalette) -> some View {
        HStack(spacing: 8) {
            ForEach(store.dateOptions) { option in
                let isSelected = store.selectedDateISO == option.isoDate
                Button {
                    Haptics.light()
                    withAnimation(.spring(response: 0.25, dampingFraction: 0.85)) {
                        store.selectedDateISO = option.isoDate
                    }
                } label: {
                    VStack(spacing: 2) {
                        Text(option.primaryLabel)
                            .font(.subheadline.weight(.bold))
                            .lineLimit(1)
                        Text(option.compactSubLabel)
                            .font(.caption2.monospacedDigit())
                            .lineLimit(1)
                            .minimumScaleFactor(0.78)
                            .opacity(isSelected ? 0.9 : 0.65)
                    }
                    .frame(maxWidth: .infinity)
                    .padding(.vertical, 10)
                    .background(
                        isSelected ? palette.accent : palette.surface,
                        in: RoundedRectangle(cornerRadius: 15, style: .continuous)
                    )
                    .foregroundStyle(isSelected ? palette.accentForeground : palette.textPrimary)
                    .overlay(
                        RoundedRectangle(cornerRadius: 15, style: .continuous)
                            .stroke(isSelected ? Color.clear : palette.border, lineWidth: 1)
                    )
                }
                .buttonStyle(.plain)
            }
        }
    }

    private func searchBar(palette: ThemePalette) -> some View {
        HStack(spacing: 8) {
            Image(systemName: "magnifyingglass")
                .font(.subheadline)
                .foregroundStyle(palette.textTertiary)
            TextField("搜索场馆名、行政区或订场小程序", text: $store.searchText)
                .font(.subheadline)
                .foregroundStyle(palette.textPrimary)
                .textInputAutocapitalization(.never)
                .autocorrectionDisabled()
            if !store.searchText.isEmpty {
                Button {
                    store.searchText = ""
                } label: {
                    Image(systemName: "xmark.circle.fill")
                        .font(.subheadline)
                        .foregroundStyle(palette.textTertiary)
                }
                .buttonStyle(.plain)
            }
        }
        .padding(.horizontal, 14)
        .padding(.vertical, 11)
        .background(palette.surface, in: RoundedRectangle(cornerRadius: 16, style: .continuous))
        .overlay(
            RoundedRectangle(cornerRadius: 16, style: .continuous)
                .stroke(palette.border, lineWidth: 1)
        )
    }

    private func filterChipsStrip(palette: ThemePalette) -> some View {
        ScrollView(.horizontal, showsIndicators: false) {
            HStack(spacing: 8) {
                filterChip(
                    title: "晚间 18–22",
                    systemImage: "moon.stars.fill",
                    isSelected: store.eveningOnly,
                    palette: palette
                ) {
                    Haptics.light()
                    withAnimation(.easeInOut(duration: 0.2)) {
                        store.eveningOnly.toggle()
                    }
                }

                filterChip(
                    title: "仅风雨室内",
                    systemImage: "cloud.rain.fill",
                    isSelected: store.indoorOnly,
                    palette: palette
                ) {
                    Haptics.light()
                    withAnimation(.easeInOut(duration: 0.2)) {
                        store.indoorOnly.toggle()
                    }
                }

                filterChip(
                    title: "仅看有空",
                    systemImage: "checkmark.circle.fill",
                    isSelected: store.filterMode == .availableOnly,
                    palette: palette
                ) {
                    Haptics.light()
                    withAnimation(.easeInOut(duration: 0.2)) {
                        store.filterMode = store.filterMode == .availableOnly ? .all : .availableOnly
                    }
                }

                Rectangle()
                    .fill(palette.border)
                    .frame(width: 1, height: 18)
                    .padding(.horizontal, 2)

                filterChip(
                    title: "全城",
                    systemImage: nil,
                    isSelected: store.selectedDistrict == nil,
                    palette: palette
                ) {
                    Haptics.light()
                    withAnimation(.easeInOut(duration: 0.2)) {
                        store.selectedDistrict = nil
                    }
                }

                ForEach(ShenzhenDistrict.allCases) { district in
                    filterChip(
                        title: district.rawValue,
                        systemImage: nil,
                        isSelected: store.selectedDistrict == district,
                        palette: palette
                    ) {
                        Haptics.light()
                        withAnimation(.easeInOut(duration: 0.2)) {
                            store.selectedDistrict = (store.selectedDistrict == district) ? nil : district
                        }
                    }
                }
            }
            .padding(.vertical, 1)
        }
    }

    private func filterChip(
        title: String,
        systemImage: String?,
        isSelected: Bool,
        palette: ThemePalette,
        action: @escaping () -> Void
    ) -> some View {
        Button(action: action) {
            HStack(spacing: 5) {
                if let systemImage {
                    Image(systemName: systemImage)
                        .font(.caption2.weight(.semibold))
                }
                Text(title)
                    .font(.caption.weight(.semibold))
            }
            .padding(.horizontal, 12)
            .padding(.vertical, 7)
            .background(
                isSelected ? palette.accentSoft : palette.surface,
                in: Capsule()
            )
            .foregroundStyle(isSelected ? palette.accent : palette.textSecondary)
            .overlay(
                Capsule().stroke(isSelected ? palette.accent.opacity(0.6) : palette.border, lineWidth: 1)
            )
        }
        .buttonStyle(.plain)
    }

    private func sectionHeader(title: String, count: Int, systemImage: String, palette: ThemePalette) -> some View {
        HStack(spacing: 6) {
            Image(systemName: systemImage)
                .font(.caption.weight(.bold))
                .foregroundStyle(palette.accent)
            Text(title)
                .font(.subheadline.weight(.bold))
                .foregroundStyle(palette.textPrimary)
            Text("\(count)")
                .font(.caption2.weight(.bold).monospacedDigit())
                .foregroundStyle(palette.textTertiary)
                .padding(.horizontal, 7)
                .padding(.vertical, 2)
                .background(palette.surfaceSecondary, in: Capsule())
            Spacer()
        }
        .padding(.top, 4)
        .padding(.horizontal, 2)
    }

    private func venueCard(venue: VenueSummary, palette: ThemePalette) -> some View {
        let meta = VenueDirectory.metadata(for: venue)
        let snap = store.daySnapshot(for: venue)
        let isFavorite = store.favoriteVenueIDs.contains(venue.id)

        return VStack(alignment: .leading, spacing: 12) {
            // Top row: Pin + Name + Badges + Quick Bell
            HStack(alignment: .top, spacing: 8) {
                Button {
                    Haptics.light()
                    withAnimation(.spring(response: 0.28, dampingFraction: 0.8)) {
                        store.toggleFavorite(venueID: venue.id)
                    }
                } label: {
                    Image(systemName: isFavorite ? "star.fill" : "star")
                        .font(.subheadline)
                        .foregroundStyle(isFavorite ? palette.warning : palette.textTertiary)
                        .frame(width: 28, height: 28)
                        .background(
                            isFavorite ? palette.warningSoft : palette.surfaceSecondary,
                            in: Circle()
                        )
                        .frame(width: 40, height: 40)
                        .contentShape(Rectangle())
                }
                .buttonStyle(.plain)
                .padding(-6)
                .accessibilityLabel(isFavorite ? "取消置顶" : "置顶常去场馆")

                VStack(alignment: .leading, spacing: 5) {
                    Text(venue.name)
                        .font(.body.weight(.bold))
                        .foregroundStyle(palette.textPrimary)
                        .lineLimit(1)

                    HStack(spacing: 6) {
                        Text(meta.district.rawValue)
                            .font(.caption2.weight(.semibold))
                            .padding(.horizontal, 7)
                            .padding(.vertical, 2.5)
                            .background(palette.surfaceSecondary, in: RoundedRectangle(cornerRadius: 6, style: .continuous))
                            .foregroundStyle(palette.textSecondary)

                        Text(meta.surfaceBadge)
                            .font(.caption2.weight(.semibold))
                            .padding(.horizontal, 7)
                            .padding(.vertical, 2.5)
                            .background(
                                meta.hasIndoorCourts ? palette.openSlotSoft : palette.surfaceSecondary,
                                in: RoundedRectangle(cornerRadius: 6, style: .continuous)
                            )
                            .foregroundStyle(meta.hasIndoorCourts ? palette.openSlot : palette.textSecondary)

                        if let mini = venue.bookingChannel.miniProgramName, !mini.isEmpty, mini != venue.id {
                            Text(mini)
                                .font(.caption2)
                                .foregroundStyle(palette.textTertiary)
                                .lineLimit(1)
                        }
                    }
                }

                Spacer(minLength: 4)

                HStack(spacing: 6) {
                    slotSummaryPill(
                        snap: snap,
                        isOffHours: store.bootstrap?.inspectionWindow.isOffHours == true,
                        palette: palette
                    )

                    Button {
                        Haptics.medium()
                        store.openCreateAlert(prefillVenueID: venue.id)
                    } label: {
                        Image(systemName: "bell.badge.fill")
                            .font(.caption.weight(.bold))
                            .foregroundStyle(palette.accent)
                            .frame(width: 30, height: 30)
                            .background(palette.accentSoft, in: Circle())
                            .frame(width: 40, height: 40)
                            .contentShape(Rectangle())
                    }
                    .buttonStyle(.plain)
                    .padding(-5)
                    .accessibilityLabel("为\(venue.name)新建盯场提醒")
                }
            }

            // Bottom row: Coalesced time chips + 4-bar Evening Radar (18-21)
            HStack(alignment: .bottom, spacing: 10) {
                if snap.previewBlocks.isEmpty {
                    let isOffHours = store.bootstrap?.inspectionWindow.isOffHours == true
                    let resumeTime = (venue.id == "xmty" || venue.id == "hmg" || venue.id == "lhty") ? "09:00" : "08:00"
                    Text(
                        isOffHours
                            ? "\(resumeTime) 恢复巡检 · 点右侧铃铛提前盯场"
                            : "当日暂无空位 · 点右侧铃铛放场秒推"
                    )
                        .font(.caption)
                        .foregroundStyle(palette.textTertiary)
                        .lineLimit(1)
                } else {
                    ScrollView(.horizontal, showsIndicators: false) {
                        HStack(spacing: 6) {
                            ForEach(snap.previewBlocks) { block in
                                HStack(spacing: 3) {
                                    if block.isPrimeEvening {
                                        Image(systemName: "sparkles")
                                            .font(.system(size: 9, weight: .bold))
                                    }
                                    Text(block.rangeLabel)
                                        .font(.caption.weight(.semibold).monospacedDigit())
                                        .lineLimit(1)
                                        .fixedSize(horizontal: true, vertical: false)
                                }
                                .padding(.horizontal, 9)
                                .padding(.vertical, 5)
                                .background(
                                    block.isPrimeEvening ? palette.accentSoft : palette.openSlotSoft,
                                    in: RoundedRectangle(cornerRadius: 9, style: .continuous)
                                )
                                .foregroundStyle(block.isPrimeEvening ? palette.accent : palette.openSlot)
                            }
                        }
                    }
                }

                Spacer(minLength: 4)

                eveningRadarBars(counts: snap.eveningHourCounts, palette: palette)
            }
        }
        .padding(14)
        .slamCard(palette: palette, cornerRadius: 20, highlighted: isFavorite && snap.hasPrimeEvening)
        .contentShape(RoundedRectangle(cornerRadius: 20, style: .continuous))
        .onTapGesture {
            Haptics.light()
            store.selectedVenueInitialDateISO = nil
            store.selectedVenue = venue
            Task { await store.refreshVenueDetail(venueID: venue.id) }
        }
        .accessibilityAddTraits(.isButton)
    }

    private func slotSummaryPill(snap: VenueDaySnapshot, isOffHours: Bool, palette: ThemePalette) -> some View {
        let text: String
        let fg: Color
        let bg: Color
        if snap.primeEveningBlockCount > 0 {
            text = "晚间 \(snap.primeEveningBlockCount) 空"
            fg = palette.accent
            bg = palette.accentSoft
        } else if snap.totalBlockCount > 0 {
            text = "白天 \(snap.totalBlockCount) 空"
            fg = palette.openSlot
            bg = palette.openSlotSoft
        } else if isOffHours {
            text = "休巡中"
            fg = palette.textTertiary
            bg = palette.surfaceSecondary
        } else {
            text = "暂无"
            fg = palette.textTertiary
            bg = palette.surfaceSecondary
        }

        return Text(text)
            .font(.caption2.weight(.bold).monospacedDigit())
            .lineLimit(1)
            .fixedSize(horizontal: true, vertical: false)
            .padding(.horizontal, 9)
            .padding(.vertical, 5)
            .background(bg, in: Capsule())
            .foregroundStyle(fg)
    }

    private func eveningRadarBars(counts: [Int], palette: ThemePalette) -> some View {
        let labels = ["18", "19", "20", "21"]
        return HStack(alignment: .bottom, spacing: 4) {
            ForEach(0 ..< min(4, counts.count), id: \.self) { idx in
                let cnt = counts[idx]
                let barHeight: CGFloat = cnt == 0 ? 5 : (cnt == 1 ? 11 : 17)
                VStack(spacing: 2) {
                    Capsule()
                        .fill(cnt > 0 ? palette.accent : palette.surfaceSecondary)
                        .frame(width: 7, height: barHeight)
                    Text(labels[idx])
                        .font(.system(size: 8.5, weight: .semibold).monospacedDigit())
                        .foregroundStyle(cnt > 0 ? palette.textSecondary : palette.textTertiary)
                }
            }
        }
        .accessibilityElement(children: .ignore)
        .accessibilityLabel("晚间18至21点空位指示")
    }

    private func loadingSkeleton(palette: ThemePalette) -> some View {
        VStack(spacing: 12) {
            ForEach(0 ..< 4, id: \.self) { _ in
                RoundedRectangle(cornerRadius: 20, style: .continuous)
                    .fill(palette.surface)
                    .frame(height: 108)
                    .overlay(ProgressView().tint(palette.accent))
                    .overlay(
                        RoundedRectangle(cornerRadius: 20, style: .continuous)
                            .stroke(palette.border, lineWidth: 1)
                    )
            }
        }
    }

    private func demandDiscoveryFooterCard(palette: ThemePalette) -> some View {
        VStack(alignment: .leading, spacing: 10) {
            VStack(alignment: .leading, spacing: 3) {
                Text("没找到你的城市或常去球场？")
                    .font(.subheadline.weight(.bold))
                    .foregroundStyle(palette.textPrimary)
                Text("支持提交其他城市网球场、羽毛球/匹克球馆接入需求，球友投票高优先排期上线。")
                    .font(.caption)
                    .foregroundStyle(palette.textSecondary)
            }

            HStack(spacing: 10) {
                Button {
                    Haptics.light()
                    cityDemandLaunch = CityDemandLaunchContext(initialSegment: .board)
                } label: {
                    Text(
                        store.developingDemandCount > 0
                            ? "查看进度（\(store.developingDemandCount) 项开发中）"
                            : "查看开通进度"
                    )
                    .font(.caption.weight(.bold))
                    .frame(maxWidth: .infinity)
                    .padding(.vertical, 10)
                    .background(palette.surfaceSecondary, in: RoundedRectangle(cornerRadius: 12, style: .continuous))
                    .foregroundStyle(palette.textPrimary)
                }
                .buttonStyle(.plain)

                Button {
                    Haptics.medium()
                    cityDemandLaunch = CityDemandLaunchContext(
                        initialSegment: .board,
                        openSubmitImmediately: true
                    )
                } label: {
                    Text("+ 提交新需求单")
                        .font(.caption.weight(.bold))
                        .frame(maxWidth: .infinity)
                        .padding(.vertical, 10)
                        .background(palette.accent, in: RoundedRectangle(cornerRadius: 12, style: .continuous))
                        .foregroundStyle(palette.accentForeground)
                }
                .buttonStyle(.plain)
            }
        }
        .padding(14)
        .slamCard(palette: palette, cornerRadius: 20)
        .padding(.top, 4)
    }

    private func emptyStateCard(palette: ThemePalette) -> some View {
        let trimmedSearch = store.searchText.trimmingCharacters(in: .whitespacesAndNewlines)
        return VStack(spacing: 12) {
            Image(systemName: "sportscourt")
                .font(.largeTitle)
                .foregroundStyle(palette.accent.opacity(0.75))
            Text(trimmedSearch.isEmpty ? "当前筛选条件下暂无匹配场馆" : "暂未收录「\(trimmedSearch)」")
                .font(.headline)
                .foregroundStyle(palette.textPrimary)
            Text(
                trimmedSearch.isEmpty
                    ? "可以切换日期、放宽筛选条件，或直接新建一条盯场规则等待退场放号。"
                    : "欢迎提交该城市或场馆的接入需求单，呼声越高越快排期上线！"
            )
                .font(.caption)
                .foregroundStyle(palette.textSecondary)
                .multilineTextAlignment(.center)

            HStack(spacing: 10) {
                Button("重置筛选") {
                    Haptics.light()
                    withAnimation {
                        store.eveningOnly = false
                        store.indoorOnly = false
                        store.selectedDistrict = nil
                        store.filterMode = .all
                        store.searchText = ""
                    }
                }
                .font(.subheadline.weight(.semibold))
                .padding(.horizontal, 16)
                .padding(.vertical, 10)
                .background(palette.surfaceSecondary, in: Capsule())
                .foregroundStyle(palette.textPrimary)

                if !trimmedSearch.isEmpty {
                    Button("提交该场馆需求") {
                        Haptics.medium()
                        cityDemandLaunch = CityDemandLaunchContext(
                            initialSegment: .board,
                            openSubmitImmediately: true,
                            initialSubmitPrefill: trimmedSearch
                        )
                    }
                    .font(.subheadline.weight(.bold))
                    .padding(.horizontal, 16)
                    .padding(.vertical, 10)
                    .background(palette.accent, in: Capsule())
                    .foregroundStyle(palette.accentForeground)
                } else {
                    Button("新建盯场") {
                        store.openCreateAlert()
                    }
                    .font(.subheadline.weight(.bold))
                    .padding(.horizontal, 16)
                    .padding(.vertical, 10)
                    .background(palette.accent, in: Capsule())
                    .foregroundStyle(palette.accentForeground)
                }
            }
            .buttonStyle(.plain)
            .padding(.top, 4)
        }
        .frame(maxWidth: .infinity)
        .padding(24)
        .slamCard(palette: palette)
    }
}
