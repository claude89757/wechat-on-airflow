import SwiftUI
import UIKit

struct VenueDetailSheet: View {
    let venue: VenueSummary
    let isOffHours: Bool
    let isRefreshing: Bool
    let onRefresh: () -> Void

    @Environment(\.dismiss) private var dismiss
    @State private var copiedFeedback = false

    var body: some View {
        NavigationStack {
            List {
                Section("场馆状态") {
                    LabeledContent("巡检状态") {
                        Label(
                            venue.healthy ? "正常监测中" : "巡检重试中",
                            systemImage: venue.healthy ? "checkmark.circle.fill" : "exclamationmark.triangle.fill"
                        )
                        .foregroundStyle(venue.healthy ? .green : .orange)
                    }
                    LabeledContent("最近巡检") {
                        Text(TimestampFormatter.relativeInspectionLabel(from: venue.lastInspectionAt))
                            .foregroundStyle(.secondary)
                    }
                    LabeledContent("当前可订空位") {
                        Text("\(venue.availableSlotCount) 个")
                            .fontWeight(.semibold)
                            .foregroundStyle(venue.availableSlotCount > 0 ? Color("AccentColor") : .secondary)
                    }
                }

                Section("订场渠道（微信官方小程序）") {
                    if let programName = venue.bookingChannel.miniProgramName {
                        LabeledContent("小程序名称") {
                            Text(programName)
                                .fontWeight(.medium)
                        }
                    }

                    if let copyable = venue.bookingChannel.copyablePayload {
                        Button {
                            copyBookingLink(copyable)
                        } label: {
                            HStack {
                                Image(systemName: copiedFeedback ? "checkmark.circle.fill" : "doc.on.doc.fill")
                                Text(copiedFeedback ? "已复制订场口令，快去微信粘贴" : "一键复制订场小程序口令")
                                    .fontWeight(.semibold)
                                Spacer()
                            }
                            .foregroundStyle(.white)
                            .padding(.vertical, 10)
                            .padding(.horizontal, 12)
                            .background(
                                copiedFeedback ? Color.green : Color("AccentColor"),
                                in: RoundedRectangle(cornerRadius: 12, style: .continuous)
                            )
                        }
                        .buttonStyle(.plain)
                        .listRowInsets(EdgeInsets(top: 8, leading: 16, bottom: 8, trailing: 16))
                    }

                    Text(venue.bookingChannel.copyHint)
                        .font(.caption)
                        .foregroundStyle(.secondary)
                }

                if venue.groupedSlotsByDate.isEmpty {
                    Section("实时空场列表") {
                        ContentUnavailableView {
                            Label(
                                isOffHours ? "场馆夜间休馆中" : "暂无可订空场",
                                systemImage: isOffHours ? "moon.zzz.fill" : "calendar.badge.clock"
                            )
                        } description: {
                            Text(
                                isOffHours
                                    ? "深圳大部分场馆于每日 08:00 恢复开放巡检。"
                                    : "该场馆目前已被订满，系统正持续自动监测退场放号。"
                            )
                        }
                        .listRowBackground(Color.clear)
                    }
                } else {
                    ForEach(venue.groupedSlotsByDate) { group in
                        Section(group.displayHeader) {
                            ForEach(group.slots) { slot in
                                HStack {
                                    Text(slot.timeRangeLabel)
                                        .font(.body.weight(.semibold).monospacedDigit())
                                        .foregroundStyle(Color("AccentColor"))
                                    Spacer()
                                    Text(slot.courtName)
                                        .font(.subheadline)
                                        .foregroundStyle(.primary)
                                }
                            }
                        }
                    }
                }
            }
            .navigationTitle(venue.name)
            .navigationBarTitleDisplayMode(.inline)
            .toolbar {
                ToolbarItem(placement: .topBarLeading) {
                    Button("关闭") {
                        dismiss()
                    }
                }
                ToolbarItem(placement: .topBarTrailing) {
                    Button {
                        onRefresh()
                    } label: {
                        if isRefreshing {
                            ProgressView()
                        } else {
                            Image(systemName: "arrow.clockwise")
                        }
                    }
                    .disabled(isRefreshing)
                }
            }
        }
    }

    private func copyBookingLink(_ value: String) {
        UIPasteboard.general.string = value
        let generator = UINotificationFeedbackGenerator()
        generator.notificationOccurred(.success)
        withAnimation {
            copiedFeedback = true
        }
        Task {
            try? await Task.sleep(for: .seconds(3))
            await MainActor.run {
                withAnimation {
                    copiedFeedback = false
                }
            }
        }
    }
}
