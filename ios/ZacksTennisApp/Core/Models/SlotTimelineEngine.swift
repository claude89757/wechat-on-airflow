import Foundation

enum ShenzhenDistrict: String, CaseIterable, Identifiable, Sendable {
    case nanshan = "南山"
    case futian = "福田"
    case baoan = "宝安"
    case longhua = "龙华"
    case longgang = "龙岗"

    var id: String { rawValue }
}

struct VenueMetadata: Equatable, Sendable {
    let district: ShenzhenDistrict
    let hasIndoorCourts: Bool
    let surfaceBadge: String
}

enum VenueDirectory {
    private static let table: [String: VenueMetadata] = [
        // 南山 Nanshan
        "szw": VenueMetadata(district: .nanshan, hasIndoorCourts: true, surfaceBadge: "风雨/室外"),
        "dsh": VenueMetadata(district: .nanshan, hasIndoorCourts: true, surfaceBadge: "风雨场"),
        "dsh_free": VenueMetadata(district: .nanshan, hasIndoorCourts: false, surfaceBadge: "公益硬地"),
        "swjj": VenueMetadata(district: .nanshan, hasIndoorCourts: true, surfaceBadge: "VIP风雨场"),
        "sysh": VenueMetadata(district: .nanshan, hasIndoorCourts: false, surfaceBadge: "标准硬地"),
        "tops": VenueMetadata(district: .nanshan, hasIndoorCourts: true, surfaceBadge: "风雨棚/室外"),
        "jdwx": VenueMetadata(district: .nanshan, hasIndoorCourts: false, surfaceBadge: "标准硬地"),
        "fft_qianhai": VenueMetadata(district: .nanshan, hasIndoorCourts: false, surfaceBadge: "前海双打场"),
        "fsb_shahe": VenueMetadata(district: .nanshan, hasIndoorCourts: false, surfaceBadge: "标准硬地"),
        "fsb_nanyou": VenueMetadata(district: .nanshan, hasIndoorCourts: true, surfaceBadge: "风雨/硬地"),
        "fsb_shekou": VenueMetadata(district: .nanshan, hasIndoorCourts: false, surfaceBadge: "标准硬地"),
        "fsb_zonglvquan": VenueMetadata(district: .nanshan, hasIndoorCourts: true, surfaceBadge: "红土风雨场"),
        "fsb_qilin": VenueMetadata(district: .nanshan, hasIndoorCourts: false, surfaceBadge: "标准硬地"),
        "fsb_shenyun": VenueMetadata(district: .nanshan, hasIndoorCourts: false, surfaceBadge: "标准硬地"),
        "fsb_zhengzhong": VenueMetadata(district: .nanshan, hasIndoorCourts: true, surfaceBadge: "风雨场"),
        // 福田 Futian
        "tyzx": VenueMetadata(district: .futian, hasIndoorCourts: false, surfaceBadge: "赛级硬地"),
        "lhty": VenueMetadata(district: .futian, hasIndoorCourts: false, surfaceBadge: "标准硬地"),
        "xmty": VenueMetadata(district: .futian, hasIndoorCourts: false, surfaceBadge: "标准硬地"),
        "hmg": VenueMetadata(district: .futian, hasIndoorCourts: false, surfaceBadge: "中心硬地"),
        "fsb_atuoshan": VenueMetadata(district: .futian, hasIndoorCourts: false, surfaceBadge: "标准硬地"),
        "fsb_baoshui": VenueMetadata(district: .futian, hasIndoorCourts: false, surfaceBadge: "标准硬地"),
        // 宝安 Bao'an
        "baoti": VenueMetadata(district: .baoan, hasIndoorCourts: false, surfaceBadge: "中心硬地"),
        "ppba": VenueMetadata(district: .baoan, hasIndoorCourts: true, surfaceBadge: "VIP风雨馆"),
        "fsb": VenueMetadata(district: .baoan, hasIndoorCourts: true, surfaceBadge: "风雨场"),
        "fsb_yifangcheng": VenueMetadata(district: .baoan, hasIndoorCourts: true, surfaceBadge: "风雨场"),
        "fsb_xinan": VenueMetadata(district: .baoan, hasIndoorCourts: false, surfaceBadge: "标准硬地"),
        "fsb_xinqiao": VenueMetadata(district: .baoan, hasIndoorCourts: false, surfaceBadge: "标准硬地"),
        "fsb_maozhouhe": VenueMetadata(district: .baoan, hasIndoorCourts: false, surfaceBadge: "标准硬地"),
        "gba": VenueMetadata(district: .baoan, hasIndoorCourts: false, surfaceBadge: "标准硬地"),
        // 龙华 / 龙岗
        "fsb_guanhu": VenueMetadata(district: .longhua, hasIndoorCourts: false, surfaceBadge: "标准硬地"),
        "fsb_bantian": VenueMetadata(district: .longgang, hasIndoorCourts: false, surfaceBadge: "标准硬地"),
    ]

    static func metadata(for venue: VenueSummary) -> VenueMetadata {
        let slotMentionsIndoor = venue.availableSlots.contains { slot in
            isIndoorCourtName(slot.courtName)
        }
        if let known = table[venue.id] {
            if slotMentionsIndoor && !known.hasIndoorCourts {
                return VenueMetadata(
                    district: known.district,
                    hasIndoorCourts: true,
                    surfaceBadge: "风雨场"
                )
            }
            return known
        }
        let inferredDistrict: ShenzhenDistrict
        if venue.name.contains("宝安") || venue.name.contains("前海") || venue.name.contains("福中福") {
            inferredDistrict = .baoan
        } else if venue.name.contains("福田") || venue.name.contains("香蜜") || venue.name.contains("莲花") || venue.name.contains("黄木岗") {
            inferredDistrict = .futian
        } else if venue.name.contains("观湖") || venue.name.contains("龙华") {
            inferredDistrict = .longhua
        } else if venue.name.contains("坂田") || venue.name.contains("龙岗") {
            inferredDistrict = .longgang
        } else {
            inferredDistrict = .nanshan
        }
        return VenueMetadata(
            district: inferredDistrict,
            hasIndoorCourts: slotMentionsIndoor,
            surfaceBadge: slotMentionsIndoor ? "风雨场" : "标准硬地"
        )
    }

    static func isIndoorCourtName(_ courtName: String) -> Bool {
        courtName.contains("风雨") || courtName.contains("室内") || courtName.contains("雨棚")
    }

    static func courtTag(for courtName: String) -> String {
        if courtName.contains("红土") && isIndoorCourtName(courtName) { return "红土风雨" }
        if courtName.contains("红土") { return "红土场" }
        if courtName.contains("VIP") && isIndoorCourtName(courtName) { return "VIP风雨" }
        if isIndoorCourtName(courtName) { return "室内风雨" }
        if courtName.contains("VIP") { return "VIP场" }
        return "室外硬地"
    }
}

struct CourtTimeBlock: Equatable, Sendable, Identifiable {
    let startMinutes: Int
    let endMinutes: Int

    var id: String { "\(startMinutes)-\(endMinutes)" }

    var startLabel: String { Self.formatMinutes(startMinutes) }
    var endLabel: String { Self.formatMinutes(endMinutes) }
    var rangeLabel: String { "\(startLabel)–\(endLabel)" }

    var durationMinutes: Int { max(0, endMinutes - startMinutes) }

    var durationLabel: String {
        let mins = durationMinutes
        if mins % 60 == 0 {
            return "\(mins / 60)h"
        }
        if mins >= 60 {
            let hours = Double(mins) / 60.0
            return String(format: "%.1fh", hours)
        }
        return "\(mins)m"
    }

    /// Overlaps the Shenzhen prime evening window 18:00–22:00.
    var isPrimeEvening: Bool {
        endMinutes > 18 * 60 && startMinutes < 22 * 60
    }

    /// Clamped fractional position on a 07:00–23:00 (960-minute) visual bar.
    var timelineStartFraction: Double {
        let clamped = min(max(startMinutes, 7 * 60), 23 * 60)
        return Double(clamped - 7 * 60) / Double(16 * 60)
    }

    var timelineWidthFraction: Double {
        let clampedStart = min(max(startMinutes, 7 * 60), 23 * 60)
        let clampedEnd = min(max(endMinutes, 7 * 60), 23 * 60)
        guard clampedEnd > clampedStart else { return 0 }
        return max(0.03, Double(clampedEnd - clampedStart) / Double(16 * 60))
    }

    static func formatMinutes(_ minutes: Int) -> String {
        let h = minutes / 60
        let m = minutes % 60
        return String(format: "%02d:%02d", h, m)
    }
}

struct CourtTimelineRow: Equatable, Sendable, Identifiable {
    var id: String { courtName }
    let courtName: String
    let courtTag: String
    let isIndoor: Bool
    let blocks: [CourtTimeBlock]

    var hasPrimeEvening: Bool {
        blocks.contains(where: \.isPrimeEvening)
    }
}

struct VenueDaySnapshot: Equatable, Sendable {
    let bookingDate: String
    let courts: [CourtTimelineRow]
    /// Number of free courts during each prime evening hour: [18:00, 19:00, 20:00, 21:00].
    let eveningHourCounts: [Int]
    let totalBlockCount: Int
    let primeEveningBlockCount: Int
    let previewBlocks: [CourtTimeBlock]

    var hasAvailableSlots: Bool { totalBlockCount > 0 }
    var hasPrimeEvening: Bool { primeEveningBlockCount > 0 }
}

struct BookingDateOption: Equatable, Sendable, Identifiable {
    var id: String { isoDate }
    let isoDate: String
    let primaryLabel: String
    let shortDate: String
    let weekdayLabel: String

    /// Subtitle for equal-width date chips: "12/12 周六" under "今天", or "12/15" under "周二".
    var compactSubLabel: String {
        guard !weekdayLabel.isEmpty, primaryLabel != weekdayLabel else {
            return shortDate
        }
        return "\(shortDate) \(weekdayLabel)"
    }

    /// Inline label with weekday always visible: "今天 12/12 周六" or "周二 12/15".
    var fullDisplayLabel: String {
        guard !weekdayLabel.isEmpty, primaryLabel != weekdayLabel else {
            return "\(primaryLabel) \(shortDate)"
        }
        return "\(primaryLabel) \(shortDate) \(weekdayLabel)"
    }
}

enum SlotTimelineEngine {
    /// Parses "HH:mm" into minutes since midnight. Returns nil on malformed inputs.
    static func parseMinutes(_ raw: String) -> Int? {
        let trimmed = raw.trimmingCharacters(in: .whitespacesAndNewlines)
        let parts = trimmed.split(separator: ":")
        guard parts.count >= 2,
              let hour = Int(parts[0]),
              let minute = Int(parts[1]),
              (0 ... 24).contains(hour),
              (0 ..< 60).contains(minute),
              !(hour == 24 && minute > 0) else {
            return nil
        }
        return hour * 60 + minute
    }

    /// Merges overlapping or contiguous time intervals into maximal contiguous free blocks.
    static func coalesce(slots: [CourtSlot]) -> [CourtTimeBlock] {
        var intervals: [(Int, Int)] = []
        intervals.reserveCapacity(slots.count)
        for slot in slots {
            guard let start = parseMinutes(slot.startTime),
                  let end = parseMinutes(slot.endTime),
                  end > start else {
                continue
            }
            intervals.append((start, end))
        }
        guard !intervals.isEmpty else { return [] }
        intervals.sort { lhs, rhs in
            if lhs.0 != rhs.0 { return lhs.0 < rhs.0 }
            return lhs.1 < rhs.1
        }
        var merged: [(Int, Int)] = [intervals[0]]
        for next in intervals.dropFirst() {
            let lastIdx = merged.count - 1
            if next.0 <= merged[lastIdx].1 {
                merged[lastIdx].1 = max(merged[lastIdx].1, next.1)
            } else {
                merged.append(next)
            }
        }
        return merged.map { CourtTimeBlock(startMinutes: $0.0, endMinutes: $0.1) }
    }

    /// Computes a coalesced court timeline & evening radar snapshot for one venue on one date.
    /// If `bookingDate` is nil, aggregates across the earliest available booking date for that venue.
    static func snapshot(for venue: VenueSummary, on bookingDate: String?) -> VenueDaySnapshot {
        let targetDate: String
        if let bookingDate {
            targetDate = bookingDate
        } else {
            targetDate = venue.availableSlots.map(\.bookingDate).sorted().first ?? ""
        }
        let daySlots = venue.availableSlots.filter { $0.bookingDate == targetDate }
        guard !daySlots.isEmpty else {
            return VenueDaySnapshot(
                bookingDate: targetDate,
                courts: [],
                eveningHourCounts: [0, 0, 0, 0],
                totalBlockCount: 0,
                primeEveningBlockCount: 0,
                previewBlocks: []
            )
        }

        let byCourt = Dictionary(grouping: daySlots, by: \.courtName)
        let rows: [CourtTimelineRow] = byCourt.map { courtName, courtSlots in
            let blocks = coalesce(slots: courtSlots)
            return CourtTimelineRow(
                courtName: courtName,
                courtTag: VenueDirectory.courtTag(for: courtName),
                isIndoor: VenueDirectory.isIndoorCourtName(courtName),
                blocks: blocks
            )
        }
        .sorted { lhs, rhs in
            if lhs.hasPrimeEvening != rhs.hasPrimeEvening {
                return lhs.hasPrimeEvening && !rhs.hasPrimeEvening
            }
            if lhs.isIndoor != rhs.isIndoor {
                return lhs.isIndoor && !rhs.isIndoor
            }
            return lhs.courtName.localizedStandardCompare(rhs.courtName) == .orderedAscending
        }

        let primeHours = [18, 19, 20, 21]
        let hourCounts: [Int] = primeHours.map { hour in
            let hStart = hour * 60
            let hEnd = (hour + 1) * 60
            return rows.reduce(0) { acc, row in
                let coversHour = row.blocks.contains { $0.startMinutes < hEnd && $0.endMinutes > hStart }
                return acc + (coversHour ? 1 : 0)
            }
        }

        let allBlocks = rows.flatMap(\.blocks)
        let primeBlocks = allBlocks.filter(\.isPrimeEvening)

        // Deduplicate preview range labels, prioritizing prime evening ranges.
        var seenRanges: Set<String> = []
        var previews: [CourtTimeBlock] = []
        let sortedCandidates = (primeBlocks.sorted { $0.startMinutes < $1.startMinutes }
            + allBlocks.sorted { $0.startMinutes < $1.startMinutes })
        for block in sortedCandidates {
            if seenRanges.insert(block.rangeLabel).inserted {
                previews.append(block)
            }
            if previews.count >= 3 { break }
        }

        return VenueDaySnapshot(
            bookingDate: targetDate,
            courts: rows,
            eveningHourCounts: hourCounts,
            totalBlockCount: allBlocks.count,
            primeEveningBlockCount: primeBlocks.count,
            previewBlocks: previews
        )
    }

    static func upcomingDateOptions(from referenceDate: Date = Date(), count: Int = 4) -> [BookingDateOption] {
        var calendar = Calendar(identifier: .gregorian)
        calendar.timeZone = TimeZone(identifier: "Asia/Shanghai") ?? .current
        let weekdays = ["", "周日", "周一", "周二", "周三", "周四", "周五", "周六"]

        return (0 ..< count).compactMap { offset in
            guard let target = calendar.date(byAdding: .day, value: offset, to: referenceDate) else {
                return nil
            }
            let comps = calendar.dateComponents([.year, .month, .day, .weekday], from: target)
            guard let y = comps.year, let m = comps.month, let d = comps.day, let w = comps.weekday else {
                return nil
            }
            let iso = String(format: "%04d-%02d-%02d", y, m, d)
            let weekdayLabel = (w >= 1 && w < weekdays.count) ? weekdays[w] : ""
            let primary: String
            switch offset {
            case 0: primary = "今天"
            case 1: primary = "明天"
            case 2: primary = "后天"
            default: primary = weekdayLabel
            }
            return BookingDateOption(
                isoDate: iso,
                primaryLabel: primary,
                shortDate: String(format: "%02d/%02d", m, d),
                weekdayLabel: weekdayLabel
            )
        }
    }
}
