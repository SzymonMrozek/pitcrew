import Darwin

/// One protocol message: string fields, framed as a netstring of netstrings.
public struct Message: Equatable {
    public var fields: [String: String]

    public init(_ type: String, _ fields: [String: String] = [:]) {
        self.fields = fields
        self.fields["type"] = type
    }

    public var type: String { fields["type"] ?? "" }

    public subscript(key: String) -> String? {
        get { fields[key] }
        set { fields[key] = newValue }
    }

    public func encoded() -> [UInt8] {
        var body: [UInt8] = []
        for key in fields.keys.sorted() {
            body += Netstring.encode(Array(key.utf8))
            body += Netstring.encode(Array(fields[key]!.utf8))
        }
        return Netstring.encode(body)
    }

    static func decode(body: ArraySlice<UInt8>) -> Message? {
        guard let items = Netstring.decodeAll(body), items.count % 2 == 0 else { return nil }
        var fields: [String: String] = [:]
        for index in stride(from: 0, to: items.count, by: 2) {
            fields[String(decoding: items[index], as: UTF8.self)] = String(decoding: items[index + 1], as: UTF8.self)
        }
        var message = Message("")
        message.fields = fields
        return message
    }
}

public enum Netstring {
    public static func encode(_ bytes: [UInt8]) -> [UInt8] {
        Array(String(bytes.count).utf8) + [UInt8(ascii: ":")] + bytes + [UInt8(ascii: ",")]
    }

    public static func encodeList(_ items: [String]) -> String {
        String(decoding: items.flatMap { encode(Array($0.utf8)) }, as: UTF8.self)
    }

    public static func decodeList(_ string: String) -> [String] {
        (decodeAll(Array(string.utf8)[...]) ?? []).map { String(decoding: $0, as: UTF8.self) }
    }

    /// The netstring starting at `bytes.startIndex`: `.incomplete` until enough bytes arrived.
    enum Parse {
        case complete(ArraySlice<UInt8>, next: Int)
        case incomplete
        case invalid
    }

    static func parse(_ bytes: ArraySlice<UInt8>) -> Parse {
        var length = 0
        var index = bytes.startIndex
        while index < bytes.endIndex, bytes[index] != UInt8(ascii: ":") {
            let digit = Int(bytes[index]) - Int(UInt8(ascii: "0"))
            guard (0...9).contains(digit), length < 1 << 26 else { return .invalid }
            length = length * 10 + digit
            index += 1
        }
        guard index < bytes.endIndex else { return index - bytes.startIndex > 9 ? .invalid : .incomplete }
        guard index > bytes.startIndex else { return .invalid }
        let start = index + 1
        let end = start + length
        guard end < bytes.endIndex else { return .incomplete }
        guard bytes[end] == UInt8(ascii: ",") else { return .invalid }
        return .complete(bytes[start..<end], next: end + 1)
    }

    static func decodeAll(_ bytes: ArraySlice<UInt8>) -> [ArraySlice<UInt8>]? {
        var items: [ArraySlice<UInt8>] = []
        var rest = bytes
        while !rest.isEmpty {
            guard case let .complete(item, next) = parse(rest) else { return nil }
            items.append(item)
            rest = rest[next...]
        }
        return items
    }
}

/// Accumulates bytes from a stream and yields whole messages.
public struct FrameReader {
    private var buffer: [UInt8] = []
    public private(set) var isCorrupt = false

    public init() {}

    public mutating func append(_ bytes: UnsafeRawBufferPointer) {
        buffer.append(contentsOf: bytes)
    }

    public mutating func next() -> Message? {
        guard !isCorrupt else { return nil }
        switch Netstring.parse(buffer[...]) {
        case .incomplete:
            return nil
        case .invalid:
            isCorrupt = true
            return nil
        case let .complete(body, next):
            let message = Message.decode(body: body)
            buffer.removeFirst(next)
            if message == nil { isCorrupt = true }
            return message
        }
    }
}

/// A connected Unix stream socket with blocking writes and framed reads.
public final class SocketConnection {
    public let fd: Int32
    private var reader = FrameReader()

    public init(fd: Int32) {
        self.fd = fd
        _ = fcntl(fd, F_SETFD, FD_CLOEXEC)
        var on: Int32 = 1
        _ = setsockopt(fd, SOL_SOCKET, SO_NOSIGPIPE, &on, socklen_t(MemoryLayout<Int32>.size))
    }

    deinit { close(fd) }

    public static func connect(path: String) -> SocketConnection? {
        let fd = socket(AF_UNIX, SOCK_STREAM, 0)
        guard fd >= 0 else { return nil }
        guard var address = UnixAddress(path: path) else {
            close(fd)
            return nil
        }
        let result = address.withSockaddr { Darwin.connect(fd, $0, $1) }
        guard result == 0 else {
            close(fd)
            return nil
        }
        return SocketConnection(fd: fd)
    }

    @discardableResult
    public func send(_ message: Message) -> Bool {
        let bytes = message.encoded()
        return bytes.withUnsafeBytes { buffer in
            var offset = 0
            while offset < buffer.count {
                let written = write(fd, buffer.baseAddress! + offset, buffer.count - offset)
                if written < 0 {
                    if errno == EINTR { continue }
                    if errno == EAGAIN {
                        var poller = pollfd(fd: fd, events: Int16(POLLOUT), revents: 0)
                        _ = poll(&poller, 1, 1000)
                        continue
                    }
                    return false
                }
                offset += written
            }
            return true
        }
    }

    /// The next message; nil on end of stream, a corrupt frame or after `timeout` milliseconds (-1 waits forever).
    public func receive(timeout: Int32 = -1) -> Message? {
        let deadline = timeout < 0 ? nil : Clock.monotonic() + Double(timeout) / 1000
        while true {
            if let message = reader.next() { return message }
            if reader.isCorrupt { return nil }
            var wait: Int32 = -1
            if let deadline {
                wait = Int32(max(0, (deadline - Clock.monotonic()) * 1000))
            }
            var poller = pollfd(fd: fd, events: Int16(POLLIN), revents: 0)
            let ready = poll(&poller, 1, wait)
            if ready < 0, errno == EINTR { continue }
            if ready <= 0 { return nil }
            guard fill() else { return nil }
        }
    }

    /// Reads what is available without blocking; false on end of stream or error.
    public func fill() -> Bool {
        var chunk = [UInt8](repeating: 0, count: 16 * 1024)
        while true {
            let count = chunk.withUnsafeMutableBytes { read(fd, $0.baseAddress, $0.count) }
            if count > 0 {
                chunk.withUnsafeBytes { reader.append(UnsafeRawBufferPointer(rebasing: $0[..<count])) }
                return true
            }
            if count < 0, errno == EINTR { continue }
            if count < 0, errno == EAGAIN { return true }
            return false
        }
    }

    public func nextBuffered() -> Message? { reader.next() }
    public var isCorrupt: Bool { reader.isCorrupt }

    public var peerPID: pid_t {
        var pid: pid_t = 0
        var size = socklen_t(MemoryLayout<pid_t>.size)
        guard getsockopt(fd, SOL_LOCAL, LOCAL_PEERPID, &pid, &size) == 0 else { return 0 }
        return pid
    }
}

struct UnixAddress {
    private var storage = sockaddr_un()

    init?(path: String) {
        let bytes = Array(path.utf8)
        guard bytes.count < MemoryLayout.size(ofValue: storage.sun_path) else { return nil }
        storage.sun_family = sa_family_t(AF_UNIX)
        withUnsafeMutableBytes(of: &storage.sun_path) { raw in
            raw.copyBytes(from: bytes)
            raw[bytes.count] = 0
        }
        storage.sun_len = UInt8(MemoryLayout<sockaddr_un>.size)
    }

    mutating func withSockaddr<T>(_ body: (UnsafePointer<sockaddr>, socklen_t) -> T) -> T {
        withUnsafePointer(to: &storage) {
            $0.withMemoryRebound(to: sockaddr.self, capacity: 1) { body($0, socklen_t(MemoryLayout<sockaddr_un>.size)) }
        }
    }
}

public enum Clock {
    public static func monotonic() -> Double {
        Double(clock_gettime_nsec_np(CLOCK_UPTIME_RAW)) / 1_000_000_000
    }

    public static func wall() -> Double {
        var now = timespec()
        clock_gettime(CLOCK_REALTIME, &now)
        return Double(now.tv_sec) + Double(now.tv_nsec) / 1_000_000_000
    }
}
