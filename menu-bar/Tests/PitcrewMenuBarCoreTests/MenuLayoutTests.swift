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
        let inbox = InboxStore(path: NSTemporaryDirectory() + "pmb-layout-\(getpid())/.git/inbox")
        let monitor = Monitor(client: BrokerClient(socketPath: broker.path), stores: [store], inboxStores: [inbox])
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
        #expect(monitor.reviews[store]?.reading == .serverStopped)
        monitor.selection = .queue(store)
        let queueCard = height()
        monitor.selection = .reviews
        let reviewsCard = height()
        #expect(monitor.inboxes[inbox]?.reading == .serverStopped)
        monitor.selection = .inbox(inbox)
        let inboxCard = height()

        #expect(monitor.tabs == [.broker, .reviews, .inbox(inbox), .queue(store)])
        #expect(monitor.tabTitle(of: inbox) == "Inbox")
        #expect(monitor.inboxPage == nil)
        #expect(monitor.tabTitle(of: store) == "Merge queue")
        #expect(brokerCard == beforeRefresh)
        #expect(queueCard == brokerCard)
        #expect(reviewsCard == brokerCard)
        #expect(inboxCard == brokerCard)
    }
}
