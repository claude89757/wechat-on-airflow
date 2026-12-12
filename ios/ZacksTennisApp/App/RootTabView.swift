import SwiftUI

struct RootTabView: View {
    @ObservedObject var store: AppStore
    @ObservedObject var themeManager: ThemeManager
    @Environment(\.colorScheme) private var colorScheme

    var body: some View {
        let palette = themeManager.palette(for: colorScheme)

        ZStack(alignment: .top) {
            TabView(selection: $store.selectedTab) {
                CourtsTabView(store: store, themeManager: themeManager)
                    .tabItem {
                        Label("找场", systemImage: "sportscourt.fill")
                    }
                    .tag(AppTab.courts)

                SubscriptionsTabView(store: store, themeManager: themeManager)
                    .tabItem {
                        Label("盯场", systemImage: "dot.radiowaves.left.and.right")
                    }
                    .tag(AppTab.alerts)

                AccountTabView(store: store, themeManager: themeManager)
                    .tabItem {
                        Label("我的", systemImage: "person.crop.circle.fill")
                    }
                    .tag(AppTab.account)
            }
            .tint(palette.accent)

            VStack(spacing: 8) {
                if let error = store.errorMessage {
                    FloatingToastView(message: error, isError: true, palette: palette) {
                        withAnimation { store.errorMessage = nil }
                    }
                    .transition(.move(edge: .top).combined(with: .opacity))
                }

                if let banner = store.statusBanner {
                    FloatingToastView(message: banner, isError: false, palette: palette) {
                        withAnimation { store.statusBanner = nil }
                    }
                    .transition(.move(edge: .top).combined(with: .opacity))
                    .task(id: banner) {
                        try? await Task.sleep(for: .seconds(3.2))
                        if store.statusBanner == banner {
                            withAnimation { store.statusBanner = nil }
                        }
                    }
                }
            }
            .padding(.horizontal, 16)
            .padding(.top, 8)
            .zIndex(50)
        }
        .animation(.spring(response: 0.32, dampingFraction: 0.85), value: store.statusBanner)
        .animation(.spring(response: 0.32, dampingFraction: 0.85), value: store.errorMessage)
    }
}
