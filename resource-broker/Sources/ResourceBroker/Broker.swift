import CDarwinShim
import Darwin
import Dispatch

public let currentRelease = 1

/// The per-user service: queues demands, admits them against the host budget and tracks holders by process.
public final class Broker {
    public struct Options {
        public var idleExitSeconds: Double?
        public var capacity: Double?
        public var policy = Policy()
        public var sampleInterval = 1.0
        /// Replaces the live host signals, for tests.
        public var hostState: ((Double) -> HostState)?
        public var log: (String) -> Void = { line in
            fputs("resource-broker: \(line)\n", stderr)
        }

        public init() {}
    }

    final class Client {
        let connection: SocketConnection
        let source: DispatchSourceRead
        var requestID: Int?

        init(connection: SocketConnection, source: DispatchSourceRead) {
            self.connection = connection
            self.source = source
        }
    }

    final class Request {
        let id: Int
        let sequence: Int
        let name: String
        let directory: String
        let kind: Demand.Kind
        let weight: Double
        let weightLabel: String
        let memory: Double
        let priority: Int
        let root: String
        let command: [String]
        let clientPID: pid_t
        var queuedAt = Clock.monotonic()
        weak var client: Client?
        var commandPID: pid_t?
        var commandSource: DispatchSourceProcess?
        var grantedAt: Double?
        var startedAtWall: Double?
        var slot: Int?
        var token: String?
        var reportedReason: WaitReason?

        init(id: Int, sequence: Int, name: String, directory: String, kind: Demand.Kind, weight: Double, weightLabel: String,
             memory: Double, priority: Int, root: String, command: [String], clientPID: pid_t, client: Client?) {
            self.id = id
            self.sequence = sequence
            self.name = name
            self.directory = directory
            self.kind = kind
            self.weight = weight
            self.weightLabel = weightLabel
            self.memory = memory
            self.priority = priority
            self.root = root
            self.command = command
            self.clientPID = clientPID
            self.client = client
        }

        var key: String { directory.isEmpty ? name : "\(directory)/\(name)" }

        var demand: Demand {
            Demand(id: id, key: key, kind: kind, weight: weight, memory: memory, priority: priority, sequence: sequence,
                   queuedAt: queuedAt)
        }

        var grant: Grant? {
            grantedAt.map { Grant(id: id, key: key, kind: kind, weight: weight, memory: memory, slot: slot, grantedAt: $0) }
        }

        func tokenPath(slot: Int?) -> String? {
            guard !directory.isEmpty else { return nil }
            return FileLocks.lockPath(directory: directory, name: slot.map { "\(name)-\($0)" } ?? name)
        }
    }

    public let queue: DispatchQueue
    public let socketPath: String
    let options: Options
    let scheduler: Scheduler
    let host: HostMonitor
    var listeners: [DispatchSourceRead] = []
    var clients: [ObjectIdentifier: Client] = [:]
    var requests: [Int: Request] = [:]
    var tokens: [String: (fd: Int32, users: Int)] = [:]
    var awaitedTokens: Set<String> = []
    var nextID = 1
    var timer: DispatchSourceTimer?
    var idleSince = Clock.monotonic()
    var waitingReasons: [Int: WaitReason] = [:]

    public init(socketPath: String, queue: DispatchQueue = DispatchQueue(label: "resource-broker"), options: Options = Options()) {
        self.socketPath = socketPath
        self.queue = queue
        self.options = options
        scheduler = Scheduler(policy: options.policy)
        host = HostMonitor(queue: queue, capacityOverride: options.capacity)
    }

    /// Listens on launchd's `Listeners` sockets when launchd started the broker, otherwise binds `socketPath`.
    public func start(launchd: Bool) throws {
        var fds: [Int32] = []
        if launchd {
            var pointer: UnsafeMutablePointer<Int32>?
            var count = 0
            let result = shim_launch_activate_socket("Listeners", &pointer, &count)
            guard result == 0, let pointer else { throw BrokerError("launchd has no Listeners socket: \(String(cString: strerror(result)))") }
            fds = Array(UnsafeBufferPointer(start: pointer, count: count))
            free(pointer)
        } else {
            fds = [try bind()]
        }
        queue.sync {
            for fd in fds {
                _ = fcntl(fd, F_SETFL, fcntl(fd, F_GETFL) | O_NONBLOCK)
                _ = fcntl(fd, F_SETFD, FD_CLOEXEC)
                let source = DispatchSource.makeReadSource(fileDescriptor: fd, queue: queue)
                source.setEventHandler { [weak self] in self?.accept(fd) }
                source.setCancelHandler { close(fd) }
                source.activate()
                listeners.append(source)
            }
            recover()
            startTimer()
        }
    }

    public func stop() {
        queue.sync {
            listeners.forEach { $0.cancel() }
            listeners.removeAll()
            timer?.cancel()
            for client in clients.values { client.source.cancel() }
            clients.removeAll()
            for request in requests.values { request.commandSource?.cancel() }
            requests.removeAll()
            for token in tokens.values { close(token.fd) }
            tokens.removeAll()
        }
    }

    func bind() throws -> Int32 {
        let fd = socket(AF_UNIX, SOCK_STREAM, 0)
        guard fd >= 0 else { throw BrokerError("socket: \(String(cString: strerror(errno)))") }
        guard var address = UnixAddress(path: socketPath) else {
            close(fd)
            throw BrokerError("socket path is too long: \(socketPath)")
        }
        if let probe = SocketConnection.connect(path: socketPath) {
            _ = probe
            close(fd)
            throw BrokerError("another broker already listens on \(socketPath)")
        }
        unlink(socketPath)
        let previous = umask(0o077)
        let bound = address.withSockaddr { Darwin.bind(fd, $0, $1) }
        umask(previous)
        guard bound == 0, listen(fd, 128) == 0 else {
            let message = String(cString: strerror(errno))
            close(fd)
            throw BrokerError("bind \(socketPath): \(message)")
        }
        return fd
    }

    func accept(_ listener: Int32) {
        while true {
            let fd = Darwin.accept(listener, nil, nil)
            if fd < 0 { return }
            _ = fcntl(fd, F_SETFL, fcntl(fd, F_GETFL) | O_NONBLOCK)
            let connection = SocketConnection(fd: fd)
            let source = DispatchSource.makeReadSource(fileDescriptor: fd, queue: queue)
            let client = Client(connection: connection, source: source)
            clients[ObjectIdentifier(client)] = client
            source.setEventHandler { [weak self, weak client] in
                guard let self, let client else { return }
                self.read(client)
            }
            source.setCancelHandler { withExtendedLifetime(connection) {} }
            source.activate()
        }
    }

    func read(_ client: Client) {
        let open = client.connection.fill()
        while let message = client.connection.nextBuffered() {
            handle(message, from: client)
        }
        if !open || client.connection.isCorrupt {
            disconnect(client)
        }
    }

    func disconnect(_ client: Client) {
        client.source.cancel()
        clients.removeValue(forKey: ObjectIdentifier(client))
        guard let id = client.requestID, let request = requests[id] else { return }
        if request.grantedAt == nil || !commandIsRunning(request) {
            release(request)
        }
        schedule()
    }

    /// The command's process group outlives its leader while anything it started in the group still runs.
    func commandIsRunning(_ request: Request) -> Bool {
        request.commandPID.map(Broker.isRunning(command:)) ?? false
    }

    static func isRunning(command pid: pid_t) -> Bool {
        Processes.isRunning(pid) || !Processes.groupMembers(pid).isEmpty
    }

    func handle(_ message: Message, from client: Client) {
        switch message.type {
        case "hold": hold(message, from: client)
        case "started": started(message, from: client)
        case "release":
            if let id = client.requestID, let request = requests[id] { release(request) }
            client.requestID = nil
            schedule()
        case "holders": client.connection.send(holders(names: Netstring.decodeList(message["names"] ?? "")))
        case "status": client.connection.send(Message("status", ["text": statusText()]))
        case "ping": client.connection.send(Message("pong", ["release": String(currentRelease)]))
        default: client.connection.send(Message("error", ["text": "unknown request \(message.type)"]))
        }
    }

    func hold(_ message: Message, from client: Client) {
        guard client.requestID == nil, let name = message["name"], !name.isEmpty else {
            client.connection.send(Message("error", ["text": "a connection holds one resource"]))
            return
        }
        let kind: Demand.Kind
        switch message["kind"] {
        case "lock": kind = .exclusive
        case "slot":
            guard let count = Int(message["slots"] ?? ""), count >= 1 else {
                client.connection.send(Message("error", ["text": "\(name) needs at least one slot, not \(message["slots"] ?? "")"]))
                return
            }
            kind = .slots(count)
        case "share": kind = .shared
        default:
            client.connection.send(Message("error", ["text": "unknown kind \(message["kind"] ?? "")"]))
            return
        }
        let label = message["weight"] ?? "light"
        guard let weight = Weights.cores(label, capacity: host.capacity) else {
            client.connection.send(Message("error", ["text": "unknown weight \(label)"]))
            return
        }
        let request = Request(
            id: nextID, sequence: nextID, name: name, directory: message["dir"] ?? "", kind: kind, weight: weight,
            weightLabel: label, memory: Weights.memory(weight: weight, capacity: host.capacity),
            priority: message["priority"] == "high" ? 1 : 0, root: message["root"] ?? "",
            command: Netstring.decodeList(message["command"] ?? ""),
            clientPID: client.connection.peerPID, client: client)
        nextID += 1
        requests[request.id] = request
        client.requestID = request.id
        if message["reclaim"] == "1" {
            let pid = pid_t(message["pid"] ?? "")
            if let recovered = requests.values.first(where: { $0.client == nil && $0.grantedAt != nil && $0.commandPID == pid && pid != nil }) {
                requests.removeValue(forKey: request.id)
                recovered.client = client
                client.requestID = recovered.id
                client.connection.send(Message("granted"))
                return
            }
            grant(request, slot: Int(message["slot"] ?? ""), force: true)
            if let pid { track(request, commandPID: pid) }
            return
        }
        schedule()
        if request.grantedAt == nil {
            reportWaiting(request)
        }
    }

    func started(_ message: Message, from client: Client) {
        guard let id = client.requestID, let request = requests[id], let pid = pid_t(message["pid"] ?? "") else { return }
        track(request, commandPID: pid)
        client.connection.send(Message("tracking"))
    }

    func track(_ request: Request, commandPID pid: pid_t) {
        request.commandPID = pid
        request.startedAtWall = Clock.wall()
        let source = DispatchSource.makeProcessSource(identifier: pid, eventMask: .exit, queue: queue)
        source.setEventHandler { [weak self, weak request] in
            guard let self, let request else { return }
            source.cancel()
            if request.client == nil, !self.commandIsRunning(request) {
                self.release(request)
                self.schedule()
            }
        }
        source.activate()
        request.commandSource = source
        writeHolder(request)
        persist()
    }

    var statePath: String { socketPath + ".state" }

    /// Records live grants so a replacement broker knows them before it admits anything.
    func persist() {
        let granted = requests.values.filter { $0.grantedAt != nil }.sorted { $0.sequence < $1.sequence }
        guard !granted.isEmpty else {
            unlink(statePath)
            return
        }
        let entries = granted.map { request -> String in
            let (kind, slots): (String, Int) = switch request.kind {
            case .exclusive: ("lock", 1)
            case let .slots(count): ("slot", count)
            case .shared: ("share", 1)
            }
            return Netstring.encodeList([
                kind, String(slots), request.name, request.directory, request.slot.map(String.init) ?? "", request.weightLabel,
                String(request.priority), request.root, Netstring.encodeList(request.command), String(request.clientPID),
                request.commandPID.map(String.init) ?? "", String(request.startedAtWall ?? Clock.wall()),
            ])
        }
        FileLocks.write(statePath, Netstring.encodeList(entries))
    }

    /// Takes over the grants a previous broker recorded whose commands still run; their clients reclaim them.
    func recover() {
        guard let text = FileLocks.read(statePath) else { return }
        for entry in Netstring.decodeList(text).map(Netstring.decodeList) where entry.count == 12 {
            guard let commandPID = pid_t(entry[10]), Broker.isRunning(command: commandPID) else { continue }
            let kind: Demand.Kind = switch entry[0] {
            case "lock": .exclusive
            case "slot": .slots(Int(entry[1]) ?? 1)
            default: .shared
            }
            let weight = Weights.cores(entry[5], capacity: host.capacity) ?? 0
            let request = Request(
                id: nextID, sequence: nextID, name: entry[2], directory: entry[3], kind: kind, weight: weight,
                weightLabel: entry[5], memory: Weights.memory(weight: weight, capacity: host.capacity),
                priority: Int(entry[6]) ?? 0, root: entry[7], command: Netstring.decodeList(entry[8]),
                clientPID: pid_t(entry[9]) ?? 0, client: nil)
            nextID += 1
            requests[request.id] = request
            grant(request, slot: Int(entry[4]), force: true)
            request.grantedAt = Clock.monotonic() - scheduler.policy.rampSeconds
            track(request, commandPID: commandPID)
            request.startedAtWall = Double(entry[11]) ?? Clock.wall()
            options.log("recovered \(request.name) held by \(request.root) for pid \(commandPID)")
        }
        persist()
    }

    func writeHolder(_ request: Request) {
        guard request.kind != .shared, let path = request.token, let pid = request.commandPID else { return }
        HolderRecord(pid: request.clientPID, group: pid, root: request.root, command: request.command,
                     startedAt: request.startedAtWall ?? Clock.wall()).write(lockPath: path)
    }

    func release(_ request: Request) {
        request.commandSource?.cancel()
        request.commandSource = nil
        requests.removeValue(forKey: request.id)
        waitingReasons.removeValue(forKey: request.id)
        if let token = request.token { releaseToken(token) }
        request.token = nil
        if requests.isEmpty { idleSince = Clock.monotonic() }
        if request.grantedAt != nil { persist() }
    }

    enum TokenResult: Equatable {
        case acquired
        case busy
        case failed(String)
    }

    func acquireToken(_ path: String) -> TokenResult {
        if var token = tokens[path] {
            token.users += 1
            tokens[path] = token
            return .acquired
        }
        let fd = FileLocks.open(path, inheritable: false)
        guard fd >= 0 else { return .failed("\(path): \(String(cString: strerror(errno)))") }
        guard FileLocks.tryLock(fd) else {
            let error = errno
            close(fd)
            return error == EWOULDBLOCK ? .busy : .failed("\(path): \(String(cString: strerror(error)))")
        }
        tokens[path] = (fd, 1)
        return .acquired
    }

    func releaseToken(_ path: String) {
        guard var token = tokens[path] else { return }
        token.users -= 1
        if token.users == 0 {
            close(token.fd)
            tokens.removeValue(forKey: path)
        } else {
            tokens[path] = token
        }
    }

    func isExternallyHeld(_ request: Request, slot: Int?) -> Bool {
        guard let path = request.tokenPath(slot: slot) else { return false }
        if let token = tokens[path] { return token.users > 0 && request.kind != .shared }
        return FileLocks.isHeld(path)
    }

    /// Joins the kernel's queue for a lock file held outside the broker, as file-lock clients do, instead of polling it.
    func awaitToken(_ path: String) {
        guard tokens[path] == nil, !awaitedTokens.contains(path) else { return }
        let fd = FileLocks.open(path, inheritable: false)
        guard fd >= 0 else { return }
        awaitedTokens.insert(path)
        DispatchQueue.global().async { [weak self, queue] in
            let locked = FileLocks.lock(fd)
            queue.async {
                guard let self, locked else {
                    close(fd)
                    return
                }
                self.tokenArrived(path, fd: fd)
            }
        }
    }

    func tokenArrived(_ path: String, fd: Int32) {
        awaitedTokens.remove(path)
        guard tokens[path] == nil else {
            close(fd)
            return
        }
        tokens[path] = (fd, 0)
        schedule()
        if tokens[path]?.users == 0 {
            close(fd)
            tokens.removeValue(forKey: path)
        }
    }

    /// Admits every demand the budget allows now.
    func schedule() {
        let queued = requests.values.filter { $0.grantedAt == nil }
        guard !queued.isEmpty else { return }
        let grants = requests.values.compactMap(\.grant)
        let (admitted, waiting) = scheduler.admissions(
            queue: queued.map(\.demand), grants: grants, host: hostState, now: Clock.monotonic(),
            externallyHeld: { [requests] demand, slot in
                guard let request = requests[demand.id] else { return true }
                return self.isExternallyHeld(request, slot: slot)
            })
        waitingReasons = waiting
        for case let .admit(id, slot) in admitted {
            guard let request = requests[id] else { continue }
            grant(request, slot: slot, force: false)
        }
        for request in queued where request.grantedAt == nil {
            if waitingReasons[request.id] == .externallyHeld, let path = request.tokenPath(slot: nil) {
                awaitToken(path)
            }
            reportWaiting(request)
        }
    }

    func grant(_ request: Request, slot: Int?, force: Bool) {
        if let path = request.tokenPath(slot: slot) {
            switch acquireToken(path) {
            case .acquired:
                request.token = path
            case .busy where !force:
                waitingReasons[request.id] = .externallyHeld
                return
            case let .failed(reason) where !force:
                request.client?.connection.send(Message("error", ["text": "cannot lock \(reason)"]))
                release(request)
                return
            case .busy, .failed:
                break
            }
        }
        request.slot = slot
        request.grantedAt = Clock.monotonic()
        waitingReasons.removeValue(forKey: request.id)
        var reply = Message("granted")
        if let slot { reply["slot"] = String(slot) }
        reply["weight"] = format(request.weight)
        request.client?.connection.send(reply)
        persist()
    }

    func reportWaiting(_ request: Request) {
        guard let reason = waitingReasons[request.id], let client = request.client else { return }
        if let reported = request.reportedReason, sameKind(reported, reason) { return }
        request.reportedReason = reason
        client.connection.send(Message("queued", ["text": waitingText(request, reason: reason)]))
    }

    func sameKind(_ lhs: WaitReason, _ rhs: WaitReason) -> Bool {
        switch (lhs, rhs) {
        case (.nameHeld, .nameHeld), (.slotsFull, .slotsFull), (.budget, .budget), (.behind, .behind), (.externallyHeld, .externallyHeld): return true
        default: return false
        }
    }

    func waitingText(_ request: Request, reason: WaitReason) -> String {
        let holders = requests.values.filter { $0.key == request.key && $0.grantedAt != nil }
            .sorted { $0.sequence < $1.sequence }
        switch reason {
        case .nameHeld:
            let holder = holders.first.map { " (held for \(describe($0)))" } ?? ""
            return "Waiting for shared lock: \(request.name)\(holder)"
        case .slotsFull:
            guard case let .slots(count) = request.kind else { return "Waiting for \(request.name)" }
            let lines = holders.map { "\n  \(request.name)-\($0.slot ?? 0) (held for \(describe($0)))" }.joined()
            return "Waiting for one of \(count) shared slots: \(request.name)\(lines)"
        case let .budget(text):
            return "Waiting for host capacity for \(request.name) (\(request.weightLabel), \(format(request.weight)) cores): \(text)\(runningSummary())"
        case let .behind(id):
            let ahead = requests[id].map { "\($0.name) from \($0.root)" } ?? "an earlier request"
            return "Waiting for host capacity for \(request.name): queued behind \(ahead)\(runningSummary())"
        case .externallyHeld:
            let holder = request.tokenPath(slot: nil).flatMap { HolderRecord.read(lockPath: $0) }.map { " (held for \($0.summary))" } ?? ""
            return "Waiting for shared lock: \(request.name), held outside the broker\(holder)"
        }
    }

    func runningSummary() -> String {
        let running = requests.values.filter { $0.grantedAt != nil && $0.weight > 0 }.sorted { $0.sequence < $1.sequence }
        guard !running.isEmpty else { return "" }
        return running.map { "\n  \($0.name) (\(format($0.weight)) cores) for \(describe($0))" }.joined()
    }

    func describe(_ request: Request) -> String {
        let started = request.startedAtWall ?? Clock.wall()
        return "\(Int(Clock.wall() - started))s by \(request.root): \(String(request.command.joined(separator: " ").prefix(120)))"
    }

    func holders(names: [String]) -> Message {
        let matching = requests.values.filter { request in request.grantedAt != nil && names.contains(request.name) }
            .sorted { $0.sequence < $1.sequence }
        let entries = matching.map { request in
            Netstring.encodeList([
                request.name, request.root, String(request.clientPID), String(request.commandPID ?? 0),
                request.command.joined(separator: " "), request.client == nil ? "0" : "1", request.token ?? "",
            ])
        }
        return Message("holders", ["holders": Netstring.encodeList(entries)])
    }

    func statusText() -> String {
        host.sample()
        let state = hostState
        var lines = [
            "resource-broker release \(currentRelease), pid \(getpid())",
            "capacity \(format(state.capacity)) cores (\(host.performanceCores) performance + \(host.efficiencyCores) efficiency), base \(format(state.capacity * scheduler.policy.baseShare)), burst \(format(state.capacity * scheduler.policy.burstShare))",
            "idle \(state.idleCores.map { format($0) } ?? "?") cores, memory \(state.availableMemory.map { format($0 / 1_073_741_824) } ?? "?") GiB available, pressure \(state.memoryPressure), thermal \(state.thermal)\(state.swapping ? ", swapping" : "")",
        ]
        let granted = requests.values.filter { $0.grantedAt != nil }.sorted { $0.sequence < $1.sequence }
        let committed = granted.reduce(0) { $0 + $1.weight }
        lines.append("holders (\(format(committed)) cores committed):")
        lines += granted.isEmpty ? ["  none"] : granted.map { request in
            let slot = request.slot.map { "-\($0)" } ?? ""
            let orphan = request.client == nil ? ", owner gone" : ""
            return "  \(request.name)\(slot) \(request.weightLabel) \(format(request.weight)) cores\(orphan), \(describe(request))"
        }
        let queued = scheduler.ordered(requests.values.filter { $0.grantedAt == nil }.map(\.demand)).compactMap { requests[$0.id] }
        lines.append("queue:")
        lines += queued.isEmpty ? ["  none"] : queued.map { request in
            let reason = waitingReasons[request.id].map { waitingText(request, reason: $0).split(separator: "\n").first.map(String.init) ?? "" } ?? "waiting"
            return "  \(request.priority > 0 ? "[high] " : "")\(Int(Clock.monotonic() - request.queuedAt))s \(request.root): \(reason)"
        }
        return lines.joined(separator: "\n")
    }

    var hostState: HostState { options.hostState?(host.capacity) ?? host.state }

    func startTimer() {
        let timer = DispatchSource.makeTimerSource(queue: queue)
        timer.schedule(deadline: .now(), repeating: options.sampleInterval, leeway: .milliseconds(100))
        timer.setEventHandler { [weak self] in self?.tick() }
        timer.activate()
        self.timer = timer
    }

    func tick() {
        if requests.isEmpty {
            host.reset()
            if let limit = options.idleExitSeconds, clients.isEmpty, Clock.monotonic() - idleSince > limit {
                options.log("idle for \(Int(limit))s, exiting")
                exit(0)
            }
            return
        }
        host.sample()
        for request in requests.values where request.client == nil && request.grantedAt != nil && !commandIsRunning(request) {
            release(request)
        }
        schedule()
    }

    func format(_ value: Double) -> String {
        let tenths = Int((value * 10).rounded())
        return "\(tenths / 10).\(abs(tenths % 10))"
    }
}

public struct BrokerError: Error, CustomStringConvertible {
    public let description: String
    public init(_ description: String) { self.description = description }
}

/// Named weights as shares of the host's capacity.
public enum Weights {
    public static let heavyShare = 0.5
    public static let mediumShare = 1.0 / 6
    public static let heavyMemory = 4.0 * 1_073_741_824
    public static let maximumCores = 4096.0

    public static func cores(_ label: String, capacity: Double) -> Double? {
        switch label {
        case "heavy": return capacity * heavyShare
        case "medium": return capacity * mediumShare
        case "light", "": return 0
        default:
            guard let value = Double(label), value >= 0, value <= maximumCores else { return nil }
            return value
        }
    }

    public static func memory(weight: Double, capacity: Double) -> Double {
        guard capacity > 0 else { return 0 }
        return heavyMemory * weight / (capacity * heavyShare)
    }
}
