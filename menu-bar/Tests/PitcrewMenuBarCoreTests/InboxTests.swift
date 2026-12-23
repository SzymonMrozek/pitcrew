import Foundation
import PitcrewMenuBarCore
import Testing
@testable import PitcrewMenuBar

struct InboxTests {
    static let json = """
    {"repository": "app", "auto": true,
     "groups": [
       {"key": "needs-you", "count": 2, "items": [
         {"id": "9b498eaf0205", "title": "KMS upgrade", "state": "plan-ready", "source": "superwhisper", "score": 0.6,
          "detail": "claude/inbox-kms-upgrade-9b498e", "since": "2026-12-18T08:00:00+00:00"},
         {"id": "1ec7fbde5143", "title": "Crash on launch", "state": "failed", "source": "sentry", "score": 0.2,
          "detail": "Clone failed", "since": null}]},
       {"key": "review", "count": 0, "items": []},
       {"key": "working", "count": 1, "items": [
         {"id": "e2f0889c0000", "title": "Trades picker", "state": "implementing", "source": "manual", "score": 0.6,
          "detail": "claude/inbox-trades", "since": "2026-12-18T08:00:00.123456+00:00"}]},
       {"key": "ready", "count": 7, "items": [
         {"id": "aaaa00000000", "title": "Retry", "state": "ready", "source": "manual", "score": 0.84, "detail": "", "since": null}]}],
     "sourceErrors": [{"name": "sentry", "error": "HTTPError: 401"}]}
    """

    @Test func decodesTheSummaryAndCountsWhatNeedsThePerson() throws {
        let summary = try InboxSummary.decode(Data(Self.json.utf8))
        #expect(summary.auto)
        #expect(summary.count("needs-you") == 2)
        #expect(summary.count("ready") == 7)
        #expect(summary.count("missing") == 0)
        #expect(summary.failed == 1)
        #expect(summary.sourceErrors.map(\.name) == ["sentry"])
        #expect(summary.sourceErrors.map(\.error) == ["HTTPError: 401"])
    }

    @Test func describesEachRowByWhatItWaitsFor() throws {
        let summary = try InboxSummary.decode(Data(Self.json.utf8))
        let now = try #require(Timestamp.parse("2026-12-18T08:12:00+00:00"))
        let rows = summary.groups.flatMap(\.items).map { InboxCard.detail(of: $0, now: now) }
        #expect(rows == ["Plan ready to approve · claude/inbox-kms-upgrade-9b498e", "Clone failed",
                         "Building · 12m · claude/inbox-trades", "Ready · 84%"])
    }

    @Test func namesAnItemWhoseSessionAnswersAMessage() throws {
        let item = try JSONDecoder().decode(InboxSummary.Item.self, from: Data(#"{"id": "b", "title": "T", "state": "replying"}"#.utf8))
        #expect(item.label == "Claude is answering")
    }

    @Test func opensTheInboxPageOnOneItemWithItsToken() throws {
        let server = try #require(InboxServer(url: "http://127.0.0.1:8741/#secret"))
        #expect(server.page.absoluteString == "http://127.0.0.1:8741/#secret")
        #expect(server.page(item: "9b498eaf0205").absoluteString == "http://127.0.0.1:8741/?item=9b498eaf0205#secret")
        #expect(server.summaryRequest.value(forHTTPHeaderField: "X-Inbox-Token") == "secret")
        #expect(server.summaryRequest.url?.path == "/api/summary")
        #expect(InboxServer(url: "http://example.com:8741/#secret") == nil)
    }

    @Test func findsTheRepositoryOfARunningInboxServer() {
        let cwd = "/work/app"
        #expect(ProcessScanner.inboxRepository(["python3", "/work/app/Tools/pitcrew/inbox/server.py", "serve"], workingDirectory: cwd) == cwd)
        #expect(ProcessScanner.inboxRepository(["python3", "inbox/server.py", "--repo", "../other", "serve"], workingDirectory: cwd) == "/work/other")
        #expect(ProcessScanner.inboxRepository(["python3", "/tools/inbox/server.py", "--repo=/work/other", "serve"], workingDirectory: cwd) == "/work/other")
        #expect(ProcessScanner.inboxRepository(["python3", "/work/app/inbox/server.py", "url"], workingDirectory: cwd) == nil)
        #expect(ProcessScanner.inboxRepository(["python3", "/work/app/local-review/server.py", "--serve"], workingDirectory: cwd) == nil)
    }

    @Test func listsOnlyStoresWhoseServerRecordNamesTheInbox() throws {
        let common = NSTemporaryDirectory() + "pmb-inbox-\(getpid())-\(UUID().uuidString)"
        defer { try? FileManager.default.removeItem(atPath: common) }
        for (name, record) in [("app-inbox", #"{"tool": "inbox", "url": "http://127.0.0.1:1/#t", "pid": 999999}"#),
                               ("review", #"{"url": "http://127.0.0.1:2/#t"}"#)] {
            try FileManager.default.createDirectory(atPath: common + "/" + name, withIntermediateDirectories: true)
            try Data(record.utf8).write(to: URL(fileURLWithPath: common + "/\(name)/server.json"))
        }
        let stores = InboxStore.stores(inCommonDirectory: common)
        #expect(stores.map(\.path) == [common + "/app-inbox"])
        #expect(stores.first?.server() == nil)
    }

    @Test func listsAStoppedInboxOnlyNextToAReviewStore() throws {
        let root = NSTemporaryDirectory() + "pmb-inbox-listed-\(getpid())-\(UUID().uuidString)"
        defer { try? FileManager.default.removeItem(atPath: root) }
        func write(_ record: String, to file: String) throws {
            let url = URL(fileURLWithPath: root + "/" + file)
            try FileManager.default.createDirectory(at: url.deletingLastPathComponent(), withIntermediateDirectories: true)
            try Data(record.utf8).write(to: url)
        }
        func inbox(_ path: String, pid: pid_t) throws -> InboxStore {
            try write(#"{"tool": "inbox", "url": "http://127.0.0.1:9/#tok", "pid": \#(pid)}"#, to: path + "/server.json")
            return InboxStore(path: root + "/" + path)
        }
        try FileManager.default.createDirectory(atPath: root + "/demo/.git", withIntermediateDirectories: true)
        let server = Process(), input = Pipe()
        server.executableURL = URL(fileURLWithPath: "/bin/sh")
        server.arguments = ["-c", "read _", "inbox/server.py", "serve"]
        server.currentDirectoryURL = URL(fileURLWithPath: root + "/demo")
        server.standardInput = input
        try server.run()
        defer { server.terminate() }

        try write("{}", to: "app/.git/review/shared-server.json")
        let reviewed = try inbox("app/.git/inbox", pid: 999_999)
        let running = try inbox("demo/.git/inbox", pid: server.processIdentifier)
        let leftover = try inbox("demo/.git/inbox-old", pid: 999_999)
        let reusedID = try inbox("other/.git/inbox", pid: getpid())
        let otherServersID = try inbox("other/.git/inbox-old", pid: server.processIdentifier)
        let removed = InboxStore(path: root + "/app/.git/removed")

        let listed = InboxStore.listed([leftover, running, removed, reusedID, otherServersID, reviewed, running])
        #expect(listed == [reviewed, running])
    }

    @MainActor
    @Test func startsStoppedInboxesWithTheLauncherTheirServerRecorded() async throws {
        let root = NSTemporaryDirectory() + "pmb-inbox-start-\(getpid())-\(UUID().uuidString)"
        defer { try? FileManager.default.removeItem(atPath: root) }
        func store(_ name: String, launcher: String?) throws -> InboxStore {
            try FileManager.default.createDirectory(atPath: root + "/" + name, withIntermediateDirectories: true)
            var record: [String: Any] = ["tool": "inbox", "url": "http://127.0.0.1:9/#tok", "pid": 999_999]
            if let launcher { record["restart"] = ["cwd": root, "launcher": launcher] }
            try JSONSerialization.data(withJSONObject: record).write(to: URL(fileURLWithPath: root + "/\(name)/server.json"))
            return InboxStore(path: root + "/" + name)
        }
        let started = try store("a", launcher: "sleep 0.3; echo x >> started")
        let broken = try store("b", launcher: "echo no config >&2; exit 3")
        let unknown = try store("c", launcher: nil)
        let monitor = Monitor(client: BrokerClient(socketPath: root + "/none.sock"), stores: [], inboxStores: [started, broken, unknown])
        #expect(monitor.canResume)

        async let first = monitor.startInboxes(shell: "/bin/sh")
        async let second = monitor.startInboxes(shell: "/bin/sh")
        let (outcomes, shared) = await (first, second)

        #expect(shared.map(\.store) == outcomes.map(\.store))
        #expect(try String(contentsOfFile: root + "/started", encoding: .utf8) == "x\n")
        #expect(outcomes.map(\.store) == [started, broken])
        #expect(monitor.inboxStartFailures.keys.map(\.self) == [broken])
        #expect(monitor.inboxStartFailures[broken]?.contains("no config") == true)
        #expect([started, broken, unknown].map { monitor.inboxes[$0]?.canStart } == [true, true, false])
    }

    @MainActor
    @Test func leavesARunningInboxAlone() async throws {
        let root = NSTemporaryDirectory() + "pmb-inbox-running-\(getpid())-\(UUID().uuidString)"
        defer { try? FileManager.default.removeItem(atPath: root) }
        try FileManager.default.createDirectory(atPath: root + "/.git/inbox", withIntermediateDirectories: true)
        let server = Process()
        server.executableURL = URL(fileURLWithPath: "/bin/sh")
        server.arguments = ["-c", "read _", "inbox/server.py", "serve"]
        server.currentDirectoryURL = URL(fileURLWithPath: root)
        server.standardInput = Pipe()
        try server.run()
        defer { server.terminate() }
        let record: [String: Any] = ["tool": "inbox", "url": "http://127.0.0.1:9/#tok", "pid": Int(server.processIdentifier),
                                     "restart": ["cwd": root, "launcher": "touch started"]]
        try JSONSerialization.data(withJSONObject: record).write(to: URL(fileURLWithPath: root + "/.git/inbox/server.json"))
        let monitor = Monitor(client: BrokerClient(socketPath: root + "/none.sock"), stores: [],
                              inboxStores: [InboxStore(path: root + "/.git/inbox")])
        #expect(await monitor.startInboxes(shell: "/bin/sh").isEmpty)
        #expect(!FileManager.default.fileExists(atPath: root + "/started"))
    }

    @MainActor
    @Test func opensTheSelectedInboxWhileItsSummaryFails() async throws {
        let root = NSTemporaryDirectory() + "pmb-inbox-open-\(getpid())-\(UUID().uuidString)"
        defer { try? FileManager.default.removeItem(atPath: root) }
        func store(_ name: String, port: Int) throws -> InboxStore {
            try FileManager.default.createDirectory(atPath: root + "/" + name, withIntermediateDirectories: true)
            let record = #"{"tool": "inbox", "url": "http://127.0.0.1:\#(port)/#tok", "pid": \#(getpid())}"#
            try Data(record.utf8).write(to: URL(fileURLWithPath: root + "/\(name)/server.json"))
            return InboxStore(path: root + "/" + name)
        }
        let first = try store("a-inbox", port: 9), second = try store("b-inbox", port: 10)
        let monitor = Monitor(client: BrokerClient(socketPath: root + "/none.sock"), stores: [], inboxStores: [first, second])
        await monitor.refresh()
        guard case .failed = monitor.inboxes[first]?.reading else {
            Issue.record("expected a failed summary, got \(String(describing: monitor.inboxes[first]?.reading))")
            return
        }
        #expect(monitor.inboxPage?.absoluteString == "http://127.0.0.1:9/#tok")
        monitor.selection = .inbox(second)
        #expect(monitor.inboxPage?.absoluteString == "http://127.0.0.1:10/#tok")
    }
}
