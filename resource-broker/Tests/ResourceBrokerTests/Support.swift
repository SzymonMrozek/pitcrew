import Foundation
@testable import ResourceBroker

final class TemporaryDirectory {
    let path: String

    init() throws {
        let base = NSTemporaryDirectory() + "rb-\(UUID().uuidString.prefix(8))"
        try FileManager.default.createDirectory(atPath: base, withIntermediateDirectories: true)
        path = Processes.realPath(base) ?? base
    }

    deinit { try? FileManager.default.removeItem(atPath: path) }

    func makeDirectories(_ paths: String...) throws {
        for path in paths { try FileManager.default.createDirectory(atPath: path, withIntermediateDirectories: true) }
    }

    func write(_ path: String, _ contents: String) throws {
        try contents.write(toFile: path, atomically: true, encoding: .utf8)
    }
}

/// A broker in this process, on its own socket, lock directory and capacity.
final class TestBroker {
    let directory: TemporaryDirectory
    var broker: Broker
    let options: Broker.Options
    let socket: String
    let locks: String

    init(capacity: Double = 12, policy: Policy = Policy(), sampleInterval: Double = 0.1) throws {
        directory = try TemporaryDirectory()
        socket = directory.path + "/b.sock"
        locks = directory.path + "/locks"
        try directory.makeDirectories(locks)
        var options = Broker.Options()
        options.capacity = capacity
        options.policy = policy
        options.sampleInterval = sampleInterval
        options.log = { _ in }
        options.hostState = { HostState(capacity: $0) }
        self.options = options
        broker = Broker(socketPath: socket, options: options)
        try broker.start(launchd: false)
    }

    /// Replaces the broker the way a crash or an upgrade does: no goodbye, a new process on the same socket.
    func restart() throws {
        broker.stop()
        broker = Broker(socketPath: socket, options: options)
        try broker.start(launchd: false)
    }

    deinit { broker.stop() }

    func connect() throws -> SocketConnection {
        guard let connection = SocketConnection.connect(path: socket) else { throw BrokerError("no broker at \(socket)") }
        return connection
    }

    /// Sends a hold and returns the connection with the broker's first reply.
    func hold(_ kind: String, _ name: String, weight: String = "light", slots: Int = 1, priority: String = "normal",
              root: String = "/work/a") throws -> (SocketConnection, Message?) {
        let connection = try connect()
        connection.send(Message("hold", ["kind": kind, "name": name, "weight": weight, "slots": String(slots), "dir": locks,
                                          "root": root, "priority": priority, "command": Netstring.encodeList(["true"])]))
        return (connection, connection.receive(timeout: 2000))
    }

    func status() throws -> String {
        let connection = try connect()
        connection.send(Message("status"))
        return connection.receive(timeout: 2000)?["text"] ?? ""
    }
}

func spawnSleeper(_ seconds: Int = 30) throws -> pid_t {
    try Processes.spawn(["/bin/sleep", String(seconds)])
}

func reap(_ pid: pid_t) {
    kill(pid, SIGKILL)
    _ = Processes.wait(pid)
}

/// The executable `swift build` produced beside this package.
var builtExecutable: String? {
    let package = URL(fileURLWithPath: #filePath).deletingLastPathComponent().deletingLastPathComponent().deletingLastPathComponent()
    for configuration in ["debug", "release"] {
        let path = package.appendingPathComponent(".build/\(configuration)/resource-broker").path
        if FileManager.default.isExecutableFile(atPath: path) { return path }
    }
    return nil
}
