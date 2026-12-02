import Darwin
import ResourceBrokerCore
import Testing

private let gib = 1_073_741_824.0

struct Admit: Equatable {
    let id: Int32
    let slot: Int32
}

enum Wait: Equatable {
    case nameHeld, slotsFull, budget(String), behind(Int32), externallyHeld
}

struct Decision {
    var admitted: [Admit] = []
    var waiting: [Int32: Wait] = [:]
}

private final class HeldBox {
    let held: (rb_demand, Int32) -> Bool
    init(_ held: @escaping (rb_demand, Int32) -> Bool) { self.held = held }
}

func reasonText(_ reason: rb_wait_reason) -> String {
    withUnsafeBytes(of: reason.text) { String(cString: $0.bindMemory(to: CChar.self).baseAddress!) }
}

func host(capacity: Double = 12, idle: Double = -1, memory: Double = -1, pressure: rb_pressure = RB_PRESSURE_NORMAL,
          thermal: rb_thermal = RB_THERMAL_NOMINAL, swapping: Bool = false) -> rb_host_state {
    var state = rb_host_state_make(capacity)
    state.idle_cores = idle
    state.available_memory = memory
    state.pressure = pressure
    state.thermal = thermal
    state.swapping = swapping
    return state
}

struct SchedulerTests {
    let policy = rb_default_policy()
    let now = 1000.0

    func demand(_ id: Int32, key: String = "build", kind: rb_kind = RB_SHARED, slots: Int32 = 1, weight: Double = 6,
                memory: Double = 0, priority: Int32 = 0, waited: Double = 0) -> rb_demand {
        rb_demand(id: id, key: cString(key), kind: kind, slots: slots, weight: weight, memory: memory, priority: priority,
                  sequence: id, queued_at: now - waited)
    }

    func grant(_ id: Int32, key: String = "build", kind: rb_kind = RB_SHARED, weight: Double = 6, memory: Double = 0,
               slot: Int32 = -1, age: Double = 60, peakCores: Double = -1, footprint: Double = -1) -> rb_grant {
        rb_grant(id: id, key: cString(key), kind: kind, weight: weight, memory: memory, slot: slot, granted_at: now - age,
                 peak_cores: peakCores, footprint: footprint)
    }

    func decide(_ queue: [rb_demand], grants: [rb_grant] = [], host state: rb_host_state = host(),
                held: ((rb_demand, Int32) -> Bool)? = nil) -> Decision {
        var policy = self.policy
        var state = state
        var outcomes = [rb_outcome](repeating: rb_outcome(), count: queue.count)
        let box = held.map(HeldBox.init)
        let context = box.map { Unmanaged.passUnretained($0).toOpaque() }
        let callback: rb_held_function? = held == nil ? nil : { context, demand, slot in
            Unmanaged<HeldBox>.fromOpaque(context!).takeUnretainedValue().held(demand!.pointee, slot)
        }
        withExtendedLifetime(box) {
            rb_admissions(&policy, queue, queue.count, grants, grants.count, &state, now, callback, context, &outcomes)
        }
        var order = [Int](repeating: 0, count: queue.count)
        rb_order(queue, queue.count, &order)
        var decision = Decision()
        for index in order {
            let outcome = outcomes[index]
            let id = queue[index].id
            if outcome.admitted {
                decision.admitted.append(Admit(id: id, slot: outcome.slot))
                continue
            }
            switch outcome.wait.kind {
            case RB_WAIT_NAME_HELD: decision.waiting[id] = .nameHeld
            case RB_WAIT_SLOTS_FULL: decision.waiting[id] = .slotsFull
            case RB_WAIT_BUDGET: decision.waiting[id] = .budget(reasonText(outcome.wait))
            case RB_WAIT_BEHIND: decision.waiting[id] = .behind(outcome.wait.behind)
            case RB_WAIT_EXTERNALLY_HELD: decision.waiting[id] = .externallyHeld
            default: break
            }
        }
        return decision
    }

    func admitted(_ queue: [rb_demand], grants: [rb_grant] = [], host state: rb_host_state = host()) -> [Admit] {
        decide(queue, grants: grants, host: state).admitted
    }

    @Test func admitsTheFirstBudgetedDemandWhateverTheHostState() {
        let strained = host(idle: 0, memory: 0, pressure: RB_PRESSURE_CRITICAL, thermal: RB_THERMAL_TRAPPING)
        #expect(admitted([demand(1, weight: 50, memory: 1e12)], host: strained) == [Admit(id: 1, slot: -1)])
    }

    @Test func admitsHeavyDemandsUpToTheBaseBeforeAnyCPUSample() {
        let result = decide((1...3).map { demand($0) })
        #expect(result.admitted == [Admit(id: 1, slot: -1), Admit(id: 2, slot: -1)])
        #expect(result.waiting[3] == .budget("waiting for the first CPU sample"))
    }

    @Test func burstsPastTheBaseWhileIdleCoresCoverTheDemand() {
        let grants = [grant(1), grant(2)]
        #expect(admitted([demand(3)], grants: grants, host: host(idle: 7)) == [Admit(id: 3, slot: -1)])
        #expect(admitted([demand(3)], grants: grants, host: host(idle: 5)) == [])
    }

    @Test func countsRecentGrantsAsBusyUntilTheSamplesShowThem() {
        let grants = [grant(1), grant(2), grant(3, age: 2)]
        #expect(admitted([demand(4)], grants: grants, host: host(idle: 10)) == [])
        #expect(admitted([demand(4)], grants: grants, host: host(idle: 13)) == [Admit(id: 4, slot: -1)])
    }

    @Test func endsTheRampOnceTheGrantsOwnSamplesShowItsLoad() {
        let quiet = [grant(1), grant(2), grant(3, age: 2, peakCores: 1)]
        let loaded = [grant(1), grant(2), grant(3, age: 2, peakCores: 4)]
        #expect(admitted([demand(4)], grants: quiet, host: host(idle: 10)) == [])
        #expect(admitted([demand(4)], grants: loaded, host: host(idle: 10)) == [Admit(id: 4, slot: -1)])
    }

    @Test func neverCommitsMoreThanTheBurstCeiling() {
        #expect(admitted([demand(5)], grants: (1...4).map { grant($0) }, host: host(idle: 12)) == [])
    }

    @Test func elevatedMemoryPressureOrSwappingKeepsToTheBase() {
        let grants = [grant(1), grant(2)]
        #expect(admitted([demand(3)], grants: grants, host: host(idle: 12, pressure: RB_PRESSURE_WARNING)) == [])
        #expect(admitted([demand(3)], grants: grants, host: host(idle: 12, swapping: true)) == [])
        #expect(admitted([demand(2)], grants: [grant(1)], host: host(pressure: RB_PRESSURE_WARNING)) == [Admit(id: 2, slot: -1)])
    }

    @Test func criticalMemoryPressureRunsOneBudgetedConsumerAtATime() {
        #expect(admitted([demand(2, weight: 1)], grants: [grant(1)], host: host(idle: 12, pressure: RB_PRESSURE_CRITICAL)) == [])
    }

    @Test func waitsForMemoryRunningCommandsHaveNotTakenYet() {
        let state = host(memory: 7 * gib)
        let next = demand(2, memory: 4 * gib)
        #expect(admitted([next], grants: [grant(1, memory: 4 * gib)], host: state) == [])
        #expect(admitted([next], grants: [grant(1, memory: 4 * gib, footprint: 0.5 * gib)], host: state) == [])
        #expect(admitted([next], grants: [grant(1, memory: 4 * gib, footprint: 1 * gib)], host: state) == [Admit(id: 2, slot: -1)])
        #expect(admitted([next], grants: [grant(1, memory: 4 * gib, footprint: 6 * gib)], host: state) == [Admit(id: 2, slot: -1)])
    }

    @Test func heavyThermalPressureKeepsToTheBaseAndThrottlingSerializes() {
        let hot = host(idle: 12, thermal: RB_THERMAL_HEAVY)
        #expect(admitted([demand(2)], grants: [grant(1)], host: hot) == [Admit(id: 2, slot: -1)])
        #expect(admitted([demand(3)], grants: [grant(1), grant(2)], host: hot) == [])
        #expect(admitted([demand(2, weight: 1)], grants: [grant(1, weight: 1)], host: host(thermal: RB_THERMAL_TRAPPING)) == [])
    }

    @Test func keepsExclusiveNamesExclusiveWithoutBlockingOthers() {
        let result = decide([demand(2, key: "sim-A", kind: RB_EXCLUSIVE, weight: 0), demand(3, key: "sim-B", kind: RB_EXCLUSIVE, weight: 0)],
                            grants: [grant(1, key: "sim-A", kind: RB_EXCLUSIVE, weight: 0)])
        #expect(result.admitted == [Admit(id: 3, slot: -1)])
        #expect(result.waiting[2] == .nameHeld)
    }

    @Test func handsOutNumberedSlotsUpToTheirCount() {
        let result = decide((1...3).map { demand($0, key: "test", kind: RB_SLOTS, slots: 2, weight: 0) })
        #expect(result.admitted == [Admit(id: 1, slot: 0), Admit(id: 2, slot: 1)])
        #expect(result.waiting[3] == .slotsFull)
    }

    @Test func skipsLockFilesHeldOutsideTheBroker() {
        let queue = [demand(1, key: "test", kind: RB_SLOTS, slots: 2, weight: 0), demand(2, key: "sim", kind: RB_EXCLUSIVE, weight: 0)]
        let result = decide(queue) { demand, slot in String(cString: demand.key) == "sim" || slot == 0 }
        #expect(result.admitted == [Admit(id: 1, slot: 1)])
        #expect(result.waiting[2] == .externallyHeld)
    }

    @Test func admitsHighPriorityDemandsFirst() {
        #expect(admitted([demand(1), demand(2), demand(3, priority: 1)], grants: [grant(9)]) == [Admit(id: 3, slot: -1)])
    }

    @Test func keepsEqualOrHeavierDemandsInArrivalOrderButLetsLighterOnesBackfill() {
        let queue = [demand(2), demand(3), demand(4, weight: 2), demand(5, weight: 0)]
        let result = decide(queue, grants: [grant(1, weight: 8)], host: host(idle: 0))
        #expect(result.admitted == [Admit(id: 4, slot: -1), Admit(id: 5, slot: -1)])
        #expect(result.waiting[2] == .budget("0.0 cores are idle, it needs 6.0"))
        #expect(result.waiting[3] == .behind(2))
    }

    @Test func stopsBackfillBehindAHighPriorityOrLongWaitingDemand() {
        let busy = host(idle: 0)
        let tests = [demand(3, key: "test", kind: RB_SLOTS, slots: 2, weight: 2)]
        #expect(admitted([demand(2, priority: 1)] + tests, grants: [grant(1, weight: 8)], host: busy) == [])
        #expect(admitted([demand(2, waited: 61)] + tests, grants: [grant(1, weight: 8)], host: busy) == [])
        #expect(admitted([demand(2, waited: 10)] + tests, grants: [grant(1, weight: 8)], host: busy) == [Admit(id: 3, slot: 0)])
    }

    @Test func lightDemandsIgnoreTheBudget() {
        let strained = host(idle: 0, pressure: RB_PRESSURE_CRITICAL)
        #expect(admitted([demand(2, key: "sim", kind: RB_EXCLUSIVE, weight: 0)], grants: [grant(1, weight: 24)], host: strained)
            == [Admit(id: 2, slot: -1)])
    }

    @Test func namedWeightsScaleWithCapacity() {
        func cores(_ label: String) -> Double? {
            var value = 0.0
            return rb_weight_cores(label, 18, &value) ? value : nil
        }
        #expect(cores("heavy") == 9)
        #expect(cores("medium") == 3)
        #expect(cores("light") == 0)
        #expect(cores("3.5") == 3.5)
        #expect(cores("lots") == nil)
        #expect(cores("1e20") == nil)
        #expect(rb_weight_memory(9, 18) == 4 * gib)
    }
}
