import SwiftUI

struct CreateSubscriptionSheet: View {
    @ObservedObject var store: AppStore
    @Environment(\.dismiss) private var dismiss

    @State private var selectedVenueIDs: Set<String> = []
    @State private var startHour = 18
    @State private var endHour = 22
    @State private var selectedWeekdays: Set<Int> = [1, 2, 3, 4, 5, 6, 7]
    @State private var termCode = "7d"
    @State private var isSubmitting = false

    private let weekdayOptions: [(Int, String)] = [
        (1, "一"), (2, "二"), (3, "三"), (4, "四"), (5, "五"), (6, "六"), (7, "日"),
    ]

    private var availableTerms: [(code: String, label: String)] {
        if store.isPro {
            return [
                ("pro_ongoing", "订阅期内长期有效（Pro）"),
                ("14d", "14 天"),
                ("7d", "7 天"),
            ]
        }
        return [
            ("7d", "7 天"),
            ("14d", "14 天"),
        ]
    }

    private var canSubmit: Bool {
        !selectedVenueIDs.isEmpty && !selectedWeekdays.isEmpty && startHour < endHour && !isSubmitting
    }

    var body: some View {
        NavigationStack {
            Form {
                Section("选择盯场场馆（已选 \(selectedVenueIDs.count) 家）") {
                    ForEach(store.bootstrap?.venues ?? []) { venue in
                        Button {
                            toggleVenue(venue.id)
                        } label: {
                            HStack {
                                Image(
                                    systemName: selectedVenueIDs.contains(venue.id)
                                        ? "checkmark.circle.fill"
                                        : "circle"
                                )
                                .foregroundStyle(
                                    selectedVenueIDs.contains(venue.id)
                                        ? Color("AccentColor")
                                        : .secondary
                                )
                                Text(venue.name)
                                    .foregroundStyle(.primary)
                                Spacer()
                                if venue.availableSlotCount > 0 {
                                    Text("\(venue.availableSlotCount) 空位")
                                        .font(.caption)
                                        .foregroundStyle(Color("AccentColor"))
                                }
                            }
                        }
                        .buttonStyle(.plain)
                    }
                }

                Section("目标时段") {
                    Picker("开始时间", selection: $startHour) {
                        ForEach(7 ..< 23, id: \.self) { hour in
                            Text(String(format: "%02d:00", hour)).tag(hour)
                        }
                    }
                    Picker("结束时间", selection: $endHour) {
                        ForEach(8 ..< 24, id: \.self) { hour in
                            Text(String(format: "%02d:00", hour)).tag(hour)
                        }
                    }
                    if startHour >= endHour {
                        Text("结束时间必须晚于开始时间")
                            .font(.caption)
                            .foregroundStyle(.red)
                    }
                }

                Section("每周生效日") {
                    HStack(spacing: 8) {
                        presetButton("每天", days: [1, 2, 3, 4, 5, 6, 7])
                        presetButton("工作日", days: [1, 2, 3, 4, 5])
                        presetButton("周末", days: [6, 7])
                    }
                    HStack(spacing: 6) {
                        ForEach(weekdayOptions, id: \.0) { day, label in
                            Button {
                                if selectedWeekdays.contains(day) {
                                    selectedWeekdays.remove(day)
                                } else {
                                    selectedWeekdays.insert(day)
                                }
                            } label: {
                                Text(label)
                                    .font(.caption.weight(.semibold))
                                    .frame(maxWidth: .infinity)
                                    .padding(.vertical, 8)
                                    .background(
                                        selectedWeekdays.contains(day)
                                            ? Color("AccentColor")
                                            : Color.secondary.opacity(0.14),
                                        in: RoundedRectangle(cornerRadius: 8, style: .continuous)
                                    )
                                    .foregroundStyle(selectedWeekdays.contains(day) ? .white : .primary)
                            }
                            .buttonStyle(.plain)
                        }
                    }
                }

                Section("规则有效期") {
                    Picker("有效期", selection: $termCode) {
                        ForEach(availableTerms, id: \.code) { item in
                            Text(item.label).tag(item.code)
                        }
                    }
                    .pickerStyle(.inline)
                    .labelsHidden()
                }
            }
            .navigationTitle("新建盯场规则")
            .navigationBarTitleDisplayMode(.inline)
            .onAppear {
                if store.isPro {
                    termCode = "pro_ongoing"
                }
            }
            .toolbar {
                ToolbarItem(placement: .topBarLeading) {
                    Button("取消") { dismiss() }
                }
                ToolbarItem(placement: .topBarTrailing) {
                    Button {
                        Task { await submit() }
                    } label: {
                        if isSubmitting {
                            ProgressView()
                        } else {
                            Text("保存").fontWeight(.semibold)
                        }
                    }
                    .disabled(!canSubmit)
                }
            }
        }
    }

    private func toggleVenue(_ id: String) {
        if selectedVenueIDs.contains(id) {
            selectedVenueIDs.remove(id)
        } else {
            selectedVenueIDs.insert(id)
        }
    }

    private func presetButton(_ title: String, days: Set<Int>) -> some View {
        Button(title) {
            selectedWeekdays = days
        }
        .buttonStyle(.bordered)
        .controlSize(.small)
    }

    private func submit() async {
        isSubmitting = true
        defer { isSubmitting = false }
        let payload = CreateSubscriptionPayload(
            venueIds: selectedVenueIDs.sorted(),
            startTime: String(format: "%02d:00", startHour),
            endTime: String(format: "%02d:00", endHour),
            weekdays: selectedWeekdays.sorted(),
            termCode: termCode
        )
        if await store.createSubscription(payload) {
            dismiss()
        }
    }
}
