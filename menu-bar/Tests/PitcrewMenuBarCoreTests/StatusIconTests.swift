import AppKit
import Testing
@testable import PitcrewMenuBar

@MainActor
struct StatusIconTests {
    private func content(pending: Int = 0, attention: Int = 0, ready: Int = 0) -> StatusIcon.Content {
        StatusIcon.content(broker: nil, pending: pending, attention: attention, ready: ready)
    }

    @Test func keepsTheQueueCountApartFromReviewsReadyToLookAt() {
        #expect(content(pending: 3, ready: 2).queueText == "3")
        #expect(content(pending: 3, ready: 2).readyText == "2")
        #expect(content(pending: 3, attention: 1, ready: 2).queueText == "3!")
        #expect(content(ready: 2).queueText == nil)
        #expect(content(pending: 3).readyText == nil)
        #expect(content(pending: 3, ready: 2).description == "Pitcrew, 3 in merge queue, 2 ready for review")
        #expect(content().description == "Pitcrew")
    }

    @Test func drawsTheBadgeOnlyWithReadyReviewsAndStaysATemplate() {
        let queue = StatusIcon.image(content(pending: 3))
        let both = StatusIcon.image(content(pending: 3, ready: 2))
        #expect(both.size.width > queue.size.width)
        #expect(StatusIcon.image(content(ready: 12)).size.width > StatusIcon.image(content(ready: 2)).size.width)
        #expect(both.isTemplate)
    }

    @Test func cutsTheReadyCountOutOfAFilledBadge() throws {
        let image = StatusIcon.image(content(ready: 1))
        let scale = 4
        let width = Int(image.size.width) * scale, height = Int(image.size.height) * scale
        let bitmap = try #require(NSBitmapImageRep(
            bitmapDataPlanes: nil, pixelsWide: width, pixelsHigh: height, bitsPerSample: 8, samplesPerPixel: 4,
            hasAlpha: true, isPlanar: false, colorSpaceName: .deviceRGB, bytesPerRow: 0, bitsPerPixel: 0
        ))
        NSGraphicsContext.saveGraphicsState()
        NSGraphicsContext.current = NSGraphicsContext(bitmapImageRep: bitmap)
        image.draw(in: NSRect(x: 0, y: 0, width: width, height: height))
        NSGraphicsContext.restoreGraphicsState()

        let badge = 14 * scale
        func alpha(_ x: Int, _ y: Int) -> CGFloat { bitmap.colorAt(x: x, y: y)?.alphaComponent ?? -1 }
        let middle = (width - badge + scale..<width - scale).map { alpha($0, height / 2) }
        #expect(middle.first == 1)
        #expect(middle.last == 1)
        #expect(middle.contains(0), "The numeral is transparent")
    }
}
