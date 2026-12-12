import SwiftUI

@main
struct ZacksTennisApp: App {
    @UIApplicationDelegateAdaptor(ZacksAppDelegate.self) private var appDelegate
    @StateObject private var store = AppStore()
    @StateObject private var themeManager = ThemeManager()
    @Environment(\.scenePhase) private var scenePhase

    var body: some Scene {
        WindowGroup {
            RootTabView(store: store, themeManager: themeManager)
                .preferredColorScheme(themeManager.appearance.preferredColorScheme)
                .task {
                    #if DEBUG
                    if ScreenshotDemoSupport.applyIfRequested(store: store, themeManager: themeManager) {
                        return
                    }
                    #endif
                    await store.loadInitialIfNeeded()
                }
                .onChange(of: scenePhase) { _, newPhase in
                    if newPhase == .active {
                        Task { await store.handleSceneBecameActive() }
                    }
                }
                .onOpenURL { url in
                    store.handleIncomingURL(url)
                }
                .sheet(isPresented: $store.showingPaywall) {
                    ProPaywallSheet(store: store, storeKit: store.storeKit, themeManager: themeManager)
                        .preferredColorScheme(themeManager.appearance.preferredColorScheme)
                }
                .sheet(
                    isPresented: $store.showingCreateRuleSheet,
                    onDismiss: { store.handleCreateRuleSheetDismissed() }
                ) {
                    CreateSubscriptionSheet(
                        store: store,
                        themeManager: themeManager,
                        initialVenueIDs: store.prefilledRuleVenueIDs
                    )
                    .preferredColorScheme(themeManager.appearance.preferredColorScheme)
                }
        }
    }
}
