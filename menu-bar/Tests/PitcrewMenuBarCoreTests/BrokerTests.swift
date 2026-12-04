import Foundation
import PitcrewMenuBarCore
import Testing

struct NetstringTests {
    @Test func encodesAMessageAsOneFrameOfSortedKeyValuePairs() {
        let frame = Netstring.encodeMessage(["type": "status", "a": "1"])
        #expect(String(decoding: frame, as: UTF8.self) == "24:1:a,1:1,4:type,6:status,,")
    }

    @Test func decodesAFrameBackIntoItsFields() throws {
        let frame = Netstring.encodeMessage(["type": "status", "text": "line\nwith: colons,"])
        guard case let .item(body, consumed) = Netstring.parse(frame) else {
            Issue.record("expected a whole frame")
            return
        }
        #expect(consumed == frame.count)
        #expect(Netstring.decodeMessage(body) == ["type": "status", "text": "line\nwith: colons,"])
    }

    @Test func keepsAReplyWhoseTextHasInvalidUTF8() throws {
        var body = Netstring.encode(Data("text".utf8))
        body.append(Netstring.encode(Data([0x61, 0xC3])))
        #expect(Netstring.decodeMessage(body)?["text"] == "a\u{FFFD}")
    }

    @Test func waitsForTheRestOfAPartialFrameAndRejectsMalformedOnes() {
        let frame = Netstring.encodeMessage(["type": "status"])
        #expect(Netstring.parse(frame.prefix(frame.count - 1)) == .incomplete)
        #expect(Netstring.parse(Data("12".utf8)) == .incomplete)
        #expect(Netstring.parse(Data("x:".utf8)) == .invalid)
        #expect(Netstring.parse(Data("2:abX".utf8)) == .invalid)
        #expect(Netstring.decodeMessage(Data("1:a,".utf8)) == nil)
    }
}

struct BrokerStatusTests {
    static let json = """
    {"release": 3, "pid": 42, "capacity": 18.000, "base": 18.000, "burst": 36.000, "idleCores": 6.000,
     "levels": [{"name": "Super", "cores": 6, "weight": 1.000, "idle": 0.500},
                {"name": "Performance", "cores": 12, "weight": 1.000, "idle": 5.500}],
     "availableMemory": 12884901888.000, "physicalMemory": 51539607552.000, "pressure": "warning",
     "thermal": "nominal", "swapping": false, "committed": 12.000,
     "holders": [
       {"name": "build", "kind": "share", "weight": "heavy", "weightCores": 9.000, "priority": "normal",
        "root": "/work/app-feature", "command": "xcodebuild build", "ownerGone": false, "usingCores": 7.500,
        "footprint": 6442450944.000, "expectedMemory": 4294967296.000, "runningSeconds": 95.000},
       {"name": "test", "kind": "slot", "weight": "medium", "weightCores": 3.000, "priority": "high",
        "root": "/work/app-fix", "command": "xcodebuild test", "slot": 1, "ownerGone": true, "usingCores": null,
        "footprint": null, "expectedMemory": 1073741824.000, "runningSeconds": 2.000}],
     "queue": [
       {"name": "simulator", "kind": "lock", "weight": "light", "weightCores": 0.000, "priority": "normal",
        "root": "/work/app-other", "command": "xcrun simctl install", "waitedSeconds": 12.000, "wait": "lock",
        "reason": "Waiting for shared lock: simulator"}]}
    """

    @Test func decodesTheBrokersJSONStatus() throws {
        let status = try BrokerStatus.decode(Self.json)
        #expect(status.release == 3)
        #expect(status.levels.map(\.busy) == [5.5, 6.5])
        #expect(status.holders.map(\.label) == ["build", "test-1"])
        #expect(status.holders[1].usingCores == nil)
        #expect(status.holders[1].ownerGone)
        #expect(status.queue.first?.wait == "lock")
        #expect(status.committedFraction == 12.0 / 18)
        #expect(status.isStrained)
    }

    @Test func splitsBusyCoresIntoBrokeredAndOtherWork() throws {
        let use = try #require(Utilization(try BrokerStatus.decode(Self.json)))
        #expect(use.capacity == 18)
        #expect(use.idle == 6)
        #expect(use.brokered == 7.5)
        #expect(use.other == 4.5)
        #expect(use.busyFraction == 12.0 / 18)
    }

    @Test func countsMeasuredCoresInCapacityUnits() throws {
        var status = try BrokerStatus.decode(Self.json)
        status.coreScale = 0.5
        let use = try #require(Utilization(status))
        #expect(use.brokered == 3.75)
        #expect(use.other == 8.25)
    }

    @Test func capsBrokeredUseAtWhatTheHostReportsBusy() throws {
        var status = try BrokerStatus.decode(Self.json)
        status.idleCores = 16
        let use = try #require(Utilization(status))
        #expect(use.brokered == 2)
        #expect(use.other == 0)
    }

    @Test func hasNoUtilizationBeforeTheFirstSample() throws {
        var status = try BrokerStatus.decode(Self.json)
        status.idleCores = nil
        #expect(Utilization(status) == nil)
    }

    @Test func attributesMemoryToRunningCommandsFromTheirFootprints() throws {
        let memory = try #require(try BrokerStatus.decode(Self.json).memoryUse)
        #expect(memory.total == 48 * 1_073_741_824)
        #expect(memory.used == 36 * 1_073_741_824)
        #expect(memory.brokered == 6 * 1_073_741_824)
    }
}

@Suite(.serialized)
struct BrokerClientTests {
    @Test func readsStatusRepeatedlyOverOneConnection() async throws {
        let broker = try FakeBroker(reply: ["type": "status", "text": "resource-broker release 3", "json": BrokerStatusTests.json])
        defer { broker.stop() }
        let client = BrokerClient(socketPath: broker.path)
        for _ in 0..<3 {
            guard case let .status(status) = await client.read() else {
                Issue.record("expected a status")
                return
            }
            #expect(status.pid == 42)
        }
        #expect(broker.connections == 1)
        #expect(broker.requests == 3)
    }

    @Test func namesTheReleaseOfABrokerWithoutJSONStatus() async throws {
        let broker = try FakeBroker(reply: ["type": "status", "text": "resource-broker release 2, pid 7\ncapacity 18.0 cores"])
        defer { broker.stop() }
        #expect(await BrokerClient(socketPath: broker.path).read() == .outdated(release: "2"))
    }

    @Test func reconnectsAfterTheBrokerRestarts() async throws {
        var broker = try FakeBroker(reply: ["type": "status", "json": BrokerStatusTests.json])
        let path = broker.path
        let client = BrokerClient(socketPath: path)
        #expect(await client.read() != .unavailable(socket: path))
        broker.stop()
        broker = try FakeBroker(reply: ["type": "status", "json": BrokerStatusTests.json], path: path)
        defer { broker.stop() }
        #expect(await client.read() != .unavailable(socket: path))
        #expect(broker.connections == 1)
    }

    @Test func reportsAMissingBrokerWithoutWaiting() async {
        let socket = NSTemporaryDirectory() + "pitcrew-menu-bar-\(getpid()).sock"
        let started = Date()
        let reading = await BrokerClient(socketPath: socket).read(timeout: 2)
        #expect(reading == .unavailable(socket: socket))
        #expect(Date().timeIntervalSince(started) < 1)
    }
}
