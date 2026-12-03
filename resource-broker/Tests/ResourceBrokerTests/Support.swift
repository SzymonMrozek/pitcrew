import Foundation
import ResourceBrokerCore

struct TestError: Error, CustomStringConvertible {
    let description: String
    init(_ description: String) { self.description = description }
}

/// A C string that lives for the rest of the test process.
func cString(_ text: String) -> UnsafePointer<CChar> {
    UnsafePointer(strdup(text)!)
}

func strings(_ list: rb_strv) -> [String] {
    (0..<list.count).map { String(cString: list.items[$0]!) }
}

func netstringList(_ items: [String]) -> String {
    var list = rb_strv()
    for item in items { rb_strv_push(&list, item) }
    let encoded = rb_netstring_list(&list)!
    defer {
        free(encoded)
        rb_strv_free(&list)
    }
    return String(cString: encoded)
}

func decodeNetstrings(_ text: String) -> [String] {
    var list = rb_strv()
    defer { rb_strv_free(&list) }
    let bytes = Array(text.utf8)
    let decoded = bytes.withUnsafeBufferPointer { buffer in
        buffer.withMemoryRebound(to: CChar.self) { rb_netstring_decode($0.baseAddress, $0.count, &list) }
    }
    return decoded ? strings(list) : []
}

/// A protocol message as Swift values.
struct Message: Equatable {
    var fields: [String: String]

    init(_ type: String, _ fields: [String: String] = [:]) {
        self.fields = fields
        self.fields["type"] = type
    }

    init(_ pointer: UnsafeMutablePointer<rb_message>) {
        let keys = strings(pointer.pointee.keys)
        let values = strings(pointer.pointee.values)
        fields = Dictionary(uniqueKeysWithValues: zip(keys, values))
    }

    var type: String { fields["type"] ?? "" }
    subscript(key: String) -> String? { fields[key] }

    func withPointer<T>(_ body: (UnsafeMutablePointer<rb_message>) -> T) -> T {
        let message = rb_message_new(type)!
        defer { rb_message_free(message) }
        for (key, value) in fields where key != "type" { rb_message_set(message, key, value) }
        return body(message)
    }

    var encoded: [UInt8] {
        withPointer { message in
            var length = 0
            let bytes = rb_message_encode(message, &length)!
            defer { free(bytes) }
            return Array(UnsafeRawBufferPointer(start: bytes, count: length))
        }
    }
}

/// A client connection to a broker socket.
final class Connection {
    let pointer: UnsafeMutablePointer<rb_connection>

    init(path: String) throws {
        guard let pointer = rb_connect(path) else { throw TestError("no broker at \(path)") }
        self.pointer = pointer
    }

    deinit { rb_connection_close(pointer) }

    @discardableResult
    func send(_ message: Message) -> Bool {
        message.withPointer { rb_send(pointer, $0) }
    }

    func receive(timeout: Int32 = 2000) -> Message? {
        guard let reply = rb_receive(pointer, timeout) else { return nil }
        defer { rb_message_free(reply) }
        return Message(reply)
    }
}

final class TemporaryDirectory {
    let path: String

    init() throws {
        let base = NSTemporaryDirectory() + "rb-\(UUID().uuidString.prefix(8))"
        try FileManager.default.createDirectory(atPath: base, withIntermediateDirectories: true)
        path = String(cString: realpath(base, nil)!)
    }

    deinit { try? FileManager.default.removeItem(atPath: path) }

    func makeDirectories(_ paths: String...) throws {
        for path in paths { try FileManager.default.createDirectory(atPath: path, withIntermediateDirectories: true) }
    }

    func write(_ path: String, _ contents: String) throws {
        try contents.write(toFile: path, atomically: true, encoding: .utf8)
    }
}

/// A broker in this process, on its own socket, lock directory and capacity, admitting on core counts alone.
final class TestBroker {
    let directory: TemporaryDirectory
    var broker: OpaquePointer
    let options: rb_broker_options
    let socket: String
    let locks: String

    init(capacity: Double = 12, sampleInterval: Double = 0.1, ignoreHostSignals: Bool = true) throws {
        directory = try TemporaryDirectory()
        socket = directory.path + "/b.sock"
        locks = directory.path + "/locks"
        try directory.makeDirectories(locks)
        var options = rb_default_broker_options()
        options.capacity = capacity
        options.sample_interval = sampleInterval
        options.ignore_host_signals = ignoreHostSignals
        options.quiet = true
        self.options = options
        broker = try TestBroker.start(socket: socket, options: options)
    }

    static func start(socket: String, options: rb_broker_options) throws -> OpaquePointer {
        var options = options
        let broker = rb_broker_create(socket, &options)!
        if let error = rb_broker_start(broker, false) {
            defer { free(error) }
            throw TestError(String(cString: error))
        }
        return broker
    }

    /// Replaces the broker the way a crash or an upgrade does: no goodbye, a new broker on the same socket.
    func restart() throws {
        rb_broker_stop(broker)
        broker = try TestBroker.start(socket: socket, options: options)
    }

    deinit { rb_broker_stop(broker) }

    func connect() throws -> Connection { try Connection(path: socket) }

    /// Sends a hold and returns the connection with the broker's first reply.
    func hold(_ kind: String, _ name: String, weight: String = "light", slots: Int = 1, priority: String = "normal",
              root: String = "/work/a") throws -> (Connection, Message?) {
        let connection = try connect()
        connection.send(Message("hold", ["kind": kind, "name": name, "weight": weight, "slots": String(slots), "dir": locks,
                                         "root": root, "priority": priority, "command": netstringList(["true"])]))
        return (connection, connection.receive())
    }

    func status() throws -> String {
        let connection = try connect()
        connection.send(Message("status"))
        return connection.receive()?["text"] ?? ""
    }

    func statusJSON() throws -> [String: Any] {
        let connection = try connect()
        connection.send(Message("status"))
        let json = connection.receive()?["json"] ?? ""
        guard let object = try JSONSerialization.jsonObject(with: Data(json.utf8)) as? [String: Any] else {
            throw TestError("status json is not an object: \(json)")
        }
        return object
    }
}

func lockPath(_ directory: String, _ name: String) -> String {
    let path = rb_lock_path(directory, name)!
    defer { free(path) }
    return String(cString: path)
}

func isHeld(_ path: String) -> Bool { rb_lock_is_held(path) }

func spawn(_ arguments: [String], suspended: Bool = false) throws -> pid_t {
    var cArguments = arguments.map { strdup($0) } + [nil]
    defer { cArguments.forEach { free($0) } }
    var pid: pid_t = 0
    let result = cArguments.withUnsafeMutableBufferPointer { rb_spawn($0.baseAddress, suspended, &pid) }
    guard result == 0 else { throw TestError("spawn \(arguments[0]): \(String(cString: strerror(result)))") }
    return pid
}

func spawnSleeper(_ seconds: Int = 30) throws -> pid_t {
    try spawn(["/bin/sleep", String(seconds)])
}

func reap(_ pid: pid_t) {
    kill(pid, SIGKILL)
    _ = rb_wait(pid)
}

func groupMembers(_ group: pid_t) -> [pid_t] {
    var members: UnsafeMutablePointer<pid_t>?
    let count = rb_group_members(group, &members)
    defer { free(members) }
    return (0..<count).map { members![$0] }
}

func treeMembers(_ group: pid_t) -> [pid_t] {
    var members: UnsafeMutablePointer<pid_t>?
    let count = rb_tree_members(group, &members)
    defer { free(members) }
    return (0..<count).map { members![$0] }
}

func waitUntil(_ timeout: Double = 2, _ condition: () -> Bool) throws {
    let deadline = rb_monotonic() + timeout
    while !condition() {
        guard rb_monotonic() < deadline else { throw TestError("condition never held") }
        Thread.sleep(forTimeInterval: 0.02)
    }
}

/// The client built by `make` from the current sources, so client tests never run a stale binary.
let builtExecutable: String? = {
    let package = URL(fileURLWithPath: #filePath).deletingLastPathComponent().deletingLastPathComponent().deletingLastPathComponent()
    let make = Process()
    make.executableURL = URL(fileURLWithPath: "/usr/bin/make")
    make.arguments = ["-s", "-C", package.path]
    make.standardOutput = FileHandle.nullDevice
    guard (try? make.run()) != nil else { return nil }
    make.waitUntilExit()
    let path = package.appendingPathComponent(".build/cc/resource-broker").path
    return make.terminationStatus == 0 && FileManager.default.isExecutableFile(atPath: path) ? path : nil
}()
