import CDarwinShim
import Darwin
import Dispatch

/// Reads the host's cores, CPU idle time, memory, swap and thermal state.
public final class HostMonitor {
    public let capacity: Double
    public let performanceCores: Int
    public let efficiencyCores: Int
    private var lastTicks: (busy: UInt64, idle: UInt64)?
    private var idleFraction: Double?
    private var pressure = HostState.MemoryPressure.normal
    private var pressureSource: DispatchSourceMemoryPressure?
    private var thermalToken: Int32 = 0
    private var swapHistory: [(time: Double, used: UInt64)] = []

    public init(queue: DispatchQueue, capacityOverride: Double? = nil) {
        let levels = HostMonitor.sysctlInt("hw.nperflevels") ?? 1
        if levels >= 2 {
            performanceCores = HostMonitor.sysctlInt("hw.perflevel0.physicalcpu") ?? 1
            efficiencyCores = HostMonitor.sysctlInt("hw.perflevel1.physicalcpu") ?? 0
        } else {
            performanceCores = HostMonitor.sysctlInt("hw.physicalcpu") ?? 1
            efficiencyCores = 0
        }
        capacity = capacityOverride ?? Double(performanceCores) + Double(efficiencyCores) / 2
        pressure = HostMonitor.kernelPressure()
        let source = DispatchSource.makeMemoryPressureSource(eventMask: [.normal, .warning, .critical], queue: queue)
        source.setEventHandler { [weak self] in
            guard let self else { return }
            let event = source.data
            self.pressure = event.contains(.critical) ? .critical : event.contains(.warning) ? .warning : .normal
        }
        source.activate()
        pressureSource = source
        thermalToken = shim_thermal_register()
    }

    deinit {
        pressureSource?.cancel()
        if thermalToken != 0 { shim_notify_cancel(thermalToken) }
    }

    /// Takes a CPU and swap sample; call about once a second while anything waits or runs.
    public func sample(now: Double = Clock.monotonic()) {
        if let ticks = HostMonitor.cpuTicks() {
            if let last = lastTicks {
                let busy = Double(ticks.busy &- last.busy)
                let idle = Double(ticks.idle &- last.idle)
                if busy + idle > 0 { idleFraction = idle / (busy + idle) }
            }
            lastTicks = ticks
        }
        if let used = HostMonitor.swapUsed() {
            swapHistory.append((now, used))
            swapHistory.removeAll { now - $0.time > 60 }
        }
    }

    public func reset() {
        lastTicks = nil
        idleFraction = nil
        swapHistory.removeAll()
    }

    public var state: HostState {
        HostState(capacity: capacity,
                  idleCores: idleFraction.map { $0 * capacity },
                  availableMemory: HostMonitor.availableMemory(),
                  memoryPressure: max(pressure, HostMonitor.kernelPressure()),
                  thermal: thermal,
                  swapping: swapGrowth > 256 * 1_048_576)
    }

    var swapGrowth: Double {
        guard let first = swapHistory.first, let last = swapHistory.last, last.used > first.used else { return 0 }
        return Double(last.used - first.used)
    }

    var thermal: HostState.Thermal {
        guard thermalToken != 0 else { return .nominal }
        let level = shim_thermal_level(thermalToken)
        return HostState.Thermal(rawValue: Int(min(max(level, 0), 4))) ?? .nominal
    }

    static func cpuTicks() -> (busy: UInt64, idle: UInt64)? {
        var info = host_cpu_load_info()
        var count = mach_msg_type_number_t(MemoryLayout<host_cpu_load_info>.size / MemoryLayout<integer_t>.size)
        let result = withUnsafeMutablePointer(to: &info) {
            $0.withMemoryRebound(to: integer_t.self, capacity: Int(count)) {
                host_statistics(mach_host_self(), HOST_CPU_LOAD_INFO, $0, &count)
            }
        }
        guard result == KERN_SUCCESS else { return nil }
        let ticks = info.cpu_ticks
        let busy = UInt64(ticks.0) + UInt64(ticks.1) + UInt64(ticks.3)
        return (busy, UInt64(ticks.2))
    }

    static func availableMemory() -> Double? {
        var stats = vm_statistics64()
        var count = mach_msg_type_number_t(MemoryLayout<vm_statistics64>.size / MemoryLayout<integer_t>.size)
        let result = withUnsafeMutablePointer(to: &stats) {
            $0.withMemoryRebound(to: integer_t.self, capacity: Int(count)) {
                host_statistics64(mach_host_self(), HOST_VM_INFO64, $0, &count)
            }
        }
        guard result == KERN_SUCCESS else { return nil }
        return availableMemory(stats, pageSize: Double(vm_kernel_page_size))
    }

    /// Free pages, which already include speculative ones, plus inactive pages the kernel can reclaim.
    static func availableMemory(_ stats: vm_statistics64, pageSize: Double) -> Double {
        Double(UInt64(stats.free_count) + UInt64(stats.inactive_count)) * pageSize
    }

    static func swapUsed() -> UInt64? {
        var usage = xsw_usage()
        var size = MemoryLayout<xsw_usage>.size
        guard sysctlbyname("vm.swapusage", &usage, &size, nil, 0) == 0 else { return nil }
        return usage.xsu_used
    }

    static func kernelPressure() -> HostState.MemoryPressure {
        switch sysctlInt("kern.memorystatus_vm_pressure_level") {
        case 4?: return .critical
        case 2?: return .warning
        default: return .normal
        }
    }

    static func sysctlInt(_ name: String) -> Int? {
        var value: Int64 = 0
        var size = MemoryLayout<Int64>.size
        guard sysctlbyname(name, &value, &size, nil, 0) == 0 else { return nil }
        if size == MemoryLayout<Int32>.size {
            return Int(Int32(truncatingIfNeeded: value))
        }
        return Int(value)
    }
}

extension HostState.MemoryPressure: Comparable {
    public static func < (lhs: Self, rhs: Self) -> Bool { lhs.rawValue < rhs.rawValue }
}
