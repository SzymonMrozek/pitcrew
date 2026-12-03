import Foundation
import Observation
import PitcrewMenuBarCore

enum Tab: Hashable {
    case broker
    case queue(ReviewStore)
}

struct QueueState: Equatable {
    var reading: QueueReading
    var updated: Date

    var queue: MergeQueue? {
        if case let .queue(queue, _) = reading { return queue }
        return nil
    }

    var server: ReviewServer? {
        if case let .queue(_, server) = reading { return server }
        return nil
    }
}

@MainActor
@Observable
final class Monitor {
    private(set) var broker: BrokerReading?
    private(set) var brokerUpdated: Date?
    private(set) var stores: [ReviewStore] = []
    private(set) var queues: [ReviewStore: QueueState] = [:]
    var selection: Tab = .broker

    @ObservationIgnored private let client: BrokerClient
    @ObservationIgnored private let discovers: Bool
    @ObservationIgnored private var polling: [Task<Void, Never>] = []
    @ObservationIgnored private var brokerRefreshing = false
    @ObservationIgnored private var queuesRefreshing = false
    @ObservationIgnored private var lastDiscovery = Date.distantPast
    @ObservationIgnored private let storesKey = "reviewStores"

    static let interval: Duration = .seconds(2)
    static let discoveryInterval: TimeInterval = 30

    /// Watches `stores` alone when given; otherwise the stores saved last time and those discovery finds.
    init(client: BrokerClient = BrokerClient(), stores: [ReviewStore]? = nil) {
        self.client = client
        discovers = stores == nil
        if let stores {
            self.stores = stores
        } else {
            let saved = UserDefaults.standard.stringArray(forKey: storesKey) ?? []
            self.stores = saved.map(ReviewStore.init(path:)).filter(\.exists)
        }
    }

    func start() {
        guard polling.isEmpty else { return }
        polling = [
            Task { [weak self] in
                while !Task.isCancelled {
                    await self?.refreshBroker()
                    try? await Task.sleep(for: Monitor.interval)
                }
            },
            Task { [weak self] in
                while !Task.isCancelled {
                    await self?.refreshQueues()
                    try? await Task.sleep(for: Monitor.interval)
                }
            },
        ]
    }

    /// Reads both sources at once; each applies its own result when it arrives.
    func refresh() async {
        async let broker: Void = refreshBroker()
        async let queues: Void = refreshQueues()
        _ = await (broker, queues)
    }

    func refreshNow() {
        lastDiscovery = .distantPast
        Task { await refresh() }
    }

    private func refreshBroker() async {
        guard !brokerRefreshing else { return }
        brokerRefreshing = true
        defer { brokerRefreshing = false }
        let reading = await client.read()
        if reading != broker { broker = reading }
        brokerUpdated = Date()
    }

    /// Each store's reading lands as soon as it arrives, so one slow server doesn't hold up the others;
    /// a reading for a store that discovery dropped meanwhile is discarded.
    private func refreshQueues() async {
        guard !queuesRefreshing else { return }
        queuesRefreshing = true
        defer { queuesRefreshing = false }
        if discovers, Date().timeIntervalSince(lastDiscovery) > Monitor.discoveryInterval {
            lastDiscovery = Date()
            await discover()
        }
        await withTaskGroup(of: (ReviewStore, QueueReading).self) { group in
            for store in stores {
                group.addTask { (store, await readQueue(of: store)) }
            }
            for await (store, reading) in group where stores.contains(store) {
                if queues[store]?.reading == reading {
                    queues[store]?.updated = Date()
                } else {
                    queues[store] = QueueState(reading: reading, updated: Date())
                }
            }
        }
    }

    private func discover() async {
        let found = await Task.detached(priority: .utility) {
            ProcessScanner.reviewStores()
        }.value
        let merged = Array(Set(stores + found)).filter(\.exists).sorted { $0.path < $1.path }
        guard merged != stores else { return }
        stores = merged
        queues = queues.filter { merged.contains($0.key) }
        UserDefaults.standard.set(merged.map(\.path), forKey: storesKey)
        if case let .queue(store) = selection, !merged.contains(store) { selection = .broker }
    }

    var brokerStatus: BrokerStatus? {
        if case let .status(status) = broker { return status }
        return nil
    }

    var tabs: [Tab] { [.broker] + stores.map(Tab.queue) }

    /// Approvals waiting or merging across every repository, and those that need attention.
    var queueCounts: (pending: Int, attention: Int) {
        queues.values.compactMap(\.queue).reduce((0, 0)) { ($0.0 + $1.pending.count, $0.1 + $1.attention.count) }
    }

    /// The repository's review title, with the repository's folder when another store has the same title.
    func title(of store: ReviewStore) -> String {
        let title = baseTitle(of: store)
        let clashes = stores.contains { $0 != store && baseTitle(of: $0) == title }
        guard clashes else { return title }
        let repository = store.repositoryName
        return repository == title ? "\(title) · \(store.name)" : "\(title) · \(repository)"
    }

    private func baseTitle(of store: ReviewStore) -> String {
        if let title = queues[store]?.queue?.tool?.title, !title.isEmpty { return title }
        return store.repositoryName
    }
}
