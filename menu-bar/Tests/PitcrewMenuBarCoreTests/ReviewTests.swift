import Foundation
import PitcrewMenuBarCore
import Testing

struct MergeQueueTests {
    static let json = """
    {"pending": [
       {"id": "aa11", "branch": "agent/feature", "target": "main", "repo": "/work/app-feature",
        "requestedAt": "2026-12-03T07:21:37.850103+00:00", "finishedAt": null, "title": "feat(feed): add filters",
        "sessionId": "5e55", "snapshotRef": "refs/review/queue/aa11", "changedPaths": ["Feed.swift"],
        "status": "working", "phase": "merging", "provider": "claude", "summary": "", "position": 1},
       {"id": "bb22", "branch": "agent/fix", "target": "main", "repo": "/work/app-fix",
        "requestedAt": "2026-12-03T07:30:00+00:00", "finishedAt": null, "title": null, "sessionId": null,
        "status": "pending", "phase": "ready", "provider": "codex", "summary": "", "position": 2},
       {"id": "dd44", "branch": "agent/later", "target": "main", "repo": "/work/app-later",
        "requestedAt": "2026-12-03T07:20:00+00:00", "finishedAt": null, "title": null, "sessionId": null,
        "status": "pending", "phase": "waiting", "provider": "claude", "summary": "", "position": 3}],
     "attention": [
       {"id": "cc33", "branch": "agent/stuck", "status": "blocked", "phase": "blocked", "title": "fix(login): retry",
        "summary": "Merge worker stopped."}],
     "recent": [],
     "current": "aa11", "next": "aa11",
     "push": {"id": "p1", "status": "scheduled", "after": null, "afterTitle": null, "target": "main",
              "remote": "origin", "branch": "main"},
     "pushDestinations": {"main": "origin/main"},
     "tool": {"title": "App", "launcher": "review"}}
    """

    @Test func decodesTheQueueAndLabelsEachPhaseLikeTheQueuePage() throws {
        let queue = try MergeQueue.decode(Data(Self.json.utf8))
        #expect(queue.pending.map(\.phaseLabel) == ["Validating & merging", "Ready · #2", "Waiting to be prepared"])
        #expect(queue.pending.map(\.isActive) == [true, true, false])
        #expect(queue.pending.map(\.displayTitle) == ["feat(feed): add filters", "agent/fix", "agent/later"])
        #expect(queue.attention.first?.phaseLabel == "Needs attention")
        #expect(queue.push?.summary == "Pushes main to origin/main once the queue is empty")
        #expect(queue.tool?.title == "App")
        #expect(queue.anyReview == "5e55")
    }

    @Test func readsTheCheckOfTheTargetAndWhatAPushWaitsFor() throws {
        func queue(_ check: String, push: String = "null") throws -> MergeQueue {
            try MergeQueue.decode(Data(#"{"pending": [], "attention": [], "recent": [], "push": \#(push), "targetCheck": \#(check)}"#.utf8))
        }
        let failed = try queue(#"{"target": "main", "commit": "abc", "status": "failed", "summary": "E2E failed on abc\nLog: x"}"#,
                               push: #"{"status": "scheduled", "target": "main", "remote": "origin", "branch": "main", "waitingFor": "E2E is running"}"#)
        #expect(failed.targetCheck?.failed == true)
        #expect(failed.targetCheck?.headline == "E2E failed on abc")
        #expect(failed.push?.summary == "Pushes main to origin/main as soon as its check passes")
        let running = try queue(#"{"target": "main", "commit": "abc", "status": "running", "summary": ""}"#)
        #expect(running.targetCheck?.failed == false)
        #expect(running.targetCheck?.headline == "main's check running")
        #expect(try queue("null").targetCheck == nil)
        #expect(try MergeQueue.decode(Data(Self.json.utf8)).targetCheck == nil, "A server from before the check still reads")
    }

    @Test func readsPythonTimestampsWithMicroseconds() throws {
        let date = try #require(Timestamp.parse("2026-12-03T07:21:37.850103+00:00"))
        #expect(abs(date.timeIntervalSince1970 - 1_796_282_497.850) < 0.001)
        #expect(Timestamp.parse("2026-12-03T07:30:00+00:00") != nil)
        #expect(Timestamp.parse("yesterday") == nil)
    }
}

struct ReviewServerTests {
    @Test func takesTheOriginAndTokenFromTheLauncherURL() throws {
        let server = try #require(ReviewServer(url: "http://127.0.0.1:8733/#secret-token"))
        #expect(server.queuePage(review: nil).absoluteString == "http://127.0.0.1:8733/queue.html#secret-token")
        #expect(server.queuePage(review: "5e55").absoluteString == "http://127.0.0.1:8733/queue.html?review=5e55#secret-token")
        #expect(server.queueRequest.url?.absoluteString == "http://127.0.0.1:8733/api/queue")
        #expect(server.queueRequest.value(forHTTPHeaderField: "X-Review-Token") == "secret-token")
        let queue = try MergeQueue.decode(Data(MergeQueueTests.json.utf8))
        #expect(server.reviewPage(for: queue.pending[0]).absoluteString == "http://127.0.0.1:8733/?merge=aa11&review=5e55#secret-token")
        #expect(server.reviewPage(for: queue.pending[1]).absoluteString == "http://127.0.0.1:8733/?merge=bb22#secret-token")
    }

    @Test func refusesURLsThatAreNotALoopbackServerWithAToken() {
        #expect(ReviewServer(url: "http://127.0.0.1:8733/") == nil)
        #expect(ReviewServer(url: "http://example.com:8733/#token") == nil)
    }
}

struct ReviewStoreTests {
    let root: URL

    init() throws {
        root = FileManager.default.temporaryDirectory.appendingPathComponent("pitcrew-menu-bar-\(UUID().uuidString)")
        try FileManager.default.createDirectory(at: root, withIntermediateDirectories: true)
    }

    private func write(_ text: String, to path: String) throws {
        let url = root.appendingPathComponent(path)
        try FileManager.default.createDirectory(at: url.deletingLastPathComponent(), withIntermediateDirectories: true)
        try text.write(to: url, atomically: true, encoding: .utf8)
    }

    @Test func findsStoresUnderTheCommonDirectoryFromTheMainCheckoutAndAWorktree() throws {
        defer { try? FileManager.default.removeItem(at: root) }
        try write("{\"url\": \"http://127.0.0.1:8733/#t\"}", to: "app/.git/review/shared-server.json")
        try write("", to: "app/.git/objects/.keep")
        try write("../..\n", to: "app/.git/worktrees/feature/commondir")
        try write("gitdir: \(root.path)/app/.git/worktrees/feature\n", to: "app-feature/.git")

        let store = root.appendingPathComponent("app/.git/review").standardizedFileURL.path
        #expect(ReviewStore.stores(forRepository: root.appendingPathComponent("app").path).map(\.path) == [store])
        #expect(ReviewStore.stores(forRepository: root.appendingPathComponent("app-feature").path).map(\.path) == [store])
        #expect(ReviewStore(path: store).repositoryName == "app")
        #expect(ReviewStore(path: store).server() == ReviewServer(url: "http://127.0.0.1:8733/#t"))
    }

    @Test func treatsAServerWhoseProcessExitedAsStopped() async throws {
        defer { try? FileManager.default.removeItem(at: root) }
        try write("{\"url\": \"http://127.0.0.1:8733/#t\", \"pid\": 999999}", to: "app/.git/review/shared-server.json")
        let store = ReviewStore(path: root.appendingPathComponent("app/.git/review").path)
        #expect(store.server() == nil)
        #expect(await readQueue(of: store) == .serverStopped)
    }

    @Test func reportsARunningServerThatDoesNotAnswerAsFailedRatherThanStopped() async throws {
        defer { try? FileManager.default.removeItem(at: root) }
        try write("{\"url\": \"http://127.0.0.1:9/#t\", \"pid\": \(getpid())}", to: "app/.git/review/shared-server.json")
        let reading = await readQueue(of: ReviewStore(path: root.appendingPathComponent("app/.git/review").path))
        guard case .failed = reading else {
            Issue.record("expected a failed reading, got \(reading)")
            return
        }
    }
}

struct ProcessScannerTests {
    @Test func readsArgumentsFromAProcargsBuffer() {
        var buffer = withUnsafeBytes(of: Int32(3)) { Array($0) }
        buffer += Array("/usr/bin/python3".utf8) + [0, 0, 0]
        buffer += Array("python3".utf8) + [0] + Array("server.py".utf8) + [0] + Array("--serve".utf8) + [0]
        buffer += Array("PATH=/usr/bin".utf8) + [0]
        #expect(ProcessScanner.parseProcessArguments(buffer) == ["python3", "server.py", "--serve"])
    }

    @Test func recognizesOnlySharedReviewServers() {
        #expect(ProcessScanner.reviewRepository(["python3", "/t/local-review/server.py", "--serve", "--repo", "/work/app", "--base", "main"]) == "/work/app")
        #expect(ProcessScanner.reviewRepository(["python3", "/t/local-review/server.py", "--repo", "/work/app", "--queue"]) == nil)
        #expect(ProcessScanner.reviewRepository(["python3", "other.py", "--serve", "--repo", "/work/app"]) == nil)
    }
}

struct FormatTests {
    @Test func formatsDurationsCoresAndMemory() {
        #expect(Format.duration(42) == "42s")
        #expect(Format.duration(600) == "10m")
        #expect(Format.duration(3 * 3600 + 12 * 60) == "3h 12m")
        #expect(Format.duration(2 * 86400 + 4 * 3600) == "2d 4h")
        #expect(Format.cores(9) == "9")
        #expect(Format.cores(2.46) == "2.5")
        #expect(Format.coreCount(1.04) == "1 core")
        #expect(Format.coreCount(0) == "0 cores")
        #expect(Format.gibibytes(1_610_612_736) == "1.5 GiB")
        #expect(Format.gibibytes(48 * 1_073_741_824) == "48 GiB")
        #expect(Format.ago(Date(timeIntervalSince1970: 100), now: Date(timeIntervalSince1970: 105)) == "just now")
        #expect(Format.ago(Date(timeIntervalSince1970: 0), now: Date(timeIntervalSince1970: 720)) == "12m ago")
    }
}
