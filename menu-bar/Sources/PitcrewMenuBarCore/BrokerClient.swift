import Darwin
import Foundation

public enum BrokerReading: Sendable, Equatable {
    case status(BrokerStatus)
    /// A broker from before `status` carried JSON; reinstalling it brings the newer release.
    case outdated(release: String?)
    case unavailable(socket: String)
}

/// Asks the resource broker for its status over one long-lived connection.
///
/// An open connection counts as a client, so the broker skips its idle exit while the menu bar watches it instead of
/// exiting and being started again by launchd on the next poll.
public final class BrokerClient: @unchecked Sendable {
    public let socketPath: String
    private let queue = DispatchQueue(label: "pitcrew.menu-bar.broker")
    private var descriptor: Int32 = -1
    private var pending = Data()

    public static var defaultSocketPath: String {
        if let configured = ProcessInfo.processInfo.environment["RESOURCE_BROKER_SOCKET"], !configured.isEmpty {
            return configured
        }
        return FileManager.default.homeDirectoryForCurrentUser
            .appendingPathComponent("Library/Application Support/pitcrew/resource-broker/broker.sock").path
    }

    public init(socketPath: String = BrokerClient.defaultSocketPath) {
        self.socketPath = socketPath
    }

    deinit { if descriptor >= 0 { close(descriptor) } }

    public func read(timeout: TimeInterval = 2) async -> BrokerReading {
        await withCheckedContinuation { continuation in
            queue.async { continuation.resume(returning: self.readNow(timeout: timeout)) }
        }
    }

    private func readNow(timeout: TimeInterval) -> BrokerReading {
        for _ in 0..<2 {
            if descriptor < 0 { connect() }
            guard descriptor >= 0 else { break }
            if let fields = exchange(["type": "status"], timeout: timeout) {
                guard let json = fields["json"] else {
                    return .outdated(release: release(from: fields["text"]))
                }
                if let status = try? BrokerStatus.decode(json) { return .status(status) }
                return .outdated(release: release(from: fields["text"]))
            }
            disconnect()
        }
        return .unavailable(socket: socketPath)
    }

    private func release(from text: String?) -> String? {
        guard let line = text?.split(separator: "\n").first, line.hasPrefix("resource-broker release ") else { return nil }
        return line.dropFirst("resource-broker release ".count).split(separator: ",").first.map(String.init)
    }

    private func connect() {
        var address = sockaddr_un()
        address.sun_family = sa_family_t(AF_UNIX)
        let path = Array(socketPath.utf8CString)
        guard path.count <= MemoryLayout.size(ofValue: address.sun_path) else { return }
        withUnsafeMutableBytes(of: &address.sun_path) { buffer in
            path.withUnsafeBytes { buffer.copyMemory(from: $0) }
        }
        let socket = Darwin.socket(AF_UNIX, SOCK_STREAM, 0)
        guard socket >= 0 else { return }
        var noSignal: Int32 = 1
        setsockopt(socket, SOL_SOCKET, SO_NOSIGPIPE, &noSignal, socklen_t(MemoryLayout<Int32>.size))
        let connected = withUnsafePointer(to: &address) {
            $0.withMemoryRebound(to: sockaddr.self, capacity: 1) {
                Darwin.connect(socket, $0, socklen_t(MemoryLayout<sockaddr_un>.size))
            }
        }
        guard connected == 0 else {
            close(socket)
            return
        }
        descriptor = socket
        pending = Data()
    }

    private func disconnect() {
        if descriptor >= 0 { close(descriptor) }
        descriptor = -1
        pending = Data()
    }

    private func exchange(_ message: [String: String], timeout: TimeInterval) -> [String: String]? {
        let frame = Netstring.encodeMessage(message)
        let sent = frame.withUnsafeBytes { buffer -> Bool in
            var offset = 0
            while offset < buffer.count {
                let written = write(descriptor, buffer.baseAddress! + offset, buffer.count - offset)
                if written <= 0 { return false }
                offset += written
            }
            return true
        }
        guard sent else { return nil }
        let deadline = Date().addingTimeInterval(timeout)
        while true {
            switch Netstring.parse(pending) {
            case let .item(body, consumed):
                pending = pending.subdata(in: consumed..<pending.count)
                return Netstring.decodeMessage(body)
            case .invalid:
                return nil
            case .incomplete:
                let remaining = deadline.timeIntervalSinceNow
                guard remaining > 0 else { return nil }
                var poller = pollfd(fd: descriptor, events: Int16(POLLIN), revents: 0)
                guard poll(&poller, 1, Int32(remaining * 1000)) > 0 else { return nil }
                var buffer = [UInt8](repeating: 0, count: 65536)
                let count = Darwin.read(descriptor, &buffer, buffer.count)
                guard count > 0 else { return nil }
                pending.append(buffer, count: count)
            }
        }
    }
}
