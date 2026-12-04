import AppKit
import SwiftUI

struct PitcrewMenuBarApp: App {
    @State private var monitor: Monitor

    init() {
        NSApplication.shared.setActivationPolicy(.accessory)
        let monitor = Monitor(notifier: ReviewNotifier())
        monitor.start()
        _monitor = State(initialValue: monitor)
    }

    var body: some Scene {
        MenuBarExtra {
            MenuContent(monitor: monitor)
        } label: {
            let counts = monitor.queueCounts
            Image(nsImage: StatusIcon.image(StatusIcon.content(
                broker: monitor.brokerStatus, pending: counts.pending, attention: counts.attention
            )))
        }
        .menuBarExtraStyle(.window)
    }
}

@main
enum Entry {
    @MainActor
    static func main() {
        let arguments = CommandLine.arguments
        if let index = arguments.firstIndex(of: "--render"), index + 1 < arguments.count {
            MenuRenderer.run(into: URL(fileURLWithPath: arguments[index + 1]))
        } else {
            PitcrewMenuBarApp.main()
        }
    }
}
