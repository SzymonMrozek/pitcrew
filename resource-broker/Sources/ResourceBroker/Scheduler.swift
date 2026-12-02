/// What a consumer asks for: a named resource and a share of the host.
public struct Demand: Equatable {
    public enum Kind: Equatable {
        /// One holder of the name at a time.
        case exclusive
        /// Up to `count` holders of the name, each on its own numbered slot.
        case slots(Int)
        /// Any number of holders of the name; only the host budget limits them.
        case shared
    }

    public var id: Int
    public var key: String
    public var kind: Kind
    /// Cores this consumer is expected to keep busy; 0 bypasses the budget.
    public var weight: Double
    /// Bytes of memory this consumer is expected to need once it is running.
    public var memory: Double
    public var priority: Int
    public var sequence: Int
    public var queuedAt: Double

    public init(id: Int, key: String, kind: Kind, weight: Double, memory: Double = 0, priority: Int = 0, sequence: Int,
                queuedAt: Double = 0) {
        self.id = id
        self.key = key
        self.kind = kind
        self.weight = weight
        self.memory = memory
        self.priority = priority
        self.sequence = sequence
        self.queuedAt = queuedAt
    }
}

public struct Grant: Equatable {
    public var id: Int
    public var key: String
    public var kind: Demand.Kind
    public var weight: Double
    public var memory: Double
    public var slot: Int?
    public var grantedAt: Double

    public init(id: Int, key: String, kind: Demand.Kind, weight: Double, memory: Double = 0, slot: Int? = nil, grantedAt: Double) {
        self.id = id
        self.key = key
        self.kind = kind
        self.weight = weight
        self.memory = memory
        self.slot = slot
        self.grantedAt = grantedAt
    }
}

/// Live host signals the scheduler admits against.
public struct HostState: Equatable {
    public enum MemoryPressure: Int { case normal, warning, critical }
    public enum Thermal: Int { case nominal, moderate, heavy, trapping, sleeping }

    /// Performance-weighted cores: a performance core counts 1, an efficiency core 0.5.
    public var capacity: Double
    /// Cores idle over the last sample window; nil before the first window completes.
    public var idleCores: Double?
    public var availableMemory: Double?
    public var memoryPressure: MemoryPressure
    public var thermal: Thermal
    /// Swap grew recently, so memory is already overcommitted.
    public var swapping: Bool

    public init(capacity: Double, idleCores: Double? = nil, availableMemory: Double? = nil,
                memoryPressure: MemoryPressure = .normal, thermal: Thermal = .nominal, swapping: Bool = false) {
        self.capacity = capacity
        self.idleCores = idleCores
        self.availableMemory = availableMemory
        self.memoryPressure = memoryPressure
        self.thermal = thermal
        self.swapping = swapping
    }
}

public struct Policy: Equatable {
    /// Budgeted work admitted on core counts alone, as a multiple of capacity.
    public var baseShare = 1.0
    /// The ceiling while the host measures idle cores for the next consumer.
    public var burstShare = 2.0
    /// Seconds a new grant is assumed to use its full weight before the samples show it.
    public var rampSeconds = 15.0
    /// Seconds a refused normal-priority waiter lets lighter ones pass it; a high-priority waiter never does.
    public var backfillSeconds = 60.0

    public init() {}
}

public enum Admission: Equatable {
    case admit(id: Int, slot: Int?)
}

/// Why a demand waits, for status and waiting messages.
public enum WaitReason: Equatable {
    case nameHeld
    case slotsFull
    case budget(String)
    case behind(Int)
    case externallyHeld
}

public struct Scheduler {
    public var policy: Policy

    public init(policy: Policy = Policy()) {
        self.policy = policy
    }

    /// Demands to admit now, in order; `externallyHeld` reports a lock file someone outside the broker holds.
    public func admissions(queue: [Demand], grants: [Grant], host: HostState, now: Double,
                           externallyHeld: (Demand, Int?) -> Bool = { _, _ in false }) -> (admitted: [Admission], waiting: [Int: WaitReason]) {
        var grants = grants
        var admitted: [Admission] = []
        var waiting: [Int: WaitReason] = [:]
        var blockedWeight: Double?
        var blockedBy: Int?
        for demand in ordered(queue) {
            var slot: Int?
            switch demand.kind {
            case .exclusive:
                if grants.contains(where: { $0.key == demand.key }) {
                    waiting[demand.id] = .nameHeld
                    continue
                }
            case let .slots(count):
                let taken = Set(grants.filter { $0.key == demand.key }.compactMap(\.slot))
                slot = (0..<max(count, 0)).first { !taken.contains($0) && !externallyHeld(demand, $0) }
                if slot == nil {
                    waiting[demand.id] = .slotsFull
                    continue
                }
            case .shared:
                break
            }
            if demand.weight > 0 {
                if let blockedWeight, demand.weight >= blockedWeight {
                    waiting[demand.id] = .behind(blockedBy!)
                    continue
                }
                if let reason = budgetRefusal(demand, grants: grants, host: host, now: now) {
                    waiting[demand.id] = .budget(reason)
                    let allowsBackfill = demand.priority == 0 && now - demand.queuedAt < policy.backfillSeconds
                    blockedWeight = min(blockedWeight ?? .infinity, allowsBackfill ? demand.weight : .leastNonzeroMagnitude)
                    blockedBy = blockedBy ?? demand.id
                    continue
                }
            }
            if slot == nil, externallyHeld(demand, nil) {
                waiting[demand.id] = .externallyHeld
                continue
            }
            admitted.append(.admit(id: demand.id, slot: slot))
            grants.append(Grant(id: demand.id, key: demand.key, kind: demand.kind, weight: demand.weight,
                                memory: demand.memory, slot: slot, grantedAt: now))
        }
        return (admitted, waiting)
    }

    public func ordered(_ queue: [Demand]) -> [Demand] {
        queue.sorted { ($1.priority, $0.sequence) < ($0.priority, $1.sequence) }
    }

    /// Nil when the budget admits `demand` beside `grants`, otherwise the reason it waits.
    public func budgetRefusal(_ demand: Demand, grants: [Grant], host: HostState, now: Double) -> String? {
        let budgeted = grants.filter { $0.weight > 0 }
        if budgeted.isEmpty { return nil }
        let committed = budgeted.reduce(0) { $0 + $1.weight }
        switch host.memoryPressure {
        case .critical: return "memory pressure is critical"
        case .warning: break
        case .normal: break
        }
        if host.thermal.rawValue >= HostState.Thermal.trapping.rawValue { return "the host is thermally throttled" }
        let base = host.capacity * policy.baseShare
        let ramping = budgeted.filter { now - $0.grantedAt < policy.rampSeconds }
        if let available = host.availableMemory {
            let rampingMemory = ramping.reduce(0) { $0 + $1.memory }
            if available - rampingMemory < demand.memory {
                return "\(gib(max(0, available - rampingMemory))) GiB of memory is free, it needs \(gib(demand.memory))"
            }
        }
        if committed + demand.weight <= base { return nil }
        if host.memoryPressure == .warning { return "memory pressure is elevated" }
        if host.swapping { return "the host is swapping" }
        if host.thermal == .heavy { return "the host is under heavy thermal pressure" }
        let burst = host.capacity * policy.burstShare
        if committed + demand.weight > burst {
            return "\(format(committed)) of \(format(burst)) cores are committed"
        }
        guard let idle = host.idleCores else { return "waiting for the first CPU sample" }
        let rampingWeight = ramping.reduce(0) { $0 + $1.weight }
        let headroom = idle - rampingWeight
        if headroom < demand.weight {
            return "\(format(max(0, headroom))) cores are idle, it needs \(format(demand.weight))"
        }
        return nil
    }

    private func format(_ value: Double) -> String {
        let tenths = Int((value * 10).rounded())
        return "\(tenths / 10).\(tenths % 10)"
    }

    private func gib(_ bytes: Double) -> String { format(bytes / 1_073_741_824) }
}
