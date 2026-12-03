import AppKit
import PitcrewMenuBarCore

/// The menu bar icon: CodexBar's two stacked meters as a template image, then the merge queue's count.
///
/// The top meter is how busy the CPU is, the bottom one how much of the base budget the broker has committed.
/// Without a broker both show only their faint tracks.
enum StatusIcon {
    struct Content: Equatable {
        var cpu: Double?
        var committed: Double?
        var queueText: String?
    }

    static func content(broker: BrokerStatus?, pending: Int, attention: Int) -> Content {
        let queueText: String? = if attention > 0 {
            pending > 0 ? "\(pending)!" : "!"
        } else {
            pending > 0 ? "\(pending)" : nil
        }
        return Content(
            cpu: broker.flatMap(Utilization.init).map(\.busyFraction),
            committed: broker?.committedFraction,
            queueText: queueText
        )
    }

    static func image(_ content: Content) -> NSImage {
        let barsWidth: CGFloat = 16
        let font = NSFont.monospacedDigitSystemFont(ofSize: 12, weight: .semibold)
        let text = content.queueText.map { NSAttributedString(string: $0, attributes: [.font: font, .foregroundColor: NSColor.black]) }
        let textWidth = text.map { ceil($0.size().width) + 3 } ?? 0
        let size = NSSize(width: barsWidth + 2 + textWidth, height: 18)
        let image = NSImage(size: size, flipped: true) { _ in
            drawBar(fraction: content.cpu, in: NSRect(x: 1, y: 4.5, width: barsWidth, height: 4))
            drawBar(fraction: content.committed, in: NSRect(x: 1, y: 10, width: barsWidth, height: 3.5))
            if let text {
                let height = text.size().height
                text.draw(at: NSPoint(x: barsWidth + 2 + 3, y: (18 - height) / 2))
            }
            return true
        }
        image.isTemplate = true
        image.accessibilityDescription = "Pitcrew"
        return image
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
