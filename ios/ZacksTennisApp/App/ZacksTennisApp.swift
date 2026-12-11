import SwiftUI

@main
struct ZacksTennisApp: App {
    @UIApplicationDelegateAdaptor(ZacksAppDelegate.self) private var appDelegate
    @StateObject private var store = AppStore()
    @StateObject private var themeManager = ThemeManager()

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
                .onOpenURL { url in
                    store.handleIncomingURL(url)
                }
                .sheet(isPresented: $store.showingPaywall) {
                    ProPaywallSheet(store: store, storeKit: store.storeKit, themeManager: themeManager)
                        .preferredColorScheme(themeManager.appearance.preferredColorScheme)
                }
                .sheet(isPresented: $store.showingCreateRuleSheet) {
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
