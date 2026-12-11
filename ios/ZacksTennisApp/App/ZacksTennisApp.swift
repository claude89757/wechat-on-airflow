import SwiftUI

@main
struct ZacksTennisApp: App {
    @UIApplicationDelegateAdaptor(ZacksAppDelegate.self) private var appDelegate
    @StateObject private var store = AppStore()

    var body: some Scene {
        WindowGroup {
            RootTabView(store: store)
                .task {
                    await store.loadInitialIfNeeded()
                }
                .onOpenURL { url in
                    store.handleIncomingURL(url)
                }
                .sheet(isPresented: $store.showingPaywall) {
                    ProPaywallSheet(store: store, storeKit: store.storeKit)
                }
        }
    }
}
