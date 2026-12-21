import Foundation
import PitcrewMenuBarCore
import Testing

struct RestartTests {
    static let report = """
    {
      "restart": {
        "id": "ab12", "status": "prepared", "preparedAt": "2026-12-21T10:00:00.123456+00:00",
        "sessions": [
          {"review": "5e55", "branch": "agent/feature", "title": "Add filters", "repo": "/work/app-feature", "state": "working",
           "agent": {"provider": "claude", "sessionId": "c1"},
           "pause": {"status": "waiting", "summary": "Claude reads the notice after its next tool call."}, "resume": null},
          {"review": "6f66", "branch": "agent/fix", "title": "", "repo": "/work/app-fix", "state": "answering",
           "agent": {"provider": "codex", "sessionId": "t1"}, "pause": {"status": "sending"}, "resume": null}
        ]
      },
      "merging": ["fix(login): retry"]
    }
    """

    func temporaryDirectory() throws -> URL {
        let directory = FileManager.default.temporaryDirectory.appendingPathComponent("pmb-restart-\(UUID().uuidString)")
        try FileManager.default.createDirectory(at: directory, withIntermediateDirectories: true)
        return directory
    }

    @Test func decodesTheReportAfterWhateverTheShellPrintsFirst() throws {
        let report = try #require(RestartReport.parse("Welcome back\n{not json\n" + Self.report + "\n"))
        #expect(report.restart?.sessions.map(\.displayTitle) == ["Add filters", "agent/fix"])
        #expect(report.restart?.sessions.map { $0.pause?.status } == ["waiting", "sending"])
        #expect(report.merging == ["fix(login): retry"])
        #expect(RestartReport.parse("no report") == nil)
        let resumed = try #require(RestartReport.parse(#"{"restart": null, "resumed": 0, "server": "http://127.0.0.1:8732/"}"#))
        #expect(resumed.restart == nil)
        #expect(resumed.server == "http://127.0.0.1:8732/")
    }

    @Test func readsTheLauncherTheServerRecordedEvenWhenItStopped() throws {
        let directory = try temporaryDirectory()
        defer { try? FileManager.default.removeItem(at: directory) }
        let store = ReviewStore(path: directory.path)
        let metadata = directory.appendingPathComponent("shared-server.json")
        try Data(#"{"url": "http://127.0.0.1:1/#token", "pid": 999999}"#.utf8).write(to: metadata)
        #expect(store.restartLauncher() == nil)
        try Data(#"{"url": "http://127.0.0.1:1/#token", "pid": 999999, "restart": {"cwd": "/work/app", "launcher": "mise run review --"}}"#.utf8)
            .write(to: metadata)
        #expect(store.server() == nil)
        #expect(store.restartLauncher() == RestartLauncher(cwd: "/work/app", launcher: "mise run review --"))
        #expect(store.restartLauncher()?.arguments(.resume, shell: "/bin/zsh")
            == ["/bin/zsh", "-lic", "mise run review -- --resume-after-restart"])
    }

    @Test func stopsWaitingWhenTheLauncherHangsOrLeavesAChildHoldingItsOutput() async throws {
        let directory = try temporaryDirectory()
        defer { try? FileManager.default.removeItem(at: directory) }
        let script = directory.appendingPathComponent("review")
        try """
        #!/bin/sh
        case "$1" in
          --resume-after-restart) (sleep 30) & printf '{"restart": null, "resumed": 0}\\n' ;;
          *) sleep 30 ;;
        esac
        """.write(to: script, atomically: true, encoding: .utf8)
        try FileManager.default.setAttributes([.posixPermissions: 0o755], ofItemAtPath: script.path)
        let launcher = RestartLauncher(cwd: directory.path, launcher: script.path)
        let started = Date()
        #expect(try await RestartRunner.run(.resume, with: launcher, shell: "/bin/sh").get().resumed == 0)
        let hung = await RestartRunner.run(.prepare, with: launcher, shell: "/bin/sh", timeout: 1)
        #expect(Date().timeIntervalSince(started) < 10)
        guard case let .failure(failure) = hung else {
            Issue.record("A hung launcher reported success")
            return
        }
        #expect(failure.message.contains("timed out"))
    }

    @Test func runsTheLauncherInItsCheckoutAndReportsFailures() async throws {
        let directory = try temporaryDirectory()
        defer { try? FileManager.default.removeItem(at: directory) }
        let script = directory.appendingPathComponent("review")
        try """
        #!/bin/sh
        [ "$(pwd -P)" = "$(cd "$(dirname "$0")" && pwd -P)" ] || { echo "wrong directory $(pwd)" >&2; exit 4; }
        case "$1" in
          --resume-after-restart) echo 'shell noise'; printf '{\\n  "restart": null,\\n  "resumed": 0\\n}\\n' ;;
          *) echo "unknown $1" >&2; exit 3 ;;
        esac
        """.write(to: script, atomically: true, encoding: .utf8)
        try FileManager.default.setAttributes([.posixPermissions: 0o755], ofItemAtPath: script.path)
        let launcher = RestartLauncher(cwd: directory.path, launcher: script.path)

        let resumed = await RestartRunner.run(.resume, with: launcher, shell: "/bin/sh")
        #expect(try resumed.get().resumed == 0)
        let prepared = await RestartRunner.run(.prepare, with: launcher, shell: "/bin/sh")
        guard case let .failure(failure) = prepared else {
            Issue.record("A failing launcher reported success")
            return
        }
        #expect(failure.message.contains("exited with 3"))
        #expect(failure.message.contains("unknown --prepare-restart"))
    }
}
