import SwiftUI

private enum AdminWorkspaceTab: String, CaseIterable, Identifiable {
    case requests
    case reports
    case users

    var id: String { rawValue }

    var label: String {
        switch self {
        case .requests: return "需求审批"
        case .reports: return "举报队列"
        case .users: return "iOS 运营"
        }
    }
}

private enum AdminRequestModFilter: String, CaseIterable, Identifiable {
    case pending = "pending_review"
    case all = "all"
    case approved = "approved"
    case rejected = "rejected"

    var id: String { rawValue }

    var label: String {
        switch self {
        case .pending: return "待审核"
        case .all: return "全部"
        case .approved: return "已公示"
        case .rejected: return "已驳回"
        }
    }
}

private struct AdminRequestEditContext: Identifiable {
    enum Mode {
        case approve
        case status
        case reject
        case merge
    }

    let id = UUID()
    let mode: Mode
    let request: AdminVenueRequestItem
}

struct AdminWorkspaceSheet: View {
    @ObservedObject var store: AppStore
    @ObservedObject var themeManager: ThemeManager
    @Environment(\.colorScheme) private var colorScheme
    @Environment(\.dismiss) private var dismiss

    @State private var selectedTab: AdminWorkspaceTab = .requests
    @State private var modFilter: AdminRequestModFilter = .all
    @State private var reportFilter: String = "open"
    @State private var userSearch: String = ""
    @State private var editContext: AdminRequestEditContext?

    var body: some View {
        let palette = themeManager.palette(for: colorScheme)

        NavigationStack {
            VStack(spacing: 0) {
                tabBar(palette: palette)
                    .padding(.horizontal, 16)
                    .padding(.top, 8)
                    .padding(.bottom, 10)

                ScrollView {
                    VStack(alignment: .leading, spacing: 14) {
                        if let ov = store.adminOverview {
                            compactOverviewStrip(ov: ov, palette: palette)
                        }

                        switch selectedTab {
                        case .requests:
                            requestsSection(palette: palette)
                        case .reports:
                            reportsSection(palette: palette)
                        case .users:
                            usersSection(palette: palette)
                        }
                    }
                    .padding(.horizontal, 16)
                    .padding(.top, 4)
                    .padding(.bottom, 32)
                }
                .refreshable {
                    await reloadAll()
                }
            }
            .background(palette.canvas.ignoresSafeArea())
            .navigationTitle("运营工作台 · Admin")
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
                        Task { await reloadAll() }
                    } label: {
                        Image(systemName: "arrow.clockwise")
                            .font(.subheadline.weight(.semibold))
                            .foregroundStyle(palette.accent)
                    }
                }
            }
            .task {
                await reloadAll()
            }
            .sheet(item: $editContext) { ctx in
                AdminRequestActionSheet(
                    context: ctx,
                    approvedTargets: store.adminRequests.filter {
                        $0.moderationStatus == "approved" && $0.id != ctx.request.id
                    },
                    store: store,
                    themeManager: themeManager,
                    onDone: {
                        editContext = nil
                        Task { await reloadAll() }
                    }
                )
                .preferredColorScheme(themeManager.appearance.preferredColorScheme)
            }
        }
    }

    private func tabBar(palette: ThemePalette) -> some View {
        HStack(spacing: 6) {
            ForEach(AdminWorkspaceTab.allCases) { tab in
                let isSelected = selectedTab == tab
                let badgeCount: Int = {
                    guard let ov = store.adminOverview else { return 0 }
                    switch tab {
                    case .requests: return ov.pendingRequests
                    case .reports: return ov.openReports
                    case .users: return ov.totalActiveUsers
                    }
                }()
                Button {
                    Haptics.light()
                    withAnimation(.easeInOut(duration: 0.16)) {
                        selectedTab = tab
                    }
                } label: {
                    HStack(spacing: 4) {
                        Text(tab.label)
                            .font(.caption.weight(.bold))
                            .lineLimit(1)
                        if badgeCount > 0 {
                            Text("\(badgeCount)")
                                .font(.caption2.weight(.bold).monospacedDigit())
                                .padding(.horizontal, 5)
                                .padding(.vertical, 1)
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
                        in: RoundedRectangle(cornerRadius: 11, style: .continuous)
                    )
                    .foregroundStyle(isSelected ? palette.accentForeground : palette.textSecondary)
                }
                .buttonStyle(.plain)
            }
        }
        .padding(4)
        .background(palette.surface, in: RoundedRectangle(cornerRadius: 14, style: .continuous))
        .overlay(
            RoundedRectangle(cornerRadius: 14, style: .continuous)
                .stroke(palette.border, lineWidth: 1)
        )
    }

    private func compactOverviewStrip(ov: AdminOverviewResponse, palette: ThemePalette) -> some View {
        LazyVGrid(columns: [GridItem(.flexible()), GridItem(.flexible()), GridItem(.flexible())], spacing: 8) {
            kpiTile(title: "iOS 活跃用户", value: "\(ov.totalActiveUsers)", sub: "Pro \(ov.proUsers)", palette: palette)
            kpiTile(title: "活跃规则", value: "\(ov.activeSubscriptions)", sub: "今推 \(ov.pushesSubmittedToday)", palette: palette)
            kpiTile(title: "待办审核", value: "\(ov.pendingRequests + ov.openReports)", sub: "需 \(ov.pendingRequests) · 举 \(ov.openReports)", palette: palette)
        }
    }

    private func kpiTile(title: String, value: String, sub: String, palette: ThemePalette) -> some View {
        VStack(alignment: .leading, spacing: 2) {
            Text(title)
                .font(.caption2)
                .foregroundStyle(palette.textTertiary)
                .lineLimit(1)
            Text(value)
                .font(.title3.weight(.heavy).monospacedDigit())
                .foregroundStyle(palette.textPrimary)
            Text(sub)
                .font(.caption2.monospacedDigit())
                .foregroundStyle(palette.textSecondary)
                .lineLimit(1)
        }
        .frame(maxWidth: .infinity, alignment: .leading)
        .padding(11)
        .slamCard(palette: palette, cornerRadius: 14)
    }

    private func requestsSection(palette: ThemePalette) -> some View {
        VStack(alignment: .leading, spacing: 10) {
            ScrollView(.horizontal, showsIndicators: false) {
                HStack(spacing: 8) {
                    ForEach(AdminRequestModFilter.allCases) { f in
                        let active = modFilter == f
                        Button {
                            Haptics.light()
                            modFilter = f
                            Task { await reloadAll() }
                        } label: {
                            Text(f.label)
                                .font(.caption.weight(.semibold))
                                .padding(.horizontal, 12)
                                .padding(.vertical, 6)
                                .background(active ? palette.accent : palette.surface, in: Capsule())
                                .foregroundStyle(active ? palette.accentForeground : palette.textSecondary)
                                .overlay(Capsule().stroke(active ? Color.clear : palette.border, lineWidth: 1))
                        }
                        .buttonStyle(.plain)
                    }
                }
            }

            if store.isLoadingAdminWorkspace && store.adminRequests.isEmpty {
                ProgressView()
                    .frame(maxWidth: .infinity)
                    .padding(.vertical, 30)
            } else if store.adminRequests.isEmpty {
                Text("当前筛选下暂无需求单")
                    .font(.caption)
                    .foregroundStyle(palette.textSecondary)
                    .frame(maxWidth: .infinity)
                    .padding(.vertical, 28)
                    .slamCard(palette: palette, cornerRadius: 16)
            } else {
                ForEach(store.adminRequests) { req in
                    adminRequestCard(req: req, palette: palette)
                }
            }
        }
    }

    private func adminRequestCard(req: AdminVenueRequestItem, palette: ThemePalette) -> some View {
        VStack(alignment: .leading, spacing: 10) {
            HStack(spacing: 6) {
                Text(req.cityName)
                    .font(.caption2.weight(.semibold))
                    .padding(.horizontal, 7)
                    .padding(.vertical, 2)
                    .background(palette.surfaceSecondary, in: RoundedRectangle(cornerRadius: 6, style: .continuous))
                Text("\(req.sportEmoji) \(req.sportName)")
                    .font(.caption2.weight(.semibold))
                    .padding(.horizontal, 7)
                    .padding(.vertical, 2)
                    .background(palette.surfaceSecondary, in: RoundedRectangle(cornerRadius: 6, style: .continuous))
                Text(req.moderationLabel)
                    .font(.caption2.weight(.bold))
                    .padding(.horizontal, 7)
                    .padding(.vertical, 2)
                    .background(
                        (req.moderationStatus == "pending_review" ? palette.warning : palette.openSlot).opacity(0.16),
                        in: Capsule()
                    )
                    .foregroundStyle(req.moderationStatus == "pending_review" ? palette.warning : palette.openSlot)
                Text(req.statusLabel)
                    .font(.caption2.weight(.bold))
                    .padding(.horizontal, 7)
                    .padding(.vertical, 2)
                    .background(palette.accentSoft, in: Capsule())
                    .foregroundStyle(palette.accent)
                Spacer()
                Text("▲ \(req.voteCount)")
                    .font(.caption.weight(.bold).monospacedDigit())
                    .foregroundStyle(palette.textPrimary)
            }

            Text(req.venueName)
                .font(.subheadline.weight(.bold))
                .foregroundStyle(palette.textPrimary)

            if !req.latestUpdate.isEmpty {
                Text("📢 \(req.latestUpdate)")
                    .font(.caption)
                    .foregroundStyle(palette.textSecondary)
                    .padding(9)
                    .frame(maxWidth: .infinity, alignment: .leading)
                    .background(palette.canvas, in: RoundedRectangle(cornerRadius: 10, style: .continuous))
            }

            if req.privateBookingNotes != nil || !req.privateNotes.isEmpty {
                VStack(alignment: .leading, spacing: 4) {
                    Label("仅管理员可见私密线索", systemImage: "lock.fill")
                        .font(.caption2.weight(.bold))
                        .foregroundStyle(palette.warning)
                    if let notes = req.privateBookingNotes, !notes.isEmpty {
                        Text("提交备注：\(notes)")
                            .font(.caption)
                            .foregroundStyle(palette.textPrimary)
                    }
                    ForEach(req.privateNotes) { note in
                        Text("球友 #\(note.submitterShortId ?? "匿名")：\(note.noteText)")
                            .font(.caption)
                            .foregroundStyle(palette.textSecondary)
                    }
                }
                .padding(10)
                .frame(maxWidth: .infinity, alignment: .leading)
                .background(palette.warning.opacity(0.10), in: RoundedRectangle(cornerRadius: 11, style: .continuous))
            }

            // Action row
            HStack(spacing: 8) {
                if req.moderationStatus == "pending_review" {
                    actionPill("通过公示", primary: true, palette: palette) {
                        editContext = AdminRequestEditContext(mode: .approve, request: req)
                    }
                }
                if req.moderationStatus == "approved" {
                    actionPill("改进度/播报", primary: true, palette: palette) {
                        editContext = AdminRequestEditContext(mode: .status, request: req)
                    }
                }
                if req.moderationStatus != "merged" {
                    actionPill("合并", primary: false, palette: palette) {
                        editContext = AdminRequestEditContext(mode: .merge, request: req)
                    }
                }
                if req.moderationStatus != "rejected" {
                    actionPill("驳回", destructive: true, palette: palette) {
                        editContext = AdminRequestEditContext(mode: .reject, request: req)
                    }
                }
            }
        }
        .padding(14)
        .slamCard(palette: palette, cornerRadius: 18)
    }

    private func reportsSection(palette: ThemePalette) -> some View {
        VStack(alignment: .leading, spacing: 10) {
            HStack(spacing: 8) {
                ForEach([("open", "待处理"), ("all", "全部记录")], id: \.0) { code, label in
                    let active = reportFilter == code
                    Button {
                        Haptics.light()
                        reportFilter = code
                        Task { await reloadAll() }
                    } label: {
                        Text(label)
                            .font(.caption.weight(.semibold))
                            .padding(.horizontal, 12)
                            .padding(.vertical, 6)
                            .background(active ? palette.accent : palette.surface, in: Capsule())
                            .foregroundStyle(active ? palette.accentForeground : palette.textSecondary)
                            .overlay(Capsule().stroke(active ? Color.clear : palette.border, lineWidth: 1))
                    }
                    .buttonStyle(.plain)
                }
            }

            if store.adminReports.isEmpty {
                Text("当前没有待处理的举报 👍")
                    .font(.caption)
                    .foregroundStyle(palette.textSecondary)
                    .frame(maxWidth: .infinity)
                    .padding(.vertical, 28)
                    .slamCard(palette: palette, cornerRadius: 16)
            } else {
                ForEach(store.adminReports) { rep in
                    VStack(alignment: .leading, spacing: 8) {
                        HStack(spacing: 6) {
                            Text(rep.status == "open" ? "待处理" : "已结案")
                                .font(.caption2.weight(.bold))
                                .padding(.horizontal, 7)
                                .padding(.vertical, 2)
                                .background(
                                    (rep.status == "open" ? Color.red : palette.openSlot).opacity(0.15),
                                    in: Capsule()
                                )
                                .foregroundStyle(rep.status == "open" ? .red : palette.openSlot)
                            Text(rep.reasonLabel)
                                .font(.caption2.weight(.semibold))
                                .padding(.horizontal, 7)
                                .padding(.vertical, 2)
                                .background(palette.warning.opacity(0.15), in: Capsule())
                                .foregroundStyle(palette.warning)
                            Spacer()
                            Text("举报人 #\(rep.reporterShortId ?? "匿名")")
                                .font(.caption2)
                                .foregroundStyle(palette.textTertiary)
                        }

                        Text("目标：\(rep.targetTitle)")
                            .font(.subheadline.weight(.bold))
                            .foregroundStyle(palette.textPrimary)

                        if let detail = rep.detail, !detail.isEmpty {
                            Text("说明：\(detail)")
                                .font(.caption)
                                .foregroundStyle(palette.textSecondary)
                        }

                        if rep.status == "open" {
                            HStack(spacing: 8) {
                                actionPill("保留内容并结案", primary: false, palette: palette) {
                                    Task {
                                        if await store.adminResolveReport(id: rep.id, action: "dismiss") {
                                            await reloadAll()
                                        }
                                    }
                                }
                                actionPill("下架并结案", destructive: true, palette: palette) {
                                    Task {
                                        if await store.adminResolveReport(id: rep.id, action: "remove_content") {
                                            await reloadAll()
                                        }
                                    }
                                }
                            }
                        }
                    }
                    .padding(14)
                    .slamCard(palette: palette, cornerRadius: 18)
                }
            }
        }
    }

    private func usersSection(palette: ThemePalette) -> some View {
        VStack(alignment: .leading, spacing: 10) {
            HStack(spacing: 8) {
                TextField("输入球友短号（如 7EC0DC）搜索", text: $userSearch)
                    .font(.subheadline)
                    .padding(10)
                    .background(palette.surface, in: RoundedRectangle(cornerRadius: 12, style: .continuous))
                    .overlay(RoundedRectangle(cornerRadius: 12, style: .continuous).stroke(palette.border, lineWidth: 1))
                    .textInputAutocapitalization(.characters)
                    .autocorrectionDisabled()
                Button("搜索") {
                    Haptics.light()
                    Task { await reloadAll() }
                }
                .font(.caption.weight(.bold))
                .padding(.horizontal, 14)
                .padding(.vertical, 10)
                .background(palette.accent, in: RoundedRectangle(cornerRadius: 12, style: .continuous))
                .foregroundStyle(palette.accentForeground)
            }

            ForEach(store.adminUsers) { user in
                VStack(alignment: .leading, spacing: 8) {
                    HStack(spacing: 6) {
                        Text("球友 #\(user.shortId)")
                            .font(.subheadline.weight(.bold))
                            .foregroundStyle(palette.textPrimary)
                        if user.isAdmin {
                            Text("管理员")
                                .font(.caption2.weight(.bold))
                                .padding(.horizontal, 6)
                                .padding(.vertical, 2)
                                .background(palette.accentSoft, in: Capsule())
                                .foregroundStyle(palette.accent)
                        }
                        Spacer()
                        Text(user.tier == "pro" ? (user.isOwnerCompPro ? "内部体验 Pro" : "Zacks Pro") : "免费版")
                            .font(.caption2.weight(.bold))
                            .padding(.horizontal, 8)
                            .padding(.vertical, 3)
                            .background(
                                (user.tier == "pro" ? palette.openSlot : palette.textTertiary).opacity(0.16),
                                in: Capsule()
                            )
                            .foregroundStyle(user.tier == "pro" ? palette.openSlot : palette.textSecondary)
                    }

                    Text("规则 \(user.activeSubscriptions) · 今推 \(user.pushesToday) · 设备 \(user.activeDevices) · 音效 \(user.soundPreference) · \(user.expirySummary)")
                        .font(.caption2.monospacedDigit())
                        .foregroundStyle(palette.textSecondary)

                    if user.isPaidAppleIAP {
                        Text("Apple IAP 付费订阅自动管理（不可手动覆盖）")
                            .font(.caption2)
                            .foregroundStyle(palette.textTertiary)
                    } else {
                        HStack(spacing: 8) {
                            if user.tier != "pro" {
                                actionPill("赠永久 Pro", primary: true, palette: palette) {
                                    Task {
                                        if await store.adminSetCompPro(userID: user.userId, action: "grant", durationDays: 0) {
                                            await reloadAll()
                                        }
                                    }
                                }
                                actionPill("赠 30 天 Pro", primary: false, palette: palette) {
                                    Task {
                                        if await store.adminSetCompPro(userID: user.userId, action: "grant", durationDays: 30) {
                                            await reloadAll()
                                        }
                                    }
                                }
                            } else {
                                actionPill("取消体验 Pro", destructive: true, palette: palette) {
                                    Task {
                                        if await store.adminSetCompPro(userID: user.userId, action: "revoke", durationDays: 0) {
                                            await reloadAll()
                                        }
                                    }
                                }
                            }
                        }
                    }
                }
                .padding(14)
                .slamCard(palette: palette, cornerRadius: 16)
            }
        }
    }

    private func actionPill(
        _ title: String,
        primary: Bool = false,
        destructive: Bool = false,
        palette: ThemePalette,
        action: @escaping () -> Void
    ) -> some View {
        Button {
            Haptics.light()
            action()
        } label: {
            Text(title)
                .font(.caption.weight(.bold))
                .padding(.horizontal, 11)
                .padding(.vertical, 7)
                .background(
                    destructive
                        ? Color.red.opacity(0.14)
                        : (primary ? palette.accent : palette.surfaceSecondary),
                    in: RoundedRectangle(cornerRadius: 10, style: .continuous)
                )
                .foregroundStyle(
                    destructive
                        ? .red
                        : (primary ? palette.accentForeground : palette.textPrimary)
                )
        }
        .buttonStyle(.plain)
    }

    private func reloadAll() async {
        await store.loadAdminWorkspace(
            moderation: modFilter.rawValue,
            reportStatus: reportFilter,
            userQuery: userSearch.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty ? nil : userSearch
        )
    }
}

private struct AdminRequestActionSheet: View {
    let context: AdminRequestEditContext
    let approvedTargets: [AdminVenueRequestItem]
    @ObservedObject var store: AppStore
    @ObservedObject var themeManager: ThemeManager
    let onDone: () -> Void

    @Environment(\.colorScheme) private var colorScheme
    @Environment(\.dismiss) private var dismiss

    @State private var titleDraft: String
    @State private var statusDraft: String
    @State private var updateDraft: String
    @State private var targetMergeID: String
    @State private var isSaving = false

    init(
        context: AdminRequestEditContext,
        approvedTargets: [AdminVenueRequestItem],
        store: AppStore,
        themeManager: ThemeManager,
        onDone: @escaping () -> Void
    ) {
        self.context = context
        self.approvedTargets = approvedTargets
        self.store = store
        self.themeManager = themeManager
        self.onDone = onDone
        _titleDraft = State(initialValue: context.request.venueName)
        _statusDraft = State(initialValue: context.request.status)
        switch context.mode {
        case .approve:
            _updateDraft = State(initialValue: "已审核通过并进入全站公示榜，欢迎球友 +1 投票加速排期。")
        case .reject:
            _updateDraft = State(initialValue: "经审核未满足公示条件或存在重复/广告信息，暂未纳入公开榜。")
        case .status, .merge:
            _updateDraft = State(initialValue: "")
        }
        _targetMergeID = State(initialValue: approvedTargets.first?.id ?? "")
    }

    private var navTitle: String {
        switch context.mode {
        case .approve: return "审核通过并公示"
        case .status: return "更新阶段与播报"
        case .reject: return "驳回 / 下架"
        case .merge: return "合并重复单"
        }
    }

    var body: some View {
        let palette = themeManager.palette(for: colorScheme)

        NavigationStack {
            Form {
                Section("目标需求单") {
                    Text("\(context.request.cityName) · \(context.request.sportEmoji) \(context.request.sportName) · \(context.request.venueName)")
                        .font(.subheadline.weight(.semibold))
                }

                if context.mode == .approve {
                    Section("规范化公开场馆名") {
                        TextField("场馆标准名称", text: $titleDraft)
                    }
                }

                if context.mode == .approve || context.mode == .status {
                    Section("排期阶段") {
                        Picker("阶段", selection: $statusDraft) {
                            Text("已收录").tag("collected")
                            Text("评估中").tag("evaluating")
                            Text("开发中").tag("developing")
                            Text("已上线").tag("launched")
                            Text("暂不接入").tag("declined")
                        }
                    }
                    Section("官方进度播报（用户可见）") {
                        TextField("输入本次进度更新说明", text: $updateDraft, axis: .vertical)
                            .lineLimit(3 ... 5)
                    }
                }

                if context.mode == .reject {
                    Section("驳回说明（仅提交者可见）") {
                        TextField("说明原因", text: $updateDraft, axis: .vertical)
                            .lineLimit(3 ... 5)
                    }
                }

                if context.mode == .merge {
                    Section("合并到已有主需求单") {
                        if approvedTargets.isEmpty {
                            Text("暂无可合并的已公示主需求单")
                                .foregroundStyle(.secondary)
                        } else {
                            Picker("目标主单", selection: $targetMergeID) {
                                ForEach(approvedTargets) { t in
                                    Text("\(t.cityName) · \(t.venueName) (\(t.voteCount)票)").tag(t.id)
                                }
                            }
                        }
                    }
                }
            }
            .navigationTitle(navTitle)
            .navigationBarTitleDisplayMode(.inline)
            .toolbar {
                ToolbarItem(placement: .topBarLeading) {
                    Button("取消") { dismiss() }
                }
                ToolbarItem(placement: .topBarTrailing) {
                    Button(isSaving ? "提交中..." : "确认") {
                        submit()
                    }
                    .font(.subheadline.weight(.bold))
                    .foregroundStyle(palette.accent)
                    .disabled(isSaving || (context.mode == .merge && targetMergeID.isEmpty) || (context.mode == .status && updateDraft.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty))
                }
            }
        }
    }

    private func submit() {
        isSaving = true
        Task {
            let ok: Bool
            switch context.mode {
            case .approve:
                ok = await store.adminApproveRequest(
                    id: context.request.id,
                    title: titleDraft.trimmingCharacters(in: .whitespacesAndNewlines),
                    status: statusDraft,
                    updateText: updateDraft.trimmingCharacters(in: .whitespacesAndNewlines)
                )
            case .status:
                ok = await store.adminUpdateRequestStatus(
                    id: context.request.id,
                    status: statusDraft,
                    updateText: updateDraft.trimmingCharacters(in: .whitespacesAndNewlines)
                )
            case .reject:
                ok = await store.adminRejectRequest(
                    id: context.request.id,
                    reason: updateDraft.trimmingCharacters(in: .whitespacesAndNewlines)
                )
            case .merge:
                ok = await store.adminMergeRequest(sourceID: context.request.id, targetID: targetMergeID)
            }
            isSaving = false
            if ok {
                onDone()
            }
        }
    }
}
