import Darwin

public enum Processes {
    /// Starts `arguments` in its own session with default SIGINT and SIGTERM handling; inherits file descriptors without FD_CLOEXEC.
    public static func spawn(_ arguments: [String], suspended: Bool = false) throws -> pid_t {
        var attributes: posix_spawnattr_t?
        posix_spawnattr_init(&attributes)
        defer { posix_spawnattr_destroy(&attributes) }
        var defaults = sigset_t()
        sigemptyset(&defaults)
        sigaddset(&defaults, SIGINT)
        sigaddset(&defaults, SIGTERM)
        sigaddset(&defaults, SIGPIPE)
        posix_spawnattr_setsigdefault(&attributes, &defaults)
        var mask = sigset_t()
        sigemptyset(&mask)
        posix_spawnattr_setsigmask(&attributes, &mask)
        let flags = POSIX_SPAWN_SETSID | POSIX_SPAWN_SETSIGDEF | POSIX_SPAWN_SETSIGMASK | (suspended ? POSIX_SPAWN_START_SUSPENDED : 0)
        posix_spawnattr_setflags(&attributes, Int16(flags))
        let cArguments = arguments.map { strdup($0) } + [nil]
        defer { cArguments.forEach { free($0) } }
        var pid: pid_t = 0
        let result = posix_spawnp(&pid, arguments[0], nil, &attributes, cArguments, environ)
        guard result == 0 else { throw SpawnError(command: arguments[0], code: result) }
        return pid
    }

    public struct SpawnError: Error, CustomStringConvertible {
        public let command: String
        public let code: Int32
        public var description: String { "\(command): \(String(cString: strerror(code)))" }
    }

    /// Exit status the way a shell reports it: the code, or 128 plus the signal.
    public static func exitCode(_ status: Int32) -> Int32 {
        let signal = status & 0x7f
        if signal == 0 { return (status >> 8) & 0xff }
        return 128 + signal
    }

    public static func wait(_ pid: pid_t) -> Int32 {
        var status: Int32 = 0
        while waitpid(pid, &status, 0) < 0 {
            if errno != EINTR { return 1 }
        }
        return exitCode(status)
    }

    public static func info(_ pid: pid_t) -> kinfo_proc? {
        var mib: [Int32] = [CTL_KERN, KERN_PROC, KERN_PROC_PID, pid]
        var info = kinfo_proc()
        var size = MemoryLayout<kinfo_proc>.stride
        guard sysctl(&mib, 4, &info, &size, nil, 0) == 0, size > 0 else { return nil }
        return info
    }

    /// Alive and not a zombie waiting to be reaped.
    public static func isRunning(_ pid: pid_t) -> Bool {
        guard pid > 0, let info = info(pid) else { return false }
        return info.kp_proc.p_stat != SZOMB
    }

    public static func parent(of pid: pid_t) -> pid_t? {
        info(pid).map { $0.kp_eproc.e_ppid }
    }

    /// Live processes in process group `group`, zombies excluded.
    public static func groupMembers(_ group: pid_t) -> [pid_t] {
        guard group > 0 else { return [] }
        var mib: [Int32] = [CTL_KERN, KERN_PROC, KERN_PROC_PGRP, group]
        var size = 0
        guard sysctl(&mib, 4, nil, &size, nil, 0) == 0, size > 0 else { return [] }
        size += MemoryLayout<kinfo_proc>.stride * 8
        var processes = [kinfo_proc](repeating: kinfo_proc(), count: size / MemoryLayout<kinfo_proc>.stride)
        guard sysctl(&mib, 4, &processes, &size, nil, 0) == 0 else { return [] }
        return processes.prefix(size / MemoryLayout<kinfo_proc>.stride)
            .filter { $0.kp_proc.p_stat != SZOMB }
            .map { $0.kp_proc.p_pid }
    }

    /// `pid` and every process it started, parents before children.
    public static func descendants(of pid: pid_t) -> [pid_t] {
        var mib: [Int32] = [CTL_KERN, KERN_PROC, KERN_PROC_ALL, 0]
        var size = 0
        guard sysctl(&mib, 4, nil, &size, nil, 0) == 0 else { return [pid] }
        size += size / 8
        var processes = [kinfo_proc](repeating: kinfo_proc(), count: size / MemoryLayout<kinfo_proc>.stride)
        guard sysctl(&mib, 4, &processes, &size, nil, 0) == 0 else { return [pid] }
        processes.removeLast(processes.count - size / MemoryLayout<kinfo_proc>.stride)
        var children: [pid_t: [pid_t]] = [:]
        for process in processes {
            children[process.kp_eproc.e_ppid, default: []].append(process.kp_proc.p_pid)
        }
        var owned = [pid]
        var index = 0
        while index < owned.count {
            owned += children[owned[index]] ?? []
            index += 1
        }
        return owned
    }

    /// Waits up to `grace` seconds for `owned` to exit, then SIGKILLs the rest and waits up to 5 more seconds.
    public static func stopSurvivors(_ owned: [pid_t], grace: Double) {
        var owned = owned
        let deadline = Clock.monotonic() + grace
        while true {
            owned = owned.filter(isRunning)
            if owned.isEmpty || Clock.monotonic() >= deadline { break }
            usleep(100_000)
        }
        for pid in owned { kill(pid, SIGKILL) }
        let killDeadline = Clock.monotonic() + 5
        while !owned.isEmpty, Clock.monotonic() < killDeadline {
            usleep(100_000)
            owned = owned.filter(isRunning)
        }
    }

    public static var currentDirectory: String {
        var buffer = [CChar](repeating: 0, count: Int(PATH_MAX))
        return getcwd(&buffer, buffer.count) != nil ? String(cString: buffer) : "."
    }

    public static func realPath(_ path: String) -> String? {
        guard let resolved = realpath(path, nil) else { return nil }
        defer { free(resolved) }
        return String(cString: resolved)
    }

    public static func environment(_ name: String) -> String? {
        getenv(name).map { String(cString: $0) }
    }
}
