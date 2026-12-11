import SwiftUI

struct CourtsTabView: View {
    @ObservedObject var store: AppStore

    var body: some View {
        NavigationStack {
            Group {
                if store.isLoading && store.bootstrap == nil {
                    ProgressView("正在同步深圳网球场空位…")
                        .frame(maxWidth: .infinity, maxHeight: .infinity)
                } else if let bootstrap = store.bootstrap {
                    contentList(bootstrap: bootstrap)
                } else {
                    ContentUnavailableView {
                        Label("暂未获取到空场数据", systemImage: "wifi.exclamationmark")
                    } description: {
                        Text(store.errorMessage ?? "请检查网络连接后重试。")
                    } actions: {
                        Button("重新加载") {
                            Task { await store.refresh() }
                        }
                        .buttonStyle(.borderedProminent)
                    }
                }
            }
            .navigationTitle("深圳空场")
            .searchable(text: $store.searchText, prompt: "搜索场馆或订场小程序")
            .refreshable {
                await store.refresh()
            }
            .sheet(item: $store.selectedVenue) { venue in
                VenueDetailSheet(
                    venue: venue,
                    isOffHours: store.bootstrap?.inspectionWindow.isOffHours ?? false,
                    isRefreshing: store.isRefreshingVenueDetail,
                    onRefresh: {
                        Task { await store.refreshVenueDetail(venueID: venue.id) }
                    }
                )
            }
        }
    }

    @ViewBuilder
    private func contentList(bootstrap: IosBootstrapResponse) -> some View {
        List {
            Section {
                LuluStatusCard(
                    lulu: bootstrap.lulu,
                    metrics: bootstrap.metrics,
                    generatedAt: bootstrap.generatedAt,
                    isShowingCachedSnapshot: store.isShowingCachedSnapshot
                )
                .listRowInsets(EdgeInsets(top: 8, leading: 16, bottom: 8, trailing: 16))
                .listRowBackground(Color.clear)
                .listRowSeparator(.hidden)
            }

            if bootstrap.inspectionWindow.isOffHours || bootstrap.inspectionWindow.nextResumeLabel != nil {
                Section {
                    HStack(alignment: .top, spacing: 10) {
                        Image(systemName: bootstrap.inspectionWindow.isOffHours ? "moon.stars.fill" : "clock.badge.exclamationmark")
                            .foregroundStyle(bootstrap.inspectionWindow.isOffHours ? .indigo : .orange)
                            .padding(.top, 2)
                        VStack(alignment: .leading, spacing: 4) {
                            Text("\(bootstrap.inspectionWindow.title) · 深圳 \(bootstrap.inspectionWindow.localTimeLabel)")
                                .font(.subheadline.weight(.semibold))
                            Text(bootstrap.inspectionWindow.message)
                                .font(.caption)
                                .foregroundStyle(.secondary)
                        }
                    }
                    .padding(.vertical, 4)
                }
            }

            if let errorMessage = store.errorMessage {
                Section {
                    Label(errorMessage, systemImage: "exclamationmark.circle.fill")
                        .font(.caption)
                        .foregroundStyle(.orange)
                }
            }

            Section {
                Picker("筛选场馆", selection: $store.filterMode) {
                    ForEach(VenueFilterMode.allCases) { mode in
                        Text(mode.label).tag(mode)
                    }
                }
                .pickerStyle(.segmented)
                .listRowInsets(EdgeInsets(top: 4, leading: 16, bottom: 4, trailing: 16))
                .listRowBackground(Color.clear)
                .listRowSeparator(.hidden)
            }

            Section {
                if store.filteredVenues.isEmpty {
                    ContentUnavailableView(
                        store.filterMode == .availableOnly ? "当前暂无可订空场" : "未找到匹配场馆",
                        systemImage: "sportscourt",
                        description: Text(
                            store.filterMode == .availableOnly
                                ? "场馆正在分钟级自动巡检，下拉刷新或订阅推送第一时间获知放场。"
                                : "试试更换场馆名称或清空搜索关键词。"
                        )
                    )
                    .listRowBackground(Color.clear)
                } else {
                    ForEach(store.filteredVenues) { venue in
                        Button {
                            store.selectedVenue = venue
                        } label: {
                            VenueRowView(venue: venue)
                        }
                        .buttonStyle(.plain)
                    }
                }
            } header: {
                Text("活跃监测场馆（\(store.filteredVenues.count)）")
            }
        }
        .listStyle(.insetGrouped)
    }
}

private struct VenueRowView: View {
    let venue: VenueSummary

    var body: some View {
        HStack(spacing: 12) {
            VStack(alignment: .leading, spacing: 6) {
                HStack(spacing: 6) {
                    Circle()
                        .fill(venue.healthy ? Color.green : Color.orange)
                        .frame(width: 8, height: 8)
                    Text(venue.name)
                        .font(.body.weight(.semibold))
                        .foregroundStyle(.primary)
                }

                HStack(spacing: 8) {
                    if let programName = venue.bookingChannel.miniProgramName {
                        Label(programName, systemImage: "arrow.up.forward.app")
                            .font(.caption)
                            .foregroundStyle(.secondary)
                    }
                    Text(TimestampFormatter.relativeInspectionLabel(from: venue.lastInspectionAt))
                        .font(.caption)
                        .foregroundStyle(.tertiary)
                }
            }

            Spacer()

            VStack(alignment: .trailing, spacing: 4) {
                Text(venue.availableSlotCount > 0 ? "\(venue.availableSlotCount) 个空位" : "暂无空位")
                    .font(.caption.weight(.semibold).monospacedDigit())
                    .padding(.horizontal, 10)
                    .padding(.vertical, 5)
                    .background(
                        venue.availableSlotCount > 0
                            ? Color("AccentColor").opacity(0.16)
                            : Color.secondary.opacity(0.12),
                        in: Capsule()
                    )
                    .foregroundStyle(venue.availableSlotCount > 0 ? Color("AccentColor") : .secondary)

                if let firstSlot = venue.availableSlots.first {
                    Text("\(VenueSummary.formatBookingDate(firstSlot.bookingDate)) \(firstSlot.startTime)")
                        .font(.caption2.monospacedDigit())
                        .foregroundStyle(.secondary)
                }
            }
        }
        .padding(.vertical, 4)
        .contentShape(Rectangle())
    }
}
