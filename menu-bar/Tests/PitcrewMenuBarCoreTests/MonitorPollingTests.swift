import AppKit
import Foundation
import Network
import PitcrewMenuBarCore
import SwiftUI
import Testing
@testable import PitcrewMenuBar

@MainActor
struct MonitorPollingTests {
    @Test func pollsSlowerWhileTheMenuIsClosed() {
        let monitor = Monitor(client: BrokerClient(socketPath: "/nonexistent/broker.sock"), stores: [])
        #expect(monitor.brokerInterval == Monitor.closedBrokerInterval)
        #expect(monitor.serversInterval == Monitor.closedServersInterval)

        monitor.menuDidChange(open: true)
        #expect(monitor.brokerInterval == Monitor.interval)
        #expect(monitor.serversInterval == Monitor.interval)

        monitor.menuDidChange(open: false)
        #expect(monitor.brokerInterval == Monitor.closedBrokerInterval)
        #expect(monitor.serversInterval == Monitor.closedServersInterval)
    }

    @Test func openingTheMenuReadsTheBrokerWithoutWaitingForTheClosedPace() async throws {
        let broker = try FakeBroker(reply: ["type": "status", "json": BrokerStatusTests.json])
        defer { broker.stop() }
        let monitor = Monitor(client: BrokerClient(socketPath: broker.path), stores: [])
        monitor.start()
        try await waitUntil { broker.requests == 1 }
        try await Task.sleep(for: .milliseconds(300))
        #expect(broker.requests == 1)

        monitor.menuDidChange(open: true)
        try await waitUntil { broker.requests == 2 }
        #expect(monitor.brokerStatus != nil)
    }

    @Test func openingTheMenuKeepsAReadThatIsUnderWay() async throws {
        let server = try SlowServer()
        defer { server.stop() }
        try await waitUntil { server.port != nil }
        let path = NSTemporaryDirectory() + "pmb-slow-\(getpid())/.git/review"
        try FileManager.default.createDirectory(atPath: path, withIntermediateDirectories: true)
        defer { try? FileManager.default.removeItem(atPath: path) }
        let record: [String: Any] = ["url": "http://127.0.0.1:\(try #require(server.port))/#token", "pid": Int(getpid())]
        try JSONSerialization.data(withJSONObject: record).write(to: URL(fileURLWithPath: path + "/shared-server.json"))
        let store = ReviewStore(path: path)
        let monitor = Monitor(client: BrokerClient(socketPath: "/nonexistent/broker.sock"), stores: [store])

        monitor.start()
        try await waitUntil { server.requests > 0 }
        #expect(monitor.queues[store] == nil)
        monitor.menuDidChange(open: true)
        try await waitUntil { monitor.queues[store] != nil }
        #expect(monitor.queues[store]?.reading == .failed("The review server answered 500"))
    }

    @Test func showsTheReviewsWithoutWaitingForASlowQueueAnswer() async throws {
        let body = #"{"reviews": []}"#
        let server = try SlowServer { requestLine in
            requestLine.contains("/api/queue")
                ? (5, "HTTP/1.1 500 Error\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
                : (0, "HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: \(body.utf8.count)\r\nConnection: close\r\n\r\n\(body)")
        }
        defer { server.stop() }
        try await waitUntil { server.port != nil }
        let path = NSTemporaryDirectory() + "pmb-split-\(getpid())/.git/review"
        try FileManager.default.createDirectory(atPath: path, withIntermediateDirectories: true)
        defer { try? FileManager.default.removeItem(atPath: path) }
        let record: [String: Any] = ["url": "http://127.0.0.1:\(try #require(server.port))/#token", "pid": Int(getpid())]
        try JSONSerialization.data(withJSONObject: record).write(to: URL(fileURLWithPath: path + "/shared-server.json"))
        let store = ReviewStore(path: path)
        let monitor = Monitor(client: BrokerClient(socketPath: "/nonexistent/broker.sock"), stores: [store])

        monitor.start()
        try await waitUntil { monitor.reviews[store] != nil }
        #expect(monitor.reviews[store]?.reading.isAnswer == true)
        #expect(monitor.queues[store] == nil)
    }

    @Test func aClosedMenuWindowKeepsTheMenuSizeWithoutDrawingIt() async throws {
        let store = ReviewStore(path: NSTemporaryDirectory() + "pmb-closed-\(getpid())/.git/review")
        let monitor = Monitor(client: BrokerClient(socketPath: "/nonexistent/broker.sock"), stores: [store])
        let view = NSHostingView(rootView: MenuContent(monitor: monitor))
        let window = NSWindow(contentRect: NSRect(x: 0, y: 0, width: 340, height: 600), styleMask: [.borderless],
                              backing: .buffered, defer: true)
        window.isReleasedWhenClosed = false
        window.contentView = view
        view.layoutSubtreeIfNeeded()
        let open = view.fittingSize
        #expect(view.drawsAnything())

        try await waitUntil {
            view.layoutSubtreeIfNeeded()
            return !view.drawsAnything()
        }
        #expect(view.fittingSize == open)
        #expect(!monitor.menuIsOpen)
    }

    private func waitUntil(timeout: Duration = .seconds(3), _ condition: () -> Bool) async throws {
        let deadline = ContinuousClock.now + timeout
        while !condition() {
            guard ContinuousClock.now < deadline else {
                Issue.record("timed out")
                return
            }
            try await Task.sleep(for: .milliseconds(20))
        }
    }
}

/// Answers every request with a 500, half a second after it arrives.
private final class SlowServer: @unchecked Sendable {
    private let listener: NWListener
    private let queue = DispatchQueue(label: "slow-server")
    private let lock = NSLock()
    private var received = 0

    var port: UInt16? { listener.port.flatMap { $0.rawValue == 0 ? nil : $0.rawValue } }
    var requests: Int { lock.withLock { received } }

    /// Answers each request after the delay `reply` gives for its request line, with the response it gives.
    init(reply: @escaping @Sendable (_ requestLine: String) -> (delay: TimeInterval, response: String) = { _ in
        (0.5, "HTTP/1.1 500 Error\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
    }) throws {
        let parameters = NWParameters.tcp
        parameters.requiredLocalEndpoint = .hostPort(host: "127.0.0.1", port: .any)
        listener = try NWListener(using: parameters)
        listener.newConnectionHandler = { [weak self] connection in
            guard let self else { return }
            connection.start(queue: queue)
            connection.receive(minimumIncompleteLength: 1, maximumLength: 65536) { [weak self] data, _, _, _ in
                guard let self else { return }
                lock.withLock { received += 1 }
                let requestLine = data.flatMap { String(data: $0, encoding: .utf8) }?.components(separatedBy: "\r\n").first ?? ""
                let (delay, response) = reply(requestLine)
                queue.asyncAfter(deadline: .now() + delay) {
                    connection.send(content: Data(response.utf8), completion: .contentProcessed { _ in connection.cancel() })
                }
            }
        }
        listener.start(queue: queue)
    }

    func stop() { listener.cancel() }
}

private extension NSView {
    func drawsAnything() -> Bool {
        setFrameSize(fittingSize)
        layoutSubtreeIfNeeded()
        guard let bitmap = bitmapImageRepForCachingDisplay(in: bounds) else { return false }
        cacheDisplay(in: bounds, to: bitmap)
        for x in stride(from: 0, to: bitmap.pixelsWide, by: 4) {
            for y in stride(from: 0, to: bitmap.pixelsHigh, by: 4) where (bitmap.colorAt(x: x, y: y)?.alphaComponent ?? 0) > 0 {
                return true
            }
        }
        return false
    }
}
