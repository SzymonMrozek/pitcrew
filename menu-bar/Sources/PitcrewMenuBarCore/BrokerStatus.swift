import Foundation

/// `resource-broker status --json`: cores in capacity units, memory in bytes, durations in seconds.
public struct BrokerStatus: Decodable, Sendable, Equatable {
    public struct Level: Decodable, Sendable, Equatable {
        public var name: String
        public var cores: Int
        public var weight: Double
        /// Idle cores of this level, unweighted; nil before the first sample window completes.
        public var idle: Double?

        public var busy: Double? { idle.map { min(max(Double(cores) - $0, 0), Double(cores)) } }
    }

    public struct Holder: Decodable, Sendable, Equatable {
        public var name: String
        public var kind: String
        public var slot: Int?
        public var weight: String
        public var weightCores: Double
        public var priority: String
        public var root: String
        public var command: String
        public var ownerGone: Bool
        public var usingCores: Double?
        public var footprint: Double?
        public var expectedMemory: Double?
        public var runningSeconds: Double

        public var label: String { slot.map { "\(name)-\($0)" } ?? name }
    }

    public struct Waiter: Decodable, Sendable, Equatable {
        public var name: String
        public var kind: String
        public var slots: Int?
        public var weight: String
        public var weightCores: Double
        public var priority: String
        public var root: String
        public var command: String
        public var waitedSeconds: Double
        public var wait: String
        public var reason: String
    }

    public var release: Int
    public var pid: Int
    public var capacity: Double
    public var base: Double
    public var burst: Double
    public var idleCores: Double?
    /// Capacity units one measured core counts as; older releases omit it.
    public var coreScale: Double?
    public var levels: [Level]
    public var availableMemory: Double?
    public var physicalMemory: Double?
    public var pressure: String
    public var thermal: String
    public var swapping: Bool
    public var committed: Double
    public var holders: [Holder]
    public var queue: [Waiter]

    public static func decode(_ json: String) throws -> BrokerStatus {
        try JSONDecoder().decode(BrokerStatus.self, from: Data(json.utf8))
    }
}

/// Where the host's capacity goes: commands the broker admitted, everything else, and idle cores.
public struct Utilization: Sendable, Equatable {
    public var capacity: Double
    public var brokered: Double
    public var other: Double
    public var idle: Double

    public var busy: Double { brokered + other }
    public var busyFraction: Double { capacity > 0 ? min(busy / capacity, 1) : 0 }

    /// Nil until the broker has measured idle cores.
    public init?(_ status: BrokerStatus) {
        guard let idleCores = status.idleCores, status.capacity > 0 else { return nil }
        capacity = status.capacity
        idle = min(max(idleCores, 0), capacity)
        let busy = capacity - idle
        let measured = status.holders.reduce(0) { $0 + max($1.usingCores ?? 0, 0) } * (status.coreScale ?? 1)
        brokered = min(measured, busy)
        other = busy - brokered
    }
}

public extension BrokerStatus {
    var committedFraction: Double { base > 0 ? min(committed / base, 1) : 0 }

    /// Memory in use and the share of it the broker's running commands account for, in bytes.
    var memoryUse: (used: Double, brokered: Double, total: Double)? {
        guard let total = physicalMemory, let available = availableMemory, total > 0 else { return nil }
        let used = min(max(total - available, 0), total)
        let brokered = min(holders.reduce(0) { $0 + max($1.footprint ?? 0, 0) }, used)
        return (used, brokered, total)
    }

    var isStrained: Bool { pressure != "normal" || !["nominal", "moderate"].contains(thermal) || swapping }
}
