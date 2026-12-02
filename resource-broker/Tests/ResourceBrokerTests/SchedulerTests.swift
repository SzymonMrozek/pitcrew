import Darwin
import Testing
@testable import ResourceBroker

struct SchedulerTests {
    let scheduler = Scheduler()
    let host = HostState(capacity: 12)
    let now = 1000.0

    func demand(_ id: Int, key: String = "build", kind: Demand.Kind = .shared, weight: Double = 6, memory: Double = 0,
                priority: Int = 0, waited: Double = 0) -> Demand {
        Demand(id: id, key: key, kind: kind, weight: weight, memory: memory, priority: priority, sequence: id, queuedAt: now - waited)
    }

    func grant(_ id: Int, key: String = "build", kind: Demand.Kind = .shared, weight: Double = 6, slot: Int? = nil,
               age: Double = 60) -> Grant {
        Grant(id: id, key: key, kind: kind, weight: weight, slot: slot, grantedAt: now - age)
    }

    func admitted(_ queue: [Demand], grants: [Grant] = [], host: HostState? = nil,
                  externallyHeld: @escaping (Demand, Int?) -> Bool = { _, _ in false }) -> [Admission] {
        scheduler.admissions(queue: queue, grants: grants, host: host ?? self.host, now: now, externallyHeld: externallyHeld).admitted
    }

    @Test func admitsTheFirstBudgetedDemandWhateverTheHostState() {
        let strained = HostState(capacity: 12, idleCores: 0, availableMemory: 0, memoryPressure: .critical, thermal: .trapping)
        #expect(admitted([demand(1, weight: 50, memory: 1e12)], host: strained) == [.admit(id: 1, slot: nil)])
    }

    @Test func admitsHeavyDemandsUpToTheBaseBeforeAnyCPUSample() {
        let result = scheduler.admissions(queue: (1...3).map { demand($0) }, grants: [], host: host, now: now)
        #expect(result.admitted == [.admit(id: 1, slot: nil), .admit(id: 2, slot: nil)])
        #expect(result.waiting[3] == .budget("waiting for the first CPU sample"))
    }

    @Test func burstsPastTheBaseWhileIdleCoresCoverTheDemand() {
        let grants = [grant(1), grant(2)]
        #expect(admitted([demand(3)], grants: grants, host: HostState(capacity: 12, idleCores: 7)) == [.admit(id: 3, slot: nil)])
        #expect(admitted([demand(3)], grants: grants, host: HostState(capacity: 12, idleCores: 5)) == [])
    }

    @Test func countsRecentGrantsAsBusyUntilTheSamplesShowThem() {
        let grants = [grant(1), grant(2), grant(3, age: 2)]
        #expect(admitted([demand(4)], grants: grants, host: HostState(capacity: 12, idleCores: 10)) == [])
        #expect(admitted([demand(4)], grants: grants, host: HostState(capacity: 12, idleCores: 13)) == [.admit(id: 4, slot: nil)])
    }

    @Test func neverCommitsMoreThanTheBurstCeiling() {
        let grants = (1...4).map { grant($0) }
        #expect(admitted([demand(5)], grants: grants, host: HostState(capacity: 12, idleCores: 12)) == [])
    }

    @Test func elevatedMemoryPressureOrSwappingKeepsToTheBase() {
        let grants = [grant(1), grant(2)]
        #expect(admitted([demand(3)], grants: grants, host: HostState(capacity: 12, idleCores: 12, memoryPressure: .warning)) == [])
        #expect(admitted([demand(3)], grants: grants, host: HostState(capacity: 12, idleCores: 12, swapping: true)) == [])
        #expect(admitted([demand(2)], grants: [grant(1)], host: HostState(capacity: 12, memoryPressure: .warning)) == [.admit(id: 2, slot: nil)])
    }

    @Test func criticalMemoryPressureRunsOneBudgetedConsumerAtATime() {
        let critical = HostState(capacity: 12, idleCores: 12, memoryPressure: .critical)
        #expect(admitted([demand(2, weight: 1)], grants: [grant(1)], host: critical) == [])
    }

    @Test func waitsForMemoryTheRunningDemandsHaveNotTakenYet() {
        let gib = 1_073_741_824.0
        let grants = [Grant(id: 1, key: "build", kind: .shared, weight: 6, memory: 4 * gib, grantedAt: now - 1)]
        let host = HostState(capacity: 12, availableMemory: 7 * gib)
        #expect(admitted([demand(2, memory: 4 * gib)], grants: grants, host: host) == [])
        let settled = [Grant(id: 1, key: "build", kind: .shared, weight: 6, memory: 4 * gib, grantedAt: now - 60)]
        #expect(admitted([demand(2, memory: 4 * gib)], grants: settled, host: host) == [.admit(id: 2, slot: nil)])
    }

    @Test func heavyThermalPressureKeepsToTheBaseAndThrottlingSerializes() {
        let hot = HostState(capacity: 12, idleCores: 12, thermal: .heavy)
        #expect(admitted([demand(2)], grants: [grant(1)], host: hot) == [.admit(id: 2, slot: nil)])
        #expect(admitted([demand(3)], grants: [grant(1), grant(2)], host: hot) == [])
        #expect(admitted([demand(2, weight: 1)], grants: [grant(1, weight: 1)], host: HostState(capacity: 12, thermal: .trapping)) == [])
    }

    @Test func keepsExclusiveNamesExclusiveWithoutBlockingOthers() {
        let result = scheduler.admissions(queue: [demand(2, key: "sim-A", kind: .exclusive, weight: 0),
                                                  demand(3, key: "sim-B", kind: .exclusive, weight: 0)],
                                          grants: [grant(1, key: "sim-A", kind: .exclusive, weight: 0)], host: host, now: now)
        #expect(result.admitted == [.admit(id: 3, slot: nil)])
        #expect(result.waiting[2] == .nameHeld)
    }

    @Test func handsOutNumberedSlotsUpToTheirCount() {
        let queue = (1...3).map { demand($0, key: "test", kind: .slots(2), weight: 0) }
        let result = scheduler.admissions(queue: queue, grants: [], host: host, now: now)
        #expect(result.admitted == [.admit(id: 1, slot: 0), .admit(id: 2, slot: 1)])
        #expect(result.waiting[3] == .slotsFull)
    }

    @Test func skipsLockFilesHeldOutsideTheBroker() {
        let queue = [demand(1, key: "test", kind: .slots(2), weight: 0), demand(2, key: "sim", kind: .exclusive, weight: 0)]
        let result = scheduler.admissions(queue: queue, grants: [], host: host, now: now) { demand, slot in
            demand.key == "sim" || slot == 0
        }
        #expect(result.admitted == [.admit(id: 1, slot: 1)])
        #expect(result.waiting[2] == .externallyHeld)
    }

    @Test func admitsHighPriorityDemandsFirst() {
        let queue = [demand(1), demand(2), demand(3, priority: 1)]
        #expect(admitted(queue, grants: [grant(9)]) == [.admit(id: 3, slot: nil)])
    }

    @Test func keepsEqualOrHeavierDemandsInArrivalOrderButLetsLighterOnesBackfill() {
        let queue = [demand(2), demand(3), demand(4, weight: 2), demand(5, weight: 0)]
        let result = scheduler.admissions(queue: queue, grants: [grant(1, weight: 8)], host: HostState(capacity: 12, idleCores: 0), now: now)
        #expect(result.admitted == [.admit(id: 4, slot: nil), .admit(id: 5, slot: nil)])
        #expect(result.waiting[2] == .budget("0.0 cores are idle, it needs 6.0"))
        #expect(result.waiting[3] == .behind(2))
    }

    @Test func stopsBackfillBehindAHighPriorityOrLongWaitingDemand() {
        let busy = HostState(capacity: 12, idleCores: 0)
        let tests = [demand(3, key: "test", kind: .slots(2), weight: 2)]
        #expect(admitted([demand(2, priority: 1)] + tests, grants: [grant(1, weight: 8)], host: busy) == [])
        #expect(admitted([demand(2, waited: 61)] + tests, grants: [grant(1, weight: 8)], host: busy) == [])
        #expect(admitted([demand(2, waited: 10)] + tests, grants: [grant(1, weight: 8)], host: busy) == [.admit(id: 3, slot: 0)])
    }

    @Test func countsFreePagesOnceWithTheirSpeculativeShare() {
        var stats = vm_statistics64()
        stats.free_count = 100
        stats.speculative_count = 40
        stats.inactive_count = 50
        stats.purgeable_count = 30
        #expect(HostMonitor.availableMemory(stats, pageSize: 16384) == 150 * 16384)
    }

    @Test func lightDemandsIgnoreTheBudget() {
        let strained = HostState(capacity: 12, idleCores: 0, memoryPressure: .critical)
        #expect(admitted([demand(2, key: "sim", kind: .exclusive, weight: 0)], grants: [grant(1, weight: 24)], host: strained)
            == [.admit(id: 2, slot: nil)])
    }

    @Test func namedWeightsScaleWithCapacity() {
        #expect(Weights.cores("heavy", capacity: 12) == 6)
        #expect(Weights.cores("medium", capacity: 12) == 2)
        #expect(Weights.cores("light", capacity: 12) == 0)
        #expect(Weights.cores("3.5", capacity: 12) == 3.5)
        #expect(Weights.cores("lots", capacity: 12) == nil)
        #expect(Weights.cores("1e20", capacity: 12) == nil)
        #expect(Weights.memory(weight: 6, capacity: 12) == 4 * 1_073_741_824)
    }
}
