import Darwin
import Foundation
import ResourceBrokerCore
import Testing

func level(_ name: String, cores: Int32) -> rb_level {
    var level = rb_level()
    withUnsafeMutableBytes(of: &level.name) { raw in
        let bytes = Array(name.utf8.prefix(raw.count - 1))
        raw.copyBytes(from: bytes + [0])
    }
    level.cores = cores
    level.cpu_count = cores
    level.weight = rb_level_weight(name)
    level.idle = -1
    return level
}

struct HostTests {
    @Test func countsEfficiencyCoresHalfAndEveryOtherLevelFully() {
        #expect(rb_level_weight("Efficiency") == 0.5)
        #expect(rb_level_weight("Performance") == 1)
        #expect(rb_level_weight("Super") == 1)
    }

    @Test func numbersCPUsFromTheSlowestLevelUp() {
        var levels = [level("Super", cores: 6), level("Performance", cores: 12)]
        #expect(rb_assign_cpus(&levels, 2, 18))
        #expect(levels.map(\.first_cpu) == [12, 0])
        #expect(!rb_assign_cpus(&levels, 2, 17))
    }

    @Test(.enabled(if: rb_sysctl_long("hw.nperflevels", 1) >= 2, "needs a Mac with more than one core level"))
    func assignsEachLevelTheCPUsTheDeviceTreeGroupsTogether() throws {
        let process = Process()
        process.executableURL = URL(fileURLWithPath: "/usr/sbin/ioreg")
        process.arguments = ["-p", "IODeviceTree", "-c", "IOPlatformDevice", "-k", "cluster-type", "-l"]
        let pipe = Pipe()
        process.standardOutput = pipe
        try process.run()
        let output = String(decoding: pipe.fileHandleForReading.readDataToEndOfFile(), as: UTF8.self)
        process.waitUntilExit()
        var clusterTypes: [Int: String] = [:]
        var pendingType: String?
        var pendingCPU: Int?
        for line in output.split(separator: "\n") {
            if line.contains("\"cluster-type\""), let type = line.split(separator: "\"").dropLast().last {
                pendingType = String(type)
            } else if line.contains("\"logical-cpu-id\""), let id = line.split(separator: "=").last.flatMap({ Int($0.trimmingCharacters(in: .whitespaces)) }) {
                pendingCPU = id
            } else if line.contains("+-o") {
                pendingType = nil
                pendingCPU = nil
            }
            if let type = pendingType, let cpu = pendingCPU {
                clusterTypes[cpu] = type
                pendingType = nil
                pendingCPU = nil
            }
        }
        let count = Int(rb_sysctl_long("hw.nperflevels", 1))
        var levels = (0..<count).map { index in
            var entry = level(String(cString: sysctlString("hw.perflevel\(index).name")), cores: Int32(rb_sysctl_long("hw.perflevel\(index).physicalcpu", 0)))
            entry.cpu_count = Int32(rb_sysctl_long("hw.perflevel\(index).logicalcpu", Int(entry.cores)))
            return entry
        }
        try #require(clusterTypes.count == Int(rb_sysctl_long("hw.logicalcpu", 0)))
        #expect(rb_assign_cpus(&levels, levels.count, Int32(clusterTypes.count)))
        let typesPerLevel = levels.map { level in
            Set((Int(level.first_cpu)..<Int(level.first_cpu + level.cpu_count)).compactMap { clusterTypes[$0] })
        }
        #expect(typesPerLevel.allSatisfy { $0.count == 1 })
        #expect(Set(typesPerLevel.compactMap(\.first)).count == levels.count)
    }

    @Test func countsFreePagesOnceWithTheirSpeculativeShare() {
        var stats = vm_statistics64_data_t()
        stats.free_count = 100
        stats.speculative_count = 40
        stats.inactive_count = 50
        stats.purgeable_count = 30
        #expect(rb_available_memory(&stats, 16384) == 150 * 16384)
    }

    @Test func measuresTheCoresAndFootprintOfACommandsProcessGroup() throws {
        let pid = try spawn(["/bin/sh", "-c", "while :; do :; done & while :; do :; done"])
        defer {
            killpg(pid, SIGKILL)
            _ = rb_wait(pid)
        }
        var tracker = rb_usage_tracker()
        defer { rb_usage_tracker_free(&tracker) }
        var cores = 0.0
        var footprint = 0.0
        Thread.sleep(forTimeInterval: 0.2)
        #expect(rb_group_usage(pid, &tracker, &cores, &footprint))
        #expect(cores == -1)
        #expect(footprint > 0)
        #expect(tracker.count == 2)
        Thread.sleep(forTimeInterval: 0.5)
        #expect(rb_group_usage(pid, &tracker, &cores, &footprint))
        #expect(cores > 0.05)
        killpg(pid, SIGKILL)
        _ = rb_wait(pid)
        try waitUntil { groupMembers(pid).isEmpty }
        #expect(!rb_group_usage(pid, &tracker, &cores, &footprint))
    }

    @Test func countsDescendantsThatStartTheirOwnProcessGroup() throws {
        let pid = try spawn(["/bin/sh", "-c", "set -m; while :; do :; done & wait"])
        defer { reap(pid) }
        try waitUntil { treeMembers(pid).count == 2 }
        let worker = try #require(treeMembers(pid).first { $0 != pid })
        defer { reap(worker) }
        #expect(!groupMembers(pid).contains(worker))
        var tracker = rb_usage_tracker()
        defer { rb_usage_tracker_free(&tracker) }
        var cores = 0.0
        var footprint = 0.0
        #expect(rb_group_usage(pid, &tracker, &cores, &footprint))
        Thread.sleep(forTimeInterval: 0.5)
        #expect(rb_group_usage(pid, &tracker, &cores, &footprint))
        #expect(tracker.count == 2)
        #expect(cores > 0.1)
    }

    @Test func countsCPUOfChildrenThatStartAndExitBetweenSamples() throws {
        let directory = try TemporaryDirectory()
        let done = directory.path + "/done"
        let pid = try spawn(["/bin/sh", "-c", "sleep 0.2; perl -e 'until ((times)[0] >= 0.4) { for (1..200000) {} }'; touch \(done); sleep 30"])
        defer { reap(pid) }
        var tracker = rb_usage_tracker()
        defer { rb_usage_tracker_free(&tracker) }
        var cores = 0.0
        var footprint = 0.0
        #expect(rb_group_usage(pid, &tracker, &cores, &footprint))
        let started = rb_monotonic()
        try waitUntil(10) { FileManager.default.fileExists(atPath: done) }
        #expect(rb_group_usage(pid, &tracker, &cores, &footprint))
        let seconds = cores * (rb_monotonic() - started)
        #expect(seconds > 0.3)
        #expect(seconds < 0.7)
    }

    @Test func countsMeasuredCoresAtTheLowestLevelWeightInCapacityUnits() throws {
        let queue = DispatchQueue(label: "host")
        let measured = try #require(rb_host_create(queue, 0))
        let overridden = try #require(rb_host_create(queue, 6))
        defer {
            rb_host_destroy(measured)
            rb_host_destroy(overridden)
        }
        var count = 0
        let levels = rb_host_levels(measured, &count)!
        let lowest = (0..<count).map { levels[$0].weight }.min() ?? 1
        #expect(rb_host_core_scale(measured) == lowest)
        #expect(abs(rb_host_core_scale(overridden) - lowest * 6 / rb_host_capacity(measured)) < 1e-9)
    }

    @Test func startsCommandsSuspendedUntilTheyAreContinued() throws {
        let pid = try spawn(["/bin/sleep", "30"], suspended: true)
        defer { reap(pid) }
        #expect(rb_is_stopped(pid) == 1)
        kill(pid, SIGCONT)
        try waitUntil { rb_is_stopped(pid) == 0 }
    }
}

func sysctlString(_ name: String) -> UnsafePointer<CChar> {
    var size = 0
    sysctlbyname(name, nil, &size, nil, 0)
    let buffer = UnsafeMutablePointer<CChar>.allocate(capacity: max(size, 1) + 1)
    buffer.initialize(repeating: 0, count: max(size, 1) + 1)
    sysctlbyname(name, buffer, &size, nil, 0)
    return UnsafePointer(buffer)
}
