import SwiftUI

struct RootTabView: View {
    @ObservedObject var store: AppStore

    var body: some View {
        TabView {
            CourtsTabView(store: store)
                .tabItem {
                    Label("空场", systemImage: "sportscourt.fill")
                }

            SubscriptionsTabView(store: store)
                .tabItem {
                    Label("订阅", systemImage: "bell.badge.fill")
                }

            AccountTabView(store: store)
                .tabItem {
                    Label("我的", systemImage: "person.crop.circle.fill")
                }
        }
        .tint(Color("AccentColor"))
    }
}
