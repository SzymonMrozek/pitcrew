import Darwin
import Dispatch

public enum Paths {
    public static var home: String { Processes.environment("HOME") ?? "/tmp" }
    public static var installDirectory: String { home + "/Library/Application Support/pitcrew/resource-broker" }

    public static var socket: String {
        if let configured = Processes.environment("RESOURCE_BROKER_SOCKET"), !configured.isEmpty { return configured }
        return installDirectory + "/broker.sock"
    }
}

/// What a client asks the broker to hold while its command runs.
public struct HoldRequest {
    public enum Kind: String { case lock, slot, share }

    public var kind: Kind
    public var name: String
    public var slots: Int
    public var weight: String
    public var priority: String
    public var command: [String]

    public init(kind: Kind, name: String, slots: Int = 1, weight: String = "light", priority: String = "normal", command: [String]) {
        self.kind = kind
        self.name = name
        self.slots = slots
        self.weight = weight
        self.priority = priority
        self.command = command
    }
}

public final class Client {
    let socketPath: String
    let root: String
    let lockDirectory: String
    let connectTimeout: Int32
    let grace: Double
    let output: (String) -> Void

    public init(socketPath: String = Paths.socket, root: String = Processes.currentDirectory,
                output: @escaping (String) -> Void = { line in
                    fputs(line + "\n", stdout)
                    fflush(stdout)
                }) {
        self.socketPath = socketPath
        self.root = root
        lockDirectory = FileLocks.directory(from: root)
        connectTimeout = Processes.environment("RESOURCE_BROKER_CONNECT_TIMEOUT_MS").flatMap { Int32($0) } ?? 5000
        grace = Processes.environment("RESOURCE_BROKER_STOP_GRACE_SECONDS").flatMap { Double($0) } ?? 15
        self.output = output
    }

    // MARK: Holding

    public func run(_ request: HoldRequest) -> Int32 {
        guard !request.command.isEmpty else {
            warn("error: \(request.kind.rawValue) \(request.name) needs a command to run")
            return 2
        }
        if request.kind == .slot, request.slots < 1 {
            warn("error: \(request.name) needs at least one slot, not \(request.slots)")
            return 1
        }
        switch acquire(request) {
        case let .broker(connection, slot):
            return execute(request, session: BrokerSession(client: self, request: request, connection: connection, slot: slot))
        case .fallback:
            return runWithFileLocks(request)
        case let .failed(code):
            return code
        }
    }

    enum Acquisition {
        case broker(SocketConnection, slot: Int?)
        case fallback
        case failed(Int32)
    }

    func acquire(_ request: HoldRequest) -> Acquisition {
        var attempts = 0
        while attempts < 2 {
            attempts += 1
            guard let connection = SocketConnection.connect(path: socketPath) else { break }
            guard connection.send(holdMessage(request)) else { continue }
            var first = true
            while true {
                guard let reply = connection.receive(timeout: first ? connectTimeout : -1) else {
                    if first { warn("resource-broker: no reply from \(socketPath); using file locks") }
                    break
                }
                first = false
                switch reply.type {
                case "queued": output(reply["text"] ?? "Waiting for \(request.name)")
                case "granted": return .broker(connection, slot: reply["slot"].flatMap { Int($0) })
                case "error":
                    warn("error: \(reply["text"] ?? "the broker refused \(request.name)")")
                    return .failed(1)
                default: break
                }
            }
        }
        return .fallback
    }

    func holdMessage(_ request: HoldRequest, reclaim: (slot: Int?, pid: pid_t)? = nil) -> Message {
        var message = Message("hold", [
            "kind": request.kind.rawValue, "name": request.name, "slots": String(request.slots), "weight": request.weight,
            "priority": request.priority, "dir": lockDirectory, "root": root, "command": Netstring.encodeList(request.command),
            "release": String(currentRelease),
        ])
        if let reclaim {
            message["reclaim"] = "1"
            message["pid"] = String(reclaim.pid)
            if let slot = reclaim.slot { message["slot"] = String(slot) }
        }
        return message
    }

    func warn(_ line: String) {
        fputs(line + "\n", stderr)
    }

    // MARK: Running the command

    protocol Session: AnyObject {
        func started(pid: pid_t)
        func finished()
    }

    final class BrokerSession: Session {
        let client: Client
        let request: HoldRequest
        var connection: SocketConnection
        let slot: Int?
        var watcher: DispatchSourceRead?
        let queue = DispatchQueue(label: "resource-broker.session")
        var pid: pid_t = 0

        init(client: Client, request: HoldRequest, connection: SocketConnection, slot: Int?) {
            self.client = client
            self.request = request
            self.connection = connection
            self.slot = slot
        }

        /// Returns once the broker tracks the command, so the command never runs untracked.
        func started(pid: pid_t) {
            self.pid = pid
            if connection.send(Message("started", ["pid": String(pid)])) {
                while let reply = connection.receive(timeout: client.connectTimeout), reply.type != "tracking" {}
            }
            watch()
        }

        func watch() {
            let fd = connection.fd
            _ = fcntl(fd, F_SETFL, fcntl(fd, F_GETFL) | O_NONBLOCK)
            let source = DispatchSource.makeReadSource(fileDescriptor: fd, queue: queue)
            let connection = self.connection
            source.setEventHandler { [weak self] in
                guard let self else { return }
                if !connection.fill() {
                    source.cancel()
                    self.reclaim()
                }
            }
            source.setCancelHandler { withExtendedLifetime(connection) {} }
            source.activate()
            watcher = source
        }

        /// The broker restarted while the command runs: register the running command again.
        func reclaim() {
            for _ in 0..<20 {
                if let replacement = SocketConnection.connect(path: client.socketPath),
                   replacement.send(client.holdMessage(request, reclaim: (slot, pid))) {
                    connection = replacement
                    watch()
                    return
                }
                usleep(250_000)
            }
            client.warn("resource-broker: lost the broker; \(request.name) is no longer tracked")
        }

        func finished() {
            queue.sync {
                watcher?.cancel()
                watcher = nil
                _ = fcntl(connection.fd, F_SETFL, fcntl(connection.fd, F_GETFL) & ~O_NONBLOCK)
                connection.send(Message("release"))
            }
        }
    }

    final class FileSession: Session {
        let path: String
        let fd: Int32
        let record: (pid_t) -> HolderRecord

        init(path: String, fd: Int32, record: @escaping (pid_t) -> HolderRecord) {
            self.path = path
            self.fd = fd
            self.record = record
        }

        func started(pid: pid_t) { record(pid).write(lockPath: path) }
        func finished() { close(fd) }
    }

    /// Runs the command in its own session, forwarding SIGINT and SIGTERM to it and holding the resource until everything it started is gone.
    func execute(_ request: HoldRequest, session: Session) -> Int32 {
        let signalQueue = DispatchQueue(label: "resource-broker.signals")
        let reaper = DispatchGroup()
        var child: pid_t = 0
        var pending: Int32?
        var reaping = false
        let forward: (Int32) -> Void = { signal in
            guard child > 0 else {
                pending = signal
                return
            }
            guard Processes.isRunning(child) else { return }
            let owned = Processes.descendants(of: child)
            killpg(child, signal)
            if !reaping {
                reaping = true
                reaper.enter()
                DispatchQueue.global().async {
                    Processes.stopSurvivors(owned, grace: self.grace)
                    reaper.leave()
                }
            }
        }
        let sources = [SIGINT, SIGTERM].map { signal -> DispatchSourceSignal in
            let source = DispatchSource.makeSignalSource(signal: signal, queue: signalQueue)
            source.setEventHandler { forward(signal) }
            source.activate()
            Darwin.signal(signal, SIG_IGN)
            return source
        }
        defer { sources.forEach { $0.cancel() } }
        let pid: pid_t
        do {
            pid = try Processes.spawn(request.command, suspended: true)
        } catch {
            warn("error: \(error)")
            session.finished()
            return 127
        }
        session.started(pid: pid)
        kill(pid, SIGCONT)
        signalQueue.sync {
            child = pid
            if let signal = pending { forward(signal) }
        }
        let status = Processes.wait(pid)
        signalQueue.sync {}
        reaper.wait()
        while !Processes.groupMembers(pid).isEmpty {
            usleep(100_000)
        }
        session.finished()
        return status
    }

    // MARK: File-lock fallback

    func runWithFileLocks(_ request: HoldRequest) -> Int32 {
        let record = { [root] (pid: pid_t) in
            HolderRecord(pid: getpid(), group: pid, root: root, command: request.command, startedAt: Clock.wall())
        }
        switch request.kind {
        case .lock, .share:
            let path = FileLocks.lockPath(directory: lockDirectory, name: request.name)
            let fd = FileLocks.open(path, inheritable: true)
            guard fd >= 0 else {
                warn("error: \(path): \(String(cString: strerror(errno)))")
                return 1
            }
            if !FileLocks.tryLock(fd) {
                guard errno == EWOULDBLOCK else {
                    warn("error: \(path): \(String(cString: strerror(errno)))")
                    return 1
                }
                let holder = HolderRecord.read(lockPath: path).map { " (held for \($0.summary))" } ?? ""
                output("Waiting for shared lock: \(request.name)\(holder)")
                guard FileLocks.lock(fd) else {
                    warn("error: \(path): \(String(cString: strerror(errno)))")
                    return 1
                }
            }
            return execute(request, session: FileSession(path: path, fd: fd, record: record))
        case .slot:
            var announced = false
            while true {
                for index in 0..<request.slots {
                    let path = FileLocks.lockPath(directory: lockDirectory, name: "\(request.name)-\(index)")
                    let fd = FileLocks.open(path, inheritable: true)
                    guard fd >= 0 else {
                        warn("error: \(path): \(String(cString: strerror(errno)))")
                        return 1
                    }
                    if FileLocks.tryLock(fd) {
                        return execute(request, session: FileSession(path: path, fd: fd, record: record))
                    }
                    let error = errno
                    close(fd)
                    guard error == EWOULDBLOCK else {
                        warn("error: \(path): \(String(cString: strerror(error)))")
                        return 1
                    }
                }
                if !announced {
                    announced = true
                    let holders = (0..<request.slots).map { index -> String in
                        let path = FileLocks.lockPath(directory: lockDirectory, name: "\(request.name)-\(index)")
                        let holder = HolderRecord.read(lockPath: path).map { " (held for \($0.summary))" } ?? ""
                        return "\n  \(request.name)-\(index)\(holder)"
                    }.joined()
                    output("Waiting for one of \(request.slots) shared slots: \(request.name)\(holders)")
                }
                sleep(1)
            }
        }
    }

    // MARK: Stopping

    enum StopOutcome { case free, stopped, foreign, unknown }

    /// Stops this directory's runs holding any of `names`; another directory's holder is no failure once this one's run stopped.
    public func stop(names: [String]) -> Int32 {
        var outcomes: [StopOutcome] = []
        var brokerHolders: [String: [[String]]] = [:]
        if let connection = SocketConnection.connect(path: socketPath),
           connection.send(Message("holders", ["names": Netstring.encodeList(names)])),
           let reply = connection.receive(timeout: connectTimeout), reply.type == "holders" {
            for entry in Netstring.decodeList(reply["holders"] ?? "").map(Netstring.decodeList) where entry.count >= 7 {
                brokerHolders[entry[0], default: []].append(entry)
            }
        }
        let brokerFiles = Set(brokerHolders.values.joined().map { $0[6] })
        for name in names {
            outcomes += (brokerHolders[name] ?? []).map(stopBrokerHolder)
            let slots = FileLocks.slotNames(directory: lockDirectory, name: name)
            let files = (slots.isEmpty ? [name] : slots).map { ($0, FileLocks.lockPath(directory: lockDirectory, name: $0)) }
                .filter { !brokerFiles.contains($0.1) }
            if brokerHolders[name] != nil, files.allSatisfy({ !FileLocks.isHeld($0.1) }) { continue }
            for (file, path) in files {
                outcomes.append(stopFileHolder(name: file, path: path))
            }
        }
        return outcomes.contains(.stopped) || outcomes.allSatisfy({ $0 == .free }) ? 0 : 1
    }

    func stopBrokerHolder(_ entry: [String]) -> StopOutcome {
        let (name, holderRoot, command) = (entry[0], entry[1], entry[4])
        let owner = pid_t(entry[2]) ?? 0
        let group = pid_t(entry[3]) ?? 0
        guard holderRoot == root else {
            warn("\(name) is held by \(holderRoot); only that worktree can stop it.")
            return .foreign
        }
        if entry[5] == "1", owner > 0, Processes.isRunning(owner) {
            kill(owner, SIGTERM)
            while Processes.isRunning(owner) { usleep(100_000) }
        } else if group > 0 {
            Processes.stopSurvivors(Processes.descendants(of: group).reversed(), grace: 0)
        }
        output("Stopped \(String(command.prefix(120)))")
        return .stopped
    }

    func stopFileHolder(name: String, path: String) -> StopOutcome {
        if !FileLocks.isHeld(path) {
            output("Nothing holds \(name).")
            return .free
        }
        guard let holder = HolderRecord.read(lockPath: path) else {
            warn("\(name) is held, but its holder is unknown.")
            return .unknown
        }
        guard holder.root == root else {
            warn("\(name) is held by \(holder.root); only that worktree can stop it.")
            return .foreign
        }
        if Processes.parent(of: holder.group) == holder.pid {
            kill(holder.pid, SIGTERM)
            while Processes.isRunning(holder.pid) { usleep(100_000) }
        } else {
            Processes.stopSurvivors(Processes.descendants(of: holder.group).reversed(), grace: 0)
        }
        output("Stopped \(String(holder.command.joined(separator: " ").prefix(120)))")
        return .stopped
    }

    // MARK: Status

    public func status() -> Int32 {
        guard let connection = SocketConnection.connect(path: socketPath),
              connection.send(Message("status")),
              let reply = connection.receive(timeout: connectTimeout), reply.type == "status" else {
            warn("No resource broker answers at \(socketPath); commands fall back to file locks in \(lockDirectory).")
            return 3
        }
        output(reply["text"] ?? "")
        return 0
    }

    /// Round trips of connect, hold, grant and release against the running broker, without starting processes.
    public func measureRoundTrips(_ count: Int) -> Int32 {
        var samples: [Double] = []
        for index in 0..<max(count, 1) {
            let start = Clock.monotonic()
            guard let connection = SocketConnection.connect(path: socketPath),
                  connection.send(holdMessage(HoldRequest(kind: .lock, name: "round-trip-\(getpid())-\(index)", command: ["true"]))),
                  connection.receive(timeout: connectTimeout)?.type == "granted",
                  connection.send(Message("release")) else {
                warn("No resource broker answers at \(socketPath).")
                return 1
            }
            samples.append((Clock.monotonic() - start) * 1000)
        }
        samples.sort()
        func percentile(_ value: Double) -> String {
            let sample = samples[min(samples.count - 1, Int(Double(samples.count) * value))]
            return String(Int(sample * 1000)) + " µs"
        }
        output("\(samples.count) round trips: median \(percentile(0.5)), p90 \(percentile(0.9)), p99 \(percentile(0.99))")
        return 0
    }

    public func ping() -> Int32 {
        guard let connection = SocketConnection.connect(path: socketPath),
              connection.send(Message("ping")),
              let reply = connection.receive(timeout: connectTimeout), reply.type == "pong" else { return 1 }
        output(reply["release"] ?? "")
        return 0
    }
}
