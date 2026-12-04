import AppKit
import PitcrewMenuBarCore
import SwiftUI

struct MeterSegment {
    var fraction: Double
    var color: Color
}

/// A thin rounded bar, CodexBar's usage meter: segments fill from the left over a faint track.
struct Meter: View {
    var segments: [MeterSegment]
    var marker: Double?
    var height: CGFloat = 6

    init(_ segments: [MeterSegment], marker: Double? = nil) {
        self.segments = segments
        self.marker = marker
    }

    init(_ fraction: Double, color: Color = .accentColor) {
        self.init([MeterSegment(fraction: fraction, color: color)])
    }

    func height(_ height: CGFloat) -> Meter {
        var meter = self
        meter.height = height
        return meter
    }

    func marker(_ marker: Double?) -> Meter {
        var meter = self
        meter.marker = marker
        return meter
    }

    var body: some View {
        GeometryReader { geometry in
            ZStack(alignment: .leading) {
                Capsule().fill(Color.primary.opacity(0.1))
                HStack(spacing: 0) {
                    ForEach(Array(segments.enumerated()), id: \.offset) { _, segment in
                        Rectangle()
                            .fill(segment.color)
                            .frame(width: geometry.size.width * min(max(segment.fraction, 0), 1))
                    }
                }
                .clipShape(Capsule())
                if let marker {
                    Rectangle()
                        .fill(Color.primary.opacity(0.45))
                        .frame(width: 1.5, height: geometry.size.height + 4)
                        .offset(x: geometry.size.width * min(max(marker, 0), 1) - 0.75)
                }
            }
        }
        .frame(height: height)
        .animation(.easeOut(duration: 0.35), value: segments.map(\.fraction))
    }
}

/// A titled block of the card: title, meter, then a caption line with a trailing detail.
struct MeterSection<Footer: View>: View {
    var title: String
    var meter: Meter?
    var leading: String
    var trailing: String
    var trailingColor: Color = .secondary
    @ViewBuilder var footer: Footer

    var body: some View {
        VStack(alignment: .leading, spacing: 6) {
            Text(title).font(.system(size: 13, weight: .semibold))
            if let meter { meter }
            HStack(alignment: .firstTextBaseline) {
                Text(leading)
                Spacer(minLength: 8)
                Text(trailing).foregroundStyle(trailingColor)
            }
            .font(.system(size: 11))
            .monospacedDigit()
            footer
        }
    }
}

extension MeterSection where Footer == EmptyView {
    init(title: String, meter: Meter?, leading: String, trailing: String, trailingColor: Color = .secondary) {
        self.init(title: title, meter: meter, leading: leading, trailing: trailing, trailingColor: trailingColor) {
            EmptyView()
        }
    }
}

struct CardHeader: View {
    var title: String
    var updated: Date?
    var trailing: String

    var body: some View {
        VStack(alignment: .leading, spacing: 2) {
            Text(title).font(.system(size: 13, weight: .semibold))
            HStack {
                TimelineView(.periodic(from: .now, by: 5)) { context in
                    Text(updated.map { "Updated \(Format.ago($0, now: context.date))" } ?? "Updating…")
                }
                Spacer()
                Text(trailing)
            }
            .font(.system(size: 11))
            .foregroundStyle(.secondary)
        }
    }
}

/// A link-coloured text button drawn in SwiftUI, unlike `.buttonStyle(.link)`, so `--render` can draw it too.
struct TextLink: View {
    var title: String
    var action: () -> Void
    @State private var hovering = false

    var body: some View {
        Button(action: action) {
            Text(title)
                .underline(hovering)
                .font(.system(size: 11))
                .foregroundStyle(Color.accentColor)
                .contentShape(Rectangle())
        }
        .buttonStyle(.plain)
        .onHover { hovering = $0 }
    }
}

/// A menu-style row that highlights under the pointer, like the native items below CodexBar's card.
struct MenuRow: View {
    var title: String
    var systemImage: String?
    var shortcut: String?
    var checked: Bool?
    var action: () -> Void
    @State private var hovering = false
    @Environment(\.isEnabled) private var isEnabled

    var body: some View {
        let highlighted = hovering && isEnabled
        Button(action: action) {
            HStack(spacing: 8) {
                if let checked {
                    Image(systemName: "checkmark").opacity(checked ? 1 : 0).frame(width: 14)
                } else if let systemImage {
                    Image(systemName: systemImage).frame(width: 14)
                }
                Text(title)
                Spacer()
                if let shortcut { Text(shortcut).foregroundStyle(highlighted ? .white.opacity(0.8) : .secondary) }
            }
            .font(.system(size: 13))
            .padding(.horizontal, 8)
            .padding(.vertical, 4)
            .foregroundStyle(highlighted ? Color.white : isEnabled ? Color.primary : Color.secondary.opacity(0.6))
            .background(RoundedRectangle(cornerRadius: 5).fill(highlighted ? Color.accentColor : .clear))
            .contentShape(Rectangle())
        }
        .buttonStyle(.plain)
        .onHover { hovering = $0 }
    }
}

/// A row in a list section that opens a page when clicked, with a hover wash.
struct LinkRow<Content: View>: View {
    var url: URL?
    @ViewBuilder var content: Content
    @State private var hovering = false

    var body: some View {
        content
            .padding(.horizontal, 6)
            .padding(.vertical, 4)
            .background(RoundedRectangle(cornerRadius: 6).fill(hovering && url != nil ? Color.primary.opacity(0.07) : .clear))
            .contentShape(Rectangle())
            .onHover { hovering = $0 }
            .onTapGesture { if let url { NSWorkspace.shared.open(url) } }
            .padding(.horizontal, -6)
    }
}

struct Badge: View {
    var text: String
    var color: Color = .secondary

    var body: some View {
        Text(text)
            .font(.system(size: 10, weight: .medium))
            .padding(.horizontal, 5)
            .padding(.vertical, 1)
            .foregroundStyle(color)
            .background(Capsule().fill(color.opacity(0.14)))
    }
}


/// A one-line list row: a status symbol, a title and a secondary detail, each with its full text in a tooltip.
struct EntryRow: View {
    var title: String
    var symbol: String
    var color: Color
    var detail: String
    var active = false

    var body: some View {
        HStack(alignment: .firstTextBaseline, spacing: 8) {
            Image(systemName: symbol)
                .foregroundStyle(color)
                .font(.system(size: 12))
                .frame(width: 14)
                .symbolEffect(.pulse, isActive: active)
            VStack(alignment: .leading, spacing: 2) {
                Text(title).font(.system(size: 12, weight: .medium)).lineLimit(1).truncationMode(.tail)
                Text(detail).font(.system(size: 11)).foregroundStyle(.secondary).lineLimit(1).help(detail)
            }
            Spacer(minLength: 0)
        }
        .help(title)
    }
}
