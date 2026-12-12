import SwiftUI

/// The app's signature element: a 07:00–23:00 strip showing when a court (or a whole venue) is bookable.
///
/// One visual language everywhere (list row, venue detail, rule editor). Meaning never relies on color alone:
/// bookable = green segment; "recommended evening" blocks additionally get a taller segment and are labelled
/// in text next to the bar by the caller. The strip is decorative for VoiceOver — callers must expose the
/// same information as text (`accessibilitySummary`).
struct AvailabilityTimelineBar: View {
    let blocks: [CourtTimeBlock]
    let palette: ThemePalette
    var height: CGFloat = 8
    var showsAxis: Bool = true
    var accessibilitySummary: String

    @Environment(\.accessibilityReduceTransparency) private var reduceTransparency

    var body: some View {
        VStack(alignment: .leading, spacing: 4) {
            GeometryReader { geo in
                ZStack(alignment: .leading) {
                    Capsule()
                        .fill(Color(uiColor: .tertiarySystemFill))
                    ForEach(blocks.filter { $0.timelineWidthFraction > 0 }) { block in
                        let x = geo.size.width * block.timelineStartFraction
                        let w = max(height, geo.size.width * block.timelineWidthFraction)
                        Capsule()
                            .fill(palette.openSlot)
                            .frame(width: min(w, max(0, geo.size.width - x)))
                            .offset(x: x)
                    }
                }
            }
            .frame(height: height)

            if showsAxis {
                HStack {
                    Text("7")
                    Spacer()
                    Text("12")
                    Spacer()
                    Text("18")
                    Spacer()
                    Text("23")
                }
                .font(.caption2.monospacedDigit())
                .foregroundStyle(palette.textTertiary)
            }
        }
        .accessibilityElement(children: .ignore)
        .accessibilityLabel(accessibilitySummary)
    }
}
