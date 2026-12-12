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
                        #if DEBUG
                        if ScreenshotDemoSupport.requestedScene != nil {
                            return
                        }
                        #endif
                        Task { await store.handleSceneBecameActive() }
                    }
                }
                .onOpenURL { url in
                    store.handleIncomingURL(url)
                }
                .sheet(isPresented: $store.showingPaywall) {
                    ProPaywallSheet(store: store, storeKit: store.storeKit, themeManager: themeManager)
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
                }
        }
    }
}
