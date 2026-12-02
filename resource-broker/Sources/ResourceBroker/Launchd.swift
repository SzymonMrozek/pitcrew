import CDarwinShim
import Darwin

/// Installs the broker as a socket-activated per-user LaunchAgent.
public enum LaunchAgent {
    public static let label = "io.github.szymonmrozek.pitcrew.resource-broker"

    static var plistPath: String { Paths.home + "/Library/LaunchAgents/\(label).plist" }
    static var binaryPath: String { Paths.installDirectory + "/resource-broker" }
    static var domain: String { "gui/\(getuid())" }

    public static func plist(binary: String, socket: String, log: String, idleExit: Int) -> String {
        """
        <?xml version="1.0" encoding="UTF-8"?>
        <!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
        <plist version="1.0">
        <dict>
        \t<key>Label</key>
        \t<string>\(escape(label))</string>
        \t<key>ProgramArguments</key>
        \t<array>
        \t\t<string>\(escape(binary))</string>
        \t\t<string>serve</string>
        \t\t<string>--launchd</string>
        \t\t<string>--idle-exit</string>
        \t\t<string>\(idleExit)</string>
        \t</array>
        \t<key>Sockets</key>
        \t<dict>
        \t\t<key>Listeners</key>
        \t\t<dict>
        \t\t\t<key>SockPathName</key>
        \t\t\t<string>\(escape(socket))</string>
        \t\t\t<key>SockPathMode</key>
        \t\t\t<integer>384</integer>
        \t\t</dict>
        \t</dict>
        \t<key>ProcessType</key>
        \t<string>Interactive</string>
        \t<key>StandardErrorPath</key>
        \t<string>\(escape(log))</string>
        </dict>
        </plist>

        """
    }

    static func escape(_ text: String) -> String {
        var result = ""
        for character in text {
            switch character {
            case "&": result += "&amp;"
            case "<": result += "&lt;"
            case ">": result += "&gt;"
            default: result.append(character)
            }
        }
        return result
    }

    /// Copies this executable into place and (re)loads the agent when anything changed; never replaces a newer release.
    public static func install(output: (String) -> Void) throws -> Int32 {
        let directory = Paths.installDirectory
        try makeDirectories(directory)
        try makeDirectories(Paths.home + "/Library/LaunchAgents")
        let lock = FileLocks.open(directory + "/install.lock", inheritable: false)
        guard lock >= 0, FileLocks.lock(lock) else { throw BrokerError("cannot lock \(directory)/install.lock") }
        defer { close(lock) }

        let source = try executablePath()
        if source != binaryPath, let installed = installedRelease(), installed > currentRelease {
            output("resource-broker release \(installed) is installed, newer than \(currentRelease); leaving it.")
            return 0
        }
        let socket = Paths.socket
        guard UnixAddress(path: socket) != nil else { throw BrokerError("socket path is too long: \(socket)") }
        var changed = false
        if source != binaryPath, FileLocks.readBytes(source) != FileLocks.readBytes(binaryPath) || !isExecutable(binaryPath) {
            try copy(source, to: binaryPath)
            changed = true
        }
        let contents = plist(binary: binaryPath, socket: socket, log: directory + "/broker.log", idleExit: 600)
        if FileLocks.read(plistPath) != contents {
            FileLocks.write(plistPath, contents)
            changed = true
        }
        let loaded = launchctl(["print", "\(domain)/\(label)"], quiet: true) == 0
        if changed || !loaded {
            if loaded { _ = launchctl(["bootout", "\(domain)/\(label)"], quiet: true) }
            unlink(socket)
            guard launchctl(["bootstrap", domain, plistPath], quiet: false) == 0 else {
                throw BrokerError("launchctl bootstrap \(domain) \(plistPath) failed")
            }
            output("Installed resource-broker release \(currentRelease) as \(label), listening on \(socket).")
        } else {
            output("resource-broker release \(currentRelease) is up to date.")
        }
        return 0
    }

    public static func uninstall(output: (String) -> Void) -> Int32 {
        _ = launchctl(["bootout", "\(domain)/\(label)"], quiet: true)
        unlink(plistPath)
        unlink(binaryPath)
        unlink(Paths.socket)
        output("Removed \(label).")
        return 0
    }

    static func installedRelease() -> Int? {
        guard isExecutable(binaryPath) else { return nil }
        var pipe: [Int32] = [0, 0]
        guard Darwin.pipe(&pipe) == 0 else { return nil }
        var actions: posix_spawn_file_actions_t?
        posix_spawn_file_actions_init(&actions)
        defer { posix_spawn_file_actions_destroy(&actions) }
        posix_spawn_file_actions_adddup2(&actions, pipe[1], STDOUT_FILENO)
        posix_spawn_file_actions_addclose(&actions, pipe[0])
        let arguments = [strdup(binaryPath), strdup("version"), nil]
        defer { arguments.forEach { free($0) } }
        var pid: pid_t = 0
        let spawned = posix_spawn(&pid, binaryPath, &actions, nil, arguments, environ)
        close(pipe[1])
        defer { close(pipe[0]) }
        guard spawned == 0 else { return nil }
        var bytes = [UInt8](repeating: 0, count: 64)
        let count = bytes.withUnsafeMutableBytes { read(pipe[0], $0.baseAddress, $0.count) }
        _ = Processes.wait(pid)
        guard count > 0 else { return nil }
        return Int(String(decoding: bytes[..<count], as: UTF8.self).trimmingWhitespace())
    }

    static func launchctl(_ arguments: [String], quiet: Bool) -> Int32 {
        var actions: posix_spawn_file_actions_t?
        posix_spawn_file_actions_init(&actions)
        defer { posix_spawn_file_actions_destroy(&actions) }
        if quiet {
            posix_spawn_file_actions_addopen(&actions, STDOUT_FILENO, "/dev/null", O_WRONLY, 0)
            posix_spawn_file_actions_addopen(&actions, STDERR_FILENO, "/dev/null", O_WRONLY, 0)
        }
        let cArguments = (["/bin/launchctl"] + arguments).map { strdup($0) } + [nil]
        defer { cArguments.forEach { free($0) } }
        var pid: pid_t = 0
        guard posix_spawn(&pid, "/bin/launchctl", &actions, nil, cArguments, environ) == 0 else { return 1 }
        return Processes.wait(pid)
    }

    static func executablePath() throws -> String {
        var size: UInt32 = UInt32(PATH_MAX)
        var buffer = [CChar](repeating: 0, count: Int(size))
        guard shim_executable_path(&buffer, &size) == 0 else { throw BrokerError("cannot find this executable") }
        let path = String(cString: buffer)
        return Processes.realPath(path) ?? path
    }

    static func makeDirectories(_ path: String) throws {
        var current = ""
        for component in path.split(separator: "/") {
            current += "/" + component
            if mkdir(current, 0o700) != 0, errno != EEXIST {
                throw BrokerError("mkdir \(current): \(String(cString: strerror(errno)))")
            }
        }
    }

    static func isExecutable(_ path: String) -> Bool { access(path, X_OK) == 0 }

    static func copy(_ source: String, to destination: String) throws {
        let temporary = destination + ".\(getpid()).tmp"
        guard copyfile(source, temporary, nil, copyfile_flags_t(COPYFILE_ALL)) == 0 else {
            throw BrokerError("copy \(source): \(String(cString: strerror(errno)))")
        }
        chmod(temporary, 0o755)
        guard rename(temporary, destination) == 0 else {
            throw BrokerError("rename \(temporary): \(String(cString: strerror(errno)))")
        }
    }
}
