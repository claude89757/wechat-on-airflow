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
    private static let selectedCityStorageKey = "zacks.selectedCityCode.v1"
    private static let selectedSportStorageKey = "zacks.selectedSportType.v1"

    @Published var selectedTab: AppTab = .courts
    @Published var selectedCityCode: String = "shenzhen"
    @Published var selectedSportType: String = "tennis"
    @Published var catalog: CatalogPayload?
    @Published var demandRequests: [VenueRequestItem] = []
    @Published var demandSummary: DemandSummary?
    @Published var isLoadingDemandRequests = false
    @Published var inFlightDemandVotes: Set<String> = []
    @Published var inFlightDemandTags: Set<String> = []
    @Published var adminOverview: AdminOverviewResponse?
    @Published var adminRequests: [AdminVenueRequestItem] = []
    @Published var adminReports: [AdminReportItem] = []
    @Published var adminUsers: [AdminIosUserItem] = []
    @Published var isLoadingAdminWorkspace = false
    @Published var bootstrap: IosBootstrapResponse? {
        didSet {
            daySnapshotsByKey.removeAll(keepingCapacity: true)
        }
    }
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
    @Published var inFlightDatePauses: Set<String> = []

    @Published var filterMode: VenueFilterMode = .all
    @Published var searchText = ""
    @Published var selectedDateISO: String
    @Published var eveningOnly = false
    @Published var indoorOnly = false
    @Published var selectedDistrict: ShenzhenDistrict?
    @Published var favoriteVenueIDs: Set<String> = []
    @Published var selectedVenue: VenueSummary?
    @Published var selectedVenueInitialDateISO: String?
    @Published var isRefreshingVenueDetail = false

    private var latestApnsToken: String?
    private var latestApnsEnvironment: String = ZacksAppDelegate.currentApnsEnvironment
    private var cancellables: Set<AnyCancellable> = []
    private var daySnapshotsByKey: [String: VenueDaySnapshot] = [:]

    private var authEpoch: UInt64 = 0
    private var needsAnotherRefresh = false
    private var refreshTask: Task<Void, Never>?
    private var lastSuccessfulRefreshAt: Date?
    private var hasReloadedWidgetsAfterAuthBootstrap = false
    private var apnsSyncedForAuthEpoch: UInt64?
    private var lastSyncedApnsToken: String?
    private var lastSyncedApnsEnvironment: String?
    private var lastSyncedApnsAuthorized: Bool?
    private var lastConfirmedPreferences: UserPreferences = .defaultValue
    private var pendingPreferencesToSave: UserPreferences?
    private var preferenceSaveTask: Task<Void, Never>?
    private var venueDetailRequestEpoch: UInt64 = 0
    private var venueDetailTask: Task<Void, Never>?
    private var pendingCreateAlertVenueID: String?
    private var pendingPaywallAfterCreateSheetDismiss = false

    init(
        config: AppConfig = .load(),
        apiClient: (any TennisAPIClient)? = nil,
        snapshotCache: (any SnapshotStoring)? = nil,
        sessionStore: (any SessionStoring)? = nil
    ) {
        self.config = config
        let store = sessionStore ?? KeychainSessionStore(
            accessGroup: config.keychainAccessGroup,
            legacyAccessGroup: config.appGroupID
        )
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
        self.selectedCityCode = defaults.string(forKey: Self.selectedCityStorageKey) ?? "shenzhen"
        self.selectedSportType = defaults.string(forKey: Self.selectedSportStorageKey) ?? "tennis"
        self.selectedDateISO = SlotTimelineEngine.upcomingDateOptions(count: 1).first?.isoDate ?? ""
        if let cached = self.snapshotCache.loadBootstrap() {
            self.bootstrap = cached
            self.catalog = cached.catalog
            self.demandSummary = cached.catalog?.demandSummary
            self.isShowingCachedSnapshot = true
        }
        self.isAuthenticated = store.loadSession() != nil
        if let bufferedToken = PushEventBridge.shared.latestApnsToken {
            self.latestApnsToken = bufferedToken
            self.latestApnsEnvironment = PushEventBridge.shared.latestApnsEnvironment
        }
        observeSystemNotifications()
    }

    var activeCatalogSelection: ActiveCatalogEntry {
        if let active = bootstrap?.activeSelection {
            return active
        }
        if let match = catalog?.activeEntries.first(where: {
            $0.cityCode == selectedCityCode && $0.sportType == selectedSportType
        }) {
            return match
        }
        return .shenzhenTennis
    }

    var developingDemandCount: Int {
        demandSummary?.developingCount ?? catalog?.demandSummary.developingCount ?? 0
    }

    func selectCitySport(cityCode: String, sportType: String) async {
        let normalizedCity = cityCode.trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
        let normalizedSport = sportType.trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
        guard !normalizedCity.isEmpty, !normalizedSport.isEmpty else { return }
        if selectedCityCode == normalizedCity && selectedSportType == normalizedSport {
            return
        }
        selectedCityCode = normalizedCity
        selectedSportType = normalizedSport
        sharedDefaults.set(normalizedCity, forKey: Self.selectedCityStorageKey)
        sharedDefaults.set(normalizedSport, forKey: Self.selectedSportStorageKey)
        selectedDistrict = nil
        await refresh()
    }

    var dateOptions: [BookingDateOption] {
        SlotTimelineEngine.upcomingDateOptions(count: 4)
    }

    func daySnapshot(for venue: VenueSummary, on dateISO: String? = nil) -> VenueDaySnapshot {
        let targetDate = dateISO ?? selectedDateISO
        let key = "\(venue.id)|\(targetDate)|\(venue.availableSlotCount)|\(venue.lastInspectionAt ?? "")"
        if let cached = daySnapshotsByKey[key] {
            return cached
        }
        let computed = SlotTimelineEngine.snapshot(for: venue, on: targetDate)
        daySnapshotsByKey[key] = computed
        return computed
    }

    var latestVenueInspectionAt: String? {
        guard let venues = bootstrap?.venues, !venues.isEmpty else {
            return bootstrap?.generatedAt
        }
        var bestDate: Date?
        var bestISO: String?
        for venue in venues {
            guard let iso = venue.lastInspectionAt,
                  let parsed = TimestampFormatter.parseISO8601(iso) else {
                continue
            }
            if bestDate == nil || parsed > bestDate! {
                bestDate = parsed
                bestISO = iso
            }
        }
        return bestISO ?? bootstrap?.generatedAt
    }

    var dailyPushLimit: Int {
        if isPro {
            return bootstrap?.tierPolicy.pro.dailyPushLimit ?? 200
        }
        return bootstrap?.tierPolicy.free.dailyPushLimit ?? 10
    }

    var pushesToday: Int {
        guard isAuthenticated else { return 0 }
        return bootstrap?.identity.pushesToday ?? 0
    }

    var isDailyPushQuotaExhausted: Bool {
        isAuthenticated && pushesToday >= dailyPushLimit
    }

    var eligibleSubscriptionCount: Int {
        (subscriptionsData?.subscriptions ?? []).filter { $0.active && $0.eligible }.count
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

    func requestCreateAlertAfterVenueDismiss(venueID: String) {
        pendingCreateAlertVenueID = venueID
    }

    func handleVenueSheetDismissed() {
        if selectedVenue == nil {
            selectedVenueInitialDateISO = nil
        }
        if let venueID = pendingCreateAlertVenueID {
            pendingCreateAlertVenueID = nil
            openCreateAlert(prefillVenueID: venueID)
        }
    }

    func requestPaywallAfterCreateSheetDismiss() {
        pendingPaywallAfterCreateSheetDismiss = true
    }

    func handleCreateRuleSheetDismissed() {
        if pendingPaywallAfterCreateSheetDismiss {
            pendingPaywallAfterCreateSheetDismiss = false
            showingPaywall = true
        }
    }

    var isPro: Bool {
        isAuthenticated && bootstrap?.identity.tier == "pro"
    }

    var isAdmin: Bool {
        isAuthenticated && bootstrap?.identity.isAdmin == true
    }

    var adminPendingSummary: AdminPendingSummary? {
        isAdmin ? bootstrap?.identity.adminSummary : nil
    }

    var hasActiveAutoRenewingSubscription: Bool {
        isAuthenticated && bootstrap?.identity.entitlement?.autoRenewStatus == true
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
        if let pendingNav = PushEventBridge.shared.consumePendingVenueNavigation() {
            openVenue(venueID: pendingNav.venueId, bookingDate: pendingNav.bookingDate)
        }
        await refresh()
        if isAuthenticated {
            await storeKit.syncUnfinishedTransactions(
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
        }
        isLoading = false
    }

    func handleSceneBecameActive(now: Date = Date()) async {
        rollSelectedDateForwardIfNeeded(now: now)
        let previousAuthStatus = notificationAuthStatus
        await refreshNotificationAuthorizationStatus()
        if isAuthenticated {
            let authChanged = notificationAuthStatus != previousAuthStatus
            if authChanged || needsApnsSync {
                await syncApnsTokenIfAvailable(force: authChanged)
            }
        }
        guard !isLoading, !isRefreshing else { return }
        let isStale: Bool
        if let last = lastSuccessfulRefreshAt {
            isStale = now.timeIntervalSince(last) > 30
        } else {
            isStale = true
        }
        if bootstrap == nil || isStale {
            await refresh()
        }
    }

    func rollSelectedDateForwardIfNeeded(now: Date = Date()) {
        guard let todayISO = SlotTimelineEngine.upcomingDateOptions(from: now, count: 1).first?.isoDate,
              !todayISO.isEmpty else {
            return
        }
        if selectedDateISO.isEmpty || selectedDateISO < todayISO {
            selectedDateISO = todayISO
        }
    }

    func purchasePro(product: Product) async throws -> StorePurchaseOutcome {
        let resolvedUserID: String?
        if let id = bootstrap?.identity.userId {
            resolvedUserID = id
        } else {
            resolvedUserID = await authCoordinator.currentSession()?.userId
        }
        guard let userID = resolvedUserID else {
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

    func openVenue(venueID: String, bookingDate: String? = nil) {
        selectedTab = .courts
        if let bookingDate, !bookingDate.isEmpty {
            selectedVenueInitialDateISO = bookingDate
            if dateOptions.contains(where: { $0.isoDate == bookingDate }) {
                selectedDateISO = bookingDate
            }
        } else {
            selectedVenueInitialDateISO = nil
        }
        if let match = bootstrap?.venues.first(where: { $0.id == venueID }) {
            selectedVenue = match
            Task { await refreshVenueDetail(venueID: venueID, allowPresentIfNil: false) }
        } else {
            Task { await refreshVenueDetail(venueID: venueID, allowPresentIfNil: true) }
        }
    }

    func handleIncomingURL(_ url: URL) {
        guard let deepLink = ZacksDeepLink.parse(url) else { return }
        switch deepLink {
        case .venue(let venueID):
            openVenue(venueID: venueID, bookingDate: nil)
        case .paywall:
            showingPaywall = true
        case .courts:
            selectedTab = .courts
        case .alerts:
            selectedTab = .alerts
        case .account:
            selectedTab = .account
        }
    }

    func refresh() async {
        if let existing = refreshTask {
            needsAnotherRefresh = true
            await existing.value
            return
        }
        let task = Task { [weak self] in
            guard let self else { return }
            self.isRefreshing = true
            defer {
                self.isRefreshing = false
                self.refreshTask = nil
            }

            repeat {
                self.needsAnotherRefresh = false
                let startEpoch = self.authEpoch

                do {
                    let fresh = try await self.apiClient.fetchBootstrap(
                        city: self.selectedCityCode,
                        sport: self.selectedSportType
                    )
                    if self.authEpoch != startEpoch {
                        self.needsAnotherRefresh = true
                        continue
                    }
                    self.bootstrap = fresh
                    if let freshCatalog = fresh.catalog {
                        self.catalog = freshCatalog
                        self.demandSummary = freshCatalog.demandSummary
                    }
                    if let active = fresh.activeSelection {
                        self.selectedCityCode = active.cityCode
                        self.selectedSportType = active.sportType
                    }
                    self.isShowingCachedSnapshot = false
                    self.errorMessage = nil
                    self.lastSuccessfulRefreshAt = Date()
                    self.isAuthenticated = fresh.identity.authenticated
                    if var prefs = fresh.identity.preferences {
                        prefs.soundPreference = NotificationSoundCatalog.normalize(prefs.soundPreference)
                        self.lastConfirmedPreferences = prefs
                        if self.preferenceSaveTask == nil {
                            self.preferences = prefs
                        }
                    }
                    self.snapshotCache.saveBootstrap(fresh)
                    if let current = self.selectedVenue,
                       let updated = fresh.venues.first(where: { $0.id == current.id }) {
                        self.selectedVenue = updated
                    }
                    if fresh.identity.authenticated {
                        if !self.hasReloadedWidgetsAfterAuthBootstrap {
                            self.hasReloadedWidgetsAfterAuthBootstrap = true
                            WidgetCenter.shared.reloadAllTimelines()
                        }
                        await self.refreshAuthenticatedData(expectedEpoch: startEpoch)
                        if self.needsApnsSync {
                            await self.syncApnsTokenIfAvailable()
                        }
                    } else {
                        self.subscriptionsData = nil
                        self.alertHistory = []
                    }
                } catch is CancellationError {
                    if !self.needsAnotherRefresh {
                        return
                    }
                } catch {
                    if self.authEpoch != startEpoch {
                        self.needsAnotherRefresh = true
                        continue
                    }
                    self.errorMessage = error.localizedDescription
                    if self.bootstrap != nil {
                        self.isShowingCachedSnapshot = true
                    }
                }
            } while self.needsAnotherRefresh
        }
        refreshTask = task
        await task.value
    }

    func refreshAuthenticatedData(expectedEpoch: UInt64? = nil) async {
        let targetEpoch = expectedEpoch ?? authEpoch
        async let subsTask = try? apiClient.fetchSubscriptions()
        async let historyTask = try? apiClient.fetchAlertHistory()
        let subs = await subsTask
        let history = await historyTask
        guard authEpoch == targetEpoch, isAuthenticated else { return }
        if let subs {
            subscriptionsData = subs
        }
        if let history {
            alertHistory = history.alerts
        }
    }

    func refreshVenueDetail(venueID: String, allowPresentIfNil: Bool = false) async {
        venueDetailTask?.cancel()
        venueDetailRequestEpoch &+= 1
        let myEpoch = venueDetailRequestEpoch
        isRefreshingVenueDetail = true

        let client = apiClient
        let task = Task { [weak self] in
            guard let self else { return }
            defer {
                if self.venueDetailRequestEpoch == myEpoch {
                    self.isRefreshingVenueDetail = false
                }
            }
            do {
                let response = try await client.fetchVenueSlots(venueID: venueID)
                guard !Task.isCancelled, self.venueDetailRequestEpoch == myEpoch else { return }
                let stillViewingSame = self.selectedVenue?.id == venueID
                let canPresent = allowPresentIfNil && self.selectedVenue == nil
                if stillViewingSame || canPresent {
                    self.selectedVenue = response.venue
                }
            } catch is CancellationError {
                return
            } catch {
                guard !Task.isCancelled, self.venueDetailRequestEpoch == myEpoch else { return }
                if allowPresentIfNil && self.selectedVenue == nil {
                    self.selectedVenueInitialDateISO = nil
                }
                self.errorMessage = error.localizedDescription
            }
        }
        venueDetailTask = task
        await task.value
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
            authEpoch &+= 1
            apnsSyncedForAuthEpoch = nil
            await authCoordinator.saveSession(session)
            isAuthenticated = true
            preferenceSaveTask?.cancel()
            pendingPreferencesToSave = nil
            var normalizedPrefs = response.user.preferences
            normalizedPrefs.soundPreference = NotificationSoundCatalog.normalize(normalizedPrefs.soundPreference)
            preferences = normalizedPrefs
            lastConfirmedPreferences = normalizedPrefs
            statusBanner = "已通过 Apple 登录"
            errorMessage = nil
            WidgetCenter.shared.reloadAllTimelines()
            await refreshNotificationAuthorizationStatus()
            await syncApnsTokenIfAvailable(force: true)
            let client = apiClient
            await storeKit.syncUnfinishedTransactions(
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
            await refresh()
        } catch is CancellationError {
            return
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
        authEpoch &+= 1
        apnsSyncedForAuthEpoch = nil
        await authCoordinator.clearSession()
        snapshotCache.clear()
        isAuthenticated = false
        subscriptionsData = nil
        alertHistory = []
        preferenceSaveTask?.cancel()
        pendingPreferencesToSave = nil
        preferences = .defaultValue
        lastConfirmedPreferences = .defaultValue
        stripIdentityFromBootstrap()
        WidgetCenter.shared.reloadAllTimelines()
        statusBanner = "已退出当前设备登录"
        await refresh()
    }

    func deleteAccountPermanently(authorizationCode: String? = nil) async -> Bool {
        guard !isDeletingAccount else { return false }
        isDeletingAccount = true
        defer { isDeletingAccount = false }

        do {
            _ = try await apiClient.deleteAccount(authorizationCode: authorizationCode)
            authEpoch &+= 1
            apnsSyncedForAuthEpoch = nil
            await authCoordinator.clearSession()
            snapshotCache.clear()
            isAuthenticated = false
            subscriptionsData = nil
            alertHistory = []
            preferenceSaveTask?.cancel()
            pendingPreferencesToSave = nil
            preferences = .defaultValue
            lastConfirmedPreferences = .defaultValue
            stripIdentityFromBootstrap()
            WidgetCenter.shared.reloadAllTimelines()
            statusBanner = "账号及推送配置已即时删除"
            errorMessage = nil
            await refresh()
            return true
        } catch is CancellationError {
            return false
        } catch {
            errorMessage = error.localizedDescription
            return false
        }
    }

    private func stripIdentityFromBootstrap() {
        guard let current = bootstrap else { return }
        bootstrap = IosBootstrapResponse(
            generatedAt: current.generatedAt,
            service: current.service,
            inspectionWindow: current.inspectionWindow,
            lulu: current.lulu,
            metrics: current.metrics,
            tierPolicy: current.tierPolicy,
            subscriptionCatalog: current.subscriptionCatalog,
            activeSelection: current.activeSelection,
            catalog: current.catalog,
            identity: IdentitySummary(
                authenticated: false,
                userId: nil,
                shortId: nil,
                tier: "free",
                activeSubscriptions: 0,
                pushesToday: 0,
                preferences: nil,
                entitlement: nil
            ),
            venues: current.venues
        )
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
            await syncApnsTokenIfAvailable(force: true)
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
        if let start = updated.quietHoursStart,
           let end = updated.quietHoursEnd,
           start == end {
            errorMessage = "勿扰开始时间与结束时间不能相同。"
            return
        }
        preferences = updated
        pendingPreferencesToSave = updated
        if let existing = preferenceSaveTask {
            await existing.value
            return
        }
        let task = Task { [weak self] in
            guard let self else { return }
            defer { self.preferenceSaveTask = nil }
            while let next = self.pendingPreferencesToSave {
                self.pendingPreferencesToSave = nil
                do {
                    var saved = try await self.apiClient.updatePreferences(next)
                    saved.soundPreference = NotificationSoundCatalog.normalize(saved.soundPreference)
                    self.lastConfirmedPreferences = saved
                    if self.pendingPreferencesToSave == nil {
                        self.preferences = saved
                        self.statusBanner = "提醒偏好已保存"
                        self.errorMessage = nil
                    }
                } catch is CancellationError {
                    return
                } catch {
                    if self.pendingPreferencesToSave == nil {
                        self.preferences = self.lastConfirmedPreferences
                        self.errorMessage = error.localizedDescription
                        await self.handleUnauthorizedIfSessionCleared(error)
                    }
                }
            }
        }
        preferenceSaveTask = task
        await task.value
    }

    func triggerSelfTestPush() async {
        guard !isSendingTestPush else { return }
        isSendingTestPush = true
        defer { isSendingTestPush = false }
        do {
            _ = try await apiClient.sendSelfTestPush()
            statusBanner = "测试推送已入队，几秒内将送达本机"
            errorMessage = nil
        } catch is CancellationError {
            return
        } catch {
            errorMessage = error.localizedDescription
            await handleUnauthorizedIfSessionCleared(error)
        }
    }

    func createSubscription(_ payload: CreateSubscriptionPayload) async -> Bool {
        do {
            _ = try await apiClient.createSubscription(payload)
            statusBanner = "订阅规则已创建，下次巡检自动开始盯场"
            errorMessage = nil
            await refresh()
            return true
        } catch is CancellationError {
            return false
        } catch {
            errorMessage = error.localizedDescription
            await handleUnauthorizedIfSessionCleared(error)
            return false
        }
    }

    func deleteSubscription(id: String) async {
        do {
            try await apiClient.deleteSubscription(id: id)
            statusBanner = "已取消该订阅规则"
            errorMessage = nil
            await refresh()
        } catch is CancellationError {
            return
        } catch {
            errorMessage = error.localizedDescription
            await handleUnauthorizedIfSessionCleared(error)
        }
    }

    func toggleDatePause(dateString: String) async {
        guard !inFlightDatePauses.contains(dateString) else { return }
        inFlightDatePauses.insert(dateString)
        defer { inFlightDatePauses.remove(dateString) }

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
            let dayText = VenueSummary.formatBookingDate(dateString)
            statusBanner = action == "pause" ? "已暂停 \(dayText) 的空场提醒" : "已恢复 \(dayText) 的空场提醒"
            errorMessage = nil
        } catch is CancellationError {
            return
        } catch {
            errorMessage = error.localizedDescription
            await handleUnauthorizedIfSessionCleared(error)
        }
    }

    func loadDemandRequests(
        status: String? = nil,
        city: String? = nil,
        sport: String? = nil,
        mine: Bool = false,
        query: String? = nil
    ) async {
        isLoadingDemandRequests = true
        defer { isLoadingDemandRequests = false }
        do {
            let response = try await apiClient.fetchVenueRequests(
                status: status,
                city: city,
                sport: sport,
                mine: mine,
                query: query
            )
            demandRequests = response.items
            demandSummary = response.summary
            errorMessage = nil
        } catch is CancellationError {
            return
        } catch {
            errorMessage = error.localizedDescription
            await handleUnauthorizedIfSessionCleared(error)
        }
    }

    func fetchSimilarDemandRequests(
        query: String,
        city: String?,
        sport: String?
    ) async -> [SimilarVenueRequestMatch] {
        let trimmed = query.trimmingCharacters(in: .whitespacesAndNewlines)
        guard trimmed.count >= 2 else { return [] }
        do {
            return try await apiClient.fetchSimilarVenueRequests(query: trimmed, city: city, sport: sport)
        } catch {
            return []
        }
    }

    func loadDemandDetail(id: String) async -> VenueRequestItem? {
        do {
            let res = try await apiClient.fetchVenueRequestDetail(id: id)
            if let idx = demandRequests.firstIndex(where: { $0.id == id }) {
                demandRequests[idx] = res.request
            }
            return res.request
        } catch is CancellationError {
            return nil
        } catch {
            errorMessage = error.localizedDescription
            return nil
        }
    }

    func submitDemandRequest(_ payload: CreateVenueRequestPayload) async -> VenueRequestItem? {
        guard isAuthenticated else {
            statusBanner = "请先在「我的」登录 Apple 账号后再提交需求单"
            return nil
        }
        do {
            let res = try await apiClient.createVenueRequest(payload)
            demandRequests.insert(res.request, at: 0)
            statusBanner = res.message
            errorMessage = nil
            return res.request
        } catch is CancellationError {
            return nil
        } catch {
            errorMessage = error.localizedDescription
            await handleUnauthorizedIfSessionCleared(error)
            return nil
        }
    }

    func toggleDemandVote(id: String) async -> ToggleVoteResponse? {
        guard isAuthenticated else {
            statusBanner = "请先在「我的」登录 Apple 账号即可 +1 投票"
            return nil
        }
        guard !inFlightDemandVotes.contains(id) else { return nil }
        inFlightDemandVotes.insert(id)
        defer { inFlightDemandVotes.remove(id) }

        do {
            let res = try await apiClient.toggleVenueRequestVote(id: id)
            if let idx = demandRequests.firstIndex(where: { $0.id == id }) {
                demandRequests[idx] = demandRequests[idx].updatingVote(
                    myVoted: res.myVoted,
                    voteCount: res.voteCount
                )
            }
            statusBanner = res.myVoted ? "已 +1 投票，感谢支持！" : "已取消投票"
            errorMessage = nil
            return res
        } catch is CancellationError {
            return nil
        } catch {
            errorMessage = error.localizedDescription
            await handleUnauthorizedIfSessionCleared(error)
            return nil
        }
    }

    func toggleDemandTag(id: String, tagCode: String) async -> ToggleTagResponse? {
        guard isAuthenticated else {
            statusBanner = "请先在「我的」登录 Apple 账号即可快捷表态"
            return nil
        }
        let key = "\(id):\(tagCode)"
        guard !inFlightDemandTags.contains(key) else { return nil }
        inFlightDemandTags.insert(key)
        defer { inFlightDemandTags.remove(key) }

        do {
            let res = try await apiClient.toggleVenueRequestTag(id: id, tagCode: tagCode)
            if let idx = demandRequests.firstIndex(where: { $0.id == id }) {
                demandRequests[idx] = demandRequests[idx].updatingTags(
                    tagCounts: res.tagCounts,
                    myTags: res.myTags
                )
            }
            return res
        } catch is CancellationError {
            return nil
        } catch {
            errorMessage = error.localizedDescription
            await handleUnauthorizedIfSessionCleared(error)
            return nil
        }
    }

    func submitDemandPrivateNote(id: String, noteText: String) async -> Bool {
        guard isAuthenticated else {
            statusBanner = "请先在「我的」登录 Apple 账号后再补充线索"
            return false
        }
        do {
            let res = try await apiClient.submitVenueRequestPrivateNote(id: id, noteText: noteText)
            statusBanner = res.message
            errorMessage = nil
            return res.saved
        } catch is CancellationError {
            return false
        } catch {
            errorMessage = error.localizedDescription
            await handleUnauthorizedIfSessionCleared(error)
            return false
        }
    }

    func reportDemandRequest(id: String, reason: String, detail: String? = nil) async -> Bool {
        guard isAuthenticated else {
            statusBanner = "请先登录 Apple 账号后再提交举报"
            return false
        }
        do {
            let res = try await apiClient.reportVenueRequest(id: id, reason: reason, detail: detail)
            statusBanner = res.message
            errorMessage = nil
            return res.reported
        } catch is CancellationError {
            return false
        } catch {
            errorMessage = error.localizedDescription
            await handleUnauthorizedIfSessionCleared(error)
            return false
        }
    }

    func blockDemandSubmitter(userID: String) async -> Bool {
        guard isAuthenticated else {
            statusBanner = "请先登录 Apple 账号"
            return false
        }
        do {
            let res = try await apiClient.blockUser(blockedUserId: userID)
            demandRequests.removeAll { $0.submitterRef == userID }
            statusBanner = res.message
            errorMessage = nil
            return res.blocked
        } catch is CancellationError {
            return false
        } catch {
            errorMessage = error.localizedDescription
            await handleUnauthorizedIfSessionCleared(error)
            return false
        }
    }

    func loadAdminWorkspace(
        moderation: String = "all",
        reportStatus: String = "open",
        userQuery: String? = nil
    ) async {
        guard isAdmin else { return }
        isLoadingAdminWorkspace = true
        defer { isLoadingAdminWorkspace = false }
        do {
            async let ov = apiClient.fetchAdminOverview()
            async let reqs = apiClient.fetchAdminRequests(moderation: moderation)
            async let reps = apiClient.fetchAdminReports(status: reportStatus)
            async let usrs = apiClient.fetchAdminUsers(query: userQuery)
            let (overviewRes, requestsRes, reportsRes, usersRes) = try await (ov, reqs, reps, usrs)
            adminOverview = overviewRes
            adminRequests = requestsRes.items
            adminReports = reportsRes.items
            adminUsers = usersRes.users
            errorMessage = nil
        } catch is CancellationError {
            return
        } catch {
            errorMessage = error.localizedDescription
            await handleUnauthorizedIfSessionCleared(error)
        }
    }

    func adminApproveRequest(
        id: String,
        title: String?,
        status: String?,
        updateText: String?
    ) async -> Bool {
        do {
            try await apiClient.approveAdminRequest(id: id, title: title, status: status, updateText: updateText)
            statusBanner = "已审核通过并公开公示"
            errorMessage = nil
            await refresh()
            return true
        } catch is CancellationError {
            return false
        } catch {
            errorMessage = error.localizedDescription
            return false
        }
    }

    func adminUpdateRequestStatus(id: String, status: String, updateText: String) async -> Bool {
        do {
            try await apiClient.updateAdminRequestStatus(id: id, status: status, updateText: updateText)
            statusBanner = "官方进度已更新并同步公示"
            errorMessage = nil
            return true
        } catch is CancellationError {
            return false
        } catch {
            errorMessage = error.localizedDescription
            return false
        }
    }

    func adminRejectRequest(id: String, reason: String?) async -> Bool {
        do {
            try await apiClient.rejectAdminRequest(id: id, reason: reason)
            statusBanner = "已驳回/下架该需求单"
            errorMessage = nil
            await refresh()
            return true
        } catch is CancellationError {
            return false
        } catch {
            errorMessage = error.localizedDescription
            return false
        }
    }

    func adminMergeRequest(sourceID: String, targetID: String) async -> Bool {
        do {
            try await apiClient.mergeAdminRequest(sourceID: sourceID, targetID: targetID)
            statusBanner = "已合并至目标主需求单"
            errorMessage = nil
            await refresh()
            return true
        } catch is CancellationError {
            return false
        } catch {
            errorMessage = error.localizedDescription
            return false
        }
    }

    func adminResolveReport(id: String, action: String, note: String? = nil) async -> Bool {
        do {
            try await apiClient.resolveAdminReport(id: id, action: action, note: note)
            statusBanner = action == "remove_content" ? "已下架对应需求单并结案" : "举报已标记结案"
            errorMessage = nil
            await refresh()
            return true
        } catch is CancellationError {
            return false
        } catch {
            errorMessage = error.localizedDescription
            return false
        }
    }

    func adminSetCompPro(userID: String, action: String, durationDays: Int = 0) async -> Bool {
        do {
            let res = try await apiClient.setAdminCompPro(userID: userID, action: action, durationDays: durationDays)
            statusBanner = res.message
            errorMessage = nil
            return true
        } catch is CancellationError {
            return false
        } catch {
            errorMessage = error.localizedDescription
            return false
        }
    }

    private func handleUnauthorizedIfSessionCleared(_ error: Error) async {
        guard let apiError = error as? APIError,
              case .serverError(let statusCode, _) = apiError,
              statusCode == 401 else {
            return
        }
        if await authCoordinator.currentSession() == nil {
            authEpoch &+= 1
            apnsSyncedForAuthEpoch = nil
            snapshotCache.clear()
            isAuthenticated = false
            subscriptionsData = nil
            alertHistory = []
            preferences = .defaultValue
            lastConfirmedPreferences = .defaultValue
            stripIdentityFromBootstrap()
            WidgetCenter.shared.reloadAllTimelines()
        }
    }

    private var needsApnsSync: Bool {
        guard isAuthenticated, let token = latestApnsToken else { return false }
        let authorized = notificationAuthStatus == .authorized || notificationAuthStatus == .provisional
        return apnsSyncedForAuthEpoch != authEpoch
            || lastSyncedApnsToken != token
            || lastSyncedApnsEnvironment != latestApnsEnvironment
            || lastSyncedApnsAuthorized != authorized
    }

    private func syncApnsTokenIfAvailable(force: Bool = false) async {
        guard isAuthenticated, let token = latestApnsToken else { return }
        if notificationAuthStatus == .notDetermined {
            let settings = await UNUserNotificationCenter.current().notificationSettings()
            notificationAuthStatus = settings.authorizationStatus
        }
        let currentEpoch = authEpoch
        let authorized = notificationAuthStatus == .authorized || notificationAuthStatus == .provisional
        if !force,
           apnsSyncedForAuthEpoch == currentEpoch,
           lastSyncedApnsToken == token,
           lastSyncedApnsEnvironment == latestApnsEnvironment,
           lastSyncedApnsAuthorized == authorized {
            return
        }
        let deviceID: String
        if let sessionDeviceID = await authCoordinator.currentSession()?.deviceId {
            deviceID = sessionDeviceID
        } else {
            deviceID = await authCoordinator.deviceID()
        }
        do {
            try await apiClient.registerAPNsDevice(
                deviceID: deviceID,
                apnsToken: token,
                apnsEnvironment: latestApnsEnvironment,
                appVersion: "\(config.appVersion) (\(config.buildNumber))",
                iosVersion: UIDevice.current.systemVersion,
                notificationsAuthorized: authorized
            )
            if authEpoch == currentEpoch {
                apnsSyncedForAuthEpoch = currentEpoch
                lastSyncedApnsToken = token
                lastSyncedApnsEnvironment = latestApnsEnvironment
                lastSyncedApnsAuthorized = authorized
            }
        } catch {
            // Keep apnsSyncedForAuthEpoch unsynced so next refresh or foreground retries automatically.
        }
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
                let bookingDate = notification.userInfo?["bookingDate"] as? String
                _ = PushEventBridge.shared.consumePendingVenueNavigation()
                self.openVenue(venueID: venueID, bookingDate: bookingDate)
            }
            .store(in: &cancellables)

        NotificationCenter.default.publisher(for: CourtNotificationAction.datePausesUpdatedNotificationName)
            .receive(on: RunLoop.main)
            .sink { [weak self] notification in
                guard let self,
                      let pausedDates = notification.userInfo?["pausedDates"] as? [String],
                      let existing = self.subscriptionsData else { return }
                let serverDate = (notification.userInfo?["serverDate"] as? String) ?? existing.serverDate
                self.subscriptionsData = SubscriptionsListResponse(
                    tier: existing.tier,
                    maxSubscriptions: existing.maxSubscriptions,
                    serverDate: serverDate,
                    pausedDates: pausedDates,
                    subscriptions: existing.subscriptions
                )
            }
            .store(in: &cancellables)
    }
}
