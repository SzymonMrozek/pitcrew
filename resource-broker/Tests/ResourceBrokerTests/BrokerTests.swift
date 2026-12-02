import Foundation
import Testing
@testable import ResourceBroker

@Suite(.serialized)
struct BrokerTests {
    @Test func releasesAnExclusiveLockWhenItsHolderDisconnects() throws {
        let broker = try TestBroker()
        var first: SocketConnection? = try broker.hold("lock", "sim").0
        let (second, queued) = try broker.hold("lock", "sim")
        #expect(first != nil)
        #expect(queued?.type == "queued")
        #expect(queued?["text"]?.hasPrefix("Waiting for shared lock: sim (held for") == true)
        first = nil
        #expect(second.receive(timeout: 2000)?.type == "granted")
    }

    @Test func keepsTheLockWhileACrashedClientsCommandRunsAndReleasesTheMomentItExits() throws {
        let broker = try TestBroker()
        var (holder, granted) = try broker.hold("lock", "sim")
        #expect(granted?.type == "granted")
        let command = try spawnSleeper()
        defer { reap(command) }
        holder.send(Message("started", ["pid": String(command)]))
        let (waiter, queued) = try broker.hold("lock", "sim")
        #expect(queued?.type == "queued")
        holder = try broker.connect()
        #expect(waiter.receive(timeout: 500) == nil)

        let killed = Clock.monotonic()
        kill(command, SIGKILL)
        #expect(waiter.receive(timeout: 2000)?.type == "granted")
        #expect(Clock.monotonic() - killed < 0.5)
    }

    @Test func admitsHeavyConsumersUpToTheBaseAndQueuesTheRest() throws {
        let broker = try TestBroker(capacity: 12)
        let holds = try (0..<3).map { _ in try broker.hold("share", "build", weight: "heavy") }
        #expect(holds.map { $0.1?.type } == ["granted", "granted", "queued"])
        #expect(holds[2].1?["text"]?.contains("Waiting for host capacity for build (heavy, 6.0 cores)") == true)
        let status = try broker.status()
        #expect(status.contains("holders (12.0 cores committed)"))
        holds[0].0.send(Message("release"))
        #expect(holds[2].0.receive(timeout: 2000)?.type == "granted")
    }

    @Test func givesHighPriorityWaitersTheNextFreeLock() throws {
        let broker = try TestBroker()
        let (holder, _) = try broker.hold("lock", "merge")
        let (normal, _) = try broker.hold("lock", "merge")
        let (urgent, _) = try broker.hold("lock", "merge", priority: "high")
        holder.send(Message("release"))
        #expect(urgent.receive(timeout: 2000)?.type == "granted")
        #expect(normal.receive(timeout: 300) == nil)
    }

    @Test func waitsForALockFileHeldOutsideTheBrokerAndHoldsItWhileGranted() throws {
        let broker = try TestBroker()
        let path = FileLocks.lockPath(directory: broker.locks, name: "sim")
        let outside = FileLocks.open(path, inheritable: false)
        #expect(FileLocks.tryLock(outside))
        let (waiter, queued) = try broker.hold("lock", "sim")
        #expect(queued?["text"]?.contains("held outside the broker") == true)
        close(outside)
        #expect(waiter.receive(timeout: 2000)?.type == "granted")
        #expect(FileLocks.isHeld(path))
        waiter.send(Message("release"))
        try waitUntil { !FileLocks.isHeld(path) }
    }

    @Test func takesAnOutsideLockFileTheMomentItIsReleasedWithoutWaitingForATick() throws {
        let broker = try TestBroker(sampleInterval: 30)
        let path = FileLocks.lockPath(directory: broker.locks, name: "build")
        let outside = FileLocks.open(path, inheritable: false)
        #expect(FileLocks.tryLock(outside))
        let (waiter, queued) = try broker.hold("share", "build", weight: "heavy")
        #expect(queued?["text"]?.contains("held outside the broker") == true)
        let released = Clock.monotonic()
        close(outside)
        #expect(waiter.receive(timeout: 2000)?.type == "granted")
        #expect(Clock.monotonic() - released < 1)
    }

    @Test func holdsTheSharedPoolFileWhileAnyPoolMemberRuns() throws {
        let broker = try TestBroker()
        let path = FileLocks.lockPath(directory: broker.locks, name: "build")
        let first = try broker.hold("share", "build", weight: "1")
        let second = try broker.hold("share", "build", weight: "1")
        #expect([first.1?.type, second.1?.type] == ["granted", "granted"])
        first.0.send(Message("release"))
        Thread.sleep(forTimeInterval: 0.2)
        #expect(FileLocks.isHeld(path))
        second.0.send(Message("release"))
        try waitUntil { !FileLocks.isHeld(path) }
    }

    @Test func reclaimsARunningCommandAfterARestartWithoutWaiting() throws {
        let broker = try TestBroker()
        let (_, granted) = try broker.hold("lock", "sim")
        #expect(granted?.type == "granted")
        let command = try spawnSleeper()
        defer { reap(command) }
        let reclaiming = try broker.connect()
        reclaiming.send(Message("hold", ["kind": "lock", "name": "other", "dir": broker.locks, "reclaim": "1", "pid": String(command)]))
        #expect(reclaiming.receive(timeout: 2000)?.type == "granted")
    }

    @Test func aReplacementBrokerKeepsRunningGrantsUntilTheirClientsReclaimThem() throws {
        let broker = try TestBroker()
        let (holder, granted) = try broker.hold("lock", "sim")
        #expect(granted?.type == "granted")
        let command = try spawnSleeper()
        defer { reap(command) }
        holder.send(Message("started", ["pid": String(command)]))
        #expect(holder.receive(timeout: 2000)?.type == "tracking")
        try broker.restart()

        let (waiter, queued) = try broker.hold("lock", "sim")
        #expect(queued?.type == "queued")
        #expect(FileLocks.isHeld(FileLocks.lockPath(directory: broker.locks, name: "sim")))
        let reclaiming = try broker.connect()
        reclaiming.send(Message("hold", ["kind": "lock", "name": "sim", "dir": broker.locks, "reclaim": "1", "pid": String(command)]))
        #expect(reclaiming.receive(timeout: 2000)?.type == "granted")
        #expect(waiter.receive(timeout: 300) == nil)
        reclaiming.send(Message("release"))
        #expect(waiter.receive(timeout: 2000)?.type == "granted")
    }

    @Test func keepsAGrantWhileTheCommandsProcessGroupOutlivesItsLeader() throws {
        let broker = try TestBroker()
        var holder: SocketConnection? = try broker.hold("lock", "sim").0
        let leader = try Processes.spawn(["/bin/sh", "-c", "/bin/sleep 30 & exit 0"])
        holder?.send(Message("started", ["pid": String(leader)]))
        #expect(holder?.receive(timeout: 2000)?.type == "tracking")
        _ = Processes.wait(leader)
        let worker = Processes.groupMembers(leader)
        defer { worker.forEach { kill($0, SIGKILL) } }
        #expect(worker.count == 1)
        holder = nil
        let (waiter, queued) = try broker.hold("lock", "sim")
        #expect(queued?.type == "queued")
        worker.forEach { kill($0, SIGKILL) }
        #expect(waiter.receive(timeout: 3000)?.type == "granted")
    }

    @Test func startsCommandsSuspendedUntilTheyAreTracked() throws {
        let pid = try Processes.spawn(["/bin/sleep", "30"], suspended: true)
        defer { reap(pid) }
        #expect(Processes.info(pid)?.kp_proc.p_stat == CChar(SSTOP))
        kill(pid, SIGCONT)
        Thread.sleep(forTimeInterval: 0.1)
        #expect(Processes.info(pid)?.kp_proc.p_stat != CChar(SSTOP))
    }

    @Test func listsHoldersForStop() throws {
        let broker = try TestBroker()
        let (holder, _) = try broker.hold("slot", "test", slots: 2, root: "/work/b")
        let command = try spawnSleeper()
        defer { reap(command) }
        holder.send(Message("started", ["pid": String(command)]))
        let query = try broker.connect()
        query.send(Message("holders", ["names": Netstring.encodeList(["test", "build"])]))
        let entries = Netstring.decodeList(try #require(query.receive(timeout: 2000))["holders"] ?? "").map(Netstring.decodeList)
        #expect(entries.count == 1)
        #expect(entries.first?[0] == "test")
        #expect(entries.first?[1] == "/work/b")
        #expect(entries.first?[3] == String(command))
    }

    func waitUntil(_ condition: () -> Bool) throws {
        let deadline = Clock.monotonic() + 2
        while !condition() {
            guard Clock.monotonic() < deadline else { throw BrokerError("condition never held") }
            Thread.sleep(forTimeInterval: 0.02)
        }
    }
}

/// The command-line client against a broker, as wrappers use it.
@Suite(.serialized, .enabled(if: builtExecutable != nil, "needs `swift build` first"))
struct ClientProcessTests {
    func client(_ arguments: [String], broker: TestBroker, root: String) throws -> Process {
        let process = Process()
        process.executableURL = URL(fileURLWithPath: builtExecutable!)
        process.arguments = arguments
        process.currentDirectoryURL = URL(fileURLWithPath: root)
        process.environment = ProcessInfo.processInfo.environment.merging([
            "RESOURCE_BROKER_SOCKET": broker.socket, "RESOURCE_BROKER_LOCK_DIR": broker.locks,
            "RESOURCE_BROKER_STOP_GRACE_SECONDS": "1",
        ]) { $1 }
        process.standardOutput = FileHandle.nullDevice
        try process.run()
        return process
    }

    func waitForFile(_ path: String) throws {
        let deadline = Clock.monotonic() + 5
        while !FileManager.default.fileExists(atPath: path) {
            guard Clock.monotonic() < deadline else { throw BrokerError("\(path) never appeared") }
            Thread.sleep(forTimeInterval: 0.02)
        }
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
        #expect(HolderRecord.read(lockPath: directory.path + "/sim.flock")?.command == ["sh", "-c", "exit 3"])
    }
}
