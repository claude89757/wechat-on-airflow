import Combine
import Foundation
import StoreKit
import UIKit
@preconcurrency import UserNotifications
import WidgetKit

enum AppTab: Hashable, Sendable {
    case courts
    case alerts
    case account
}

enum VenueFilterMode: String, CaseIterable, Identifiable, Sendable {
    case all
    case availableOnly

    var id: String { rawValue }

    var label: String {
        switch self {
        case .all: return "全部场馆"
        case .availableOnly: return "仅看有空场"
        }
    }
}

@MainActor
final class AppStore: ObservableObject {
    let config: AppConfig
    let authCoordinator: AuthSessionCoordinator
    let storeKit = StoreKitManager()
    private let apiClient: any TennisAPIClient
    private let snapshotCache: any SnapshotStoring
    private let sharedDefaults: UserDefaults
    private static let favoritesStorageKey = "zacks.favoriteVenueIDs.v1"

    @Published var selectedTab: AppTab = .courts
    @Published var bootstrap: IosBootstrapResponse?
    @Published var showingPaywall = false
    @Published var showingCreateRuleSheet = false
    @Published var prefilledRuleVenueIDs: Set<String> = []
    @Published var isLoading = false
    @Published var isRefreshing = false
    @Published var isShowingCachedSnapshot = false
    @Published var errorMessage: String?
    @Published var statusBanner: String?

    @Published var isAuthenticated = false
    @Published var isSigningIn = false
    @Published var subscriptionsData: SubscriptionsListResponse?
    @Published var alertHistory: [AlertHistoryItem] = []
    @Published var preferences: UserPreferences = .defaultValue
    @Published var notificationAuthStatus: UNAuthorizationStatus = .notDetermined
    @Published var isSendingTestPush = false
    @Published var isDeletingAccount = false

    @Published var filterMode: VenueFilterMode = .all
    @Published var searchText = ""
    @Published var selectedDateISO: String
    @Published var eveningOnly = false
    @Published var indoorOnly = false
    @Published var selectedDistrict: ShenzhenDistrict?
    @Published var favoriteVenueIDs: Set<String> = []
    @Published var selectedVenue: VenueSummary?
    @Published var isRefreshingVenueDetail = false

    private var latestApnsToken: String?
    private var latestApnsEnvironment: String = ZacksAppDelegate.currentApnsEnvironment
    private var cancellables: Set<AnyCancellable> = []

    init(
        config: AppConfig = .load(),
        apiClient: (any TennisAPIClient)? = nil,
        snapshotCache: (any SnapshotStoring)? = nil,
        sessionStore: (any SessionStoring)? = nil
    ) {
        self.config = config
        let store = sessionStore ?? KeychainSessionStore(accessGroup: config.appGroupID)
        let coordinator = AuthSessionCoordinator(store: store, appGroupID: config.appGroupID)
        self.authCoordinator = coordinator
        self.apiClient = apiClient ?? URLSessionTennisAPIClient(
            baseURL: config.apiBaseURL,
            authCoordinator: coordinator
        )
        self.snapshotCache = snapshotCache ?? SnapshotCache(appGroupID: config.appGroupID)
        let defaults = UserDefaults(suiteName: config.appGroupID) ?? .standard
        self.sharedDefaults = defaults
        let savedFavorites = defaults.stringArray(forKey: Self.favoritesStorageKey) ?? []
        self.favoriteVenueIDs = Set(savedFavorites)
        self.selectedDateISO = SlotTimelineEngine.upcomingDateOptions(count: 1).first?.isoDate ?? ""
        if let cached = self.snapshotCache.loadBootstrap() {
            self.bootstrap = cached
            self.isShowingCachedSnapshot = true
        }
        self.isAuthenticated = store.loadSession() != nil
        observeSystemNotifications()
    }

    var dateOptions: [BookingDateOption] {
        SlotTimelineEngine.upcomingDateOptions(count: 4)
    }

    func daySnapshot(for venue: VenueSummary, on dateISO: String? = nil) -> VenueDaySnapshot {
        SlotTimelineEngine.snapshot(for: venue, on: dateISO ?? selectedDateISO)
    }

    var filteredVenues: [VenueSummary] {
        guard let venues = bootstrap?.venues else { return [] }
        let query = searchText.trimmingCharacters(in: .whitespacesAndNewlines)
        return venues.filter { venue in
            if filterMode == .availableOnly && venue.availableSlotCount == 0 {
                return false
            }
            if !query.isEmpty {
                let matchesName = venue.name.localizedCaseInsensitiveContains(query)
                let matchesProgram = venue.bookingChannel.miniProgramName?.localizedCaseInsensitiveContains(query) == true
                return matchesName || matchesProgram
            }
            return true
        }
    }

    var smartFilteredVenues: [VenueSummary] {
        guard let venues = bootstrap?.venues else { return [] }
        let query = searchText.trimmingCharacters(in: .whitespacesAndNewlines)
        let filtered = venues.filter { venue in
            let meta = VenueDirectory.metadata(for: venue)
            let snap = daySnapshot(for: venue)

            if let district = selectedDistrict, meta.district != district {
                return false
            }
            if indoorOnly && !meta.hasIndoorCourts {
                return false
            }
            if eveningOnly && !snap.hasPrimeEvening {
                return false
            }
            if filterMode == .availableOnly && !snap.hasAvailableSlots {
                return false
            }
            if !query.isEmpty {
                let matchesName = venue.name.localizedCaseInsensitiveContains(query)
                let matchesProgram = venue.bookingChannel.miniProgramName?.localizedCaseInsensitiveContains(query) == true
                let matchesDistrict = meta.district.rawValue.localizedCaseInsensitiveContains(query)
                return matchesName || matchesProgram || matchesDistrict
            }
            return true
        }

        return filtered.sorted { lhs, rhs in
            let lFav = favoriteVenueIDs.contains(lhs.id)
            let rFav = favoriteVenueIDs.contains(rhs.id)
            if lFav != rFav { return lFav && !rFav }

            let lSnap = daySnapshot(for: lhs)
            let rSnap = daySnapshot(for: rhs)
            if lSnap.primeEveningBlockCount != rSnap.primeEveningBlockCount {
                return lSnap.primeEveningBlockCount > rSnap.primeEveningBlockCount
            }
            if lSnap.totalBlockCount != rSnap.totalBlockCount {
                return lSnap.totalBlockCount > rSnap.totalBlockCount
            }
            return lhs.availableSlotCount > rhs.availableSlotCount
        }
    }

    var pinnedFilteredVenues: [VenueSummary] {
        smartFilteredVenues.filter { favoriteVenueIDs.contains($0.id) }
    }

    var unpinnedFilteredVenues: [VenueSummary] {
        smartFilteredVenues.filter { !favoriteVenueIDs.contains($0.id) }
    }

    var selectedDayPrimeEveningCount: Int {
        guard let venues = bootstrap?.venues else { return 0 }
        return venues.reduce(0) { acc, venue in
            acc + daySnapshot(for: venue).primeEveningBlockCount
        }
    }

    var selectedDayTotalBlocksCount: Int {
        guard let venues = bootstrap?.venues else { return 0 }
        return venues.reduce(0) { acc, venue in
            acc + daySnapshot(for: venue).totalBlockCount
        }
    }

    var selectedDayVenuesWithSlotsCount: Int {
        guard let venues = bootstrap?.venues else { return 0 }
        return venues.filter { daySnapshot(for: $0).hasAvailableSlots }.count
    }

    func toggleFavorite(venueID: String) {
        if favoriteVenueIDs.contains(venueID) {
            favoriteVenueIDs.remove(venueID)
        } else {
            favoriteVenueIDs.insert(venueID)
        }
        sharedDefaults.set(Array(favoriteVenueIDs).sorted(), forKey: Self.favoritesStorageKey)
    }

    func openCreateAlert(prefillVenueID: String? = nil) {
        if let prefillVenueID {
            prefilledRuleVenueIDs = [prefillVenueID]
        } else {
            prefilledRuleVenueIDs = favoriteVenueIDs.isEmpty ? [] : favoriteVenueIDs
        }
        if isAuthenticated {
            showingCreateRuleSheet = true
        } else {
            selectedTab = .alerts
            statusBanner = "登录 Apple 账号即可开启秒级空场推送"
        }
    }

    var isPro: Bool {
        bootstrap?.identity.tier == "pro"
    }

    var hasActiveAutoRenewingSubscription: Bool {
        bootstrap?.identity.entitlement?.autoRenewStatus == true
    }

    func loadInitialIfNeeded() async {
        guard !isLoading else { return }
        if bootstrap == nil {
            isLoading = true
        }
        let client = apiClient
        storeKit.startObservingTransactions(
            verifyHandler: { jws in
                try await client.verifyAppleTransaction(jwsRepresentation: jws)
            },
            onVerified: { [weak self] _ in
                guard let self else { return }
                self.statusBanner = "Zacks Pro 权益已自动同步生效"
                WidgetCenter.shared.reloadAllTimelines()
                Task { await self.refresh() }
            }
        )
        await refreshNotificationAuthorizationStatus()
        await refresh()
        isLoading = false
    }

    func purchasePro(product: Product) async throws -> StorePurchaseOutcome {
        guard let userID = bootstrap?.identity.userId else {
            throw APIError.serverError(statusCode: 401, message: "请先通过 Apple 账号登录")
        }
        let client = apiClient
        let outcome = try await storeKit.purchase(product, userID: userID) { jws in
            try await client.verifyAppleTransaction(jwsRepresentation: jws)
        }
        if case .verified(let response) = outcome {
            statusBanner = response.restoredSubscriptions > 0
                ? "已开通 Zacks Pro，并自动恢复了 \(response.restoredSubscriptions) 条规则"
                : "已开通 Zacks Pro，小组件与强提醒已解锁"
            WidgetCenter.shared.reloadAllTimelines()
            await refresh()
        }
        return outcome
    }

    func restoreProPurchases() async throws -> Bool {
        let client = apiClient
        let verified = try await storeKit.restorePurchases { jws in
            try await client.verifyAppleTransaction(jwsRepresentation: jws)
        }
        if verified?.entitlement.active == true {
            statusBanner = "已恢复 Zacks Pro 订阅权益"
            WidgetCenter.shared.reloadAllTimelines()
            await refresh()
            return true
        }
        return false
    }

    func handleIncomingURL(_ url: URL) {
        guard let deepLink = ZacksDeepLink.parse(url) else { return }
        switch deepLink {
        case .venue(let venueID):
            if let match = bootstrap?.venues.first(where: { $0.id == venueID }) {
                selectedVenue = match
            }
            Task { await refreshVenueDetail(venueID: venueID) }
        case .paywall:
            showingPaywall = true
        case .courts:
            break
        }
    }

    func refresh() async {
        guard !isRefreshing else { return }
        isRefreshing = true
        defer { isRefreshing = false }

        do {
            let fresh = try await apiClient.fetchBootstrap()
            bootstrap = fresh
            isShowingCachedSnapshot = false
            errorMessage = nil
            isAuthenticated = fresh.identity.authenticated
            if let prefs = fresh.identity.preferences {
                preferences = prefs
            }
            snapshotCache.saveBootstrap(fresh)
            if let current = selectedVenue,
               let updated = fresh.venues.first(where: { $0.id == current.id }) {
                selectedVenue = updated
            }
            if fresh.identity.authenticated {
                await refreshAuthenticatedData()
            } else {
                subscriptionsData = nil
                alertHistory = []
            }
        } catch {
            errorMessage = error.localizedDescription
            if bootstrap != nil {
                isShowingCachedSnapshot = true
            }
        }
    }

    func refreshAuthenticatedData() async {
        async let subsTask = try? apiClient.fetchSubscriptions()
        async let historyTask = try? apiClient.fetchAlertHistory()
        if let subs = await subsTask {
            subscriptionsData = subs
        }
        if let history = await historyTask {
            alertHistory = history.alerts
        }
    }

    func refreshVenueDetail(venueID: String) async {
        guard !isRefreshingVenueDetail else { return }
        isRefreshingVenueDetail = true
        defer { isRefreshingVenueDetail = false }

        do {
            let response = try await apiClient.fetchVenueSlots(venueID: venueID)
            selectedVenue = response.venue
        } catch {
            errorMessage = error.localizedDescription
        }
    }

    func completeAppleSignIn(payload: AppleSignInPayload) async {
        guard !isSigningIn else { return }
        isSigningIn = true
        defer { isSigningIn = false }

        do {
            let deviceID = await authCoordinator.deviceID()
            let response = try await apiClient.signInWithApple(payload: payload, deviceID: deviceID)
            let session = StoredAuthSession(
                accessToken: response.accessToken,
                refreshToken: response.refreshToken,
                userId: response.user.userId,
                deviceId: deviceID
            )
            await authCoordinator.saveSession(session)
            isAuthenticated = true
            preferences = response.user.preferences
            statusBanner = "已通过 Apple 登录"
            errorMessage = nil
            await syncApnsTokenIfAvailable()
            await refresh()
        } catch {
            errorMessage = error.localizedDescription
        }
    }

    func signOutCurrentDevice() async {
        do {
            try await apiClient.logout()
        } catch {
            // Even if network fails, clear local credentials so user exits cleanly.
        }
        await authCoordinator.clearSession()
        isAuthenticated = false
        subscriptionsData = nil
        alertHistory = []
        preferences = .defaultValue
        statusBanner = "已退出当前设备登录"
        await refresh()
    }

    func deleteAccountPermanently(authorizationCode: String? = nil) async -> Bool {
        guard !isDeletingAccount else { return false }
        isDeletingAccount = true
        defer { isDeletingAccount = false }

        do {
            _ = try await apiClient.deleteAccount(authorizationCode: authorizationCode)
            await authCoordinator.clearSession()
            isAuthenticated = false
            subscriptionsData = nil
            alertHistory = []
            preferences = .defaultValue
            statusBanner = "账号及推送配置已即时删除"
            errorMessage = nil
            await refresh()
            return true
        } catch {
            errorMessage = error.localizedDescription
            return false
        }
    }

    func requestPushPermission() async {
        let center = UNUserNotificationCenter.current()
        do {
            let granted = try await center.requestAuthorization(options: [.alert, .sound, .badge])
            await refreshNotificationAuthorizationStatus()
            if granted {
                UIApplication.shared.registerForRemoteNotifications()
                statusBanner = "已开启系统推送通知"
            } else {
                statusBanner = "未开启通知权限，可在系统设置中随时开启"
            }
        } catch {
            errorMessage = "申请通知权限失败：\(error.localizedDescription)"
        }
    }

    func refreshNotificationAuthorizationStatus() async {
        let settings = await UNUserNotificationCenter.current().notificationSettings()
        notificationAuthStatus = settings.authorizationStatus
        if settings.authorizationStatus == .authorized || settings.authorizationStatus == .provisional {
            UIApplication.shared.registerForRemoteNotifications()
        }
    }

    func savePreferences(_ updated: UserPreferences) async {
        do {
            let saved = try await apiClient.updatePreferences(updated)
            preferences = saved
            statusBanner = "提醒偏好已保存"
            errorMessage = nil
        } catch {
            errorMessage = error.localizedDescription
        }
    }

    func triggerSelfTestPush() async {
        guard !isSendingTestPush else { return }
        isSendingTestPush = true
        defer { isSendingTestPush = false }
        do {
            _ = try await apiClient.sendSelfTestPush()
            statusBanner = "测试推送已入队，几秒内将送达本机"
            errorMessage = nil
        } catch {
            errorMessage = error.localizedDescription
        }
    }

    func createSubscription(_ payload: CreateSubscriptionPayload) async -> Bool {
        do {
            _ = try await apiClient.createSubscription(payload)
            statusBanner = "订阅规则已创建，下次巡检自动开始盯场"
            errorMessage = nil
            await refresh()
            return true
        } catch {
            errorMessage = error.localizedDescription
            return false
        }
    }

    func deleteSubscription(id: String) async {
        do {
            try await apiClient.deleteSubscription(id: id)
            statusBanner = "已取消该订阅规则"
            errorMessage = nil
            await refresh()
        } catch {
            errorMessage = error.localizedDescription
        }
    }

    func toggleDatePause(dateString: String) async {
        let currentlyPaused = subscriptionsData?.pausedDates.contains(dateString) == true
        let action = currentlyPaused ? "resume" : "pause"
        do {
            let result = try await apiClient.updateDatePauses(action: action, dates: [dateString])
            if let existing = subscriptionsData {
                subscriptionsData = SubscriptionsListResponse(
                    tier: existing.tier,
                    maxSubscriptions: existing.maxSubscriptions,
                    serverDate: result.serverDate,
                    pausedDates: result.pausedDates,
                    subscriptions: existing.subscriptions
                )
            }
            statusBanner = action == "pause" ? "已暂停 \(dateString) 的空场提醒" : "已恢复 \(dateString) 的空场提醒"
            errorMessage = nil
        } catch {
            errorMessage = error.localizedDescription
        }
    }

    private func syncApnsTokenIfAvailable() async {
        guard isAuthenticated, let token = latestApnsToken else { return }
        let deviceID = await authCoordinator.deviceID()
        let authorized = notificationAuthStatus == .authorized || notificationAuthStatus == .provisional
        try? await apiClient.registerAPNsDevice(
            deviceID: deviceID,
            apnsToken: token,
            apnsEnvironment: latestApnsEnvironment,
            appVersion: config.appVersion,
            iosVersion: UIDevice.current.systemVersion,
            notificationsAuthorized: authorized
        )
    }

    private func observeSystemNotifications() {
        NotificationCenter.default.publisher(for: CourtNotificationAction.apnsTokenUpdatedNotificationName)
            .receive(on: RunLoop.main)
            .sink { [weak self] notification in
                guard let self,
                      let token = notification.userInfo?["apnsToken"] as? String else { return }
                let env = (notification.userInfo?["apnsEnvironment"] as? String)
                    ?? ZacksAppDelegate.currentApnsEnvironment
                self.latestApnsToken = token
                self.latestApnsEnvironment = env
                Task { await self.syncApnsTokenIfAvailable() }
            }
            .store(in: &cancellables)

        NotificationCenter.default.publisher(for: CourtNotificationAction.openVenueNotificationName)
            .receive(on: RunLoop.main)
            .sink { [weak self] notification in
                guard let self,
                      let venueID = notification.userInfo?["venueId"] as? String else { return }
                if let match = self.bootstrap?.venues.first(where: { $0.id == venueID }) {
                    self.selectedVenue = match
                }
                Task { await self.refreshVenueDetail(venueID: venueID) }
            }
            .store(in: &cancellables)
    }
}
