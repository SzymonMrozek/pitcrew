import AppKit
import PitcrewMenuBarCore

/// The menu bar icon: CodexBar's two stacked meters as a template image, then the merge queue's count as a plain number
/// and the reviews ready to look at as a number cut out of a filled badge.
///
/// The top meter is how busy the CPU is, the bottom one how much of the base budget the broker has committed.
/// Without a broker both show only their faint tracks.
enum StatusIcon {
    struct Content: Equatable {
        var cpu: Double?
        var committed: Double?
        var queueText: String?
        var readyText: String?
        var description = "Pitcrew"
    }

    static func content(broker: BrokerStatus?, pending: Int, attention: Int, ready: Int) -> Content {
        let queueText: String? = if attention > 0 {
            pending > 0 ? "\(pending)!" : "!"
        } else {
            pending > 0 ? "\(pending)" : nil
        }
        let description = [
            "Pitcrew",
            pending > 0 ? "\(pending) in merge queue" : nil,
            attention > 0 ? "\(attention) needing attention" : nil,
            ready > 0 ? "\(ready) ready for review" : nil,
        ].compactMap { $0 }.joined(separator: ", ")
        return Content(
            cpu: broker.flatMap(Utilization.init).map(\.busyFraction),
            committed: broker?.committedFraction,
            queueText: queueText,
            readyText: ready > 0 ? "\(ready)" : nil,
            description: description
        )
    }

    static func image(_ content: Content) -> NSImage {
        let barsWidth: CGFloat = 16
        let font = NSFont.monospacedDigitSystemFont(ofSize: 12, weight: .semibold)
        let text = content.queueText.map { NSAttributedString(string: $0, attributes: [.font: font, .foregroundColor: NSColor.black]) }
        let textWidth = text.map { ceil($0.size().width) + 3 } ?? 0
        let badgeText = content.readyText.map {
            NSAttributedString(string: $0, attributes: [
                .font: NSFont.monospacedDigitSystemFont(ofSize: 10, weight: .bold), .foregroundColor: NSColor.black,
            ])
        }
        let badgeHeight: CGFloat = 14
        let badgeWidth = badgeText.map { max(ceil($0.size().width) + 7, badgeHeight) } ?? 0
        let badgeX = barsWidth + 2 + textWidth + 4
        let size = NSSize(width: badgeText == nil ? barsWidth + 2 + textWidth : badgeX + badgeWidth, height: 18)
        let image = NSImage(size: size, flipped: true) { _ in
            drawBar(fraction: content.cpu, in: NSRect(x: 1, y: 4.5, width: barsWidth, height: 4))
            drawBar(fraction: content.committed, in: NSRect(x: 1, y: 10, width: barsWidth, height: 3.5))
            if let text {
                let height = text.size().height
                text.draw(at: NSPoint(x: barsWidth + 2 + 3, y: (18 - height) / 2))
            }
            if let badgeText {
                drawBadge(badgeText, in: NSRect(x: badgeX, y: (18 - badgeHeight) / 2, width: badgeWidth, height: badgeHeight))
            }
            return true
        }
        image.isTemplate = true
        image.accessibilityDescription = content.description
        return image
    }

    /// A template image has one colour, so the number is cut out of the badge; the layer keeps the cut off what's behind.
    private static func drawBadge(_ text: NSAttributedString, in rect: NSRect) {
        guard let context = NSGraphicsContext.current?.cgContext else { return }
        context.saveGState()
        context.beginTransparencyLayer(auxiliaryInfo: nil)
        NSColor.black.setFill()
        NSBezierPath(roundedRect: rect, xRadius: rect.height / 2, yRadius: rect.height / 2).fill()
        context.setBlendMode(.destinationOut)
        let size = text.size()
        text.draw(at: NSPoint(x: rect.midX - size.width / 2, y: rect.midY - size.height / 2))
        context.endTransparencyLayer()
        context.restoreGState()
    }

    private static func drawBar(fraction: Double?, in rect: NSRect) {
        let radius = rect.height / 2
        NSColor.black.withAlphaComponent(0.28).setFill()
        NSBezierPath(roundedRect: rect, xRadius: radius, yRadius: radius).fill()
        guard let fraction, fraction > 0 else { return }
        let width = max(rect.width * min(fraction, 1), rect.height)
        NSColor.black.setFill()
        NSBezierPath(roundedRect: NSRect(x: rect.minX, y: rect.minY, width: width, height: rect.height),
                     xRadius: radius, yRadius: radius).fill()
    }
}
