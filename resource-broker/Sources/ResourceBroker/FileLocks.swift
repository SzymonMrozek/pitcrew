import Darwin

/// `flock` files that name a resource, shared by the broker, the fallback path and older file-lock clients.
public enum FileLocks {
    /// `RESOURCE_BROKER_LOCK_DIR`, else the Git common directory above `directory`, else the user's temporary directory.
    public static func directory(from directory: String) -> String {
        if let configured = Processes.environment("RESOURCE_BROKER_LOCK_DIR"), !configured.isEmpty { return configured }
        if let common = gitCommonDirectory(from: directory) { return common }
        return temporaryDirectory
    }

    static var temporaryDirectory: String {
        var buffer = [CChar](repeating: 0, count: Int(PATH_MAX))
        guard confstr(_CS_DARWIN_USER_TEMP_DIR, &buffer, buffer.count) > 0 else { return "/tmp" }
        return String(cString: buffer).trimmingSuffix("/")
    }

    /// What `git rev-parse --git-common-dir` prints, without starting Git.
    public static func gitCommonDirectory(from start: String) -> String? {
        var directory = start
        while true {
            let candidate = directory + "/.git"
            var info = stat()
            if stat(candidate, &info) == 0 {
                if info.st_mode & S_IFMT == S_IFDIR { return candidate }
                guard let contents = read(candidate), contents.hasPrefix("gitdir:") else { return nil }
                var gitDirectory = String(contents.dropFirst("gitdir:".count)).trimmingWhitespace()
                if !gitDirectory.hasPrefix("/") { gitDirectory = directory + "/" + gitDirectory }
                if let common = read(gitDirectory + "/commondir")?.trimmingWhitespace() {
                    let path = common.hasPrefix("/") ? common : gitDirectory + "/" + common
                    return Processes.realPath(path) ?? path
                }
                return Processes.realPath(gitDirectory) ?? gitDirectory
            }
            guard let slash = directory.lastIndex(of: "/"), directory != "/" else { return nil }
            directory = slash == directory.startIndex ? "/" : String(directory[..<slash])
        }
    }

    static func read(_ path: String) -> String? {
        readBytes(path).map { String(decoding: $0, as: UTF8.self) }
    }

    static func readBytes(_ path: String) -> [UInt8]? {
        let fd = Darwin.open(path, O_RDONLY | O_CLOEXEC)
        guard fd >= 0 else { return nil }
        defer { close(fd) }
        var bytes: [UInt8] = []
        var chunk = [UInt8](repeating: 0, count: 4096)
        while true {
            let count = chunk.withUnsafeMutableBytes { Darwin.read(fd, $0.baseAddress, $0.count) }
            if count < 0, errno == EINTR { continue }
            if count <= 0 { break }
            bytes += chunk[..<count]
        }
        return bytes
    }

    static func write(_ path: String, _ contents: String) {
        let temporary = path + ".\(getpid()).tmp"
        let fd = Darwin.open(temporary, O_WRONLY | O_CREAT | O_TRUNC | O_CLOEXEC, 0o644)
        guard fd >= 0 else { return }
        let bytes = Array(contents.utf8)
        _ = bytes.withUnsafeBytes { Darwin.write(fd, $0.baseAddress, $0.count) }
        close(fd)
        rename(temporary, path)
    }

    public static func lockPath(directory: String, name: String) -> String { "\(directory)/\(name).flock" }

    public static func holderPath(lockPath: String) -> String {
        String(lockPath.dropLast(".flock".count)) + ".holder"
    }

    /// Opens the lock file; `inheritable` keeps it open in spawned commands so it outlives this process.
    public static func open(_ path: String, inheritable: Bool) -> Int32 {
        Darwin.open(path, O_WRONLY | O_CREAT | O_APPEND | (inheritable ? 0 : O_CLOEXEC), 0o644)
    }

    public static func tryLock(_ fd: Int32) -> Bool {
        flock(fd, LOCK_EX | LOCK_NB) == 0
    }

    public static func lock(_ fd: Int32) -> Bool {
        while flock(fd, LOCK_EX) != 0 {
            if errno != EINTR { return false }
        }
        return true
    }

    /// True when another process holds the lock file; never takes it for longer than the probe.
    public static func isHeld(_ path: String) -> Bool {
        let fd = open(path, inheritable: false)
        guard fd >= 0 else { return false }
        defer { close(fd) }
        return !tryLock(fd)
    }

    /// Numbered slot files `<name>-<n>.flock`, sorted by number.
    public static func slotNames(directory: String, name: String) -> [String] {
        guard let handle = opendir(directory) else { return [] }
        defer { closedir(handle) }
        var slots: [(Int, String)] = []
        while let entry = readdir(handle) {
            let file = withUnsafeBytes(of: entry.pointee.d_name) { raw in
                String(decoding: raw.prefix(Int(entry.pointee.d_namlen)), as: UTF8.self)
            }
            guard file.hasPrefix(name + "-"), file.hasSuffix(".flock") else { continue }
            let number = file.dropFirst(name.count + 1).dropLast(".flock".count)
            guard !number.isEmpty, let index = Int(number), number.allSatisfy(\.isNumber) else { continue }
            slots.append((index, String(file.dropLast(".flock".count))))
        }
        return slots.sorted { $0.0 < $1.0 }.map(\.1)
    }
}

/// The JSON a holder writes beside its lock file: `{"pid", "group", "root", "command", "startedAt"}`.
public struct HolderRecord: Equatable {
    public var pid: pid_t
    public var group: pid_t
    public var root: String
    public var command: [String]
    public var startedAt: Double

    public init(pid: pid_t, group: pid_t, root: String, command: [String], startedAt: Double) {
        self.pid = pid
        self.group = group
        self.root = root
        self.command = command
        self.startedAt = startedAt
    }

    public var json: String {
        let command = self.command.map(JSON.quote).joined(separator: ", ")
        return "{\"pid\": \(pid), \"group\": \(group), \"root\": \(JSON.quote(root)), \"command\": [\(command)], \"startedAt\": \(startedAt)}"
    }

    public init?(json: String) {
        guard case let .object(fields)? = JSON.parse(json),
              case let .number(pid)? = fields["pid"], case let .number(group)? = fields["group"],
              case let .string(root)? = fields["root"], case let .array(command)? = fields["command"],
              case let .number(startedAt)? = fields["startedAt"] else { return nil }
        self.init(pid: pid_t(pid), group: pid_t(group), root: root,
                  command: command.compactMap { if case let .string(value) = $0 { return value } else { return nil } },
                  startedAt: startedAt)
    }

    public static func read(lockPath: String) -> HolderRecord? {
        FileLocks.read(FileLocks.holderPath(lockPath: lockPath)).flatMap(HolderRecord.init(json:))
    }

    public func write(lockPath: String) {
        FileLocks.write(FileLocks.holderPath(lockPath: lockPath), json)
    }

    public var summary: String {
        "\(Int(Clock.wall() - startedAt))s by \(root): \(String(command.joined(separator: " ").prefix(120)))"
    }
}

/// Just enough JSON for holder records.
enum JSON: Equatable {
    case object([String: JSON])
    case array([JSON])
    case string(String)
    case number(Double)
    case other

    static func quote(_ string: String) -> String {
        var result = "\""
        for scalar in string.unicodeScalars {
            switch scalar {
            case "\"": result += "\\\""
            case "\\": result += "\\\\"
            case "\n": result += "\\n"
            case "\r": result += "\\r"
            case "\t": result += "\\t"
            case _ where scalar.value < 0x20:
                let hex = String(scalar.value, radix: 16)
                result += "\\u" + String(repeating: "0", count: 4 - hex.count) + hex
            default: result.unicodeScalars.append(scalar)
            }
        }
        return result + "\""
    }

    static func parse(_ text: String) -> JSON? {
        var parser = Parser(scalars: Array(text.unicodeScalars))
        let value = parser.value()
        parser.skipSpace()
        return parser.index == parser.scalars.count ? value : nil
    }

    private struct Parser {
        let scalars: [Unicode.Scalar]
        var index = 0

        mutating func skipSpace() {
            while index < scalars.count, [" ", "\n", "\r", "\t"].contains(scalars[index]) { index += 1 }
        }

        mutating func value() -> JSON? {
            skipSpace()
            guard index < scalars.count else { return nil }
            switch scalars[index] {
            case "{":
                index += 1
                var fields: [String: JSON] = [:]
                skipSpace()
                if index < scalars.count, scalars[index] == "}" { index += 1; return .object(fields) }
                while true {
                    skipSpace()
                    guard case let .string(key)? = value() else { return nil }
                    skipSpace()
                    guard index < scalars.count, scalars[index] == ":" else { return nil }
                    index += 1
                    guard let item = value() else { return nil }
                    fields[key] = item
                    skipSpace()
                    guard index < scalars.count else { return nil }
                    if scalars[index] == "," { index += 1; continue }
                    if scalars[index] == "}" { index += 1; return .object(fields) }
                    return nil
                }
            case "[":
                index += 1
                var items: [JSON] = []
                skipSpace()
                if index < scalars.count, scalars[index] == "]" { index += 1; return .array(items) }
                while true {
                    guard let item = value() else { return nil }
                    items.append(item)
                    skipSpace()
                    guard index < scalars.count else { return nil }
                    if scalars[index] == "," { index += 1; continue }
                    if scalars[index] == "]" { index += 1; return .array(items) }
                    return nil
                }
            case "\"":
                index += 1
                var result = String.UnicodeScalarView()
                while index < scalars.count {
                    let scalar = scalars[index]
                    index += 1
                    if scalar == "\"" { return .string(String(result)) }
                    guard scalar == "\\" else { result.append(scalar); continue }
                    guard index < scalars.count else { return nil }
                    let escape = scalars[index]
                    index += 1
                    switch escape {
                    case "n": result.append("\n")
                    case "r": result.append("\r")
                    case "t": result.append("\t")
                    case "b": result.append("\u{8}")
                    case "f": result.append("\u{c}")
                    case "u":
                        guard index + 4 <= scalars.count,
                              var code = UInt32(String(String.UnicodeScalarView(scalars[index..<index + 4])), radix: 16) else { return nil }
                        index += 4
                        if (0xD800..<0xDC00).contains(code), index + 6 <= scalars.count, scalars[index] == "\\", scalars[index + 1] == "u",
                           let low = UInt32(String(String.UnicodeScalarView(scalars[index + 2..<index + 6])), radix: 16) {
                            code = 0x10000 + ((code - 0xD800) << 10) + (low - 0xDC00)
                            index += 6
                        }
                        result.append(Unicode.Scalar(code) ?? "\u{FFFD}")
                    default: result.append(escape)
                    }
                }
                return nil
            default:
                let start = index
                while index < scalars.count, !",}] \n\r\t".unicodeScalars.contains(scalars[index]) { index += 1 }
                let token = String(String.UnicodeScalarView(scalars[start..<index]))
                if let number = Double(token) { return .number(number) }
                return ["true", "false", "null"].contains(token) ? .other : nil
            }
        }
    }
}

extension String {
    func trimmingWhitespace() -> String {
        var scalars = Substring(self)
        while let first = scalars.first, first.isWhitespace { scalars.removeFirst() }
        while let last = scalars.last, last.isWhitespace { scalars.removeLast() }
        return String(scalars)
    }

    func trimmingSuffix(_ suffix: String) -> String {
        hasSuffix(suffix) && count > suffix.count ? String(dropLast(suffix.count)) : self
    }
}
