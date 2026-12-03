import Foundation
import ResourceBrokerCore
import Testing

@Suite(.serialized)
struct BrokerTests {
    @Test func releasesAnExclusiveLockWhenItsHolderDisconnects() throws {
        let broker = try TestBroker()
        var first: Connection? = try broker.hold("lock", "sim").0
        let (second, queued) = try broker.hold("lock", "sim")
        #expect(first != nil)
        #expect(queued?.type == "queued")
        #expect(queued?["text"]?.hasPrefix("Waiting for shared lock: sim (held for") == true)
        first = nil
        #expect(second.receive()?.type == "granted")
    }

    @Test func keepsTheLockWhileACrashedClientsCommandRunsAndReleasesTheMomentItExits() throws {
        let broker = try TestBroker()
        var (holder, granted) = try broker.hold("lock", "sim")
        #expect(granted?.type == "granted")
        let command = try spawnSleeper()
        defer { reap(command) }
        holder.send(Message("started", ["pid": String(command)]))
        #expect(holder.receive()?.type == "tracking")
        let (waiter, queued) = try broker.hold("lock", "sim")
        #expect(queued?.type == "queued")
        holder = try broker.connect()
        #expect(waiter.receive(timeout: 500) == nil)

        let killed = rb_monotonic()
        kill(command, SIGKILL)
        #expect(waiter.receive()?.type == "granted")
        #expect(rb_monotonic() - killed < 0.5)
    }

    @Test func admitsHeavyConsumersUpToTheBaseAndQueuesTheRest() throws {
        let broker = try TestBroker(capacity: 12)
        let holds = try (0..<3).map { _ in try broker.hold("share", "build", weight: "heavy") }
        #expect(holds.map { $0.1?.type } == ["granted", "granted", "queued"])
        #expect(holds[2].1?["text"]?.contains("Waiting for host capacity for build (heavy, 6.0 cores)") == true)
        #expect(try broker.status().contains("holders (12.0 cores committed)"))
        holds[0].0.send(Message("release"))
        #expect(holds[2].0.receive()?.type == "granted")
    }

    @Test func reportsHoldersAndTheOrderedQueueAsJSON() throws {
        let broker = try TestBroker(capacity: 12)
        let holds = try (0..<3).map { _ in try broker.hold("share", "build", weight: "heavy", root: "/work/b") }
        let (urgentConnection, urgent) = try broker.hold("slot", "test", weight: "heavy", slots: 2, priority: "high")
        #expect(holds.map { $0.1?.type } == ["granted", "granted", "queued"])
        #expect(urgent?.type == "queued")
        let status = try broker.statusJSON()
        #expect(status["release"] as? Int == Int(RB_RELEASE))
        #expect(status["capacity"] as? Double == 12)
        #expect(status["committed"] as? Double == 12)
        let holders = try #require(status["holders"] as? [[String: Any]])
        #expect(holders.map { $0["name"] as? String } == ["build", "build"])
        #expect(holders.map { $0["root"] as? String } == ["/work/b", "/work/b"])
        #expect(holders.map { $0["weightCores"] as? Double } == [6, 6])
        let queue = try #require(status["queue"] as? [[String: Any]])
        #expect(queue.map { $0["name"] as? String } == ["test", "build"])
        #expect(queue.map { $0["priority"] as? String } == ["high", "normal"])
        #expect(queue.map { $0["wait"] as? String } == ["budget", "behind"])
        #expect(queue.first?["slots"] as? Int == 2)
        #expect(queue.last?["reason"] as? String == "Waiting for host capacity for build: queued behind test from /work/a")
        withExtendedLifetime((holds, urgentConnection)) {}
    }

    @Test func keepsMeasuringIdleCoresWhileAnObserverStaysConnected() throws {
        let broker = try TestBroker(ignoreHostSignals: false)
        let observer = try broker.connect()
        try waitUntil(3) { (try? broker.statusJSON())?["idleCores"] is Double }
        let status = try broker.statusJSON()
        let levels = try #require(status["levels"] as? [[String: Any]])
        #expect(levels.allSatisfy { $0["idle"] is Double })
        #expect(status["coreScale"] as? Double ?? 0 > 0)
        withExtendedLifetime(observer) {}
    }

    @Test func reportsMeasuredUsageOfARunningCommand() throws {
        let broker = try TestBroker()
        let (holder, granted) = try broker.hold("share", "build", weight: "heavy")
        #expect(granted?.type == "granted")
        let command = try spawn(["/bin/sh", "-c", "while :; do :; done"])
        defer { reap(command) }
        holder.send(Message("started", ["pid": String(command)]))
        #expect(holder.receive()?.type == "tracking")
        try waitUntil(3) { (try? broker.status())?.contains(" cores and ") == true }
        let status = try broker.status()
        #expect(status.contains("expects 4.0 GiB"))
    }

    @Test func givesHighPriorityWaitersTheNextFreeLock() throws {
        let broker = try TestBroker()
        let (holder, _) = try broker.hold("lock", "merge")
        let (normal, _) = try broker.hold("lock", "merge")
        let (urgent, _) = try broker.hold("lock", "merge", priority: "high")
        holder.send(Message("release"))
        #expect(urgent.receive()?.type == "granted")
        #expect(normal.receive(timeout: 300) == nil)
    }

    @Test func waitsForALockFileHeldOutsideTheBrokerAndHoldsItWhileGranted() throws {
        let broker = try TestBroker()
        let path = lockPath(broker.locks, "sim")
        let outside = rb_lock_open(path, false)
        #expect(rb_try_lock(outside))
        let (waiter, queued) = try broker.hold("lock", "sim")
        #expect(queued?["text"]?.contains("held outside the broker") == true)
        close(outside)
        #expect(waiter.receive()?.type == "granted")
        #expect(isHeld(path))
        waiter.send(Message("release"))
        try waitUntil { !isHeld(path) }
    }

    @Test func takesAnOutsideLockFileTheMomentItIsReleasedWithoutWaitingForATick() throws {
        let broker = try TestBroker(sampleInterval: 30)
        let path = lockPath(broker.locks, "build")
        let outside = rb_lock_open(path, false)
        #expect(rb_try_lock(outside))
        let (waiter, queued) = try broker.hold("share", "build", weight: "heavy")
        #expect(queued?["text"]?.contains("held outside the broker") == true)
        let released = rb_monotonic()
        close(outside)
        #expect(waiter.receive()?.type == "granted")
        #expect(rb_monotonic() - released < 1)
    }

    @Test func holdsTheSharedPoolFileWhileAnyPoolMemberRuns() throws {
        let broker = try TestBroker()
        let path = lockPath(broker.locks, "build")
        let first = try broker.hold("share", "build", weight: "1")
        let second = try broker.hold("share", "build", weight: "1")
        #expect([first.1?.type, second.1?.type] == ["granted", "granted"])
        first.0.send(Message("release"))
        Thread.sleep(forTimeInterval: 0.2)
        #expect(isHeld(path))
        second.0.send(Message("release"))
        try waitUntil { !isHeld(path) }
    }

    @Test func reclaimsARunningCommandAfterARestartWithoutWaiting() throws {
        let broker = try TestBroker()
        let (_, granted) = try broker.hold("lock", "sim")
        #expect(granted?.type == "granted")
        let command = try spawnSleeper()
        defer { reap(command) }
        let reclaiming = try broker.connect()
        reclaiming.send(Message("hold", ["kind": "lock", "name": "other", "dir": broker.locks, "reclaim": "1", "pid": String(command)]))
        #expect(reclaiming.receive()?.type == "granted")
    }

    @Test func aReplacementBrokerKeepsRunningGrantsUntilTheirClientsReclaimThem() throws {
        let broker = try TestBroker()
        let (holder, granted) = try broker.hold("lock", "sim")
        #expect(granted?.type == "granted")
        let command = try spawnSleeper()
        defer { reap(command) }
        holder.send(Message("started", ["pid": String(command)]))
        #expect(holder.receive()?.type == "tracking")
        try broker.restart()

        let (waiter, queued) = try broker.hold("lock", "sim")
        #expect(queued?.type == "queued")
        #expect(isHeld(lockPath(broker.locks, "sim")))
        let reclaiming = try broker.connect()
        reclaiming.send(Message("hold", ["kind": "lock", "name": "sim", "dir": broker.locks, "reclaim": "1", "pid": String(command)]))
        #expect(reclaiming.receive()?.type == "granted")
        #expect(waiter.receive(timeout: 300) == nil)
        reclaiming.send(Message("release"))
        #expect(waiter.receive()?.type == "granted")
    }

    @Test func remembersTheHighestFootprintOfEachKeyAcrossRestarts() throws {
        let broker = try TestBroker()
        let (holder, _) = try broker.hold("share", "build", weight: "heavy")
        let command = try spawn(["/bin/sh", "-c", "while :; do :; done"])
        holder.send(Message("started", ["pid": String(command)]))
        #expect(holder.receive()?.type == "tracking")
        Thread.sleep(forTimeInterval: 0.3)
        reap(command)
        holder.send(Message("release"))
        try waitUntil { FileManager.default.fileExists(atPath: broker.socket + ".profiles") }
        try broker.restart()
        let (next, granted) = try broker.hold("share", "build", weight: "heavy")
        #expect(granted?.type == "granted")
        #expect(try broker.status().contains("expects 0.0 GiB"))
        next.send(Message("release"))
    }

    @Test func givesAQueuedDemandTheLatestMemoryEstimateOfItsName() throws {
        let broker = try TestBroker()
        let first = try broker.hold("share", "build", weight: "heavy")
        let second = try broker.hold("share", "build", weight: "heavy")
        let (waiter, queued) = try broker.hold("share", "build", weight: "heavy")
        #expect([first.1?.type, second.1?.type, queued?.type] == ["granted", "granted", "queued"])
        let command = try spawn(["/bin/sh", "-c", "while :; do :; done"])
        first.0.send(Message("started", ["pid": String(command)]))
        #expect(first.0.receive()?.type == "tracking")
        Thread.sleep(forTimeInterval: 0.3)
        reap(command)
        first.0.send(Message("release"))
        #expect(waiter.receive()?.type == "granted")
        let lines = try broker.status().split(separator: "\n").filter { $0.contains("build heavy") }
        #expect(lines.filter { $0.contains("expects 0.0 GiB") }.count == 1)
        #expect(lines.filter { $0.contains("expects 4.0 GiB") }.count == 1)
    }

    @Test func keepsAGrantWhileTheCommandsProcessGroupOutlivesItsLeader() throws {
        let broker = try TestBroker()
        var holder: Connection? = try broker.hold("lock", "sim").0
        let leader = try spawn(["/bin/sh", "-c", "/bin/sleep 30 & exit 0"])
        holder?.send(Message("started", ["pid": String(leader)]))
        #expect(holder?.receive()?.type == "tracking")
        _ = rb_wait(leader)
        let worker = groupMembers(leader)
        defer { worker.forEach { kill($0, SIGKILL) } }
        #expect(worker.count == 1)
        holder = nil
        let (waiter, queued) = try broker.hold("lock", "sim")
        #expect(queued?.type == "queued")
        worker.forEach { kill($0, SIGKILL) }
        #expect(waiter.receive(timeout: 3000)?.type == "granted")
    }

    @Test func listsHoldersForStop() throws {
        let broker = try TestBroker()
        let (holder, _) = try broker.hold("slot", "test", slots: 2, root: "/work/b")
        let command = try spawnSleeper()
        defer { reap(command) }
        holder.send(Message("started", ["pid": String(command)]))
        #expect(holder.receive()?.type == "tracking")
        let query = try broker.connect()
        query.send(Message("holders", ["names": netstringList(["test", "build"])]))
        let entries = decodeNetstrings(try #require(query.receive())["holders"] ?? "").map(decodeNetstrings)
        #expect(entries.count == 1)
        #expect(entries.first?[0] == "test")
        #expect(entries.first?[1] == "/work/b")
        #expect(entries.first?[3] == String(command))
    }
}

/// The command-line client against a broker, as wrappers use it.
@Suite(.serialized, .enabled(if: builtExecutable != nil, "needs `make` and the Command Line Tools"))
struct ClientProcessTests {
    func client(_ arguments: [String], broker: TestBroker, root: String, environment: [String: String] = [:]) throws -> Process {
        let process = Process()
        process.executableURL = URL(fileURLWithPath: builtExecutable!)
        process.arguments = arguments
        process.currentDirectoryURL = URL(fileURLWithPath: root)
        process.environment = ProcessInfo.processInfo.environment.merging([
            "RESOURCE_BROKER_SOCKET": broker.socket, "RESOURCE_BROKER_LOCK_DIR": broker.locks,
            "RESOURCE_BROKER_STOP_GRACE_SECONDS": "1",
        ].merging(environment) { $1 }) { $1 }
        process.standardOutput = FileHandle.nullDevice
        try process.run()
        return process
    }

    func waitForFile(_ path: String) throws {
        try waitUntil(5) { FileManager.default.fileExists(atPath: path) }
    }

    @Test func aKilledClientsCommandKeepsTheLockUntilItExits() throws {
        let broker = try TestBroker()
        let work = broker.directory.path
        let holder = try client(["lock", "sim", "sh", "-c", "echo $$ > \(work)/pid; exec sleep 30"], broker: broker, root: work)
        try waitForFile(work + "/pid")
        let follower = try client(["lock", "sim", "touch", "\(work)/follower"], broker: broker, root: work)
        kill(holder.processIdentifier, SIGKILL)
        holder.waitUntilExit()
        Thread.sleep(forTimeInterval: 0.3)
        #expect(!FileManager.default.fileExists(atPath: work + "/follower"))
        let command = pid_t(try String(contentsOfFile: work + "/pid", encoding: .utf8).trimmingCharacters(in: .whitespacesAndNewlines))!
        kill(command, SIGKILL)
        follower.waitUntilExit()
        #expect(follower.terminationStatus == 0)
        #expect(FileManager.default.fileExists(atPath: work + "/follower"))
    }

    @Test func forwardsSIGTERMAndReportsTheSignalAsTheExitStatus() throws {
        let broker = try TestBroker()
        let work = broker.directory.path
        let holder = try client(["share", "--weight", "heavy", "build", "sh", "-c", "touch \(work)/started; exec sleep 30"],
                                broker: broker, root: work)
        try waitForFile(work + "/started")
        holder.terminate()
        holder.waitUntilExit()
        #expect(holder.terminationStatus == 128 + SIGTERM)
    }

    @Test func passesTheCommandsExitStatusThrough() throws {
        let broker = try TestBroker()
        let process = try client(["slot", "test", "2", "sh", "-c", "exit 7"], broker: broker, root: broker.directory.path)
        process.waitUntilExit()
        #expect(process.terminationStatus == 7)
    }

    @Test func holdsTheLockUntilABackgroundWorkerTheCommandLeftBehindExits() throws {
        let broker = try TestBroker()
        let work = broker.directory.path
        let holder = try client(["lock", "sim", "sh", "-c", "(sleep 1; touch \(work)/worker-done) & exit 0"], broker: broker, root: work)
        Thread.sleep(forTimeInterval: 0.3)
        let follower = try client(["lock", "sim", "sh", "-c", "test -f \(work)/worker-done && touch \(work)/after-worker"],
                                  broker: broker, root: work)
        holder.waitUntilExit()
        follower.waitUntilExit()
        #expect(holder.terminationStatus == 0)
        #expect(FileManager.default.fileExists(atPath: work + "/after-worker"))
    }

    @Test func stopEndsThisDirectorysHolderAndLeavesOthers() throws {
        let broker = try TestBroker()
        let work = broker.directory.path
        let other = work + "/other"
        try broker.directory.makeDirectories(other)
        let mine = try client(["slot", "test", "2", "sh", "-c", "touch \(work)/mine; exec sleep 30"], broker: broker, root: work)
        let theirs = try client(["lock", "build", "sh", "-c", "touch \(work)/theirs; exec sleep 30"], broker: broker, root: other)
        defer { theirs.terminate(); theirs.waitUntilExit() }
        try waitForFile(work + "/mine")
        try waitForFile(work + "/theirs")
        let stop = try client(["stop", "build", "test"], broker: broker, root: work)
        stop.waitUntilExit()
        #expect(stop.terminationStatus == 0)
        mine.waitUntilExit()
        #expect(mine.terminationStatus == 128 + SIGTERM)
        #expect(theirs.isRunning)
    }

    @Test func killsTheCommandWhenNoBrokerConfirmsTrackingIt() throws {
        let directory = try TemporaryDirectory()
        let socket = directory.path + "/fake.sock"
        let listener = Darwin.socket(AF_UNIX, SOCK_STREAM, 0)
        var address = sockaddr_un()
        #expect(rb_unix_address(socket, &address))
        let bound = withUnsafePointer(to: &address) {
            $0.withMemoryRebound(to: sockaddr.self, capacity: 1) { bind(listener, $0, socklen_t(MemoryLayout<sockaddr_un>.size)) }
        }
        #expect(bound == 0)
        #expect(listen(listener, 4) == 0)
        let process = Process()
        process.executableURL = URL(fileURLWithPath: builtExecutable!)
        process.arguments = ["lock", "sim", "touch", directory.path + "/ran"]
        process.environment = ["RESOURCE_BROKER_SOCKET": socket, "RESOURCE_BROKER_LOCK_DIR": directory.path,
                               "RESOURCE_BROKER_CONNECT_TIMEOUT_MS": "500", "PATH": "/usr/bin:/bin"]
        process.standardError = FileHandle.nullDevice
        try process.run()
        let client = rb_connection_wrap(accept(listener, nil, nil))!
        #expect(rb_receive(client, 2000).map { message in defer { rb_message_free(message) }; return Message(message).type } == "hold")
        Message("granted").withPointer { _ = rb_send(client, $0) }
        let started = rb_receive(client, 2000)
        #expect(started.map { message in defer { rb_message_free(message) }; return Message(message).type } == "started")
        rb_connection_close(client)
        close(listener)
        unlink(socket)
        process.waitUntilExit()
        #expect(process.terminationStatus == 75)
        #expect(!FileManager.default.fileExists(atPath: directory.path + "/ran"))
    }

    @Test func fallsBackToFileLocksWithoutABroker() throws {
        let directory = try TemporaryDirectory()
        let process = Process()
        process.executableURL = URL(fileURLWithPath: builtExecutable!)
        process.arguments = ["lock", "sim", "sh", "-c", "exit 3"]
        process.environment = ["RESOURCE_BROKER_SOCKET": directory.path + "/none.sock", "RESOURCE_BROKER_LOCK_DIR": directory.path,
                               "PATH": "/usr/bin:/bin"]
        try process.run()
        process.waitUntilExit()
        #expect(process.terminationStatus == 3)
        var holder = rb_holder()
        defer { rb_holder_free(&holder) }
        #expect(rb_holder_read(directory.path + "/sim.flock", &holder))
        #expect(strings(holder.command) == ["sh", "-c", "exit 3"])
    }
}
