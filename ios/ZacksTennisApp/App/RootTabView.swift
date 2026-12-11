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

            if let banner = store.statusBanner {
                FloatingToastView(message: banner, isError: false, palette: palette) {
                    withAnimation { store.statusBanner = nil }
                }
                .padding(.horizontal, 16)
                .padding(.top, 8)
                .transition(.move(edge: .top).combined(with: .opacity))
                .zIndex(50)
                .task(id: banner) {
                    try? await Task.sleep(for: .seconds(3.2))
                    if store.statusBanner == banner {
                        withAnimation { store.statusBanner = nil }
                    }
                }
            }
        }
        .animation(.spring(response: 0.32, dampingFraction: 0.85), value: store.statusBanner)
    }
}
