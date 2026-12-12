import SwiftUI

struct CityDemandLaunchContext: Identifiable, Equatable {
    let id = UUID()
    let initialSegment: CityDemandSegment
    let openSubmitImmediately: Bool
    let initialSubmitPrefill: String

    init(
        initialSegment: CityDemandSegment = .switcher,
        openSubmitImmediately: Bool = false,
        initialSubmitPrefill: String = ""
    ) {
        self.initialSegment = initialSegment
        self.openSubmitImmediately = openSubmitImmediately
        self.initialSubmitPrefill = initialSubmitPrefill
    }
}

enum CityDemandSegment: String, CaseIterable, Identifiable {
    case switcher
    case board

    var id: String { rawValue }

    var label: String {
        switch self {
        case .switcher: return "切换已开通"
        case .board: return "需求公示与投票"
        }
    }
}

enum DemandBoardFilter: String, CaseIterable, Identifiable {
    case all
    case developing
    case evaluating
    case launched
    case mine

    var id: String { rawValue }

    var label: String {
        switch self {
        case .all: return "全部最热"
        case .developing: return "开发中"
        case .evaluating: return "评估中"
        case .launched: return "已上线"
        case .mine: return "我参与的"
        }
    }

    var statusParam: String? {
        switch self {
        case .developing: return "developing"
        case .evaluating: return "evaluating"
        case .launched: return "launched"
        case .all, .mine: return nil
        }
    }
}

struct CityDemandSheet: View {
    @ObservedObject var store: AppStore
    @ObservedObject var themeManager: ThemeManager
    @Environment(\.colorScheme) private var colorScheme
    @Environment(\.dismiss) private var dismiss

    @State private var segment: CityDemandSegment
    @State private var boardFilter: DemandBoardFilter = .all
    @State private var cityFilterCode: String?
    @State private var cityFilterLabel: String?
    @State private var sportFilterCode: String?
    @State private var selectedRequest: VenueRequestItem?
    @State private var showingSubmitSheet: Bool
    @State private var submitPrefillVenue: String

    init(
        store: AppStore,
        themeManager: ThemeManager,
        initialSegment: CityDemandSegment = .switcher,
        openSubmitImmediately: Bool = false,
        initialSubmitPrefill: String = ""
    ) {
        self.store = store
        self.themeManager = themeManager
        _segment = State(initialValue: initialSegment)
        _showingSubmitSheet = State(initialValue: openSubmitImmediately)
        _submitPrefillVenue = State(initialValue: initialSubmitPrefill)
    }

    var body: some View {
        let palette = themeManager.palette(for: colorScheme)

        NavigationStack {
            VStack(spacing: 0) {
                segmentBar(palette: palette)
                    .padding(.horizontal, 16)
                    .padding(.top, 8)
                    .padding(.bottom, 10)

                ScrollView {
                    VStack(alignment: .leading, spacing: 14) {
                        if segment == .switcher {
                            switcherContent(palette: palette)
                        } else {
                            boardContent(palette: palette)
                        }
                    }
                    .padding(.horizontal, 16)
                    .padding(.top, 4)
                    .padding(.bottom, 32)
                }
            }
            .background(palette.canvas.ignoresSafeArea())
            .navigationTitle("城市与场馆巡检")
            .navigationBarTitleDisplayMode(.inline)
            .toolbar {
                ToolbarItem(placement: .topBarLeading) {
                    Button("关闭") { dismiss() }
                        .font(.subheadline.weight(.medium))
                        .foregroundStyle(palette.textSecondary)
                }
                ToolbarItem(placement: .topBarTrailing) {
                    Button {
                        Haptics.light()
                        submitPrefillVenue = ""
                        showingSubmitSheet = true
                    } label: {
                        HStack(spacing: 3) {
                            Image(systemName: "plus")
                                .font(.caption.weight(.bold))
                            Text("提需求")
                                .font(.subheadline.weight(.semibold))
                        }
                        .foregroundStyle(palette.accent)
                    }
                }
            }
            .task {
                await reloadBoard()
            }
            .sheet(item: $selectedRequest) { item in
                VenueRequestDetailSheet(
                    initialRequest: item,
                    store: store,
                    themeManager: themeManager
                )
                .preferredColorScheme(themeManager.appearance.preferredColorScheme)
            }
            .sheet(isPresented: $showingSubmitSheet) {
                SubmitVenueRequestSheet(
                    store: store,
                    themeManager: themeManager,
                    prefillVenueName: submitPrefillVenue,
                    onJumpToExisting: { existingID in
                        showingSubmitSheet = false
                        segment = .board
                        Task {
                            if let loaded = await store.loadDemandDetail(id: existingID) {
                                selectedRequest = loaded
                            }
                        }
                    },
                    onSubmitted: { created in
                        showingSubmitSheet = false
                        segment = .board
                        boardFilter = .mine
                        selectedRequest = created
                        Task { await reloadBoard() }
                    }
                )
                .preferredColorScheme(themeManager.appearance.preferredColorScheme)
            }
        }
    }

    private func segmentBar(palette: ThemePalette) -> some View {
        HStack(spacing: 6) {
            ForEach(CityDemandSegment.allCases) { item in
                let isSelected = segment == item
                Button {
                    Haptics.light()
                    withAnimation(.easeInOut(duration: 0.18)) {
                        segment = item
                    }
                    if item == .board {
                        Task { await reloadBoard() }
                    }
                } label: {
                    HStack(spacing: 5) {
                        Text(item.label)
                            .font(.subheadline.weight(.bold))
                            .lineLimit(1)
                        if item == .board, let total = store.demandSummary?.totalApproved, total > 0 {
                            Text("\(total)")
                                .font(.caption2.weight(.bold).monospacedDigit())
                                .padding(.horizontal, 6)
                                .padding(.vertical, 2)
                                .background(
                                    isSelected ? Color.white.opacity(0.22) : palette.surfaceSecondary,
                                    in: Capsule()
                                )
                        }
                    }
                    .frame(maxWidth: .infinity)
                    .padding(.vertical, 9)
                    .background(
                        isSelected ? palette.accent : Color.clear,
                        in: RoundedRectangle(cornerRadius: 12, style: .continuous)
                    )
                    .foregroundStyle(isSelected ? palette.accentForeground : palette.textSecondary)
                }
                .buttonStyle(.plain)
            }
        }
        .padding(4)
        .background(palette.surface, in: RoundedRectangle(cornerRadius: 15, style: .continuous))
        .overlay(
            RoundedRectangle(cornerRadius: 15, style: .continuous)
                .stroke(palette.border, lineWidth: 1)
        )
    }

    private func switcherContent(palette: ThemePalette) -> some View {
        let activeEntries = store.catalog?.activeEntries ?? [.shenzhenTennis]
        let upcomingEntries = store.catalog?.upcomingEntries ?? []

        return VStack(alignment: .leading, spacing: 16) {
            VStack(alignment: .leading, spacing: 10) {
                HStack {
                    Text("已开通实时巡检")
                        .font(.subheadline.weight(.bold))
                        .foregroundStyle(palette.textPrimary)
                    Spacer()
                    Text("点击立即切换找场")
                        .font(.caption2)
                        .foregroundStyle(palette.textTertiary)
                }

                ForEach(activeEntries) { entry in
                    let isCurrent = entry.cityCode == store.activeCatalogSelection.cityCode
                        && entry.sportType == store.activeCatalogSelection.sportType
                    Button {
                        Haptics.medium()
                        Task {
                            await store.selectCitySport(cityCode: entry.cityCode, sportType: entry.sportType)
                            dismiss()
                        }
                    } label: {
                        HStack(spacing: 12) {
                            Text(entry.emoji)
                                .font(.title2)
                                .frame(width: 44, height: 44)
                                .background(palette.accentSoft, in: RoundedRectangle(cornerRadius: 13, style: .continuous))

                            VStack(alignment: .leading, spacing: 3) {
                                HStack(spacing: 6) {
                                    Text(entry.pillLabel)
                                        .font(.headline.weight(.bold))
                                        .foregroundStyle(palette.textPrimary)
                                    if isCurrent {
                                        Text("当前使用")
                                            .font(.caption2.weight(.bold))
                                            .padding(.horizontal, 7)
                                            .padding(.vertical, 2)
                                            .background(palette.accent, in: Capsule())
                                            .foregroundStyle(palette.accentForeground)
                                    }
                                }
                                Text("\(entry.venueCount) 个场馆 · \(entry.subtitle)")
                                    .font(.caption)
                                    .foregroundStyle(palette.textSecondary)
                                    .lineLimit(1)
                            }
                            Spacer()
                            Image(systemName: isCurrent ? "checkmark.circle.fill" : "chevron.right")
                                .font(.subheadline.weight(.bold))
                                .foregroundStyle(isCurrent ? palette.accent : palette.textTertiary)
                        }
                        .padding(14)
                        .background(palette.surface, in: RoundedRectangle(cornerRadius: 18, style: .continuous))
                        .overlay(
                            RoundedRectangle(cornerRadius: 18, style: .continuous)
                                .stroke(isCurrent ? palette.accent : palette.border, lineWidth: isCurrent ? 1.5 : 1)
                        )
                    }
                    .buttonStyle(.plain)
                }
            }

            if !upcomingEntries.isEmpty {
                VStack(alignment: .leading, spacing: 10) {
                    HStack {
                        Text("筹备与投票中（按呼声排期）")
                            .font(.subheadline.weight(.bold))
                            .foregroundStyle(palette.textPrimary)
                        Spacer()
                        Text("点击直达投票页")
                            .font(.caption2)
                            .foregroundStyle(palette.textTertiary)
                    }

                    ForEach(upcomingEntries) { item in
                        Button {
                            Haptics.light()
                            cityFilterCode = item.cityCode
                            cityFilterLabel = "\(item.cityName) · \(item.sportName)"
                            sportFilterCode = item.sportType
                            boardFilter = .all
                            withAnimation(.easeInOut(duration: 0.18)) {
                                segment = .board
                            }
                            Task { await reloadBoard() }
                        } label: {
                            HStack(spacing: 12) {
                                Text(item.emoji)
                                    .font(.title3)
                                    .frame(width: 40, height: 40)
                                    .background(palette.surfaceSecondary, in: RoundedRectangle(cornerRadius: 12, style: .continuous))

                                VStack(alignment: .leading, spacing: 3) {
                                    HStack(spacing: 6) {
                                        Text("\(item.cityName) · \(item.sportName)")
                                            .font(.subheadline.weight(.bold))
                                            .foregroundStyle(palette.textPrimary)
                                        statusBadge(status: item.status, palette: palette)
                                    }
                                    Text("\(item.requestCount) 个场馆需求 · \(item.totalVotes) 票催更")
                                        .font(.caption.monospacedDigit())
                                        .foregroundStyle(palette.textSecondary)
                                }
                                Spacer()
                                HStack(spacing: 3) {
                                    Text("去投票")
                                        .font(.caption.weight(.bold))
                                    Image(systemName: "chevron.right")
                                        .font(.caption2.weight(.bold))
                                }
                                .foregroundStyle(palette.accent)
                            }
                            .padding(13)
                            .background(palette.surface, in: RoundedRectangle(cornerRadius: 16, style: .continuous))
                            .overlay(
                                RoundedRectangle(cornerRadius: 16, style: .continuous)
                                    .stroke(palette.border, lineWidth: 1)
                            )
                        }
                        .buttonStyle(.plain)
                    }
                }
            }

            // Clear CTA to submit any new city/sport/venue
            VStack(alignment: .leading, spacing: 10) {
                HStack(spacing: 10) {
                    Image(systemName: "map.fill")
                        .font(.title3)
                        .foregroundStyle(palette.accent)
                        .frame(width: 38, height: 38)
                        .background(palette.accentSoft, in: RoundedRectangle(cornerRadius: 11, style: .continuous))
                    VStack(alignment: .leading, spacing: 2) {
                        Text("想要开通其他城市或运动场地？")
                            .font(.subheadline.weight(.bold))
                            .foregroundStyle(palette.textPrimary)
                        Text("支持网球、羽毛球、匹克球等场馆需求单，球友投票高优先接入")
                            .font(.caption)
                            .foregroundStyle(palette.textSecondary)
                    }
                }

                Button {
                    Haptics.medium()
                    submitPrefillVenue = ""
                    showingSubmitSheet = true
                } label: {
                    HStack(spacing: 6) {
                        Image(systemName: "plus.circle.fill")
                            .font(.subheadline.weight(.bold))
                        Text("提交新城市 / 场馆需求单")
                            .font(.subheadline.weight(.bold))
                    }
                    .frame(maxWidth: .infinity)
                    .padding(.vertical, 12)
                    .background(palette.accent, in: RoundedRectangle(cornerRadius: 14, style: .continuous))
                    .foregroundStyle(palette.accentForeground)
                }
                .buttonStyle(.plain)
            }
            .padding(14)
            .slamCard(palette: palette, cornerRadius: 18)
        }
    }

    private func boardContent(palette: ThemePalette) -> some View {
        VStack(alignment: .leading, spacing: 12) {
            // 3-step visual flow guide so users immediately understand the loop
            HStack(spacing: 6) {
                flowStep(num: "1", title: "提需求", sub: "填城市和球场", palette: palette)
                Image(systemName: "arrow.right")
                    .font(.caption2.weight(.bold))
                    .foregroundStyle(palette.textTertiary)
                flowStep(num: "2", title: "+1 投票", sub: "呼声高优先接", palette: palette)
                Image(systemName: "arrow.right")
                    .font(.caption2.weight(.bold))
                    .foregroundStyle(palette.textTertiary)
                flowStep(num: "3", title: "公示上线", sub: "进度透明追踪", palette: palette)
            }
            .padding(12)
            .background(palette.surface, in: RoundedRectangle(cornerRadius: 16, style: .continuous))
            .overlay(
                RoundedRectangle(cornerRadius: 16, style: .continuous)
                    .stroke(palette.border, lineWidth: 1)
            )

            // Active city/sport filter chip (if navigated from upcoming city row)
            if let label = cityFilterLabel {
                HStack(spacing: 8) {
                    Text("当前筛选：\(label)")
                        .font(.caption.weight(.semibold))
                        .foregroundStyle(palette.accent)
                    Spacer()
                    Button("显示全部城市") {
                        Haptics.light()
                        cityFilterCode = nil
                        cityFilterLabel = nil
                        sportFilterCode = nil
                        Task { await reloadBoard() }
                    }
                    .font(.caption.weight(.bold))
                    .foregroundStyle(palette.accent)
                }
                .padding(.horizontal, 12)
                .padding(.vertical, 8)
                .background(palette.accentSoft, in: RoundedRectangle(cornerRadius: 12, style: .continuous))
            }

            // Status filter chips
            ScrollView(.horizontal, showsIndicators: false) {
                HStack(spacing: 8) {
                    ForEach(DemandBoardFilter.allCases) { filter in
                        let isSelected = boardFilter == filter
                        Button {
                            Haptics.light()
                            boardFilter = filter
                            Task { await reloadBoard() }
                        } label: {
                            Text(filter.label)
                                .font(.caption.weight(.semibold))
                                .padding(.horizontal, 12)
                                .padding(.vertical, 7)
                                .background(
                                    isSelected ? palette.accent : palette.surface,
                                    in: Capsule()
                                )
                                .foregroundStyle(isSelected ? palette.accentForeground : palette.textSecondary)
                                .overlay(
                                    Capsule().stroke(isSelected ? Color.clear : palette.border, lineWidth: 1)
                                )
                        }
                        .buttonStyle(.plain)
                    }
                }
            }

            if store.isLoadingDemandRequests && store.demandRequests.isEmpty {
                HStack(spacing: 10) {
                    ProgressView()
                    Text("正在加载场馆需求公示榜...")
                        .font(.caption)
                        .foregroundStyle(palette.textSecondary)
                }
                .frame(maxWidth: .infinity)
                .padding(.vertical, 32)
            } else if store.demandRequests.isEmpty {
                VStack(spacing: 10) {
                    Image(systemName: "tray")
                        .font(.title2)
                        .foregroundStyle(palette.textTertiary)
                    Text(boardFilter == .mine ? "你还没有提交或投票过的需求单" : "当前筛选下暂无需求单")
                        .font(.subheadline.weight(.semibold))
                        .foregroundStyle(palette.textPrimary)
                    Button("提交一条新场馆需求") {
                        submitPrefillVenue = ""
                        showingSubmitSheet = true
                    }
                    .font(.caption.weight(.bold))
                    .padding(.horizontal, 14)
                    .padding(.vertical, 8)
                    .background(palette.accent, in: Capsule())
                    .foregroundStyle(palette.accentForeground)
                }
                .frame(maxWidth: .infinity)
                .padding(.vertical, 32)
                .slamCard(palette: palette, cornerRadius: 18)
            } else {
                ForEach(store.demandRequests) { item in
                    demandCard(item: item, palette: palette)
                }
            }
        }
    }

    private func flowStep(num: String, title: String, sub: String, palette: ThemePalette) -> some View {
        VStack(spacing: 2) {
            Text("①②③".map(String.init)[(Int(num) ?? 1) - 1] + " " + title)
                .font(.caption.weight(.bold))
                .foregroundStyle(palette.textPrimary)
                .lineLimit(1)
            Text(sub)
                .font(.caption2)
                .foregroundStyle(palette.textTertiary)
                .lineLimit(1)
        }
        .frame(maxWidth: .infinity)
    }

    private func demandCard(item: VenueRequestItem, palette: ThemePalette) -> some View {
        VStack(alignment: .leading, spacing: 10) {
            HStack(alignment: .top, spacing: 10) {
                Button {
                    Haptics.light()
                    selectedRequest = item
                } label: {
                    VStack(alignment: .leading, spacing: 5) {
                        HStack(spacing: 6) {
                            Text(item.cityName)
                                .font(.caption2.weight(.semibold))
                                .padding(.horizontal, 7)
                                .padding(.vertical, 3)
                                .background(palette.surfaceSecondary, in: RoundedRectangle(cornerRadius: 6, style: .continuous))
                                .foregroundStyle(palette.textSecondary)

                            Text("\(item.sportEmoji) \(item.sportName)")
                                .font(.caption2.weight(.semibold))
                                .padding(.horizontal, 7)
                                .padding(.vertical, 3)
                                .background(palette.surfaceSecondary, in: RoundedRectangle(cornerRadius: 6, style: .continuous))
                                .foregroundStyle(palette.textSecondary)

                            if item.isPendingReview {
                                Text("审核中 · 仅你可见")
                                    .font(.caption2.weight(.bold))
                                    .padding(.horizontal, 7)
                                    .padding(.vertical, 3)
                                    .background(palette.warning.opacity(0.16), in: Capsule())
                                    .foregroundStyle(palette.warning)
                            } else {
                                statusBadge(status: item.status, palette: palette)
                            }
                        }

                        Text(item.venueName)
                            .font(.subheadline.weight(.bold))
                            .foregroundStyle(palette.textPrimary)
                            .multilineTextAlignment(.leading)
                    }
                    .frame(maxWidth: .infinity, alignment: .leading)
                }
                .buttonStyle(.plain)

                // Tactile +1 Upvote Button
                Button {
                    Haptics.medium()
                    Task { _ = await store.toggleDemandVote(id: item.id) }
                } label: {
                    VStack(spacing: 2) {
                        Image(systemName: item.myVoted ? "arrowtriangle.up.fill" : "arrowtriangle.up")
                            .font(.caption2.weight(.bold))
                        Text("\(item.voteCount)")
                            .font(.subheadline.weight(.bold).monospacedDigit())
                    }
                    .frame(minWidth: 52, minHeight: 48)
                    .background(
                        item.myVoted ? palette.accent : palette.surfaceSecondary,
                        in: RoundedRectangle(cornerRadius: 13, style: .continuous)
                    )
                    .foregroundStyle(item.myVoted ? palette.accentForeground : palette.textPrimary)
                    .overlay(
                        RoundedRectangle(cornerRadius: 13, style: .continuous)
                            .stroke(item.myVoted ? Color.clear : palette.border, lineWidth: 1)
                    )
                }
                .buttonStyle(.plain)
                .disabled(store.inFlightDemandVotes.contains(item.id))
            }

            if !item.latestUpdate.isEmpty {
                HStack(alignment: .top, spacing: 6) {
                    Image(systemName: "megaphone.fill")
                        .font(.caption2)
                        .foregroundStyle(palette.accent)
                        .padding(.top, 2)
                    Text(item.latestUpdate)
                        .font(.caption)
                        .foregroundStyle(palette.textSecondary)
                        .lineLimit(2)
                }
                .padding(10)
                .frame(maxWidth: .infinity, alignment: .leading)
                .background(palette.canvas, in: RoundedRectangle(cornerRadius: 11, style: .continuous))
            }

            Button {
                Haptics.light()
                selectedRequest = item
            } label: {
                HStack {
                    Text(item.myVoted ? "已 +1 投票 · 支持快捷标签表态" : "点击查看 4 阶段进度与官方播报")
                        .font(.caption2)
                        .foregroundStyle(palette.textTertiary)
                    Spacer()
                    HStack(spacing: 3) {
                        Text("进度详情")
                            .font(.caption.weight(.bold))
                        Image(systemName: "chevron.right")
                            .font(.caption2.weight(.bold))
                    }
                    .foregroundStyle(palette.accent)
                }
            }
            .buttonStyle(.plain)
        }
        .padding(14)
        .slamCard(palette: palette, cornerRadius: 18)
    }

    private func reloadBoard() async {
        await store.loadDemandRequests(
            status: boardFilter.statusParam,
            city: cityFilterCode,
            sport: sportFilterCode,
            mine: boardFilter == .mine,
            query: nil
        )
    }
}

private func statusBadge(status: String, palette: ThemePalette) -> some View {
    let (label, color): (String, Color) = {
        switch status {
        case "developing": return ("开发中", palette.accent)
        case "evaluating": return ("评估中", palette.warning)
        case "launched": return ("已上线", palette.openSlot)
        case "declined": return ("暂不接入", palette.textTertiary)
        default: return ("已收录", palette.textSecondary)
        }
    }()
    return Text(label)
        .font(.caption2.weight(.bold))
        .padding(.horizontal, 7)
        .padding(.vertical, 3)
        .background(color.opacity(0.16), in: Capsule())
        .foregroundStyle(color)
}

// MARK: - Request Detail & 4-Stage Progress Sheet (Mode A Zero-Redline + Guideline 1.2 Safeguards)

struct VenueRequestDetailSheet: View {
    let initialRequest: VenueRequestItem
    @ObservedObject var store: AppStore
    @ObservedObject var themeManager: ThemeManager
    @Environment(\.colorScheme) private var colorScheme
    @Environment(\.dismiss) private var dismiss

    @State private var detail: VenueRequestItem
    @State private var showingNoteEditor = false
    @State private var privateNoteDraft = ""
    @State private var isSubmittingNote = false
    @State private var showingReportDialog = false
    @State private var showingBlockConfirm = false

    init(initialRequest: VenueRequestItem, store: AppStore, themeManager: ThemeManager) {
        self.initialRequest = initialRequest
        self.store = store
        self.themeManager = themeManager
        _detail = State(initialValue: initialRequest)
    }

    var body: some View {
        let palette = themeManager.palette(for: colorScheme)
        let quickTags = store.catalog?.quickTags ?? QuickReactionTag.defaults

        NavigationStack {
            ScrollView {
                VStack(alignment: .leading, spacing: 14) {
                    // Header Card + Upvote + 4-Stage Progress Stepper
                    VStack(alignment: .leading, spacing: 14) {
                        HStack(alignment: .top, spacing: 12) {
                            VStack(alignment: .leading, spacing: 6) {
                                HStack(spacing: 6) {
                                    Text(detail.cityName)
                                        .font(.caption2.weight(.semibold))
                                        .padding(.horizontal, 7)
                                        .padding(.vertical, 3)
                                        .background(palette.surfaceSecondary, in: RoundedRectangle(cornerRadius: 6, style: .continuous))
                                        .foregroundStyle(palette.textSecondary)
                                    Text("\(detail.sportEmoji) \(detail.sportName)")
                                        .font(.caption2.weight(.semibold))
                                        .padding(.horizontal, 7)
                                        .padding(.vertical, 3)
                                        .background(palette.surfaceSecondary, in: RoundedRectangle(cornerRadius: 6, style: .continuous))
                                        .foregroundStyle(palette.textSecondary)
                                    statusBadge(status: detail.status, palette: palette)
                                }
                                Text(detail.venueName)
                                    .font(.title3.weight(.bold))
                                    .foregroundStyle(palette.textPrimary)
                            }
                            Spacer()
                            Button {
                                Haptics.medium()
                                Task {
                                    if let res = await store.toggleDemandVote(id: detail.id) {
                                        detail = detail.updatingVote(myVoted: res.myVoted, voteCount: res.voteCount)
                                    }
                                }
                            } label: {
                                VStack(spacing: 2) {
                                    Text("▲ \(detail.voteCount)")
                                        .font(.subheadline.weight(.bold).monospacedDigit())
                                    Text(detail.myVoted ? "已顶" : "+1 催更")
                                        .font(.caption2.weight(.semibold))
                                }
                                .padding(.horizontal, 12)
                                .padding(.vertical, 8)
                                .background(
                                    detail.myVoted ? palette.accent : palette.surfaceSecondary,
                                    in: RoundedRectangle(cornerRadius: 13, style: .continuous)
                                )
                                .foregroundStyle(detail.myVoted ? palette.accentForeground : palette.textPrimary)
                            }
                            .buttonStyle(.plain)
                        }

                        if detail.isPendingReview {
                            Text("该需求单目前仅对你可见，管理员核实并标准化场馆名称后会进入全站公示榜供更多球友投票。")
                                .font(.caption)
                                .foregroundStyle(palette.warning)
                                .padding(10)
                                .frame(maxWidth: .infinity, alignment: .leading)
                                .background(palette.warning.opacity(0.12), in: RoundedRectangle(cornerRadius: 12, style: .continuous))
                        }

                        Divider().overlay(palette.border)

                        // 4-stage visual stepper
                        HStack(spacing: 6) {
                            let stages = ["已收录", "评估中", "开发中", "已上线"]
                            ForEach(Array(stages.enumerated()), id: \.offset) { idx, label in
                                let reached = (idx + 1) <= detail.progressStageIndex
                                VStack(spacing: 5) {
                                    Capsule()
                                        .fill(reached ? palette.accent : palette.border)
                                        .frame(height: 6)
                                    Text(label)
                                        .font(.caption2.weight(reached ? .bold : .medium))
                                        .foregroundStyle(reached ? palette.textPrimary : palette.textTertiary)
                                }
                                .frame(maxWidth: .infinity)
                            }
                        }
                    }
                    .padding(16)
                    .slamCard(palette: palette, cornerRadius: 20)

                    // Official Progress Timeline
                    VStack(alignment: .leading, spacing: 10) {
                        Label("官方接入进展时间线", systemImage: "megaphone.fill")
                            .font(.subheadline.weight(.bold))
                            .foregroundStyle(palette.textPrimary)

                        let timeline = detail.timeline ?? []
                        if timeline.isEmpty {
                            Text(detail.latestUpdate.isEmpty ? "已收录，等待进入排期评估。" : detail.latestUpdate)
                                .font(.caption)
                                .foregroundStyle(palette.textSecondary)
                        } else {
                            ForEach(Array(timeline.enumerated()), id: \.offset) { idx, entry in
                                HStack(alignment: .top, spacing: 10) {
                                    Text(entry.date)
                                        .font(.caption2.weight(.bold).monospacedDigit())
                                        .padding(.horizontal, 7)
                                        .padding(.vertical, 3)
                                        .background(palette.surfaceSecondary, in: RoundedRectangle(cornerRadius: 6, style: .continuous))
                                        .foregroundStyle(idx == 0 ? palette.accent : palette.textTertiary)
                                    Text(entry.text)
                                        .font(.caption)
                                        .foregroundStyle(idx == 0 ? palette.textPrimary : palette.textSecondary)
                                        .frame(maxWidth: .infinity, alignment: .leading)
                                }
                            }
                        }
                    }
                    .padding(16)
                    .slamCard(palette: palette, cornerRadius: 20)

                    // Mode A: Structured Quick Reaction Tags (Zero-Redline interactive engagement!)
                    VStack(alignment: .leading, spacing: 10) {
                        HStack {
                            Label("球友诉求快捷表态", systemImage: "hand.thumbsup.fill")
                                .font(.subheadline.weight(.bold))
                                .foregroundStyle(palette.textPrimary)
                            Spacer()
                            Text("可多选")
                                .font(.caption2)
                                .foregroundStyle(palette.textTertiary)
                        }
                        Text("轻点你最关心的场景标签，帮助我们判断优先适配哪些时段与场地类型：")
                            .font(.caption)
                            .foregroundStyle(palette.textSecondary)

                        LazyVGrid(columns: [GridItem(.flexible()), GridItem(.flexible())], spacing: 8) {
                            ForEach(quickTags) { tag in
                                let active = detail.myTags.contains(tag.code)
                                let count = detail.tagCounts[tag.code] ?? 0
                                Button {
                                    Haptics.light()
                                    Task {
                                        if let res = await store.toggleDemandTag(id: detail.id, tagCode: tag.code) {
                                            detail = detail.updatingTags(tagCounts: res.tagCounts, myTags: res.myTags)
                                        }
                                    }
                                } label: {
                                    HStack(spacing: 6) {
                                        Image(systemName: tag.sfSymbol)
                                            .font(.caption2.weight(.bold))
                                        Text(tag.label)
                                            .font(.caption.weight(.semibold))
                                            .lineLimit(1)
                                            .minimumScaleFactor(0.82)
                                        Spacer(minLength: 2)
                                        Text("\(count)")
                                            .font(.caption2.weight(.bold).monospacedDigit())
                                            .opacity(0.85)
                                    }
                                    .padding(.horizontal, 10)
                                    .padding(.vertical, 10)
                                    .background(
                                        active ? palette.accent : palette.surfaceSecondary,
                                        in: RoundedRectangle(cornerRadius: 12, style: .continuous)
                                    )
                                    .foregroundStyle(active ? palette.accentForeground : palette.textPrimary)
                                }
                                .buttonStyle(.plain)
                            }
                        }
                    }
                    .padding(16)
                    .slamCard(palette: palette, cornerRadius: 20)

                    // Private Developer-Only Booking Tip Supplement
                    VStack(alignment: .leading, spacing: 10) {
                        HStack {
                            Label("私密补充订场线索", systemImage: "lock.fill")
                                .font(.subheadline.weight(.bold))
                                .foregroundStyle(palette.textPrimary)
                            Spacer()
                            Text("仅开发者可见")
                                .font(.caption2.weight(.semibold))
                                .foregroundStyle(palette.textTertiary)
                        }
                        Text("知道该球馆的微信订场小程序名或放号时间？点下方私密补充，不会在公屏公开展示。")
                            .font(.caption)
                            .foregroundStyle(palette.textSecondary)

                        if let myNotes = detail.privateBookingNotes, !myNotes.isEmpty {
                            Text("你提交的私密备注：\(myNotes)")
                                .font(.caption)
                                .foregroundStyle(palette.textSecondary)
                                .padding(10)
                                .frame(maxWidth: .infinity, alignment: .leading)
                                .background(palette.canvas, in: RoundedRectangle(cornerRadius: 10, style: .continuous))
                        }

                        if showingNoteEditor {
                            TextField("例：微信搜「群体通」，每天 09:00 放第 7 天场", text: $privateNoteDraft, axis: .vertical)
                                .lineLimit(2 ... 4)
                                .font(.subheadline)
                                .padding(10)
                                .background(palette.canvas, in: RoundedRectangle(cornerRadius: 12, style: .continuous))
                                .overlay(
                                    RoundedRectangle(cornerRadius: 12, style: .continuous)
                                        .stroke(palette.border, lineWidth: 1)
                                )
                            HStack(spacing: 10) {
                                Button("取消") {
                                    showingNoteEditor = false
                                    privateNoteDraft = ""
                                }
                                .font(.caption.weight(.semibold))
                                .foregroundStyle(palette.textSecondary)

                                Spacer()

                                Button {
                                    let text = privateNoteDraft.trimmingCharacters(in: .whitespacesAndNewlines)
                                    guard !text.isEmpty else { return }
                                    isSubmittingNote = true
                                    Task {
                                        let ok = await store.submitDemandPrivateNote(id: detail.id, noteText: text)
                                        isSubmittingNote = false
                                        if ok {
                                            privateNoteDraft = ""
                                            showingNoteEditor = false
                                        }
                                    }
                                } label: {
                                    if isSubmittingNote {
                                        ProgressView().tint(palette.accentForeground)
                                    } else {
                                        Text("发送给开发者")
                                            .font(.caption.weight(.bold))
                                    }
                                }
                                .padding(.horizontal, 14)
                                .padding(.vertical, 8)
                                .background(palette.accent, in: Capsule())
                                .foregroundStyle(palette.accentForeground)
                                .disabled(isSubmittingNote || privateNoteDraft.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty)
                            }
                        } else {
                            Button {
                                Haptics.light()
                                showingNoteEditor = true
                            } label: {
                                HStack(spacing: 6) {
                                    Image(systemName: "square.and.pencil")
                                        .font(.caption.weight(.bold))
                                    Text("补充订场小程序 / 放号规律")
                                        .font(.caption.weight(.bold))
                                }
                                .frame(maxWidth: .infinity)
                                .padding(.vertical, 10)
                                .background(palette.surfaceSecondary, in: RoundedRectangle(cornerRadius: 12, style: .continuous))
                                .foregroundStyle(palette.accent)
                            }
                            .buttonStyle(.plain)
                        }
                    }
                    .padding(16)
                    .slamCard(palette: palette, cornerRadius: 20)
                }
                .padding(.horizontal, 16)
                .padding(.vertical, 12)
            }
            .background(palette.canvas.ignoresSafeArea())
            .navigationTitle("需求单详情")
            .navigationBarTitleDisplayMode(.inline)
            .toolbar {
                ToolbarItem(placement: .topBarLeading) {
                    Button("返回") { dismiss() }
                        .font(.subheadline.weight(.medium))
                        .foregroundStyle(palette.textSecondary)
                }
                ToolbarItem(placement: .topBarTrailing) {
                    Menu {
                        Button(role: .destructive) {
                            showingReportDialog = true
                        } label: {
                            Label("举报此需求单", systemImage: "flag")
                        }
                        if detail.canBlockSubmitter, detail.submitterRef != nil {
                            Button(role: .destructive) {
                                showingBlockConfirm = true
                            } label: {
                                Label("屏蔽该提交者", systemImage: "hand.raised")
                            }
                        }
                    } label: {
                        Image(systemName: "ellipsis.circle")
                            .font(.subheadline.weight(.semibold))
                            .foregroundStyle(palette.textSecondary)
                    }
                }
            }
            .task {
                if let fresh = await store.loadDemandDetail(id: detail.id) {
                    detail = fresh
                }
            }
            .confirmationDialog("选择举报原因（我们将在 24 小时内核查处理）", isPresented: $showingReportDialog, titleVisibility: .visible) {
                Button("重复需求单") { submitReport("duplicate") }
                Button("垃圾广告或推广信息", role: .destructive) { submitReport("spam_ad") }
                Button("场馆信息不实") { submitReport("incorrect_info") }
                Button("不当或违规内容", role: .destructive) { submitReport("inappropriate") }
                Button("取消", role: .cancel) {}
            }
            .alert("屏蔽该提交者？", isPresented: $showingBlockConfirm) {
                Button("确认屏蔽并立即隐藏", role: .destructive) {
                    if let ref = detail.submitterRef {
                        Task {
                            let ok = await store.blockDemandSubmitter(userID: ref)
                            if ok { dismiss() }
                        }
                    }
                }
                Button("取消", role: .cancel) {}
            } message: {
                Text("屏蔽后，该用户提交的所有需求单将立即从你的公示榜中隐藏。")
            }
        }
    }

    private func submitReport(_ reason: String) {
        Task { _ = await store.reportDemandRequest(id: detail.id, reason: reason) }
    }
}

// MARK: - Guided Submit Venue Request Sheet (With Live Duplicate Detection)

struct SubmitVenueRequestSheet: View {
    @ObservedObject var store: AppStore
    @ObservedObject var themeManager: ThemeManager
    let prefillVenueName: String
    let onJumpToExisting: (String) -> Void
    let onSubmitted: (VenueRequestItem) -> Void

    @Environment(\.colorScheme) private var colorScheme
    @Environment(\.dismiss) private var dismiss

    @State private var selectedCityName: String = "广州"
    @State private var customCityInput: String = ""
    @State private var useCustomCity = false
    @State private var selectedSportType: String = "tennis"
    @State private var venueName: String = ""
    @State private var privateBookingNotes: String = ""
    @State private var similarMatches: [SimilarVenueRequestMatch] = []
    @State private var similarTask: Task<Void, Never>?
    @State private var isSubmitting = false

    private var effectiveCityName: String {
        useCustomCity ? customCityInput.trimmingCharacters(in: .whitespacesAndNewlines) : selectedCityName
    }

    private var canSubmit: Bool {
        !isSubmitting
            && effectiveCityName.count >= 2
            && venueName.trimmingCharacters(in: .whitespacesAndNewlines).count >= 2
    }

    var body: some View {
        let palette = themeManager.palette(for: colorScheme)
        let popularCities = store.catalog?.popularCities ?? [
            PopularCity(code: "shenzhen", name: "深圳"),
            PopularCity(code: "guangzhou", name: "广州"),
            PopularCity(code: "shanghai", name: "上海"),
            PopularCity(code: "beijing", name: "北京"),
            PopularCity(code: "hangzhou", name: "杭州"),
            PopularCity(code: "chengdu", name: "成都"),
        ]
        let sports = store.catalog?.supportedSports ?? [
            SupportedSport(code: "tennis", name: "网球", emoji: "🎾"),
            SupportedSport(code: "badminton", name: "羽毛球", emoji: "🏸"),
            SupportedSport(code: "pickleball", name: "匹克球", emoji: "🏓"),
            SupportedSport(code: "other", name: "其他运动", emoji: "🏟️"),
        ]

        NavigationStack {
            ScrollView {
                VStack(alignment: .leading, spacing: 16) {
                    Text("填写城市、运动与场馆名即可提交。为避免重复刷屏与广告，需求单先在「我参与的」中为你保留，管理员核实标准化后将进入全站公示榜供球友投票！")
                        .font(.caption)
                        .foregroundStyle(palette.textSecondary)
                        .padding(12)
                        .frame(maxWidth: .infinity, alignment: .leading)
                        .background(palette.surface, in: RoundedRectangle(cornerRadius: 14, style: .continuous))
                        .overlay(
                            RoundedRectangle(cornerRadius: 14, style: .continuous)
                                .stroke(palette.border, lineWidth: 1)
                        )

                    // 1. City
                    VStack(alignment: .leading, spacing: 8) {
                        Text("1. 选择城市")
                            .font(.subheadline.weight(.bold))
                            .foregroundStyle(palette.textPrimary)

                        LazyVGrid(columns: [GridItem(.adaptive(minimum: 74), spacing: 8)], spacing: 8) {
                            ForEach(popularCities) { city in
                                let active = !useCustomCity && selectedCityName == city.name
                                Button {
                                    Haptics.light()
                                    useCustomCity = false
                                    selectedCityName = city.name
                                    triggerSimilarLookup()
                                } label: {
                                    Text(city.name)
                                        .font(.caption.weight(.semibold))
                                        .frame(maxWidth: .infinity)
                                        .padding(.vertical, 9)
                                        .background(
                                            active ? palette.accent : palette.surface,
                                            in: RoundedRectangle(cornerRadius: 11, style: .continuous)
                                        )
                                        .foregroundStyle(active ? palette.accentForeground : palette.textPrimary)
                                        .overlay(
                                            RoundedRectangle(cornerRadius: 11, style: .continuous)
                                                .stroke(active ? Color.clear : palette.border, lineWidth: 1)
                                        )
                                }
                                .buttonStyle(.plain)
                            }

                            Button {
                                Haptics.light()
                                useCustomCity = true
                            } label: {
                                Text("其他城市")
                                    .font(.caption.weight(.semibold))
                                    .frame(maxWidth: .infinity)
                                    .padding(.vertical, 9)
                                    .background(
                                        useCustomCity ? palette.accent : palette.surface,
                                        in: RoundedRectangle(cornerRadius: 11, style: .continuous)
                                    )
                                    .foregroundStyle(useCustomCity ? palette.accentForeground : palette.textPrimary)
                                    .overlay(
                                        RoundedRectangle(cornerRadius: 11, style: .continuous)
                                            .stroke(useCustomCity ? Color.clear : palette.border, lineWidth: 1)
                                    )
                            }
                            .buttonStyle(.plain)
                        }

                        if useCustomCity {
                            TextField("输入城市名（例如：厦门、重庆、香港）", text: $customCityInput)
                                .font(.subheadline)
                                .padding(12)
                                .background(palette.surface, in: RoundedRectangle(cornerRadius: 12, style: .continuous))
                                .overlay(
                                    RoundedRectangle(cornerRadius: 12, style: .continuous)
                                        .stroke(palette.border, lineWidth: 1)
                                )
                                .onChange(of: customCityInput) { _, _ in triggerSimilarLookup() }
                        }
                    }

                    // 2. Sport
                    VStack(alignment: .leading, spacing: 8) {
                        Text("2. 选择运动类型")
                            .font(.subheadline.weight(.bold))
                            .foregroundStyle(palette.textPrimary)

                        LazyVGrid(columns: [GridItem(.flexible()), GridItem(.flexible())], spacing: 8) {
                            ForEach(sports) { sport in
                                let active = selectedSportType == sport.code
                                Button {
                                    Haptics.light()
                                    selectedSportType = sport.code
                                    triggerSimilarLookup()
                                } label: {
                                    HStack(spacing: 8) {
                                        Text(sport.emoji)
                                        Text(sport.name)
                                            .font(.subheadline.weight(.semibold))
                                        Spacer()
                                        if active {
                                            Image(systemName: "checkmark")
                                                .font(.caption.weight(.bold))
                                        }
                                    }
                                    .padding(.horizontal, 12)
                                    .padding(.vertical, 11)
                                    .background(
                                        active ? palette.accent : palette.surface,
                                        in: RoundedRectangle(cornerRadius: 13, style: .continuous)
                                    )
                                    .foregroundStyle(active ? palette.accentForeground : palette.textPrimary)
                                    .overlay(
                                        RoundedRectangle(cornerRadius: 13, style: .continuous)
                                            .stroke(active ? Color.clear : palette.border, lineWidth: 1)
                                    )
                                }
                                .buttonStyle(.plain)
                            }
                        }
                    }

                    // 3. Venue name + Live Similar Duplicate Guard
                    VStack(alignment: .leading, spacing: 8) {
                        Text("3. 场馆名称")
                            .font(.subheadline.weight(.bold))
                            .foregroundStyle(palette.textPrimary)

                        TextField("例：广州天河体育中心网球场", text: $venueName)
                            .font(.subheadline)
                            .padding(12)
                            .background(palette.surface, in: RoundedRectangle(cornerRadius: 13, style: .continuous))
                            .overlay(
                                RoundedRectangle(cornerRadius: 13, style: .continuous)
                                    .stroke(palette.border, lineWidth: 1)
                            )
                            .onChange(of: venueName) { _, _ in triggerSimilarLookup() }

                        if !similarMatches.isEmpty {
                            VStack(alignment: .leading, spacing: 8) {
                                Label("发现公示榜中已有相似场馆，直接去 +1 投票更快排期！", systemImage: "lightbulb.fill")
                                    .font(.caption.weight(.bold))
                                    .foregroundStyle(palette.accent)

                                ForEach(similarMatches) { match in
                                    Button {
                                        Haptics.medium()
                                        onJumpToExisting(match.id)
                                    } label: {
                                        HStack {
                                            VStack(alignment: .leading, spacing: 2) {
                                                Text("\(match.cityName) · \(match.venueName)")
                                                    .font(.caption.weight(.bold))
                                                    .foregroundStyle(palette.textPrimary)
                                                Text("\(match.sportEmoji) \(match.sportName) · 已有 \(match.voteCount) 票")
                                                    .font(.caption2)
                                                    .foregroundStyle(palette.textSecondary)
                                            }
                                            Spacer()
                                            Text("去 +1 投票 ›")
                                                .font(.caption.weight(.bold))
                                                .foregroundStyle(palette.accent)
                                        }
                                        .padding(10)
                                        .background(palette.surface, in: RoundedRectangle(cornerRadius: 11, style: .continuous))
                                    }
                                    .buttonStyle(.plain)
                                }
                            }
                            .padding(12)
                            .background(palette.accentSoft, in: RoundedRectangle(cornerRadius: 14, style: .continuous))
                        }
                    }

                    // 4. Private Booking Notes
                    VStack(alignment: .leading, spacing: 8) {
                        HStack {
                            Text("4. 订场小程序 / 放号时间补充（选填）")
                                .font(.subheadline.weight(.bold))
                                .foregroundStyle(palette.textPrimary)
                            Spacer()
                            Label("仅开发者可见", systemImage: "lock.fill")
                                .font(.caption2.weight(.semibold))
                                .foregroundStyle(palette.textTertiary)
                        }

                        TextField("例：微信搜「群体通」，每天 09:00 放第 7 天场地（绝不会公开展示）", text: $privateBookingNotes, axis: .vertical)
                            .lineLimit(2 ... 4)
                            .font(.subheadline)
                            .padding(12)
                            .background(palette.surface, in: RoundedRectangle(cornerRadius: 13, style: .continuous))
                            .overlay(
                                RoundedRectangle(cornerRadius: 13, style: .continuous)
                                    .stroke(palette.border, lineWidth: 1)
                            )
                    }

                    if !store.isAuthenticated {
                        Text("提交需求单需先使用 Apple 账号登录（用于防刷票与进度归属）。")
                            .font(.caption)
                            .foregroundStyle(palette.warning)
                    }

                    Button {
                        Haptics.medium()
                        submit()
                    } label: {
                        HStack(spacing: 8) {
                            if isSubmitting {
                                ProgressView().tint(palette.accentForeground)
                            } else {
                                Image(systemName: "paperplane.fill")
                                    .font(.subheadline.weight(.bold))
                                Text(store.isAuthenticated ? "提交需求单（每日限 3 单）" : "请先登录 Apple 账号")
                                    .font(.subheadline.weight(.bold))
                            }
                        }
                        .frame(maxWidth: .infinity)
                        .padding(.vertical, 14)
                        .background(
                            (canSubmit && store.isAuthenticated) ? palette.accent : palette.surfaceSecondary,
                            in: RoundedRectangle(cornerRadius: 16, style: .continuous)
                        )
                        .foregroundStyle(
                            (canSubmit && store.isAuthenticated) ? palette.accentForeground : palette.textTertiary
                        )
                    }
                    .buttonStyle(.plain)
                    .disabled(!canSubmit || !store.isAuthenticated)
                }
                .padding(.horizontal, 16)
                .padding(.vertical, 12)
            }
            .background(palette.canvas.ignoresSafeArea())
            .navigationTitle("提交新场馆需求")
            .navigationBarTitleDisplayMode(.inline)
            .toolbar {
                ToolbarItem(placement: .topBarLeading) {
                    Button("取消") { dismiss() }
                        .font(.subheadline.weight(.medium))
                        .foregroundStyle(palette.textSecondary)
                }
            }
            .onAppear {
                if !prefillVenueName.isEmpty && venueName.isEmpty {
                    venueName = prefillVenueName
                    triggerSimilarLookup()
                }
            }
            .onDisappear {
                similarTask?.cancel()
            }
        }
    }

    private func triggerSimilarLookup() {
        similarTask?.cancel()
        let q = venueName.trimmingCharacters(in: .whitespacesAndNewlines)
        guard q.count >= 2 else {
            similarMatches = []
            return
        }
        let city = effectiveCityName
        let sport = selectedSportType
        similarTask = Task {
            try? await Task.sleep(for: .milliseconds(280))
            guard !Task.isCancelled else { return }
            let matches = await store.fetchSimilarDemandRequests(query: q, city: city, sport: sport)
            guard !Task.isCancelled else { return }
            similarMatches = matches
        }
    }

    private func submit() {
        let trimmedVenue = venueName.trimmingCharacters(in: .whitespacesAndNewlines)
        let trimmedCity = effectiveCityName
        let trimmedNotes = privateBookingNotes.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !trimmedVenue.isEmpty, !trimmedCity.isEmpty else { return }
        isSubmitting = true
        let payload = CreateVenueRequestPayload(
            cityCode: nil,
            cityName: trimmedCity,
            sportType: selectedSportType,
            venueName: trimmedVenue,
            privateBookingNotes: trimmedNotes.isEmpty ? nil : trimmedNotes
        )
        Task {
            let created = await store.submitDemandRequest(payload)
            isSubmitting = false
            if let created {
                onSubmitted(created)
            }
        }
    }
}
