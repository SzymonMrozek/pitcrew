import AppKit
import Foundation
import PitcrewMenuBarCore
import SwiftUI
import Testing
@testable import PitcrewMenuBar

@MainActor
struct MenuLayoutTests {
    @Test func keepsOneHeightAcrossRefreshesAndTabs() async throws {
        let broker = try FakeBroker(reply: ["type": "status", "json": BrokerStatusTests.json])
        defer { broker.stop() }
        let store = ReviewStore(path: NSTemporaryDirectory() + "pmb-layout-\(getpid())/.git/review")
        let monitor = Monitor(client: BrokerClient(socketPath: broker.path), stores: [store])
        let view = NSHostingView(rootView: MenuContent(monitor: monitor))
        func height() -> CGFloat {
            view.layoutSubtreeIfNeeded()
            return view.fittingSize.height
        }

        let beforeRefresh = height()
        await monitor.refresh()
        #expect(monitor.brokerStatus?.holders.count == 2)
        #expect(monitor.queues[store]?.reading == .serverStopped)
        let brokerCard = height()
        monitor.selection = .queue(store)
        let queueCard = height()

        #expect(brokerCard == beforeRefresh)
        #expect(queueCard == brokerCard)
    }
}
