import Foundation

/// local-review's two restart commands, run through a repository's review launcher.
public enum RestartAction: String, Sendable, Equatable {
    /// Asks every agent working on a live review to pause, and remembers them.
    case prepare = "--prepare-restart"
    /// Starts the shared review server and asks the paused agents to continue.
    case resume = "--resume-after-restart"
}

/// Where and how to run a repository's review or inbox launcher. The server records it in `shared-server.json` or
/// `server.json`, which stays readable while no server runs, as after a restart.
public struct RestartLauncher: Sendable, Hashable, Decodable {
    public var cwd: String
    public var launcher: String

    public init(cwd: String, launcher: String) {
        self.cwd = cwd
        self.launcher = launcher
    }

    /// The `restart` entry of a server's record.
    init?(record: [String: Any]?) {
        guard let restart = record?["restart"] as? [String: Any],
              let cwd = restart["cwd"] as? String, let launcher = restart["launcher"] as? String,
              !launcher.isEmpty else { return nil }
        self.init(cwd: cwd, launcher: launcher)
    }

    /// The launcher is shell text such as `mise run review --`, so it runs in the person's login, interactive shell,
    /// which has the `PATH` their terminal has. An inbox's launcher starts its server without an action.
    public func arguments(_ action: RestartAction? = nil, shell: String) -> [String] {
        [shell, "-lic", command(action)]
    }

    func command(_ action: RestartAction?) -> String {
        action.map { "\(launcher) \($0.rawValue)" } ?? launcher
    }
}

/// What `--prepare-restart` and `--resume-after-restart` print.
public struct RestartReport: Decodable, Sendable, Equatable {
    public struct Delivery: Decodable, Sendable, Equatable {
        public var status: String
        public var summary: String?
    }

    public struct Session: Decodable, Sendable, Equatable, Identifiable {
        public var review: String
        public var branch: String
        public var title: String?
        public var state: String?
        public var pause: Delivery?
        public var resume: Delivery?

        public var id: String { review }
        public var displayTitle: String {
            if let title, !title.isEmpty { return title }
            return branch
        }
    }

    public struct Plan: Decodable, Sendable, Equatable {
        public var status: String?
        public var sessions: [Session]
    }

    public var restart: Plan?
    /// Approvals merging while preparing; a restart interrupts them.
    public var merging: [String]?
    /// Agents asked to continue.
    public var resumed: Int?
    /// The shared server's address without its token, after resuming.
    public var server: String?

    /// The pretty-printed JSON object in the command's output, which an interactive shell's own output can precede.
    public static func parse(_ output: String) -> RestartReport? {
        var lines = output.components(separatedBy: "\n")[...]
        while let first = lines.first {
            if first.hasPrefix("{"), let report = try? JSONDecoder().decode(RestartReport.self, from: Data(lines.joined(separator: "\n").utf8)) {
                return report
            }
            lines = lines.dropFirst()
        }
        return nil
    }
}

extension ReviewStore {
    /// The launcher the store's shared server recorded last, whether or not it still runs.
    public func restartLauncher() -> RestartLauncher? {
        guard let data = FileManager.default.contents(atPath: path + "/shared-server.json"),
              let object = try? JSONSerialization.jsonObject(with: data) as? [String: Any] else { return nil }
        return RestartLauncher(record: object)
    }
}

public enum RestartRunner {
    public struct Failure: Error, Sendable, Equatable {
        public var message: String
    }

    /// Runs the action and decodes its report; gives up after `timeout`, which only a hung shell reaches.
    public static func run(_ action: RestartAction, with launcher: RestartLauncher,
                           shell: String = defaultShell, timeout: TimeInterval = 120) async -> Result<RestartReport, Failure> {
        await output(of: launcher, action, shell: shell, timeout: timeout).flatMap { text in
            RestartReport.parse(text).map(Result.success)
                ?? .failure(failure(launcher.command(action), "it printed no report", text))
        }
    }

    /// Starts an inbox server in the background; its launcher succeeds when one runs already.
    public static func startInbox(with launcher: RestartLauncher, shell: String = defaultShell,
                                  timeout: TimeInterval = 120) async -> Result<Void, Failure> {
        await output(of: launcher, nil, shell: shell, timeout: timeout).map { _ in }
    }

    public static var defaultShell: String { ProcessInfo.processInfo.environment["SHELL"] ?? "/bin/zsh" }

    private static func output(of launcher: RestartLauncher, _ action: RestartAction?, shell: String,
                               timeout: TimeInterval) async -> Result<String, Failure> {
        await Task.detached(priority: .userInitiated) {
            runBlocking(action, with: launcher, shell: shell, timeout: timeout)
        }.value
    }

    private static func failure(_ command: String, _ reason: String, _ detail: String) -> Failure {
        Failure(message: "\(command) failed: \(reason). \(String(detail.suffix(600)))")
    }

    private static func runBlocking(_ action: RestartAction?, with launcher: RestartLauncher, shell: String,
                                    timeout: TimeInterval) -> Result<String, Failure> {
        let arguments = launcher.arguments(action, shell: shell)
        let process = Process()
        process.executableURL = URL(fileURLWithPath: arguments[0])
        process.arguments = Array(arguments.dropFirst())
        process.currentDirectoryURL = URL(fileURLWithPath: launcher.cwd, isDirectory: true)
        process.standardInput = FileHandle.nullDevice
        let output = Collected()
        let errors = Collected()
        let outputPipe = Pipe()
        let errorPipe = Pipe()
        process.standardOutput = outputPipe
        process.standardError = errorPipe
        outputPipe.fileHandleForReading.readabilityHandler = { output.append($0.availableData) }
        errorPipe.fileHandleForReading.readabilityHandler = { errors.append($0.availableData) }
        let exited = DispatchSemaphore(value: 0)
        process.terminationHandler = { _ in exited.signal() }
        do {
            try process.run()
        } catch {
            return .failure(Failure(message: "Could not run \(launcher.launcher): \(error.localizedDescription)"))
        }
        let timedOut = exited.wait(timeout: .now() + timeout) == .timedOut
        if timedOut {
            process.terminate()
            _ = exited.wait(timeout: .now() + 2)
        }
        // A child the launcher left running can hold the pipes open; what it writes after the launcher exits is not
        // part of the report.
        Thread.sleep(forTimeInterval: 0.2)
        outputPipe.fileHandleForReading.readabilityHandler = nil
        errorPipe.fileHandleForReading.readabilityHandler = nil
        let text = output.text
        if !timedOut, process.terminationStatus == 0 { return .success(text) }
        let detail = [errors.text, text].map { $0.trimmingCharacters(in: .whitespacesAndNewlines) }.first { !$0.isEmpty } ?? ""
        let reason = timedOut ? "it timed out" : "it exited with \(process.terminationStatus)"
        return .failure(failure(launcher.command(action), reason, detail))
    }

    private final class Collected: @unchecked Sendable {
        private let lock = NSLock()
        private var data = Data()

        func append(_ chunk: Data) {
            lock.withLock { data.append(chunk) }
        }

        var text: String { lock.withLock { String(decoding: data, as: UTF8.self) } }
    }
}
