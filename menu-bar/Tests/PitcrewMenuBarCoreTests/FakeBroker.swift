import Darwin
import Foundation
import PitcrewMenuBarCore

/// A Unix socket that answers every frame with the same reply, counting connections and requests.
/// Its accept thread keeps it alive, so every test calls `stop()`.
final class FakeBroker: @unchecked Sendable {
    let path: String
    private let listener: Int32
    private let reply: Data
    private let lock = NSLock()
    private var acceptedConnections = 0
    private var receivedRequests = 0
    private var clients: [Int32] = []
    private var stopped = false

    var connections: Int { lock.withLock { acceptedConnections } }
    var requests: Int { lock.withLock { receivedRequests } }

    init(reply: [String: String], path: String? = nil) throws {
        self.path = path ?? NSTemporaryDirectory() + "pmb-\(getpid())-\(UInt32.random(in: 0...UInt32.max)).sock"
        self.reply = Netstring.encodeMessage(reply)
        unlink(self.path)
        listener = socket(AF_UNIX, SOCK_STREAM, 0)
        var address = sockaddr_un()
        address.sun_family = sa_family_t(AF_UNIX)
        let bytes = Array(self.path.utf8CString)
        withUnsafeMutableBytes(of: &address.sun_path) { buffer in bytes.withUnsafeBytes { buffer.copyMemory(from: $0) } }
        let bound = withUnsafePointer(to: &address) {
            $0.withMemoryRebound(to: sockaddr.self, capacity: 1) { bind(listener, $0, socklen_t(MemoryLayout<sockaddr_un>.size)) }
        }
        guard bound == 0, listen(listener, 8) == 0 else { throw POSIXError(.EADDRINUSE) }
        Thread.detachNewThread { [self] in acceptLoop() }
    }

    func stop() {
        guard lock.withLock({ () -> Bool in
            defer { stopped = true }
            return !stopped
        }) else { return }
        shutdown(listener, SHUT_RDWR)
        close(listener)
        lock.withLock { clients.forEach { close($0) } }
        unlink(path)
    }

    private func acceptLoop() {
        while true {
            let client = accept(listener, nil, nil)
            guard client >= 0 else { return }
            lock.withLock {
                acceptedConnections += 1
                clients.append(client)
            }
            Thread.detachNewThread { [self] in serve(client) }
        }
    }

    private func serve(_ client: Int32) {
        var pending = Data()
        var buffer = [UInt8](repeating: 0, count: 4096)
        while true {
            let count = read(client, &buffer, buffer.count)
            guard count > 0 else { return }
            pending.append(buffer, count: count)
            while case let .item(_, consumed) = Netstring.parse(pending) {
                pending = pending.subdata(in: consumed..<pending.count)
                lock.withLock { receivedRequests += 1 }
                _ = reply.withUnsafeBytes { write(client, $0.baseAddress, $0.count) }
            }
        }
    }
}
