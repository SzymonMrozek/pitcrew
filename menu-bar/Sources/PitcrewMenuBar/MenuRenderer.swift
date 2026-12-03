import AppKit
import SwiftUI

/// `pitcrew-menu-bar --render <directory>`: reads every source once and writes the menu and the icon as PNGs,
/// light and dark, for documentation and for checking the layout without opening the menu.
enum MenuRenderer {
    @MainActor
    static func run(into directory: URL) {
        Task { @MainActor in
            let monitor = Monitor()
            await monitor.refresh()
            try? await Task.sleep(for: .seconds(1.2))
            await monitor.refresh()
            try? FileManager.default.createDirectory(at: directory, withIntermediateDirectories: true)
            for (index, tab) in monitor.tabs.enumerated() {
                monitor.selection = tab
                for scheme in [ColorScheme.light, .dark] {
                    let name = "menu-\(index)-\(scheme == .light ? "light" : "dark").png"
                    write(menu(monitor, scheme), to: directory.appendingPathComponent(name))
                }
            }
            let counts = monitor.queueCounts
            let icon = StatusIcon.image(StatusIcon.content(
                broker: monitor.brokerStatus, pending: counts.pending, attention: counts.attention
            ))
            write(icon, scale: 4, to: directory.appendingPathComponent("icon.png"))
            print(directory.path)
            exit(0)
        }
        NSApplication.shared.setActivationPolicy(.prohibited)
        NSApplication.shared.run()
    }

    @MainActor
    private static func menu(_ monitor: Monitor, _ scheme: ColorScheme) -> NSImage? {
        let view = MenuContent(monitor: monitor)
            .background(RoundedRectangle(cornerRadius: 10).fill(Color(nsColor: .windowBackgroundColor)))
            .padding(12)
            .environment(\.colorScheme, scheme)
            .environment(\.rendersStatically, true)
        let renderer = ImageRenderer(content: view)
        renderer.scale = 2
        return renderer.nsImage
    }

    private static func write(_ image: NSImage?, scale: CGFloat = 1, to url: URL) {
        guard let image, let tiff = image.tiffRepresentation, let bitmap = NSBitmapImageRep(data: tiff) else { return }
        if scale != 1 {
            let size = NSSize(width: image.size.width * scale, height: image.size.height * scale)
            let scaled = NSImage(size: size, flipped: false) { rect in
                NSColor.white.setFill()
                rect.fill()
                image.draw(in: rect)
                return true
            }
            write(scaled, to: url)
            return
        }
        try? bitmap.representation(using: .png, properties: [:])?.write(to: url)
    }
}
