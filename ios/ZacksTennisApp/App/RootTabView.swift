import SwiftUI

struct RootTabView: View {
    @ObservedObject var store: AppStore
    @ObservedObject var themeManager: ThemeManager
    @Environment(\.colorScheme) private var colorScheme
    @Environment(\.accessibilityReduceMotion) private var reduceMotion

    /// Reduce-motion aware animation for banners (nil = no animation).
    private var bannerAnimation: Animation? {
        reduceMotion ? nil : .easeInOut(duration: 0.25)
    }

    private var bannerTransition: AnyTransition {
        reduceMotion ? .opacity : .move(edge: .top).combined(with: .opacity)
    }

    var body: some View {
        let palette = themeManager.palette(for: colorScheme)

        // System TabView: Liquid Glass tab bar on iOS 26, standard bar earlier.
        TabView(selection: $store.selectedTab) {
            CourtsTabView(store: store, themeManager: themeManager)
                .tabItem {
                    Label("找场", systemImage: "sportscourt.fill")
                }
                .tag(AppTab.courts)

            SubscriptionsTabView(store: store, themeManager: themeManager)
                .tabItem {
                    Label("盯场", systemImage: "bell.badge.fill")
                }
                .tag(AppTab.alerts)

            AccountTabView(store: store, themeManager: themeManager)
                .tabItem {
                    Label("我的", systemImage: "person.crop.circle.fill")
                }
                .tag(AppTab.account)
        }
        .tint(palette.accent)
        // Errors live in the top safe-area inset: they sit below the status bar, never cover
        // content, and stay until dismissed or replaced.
        .safeAreaInset(edge: .top, spacing: 0) {
            if let error = store.errorMessage {
                FloatingToastView(message: error, isError: true, palette: palette) {
                    store.errorMessage = nil
                }
                .padding(.horizontal, 16)
                .padding(.vertical, 6)
                .transition(bannerTransition)
            }
        }
        // Success banners are a light, auto-dismissing overlay below the top safe area.
        .overlay(alignment: .top) {
            if let banner = store.statusBanner {
                FloatingToastView(message: banner, isError: false, palette: palette) {
                    store.statusBanner = nil
                }
                .padding(.horizontal, 16)
                .padding(.top, 8)
                .transition(bannerTransition)
                .task(id: banner) {
                    try? await Task.sleep(for: .seconds(3.2))
                    if store.statusBanner == banner {
                        store.statusBanner = nil
                    }
                }
            }
        }
        .animation(bannerAnimation, value: store.statusBanner)
        .animation(bannerAnimation, value: store.errorMessage)
        .onChange(of: store.errorMessage) { _, newValue in
            if let newValue {
                AccessibilityNotification.Announcement(newValue).post()
            }
        }
        .onChange(of: store.statusBanner) { _, newValue in
            if let newValue {
                AccessibilityNotification.Announcement(newValue).post()
            }
        }
    }
}
