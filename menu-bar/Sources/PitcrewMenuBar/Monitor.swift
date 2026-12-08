import Foundation
import Observation
import PitcrewMenuBarCore

enum Tab: Hashable {
    case broker
    case reviews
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

struct ReviewsState: Equatable {
    var reading: ReviewsReading
    var updated: Date

    var reviews: [ActiveReviews.Review] {
        if case let .reviews(reviews, _) = reading { return reviews.reviews }
        return []
    }

    var server: ReviewServer? {
        if case let .reviews(_, server) = reading { return server }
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
    private(set) var reviews: [ReviewStore: ReviewsState] = [:]
    /// Whether macOS keeps the app's notifications from showing as banners.
    private(set) var notificationsOff = false
    var selection: Tab = .broker

    @ObservationIgnored private let client: BrokerClient
    @ObservationIgnored private let notifier: ReviewNotifier?
    @ObservationIgnored private let discovers: Bool
    @ObservationIgnored private var polling: [Task<Void, Never>] = []
    @ObservationIgnored private var brokerRefreshing = false
    @ObservationIgnored private var queuesRefreshing = false
    @ObservationIgnored private var lastDiscovery = Date.distantPast
    @ObservationIgnored private let storesKey = "reviewStores"

    static let interval: Duration = .seconds(2)
    static let discoveryInterval: TimeInterval = 30

    /// Watches `stores` alone when given; otherwise the stores saved last time and those discovery finds.
    /// Posts a notification through `notifier` when a review's new interaction is ready or a sent review fails.
    init(client: BrokerClient = BrokerClient(), stores: [ReviewStore]? = nil, notifier: ReviewNotifier? = nil) {
        self.client = client
        self.notifier = notifier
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
            Task { [weak self] in
                while !Task.isCancelled {
                    await self?.refreshNotificationSettings()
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

    private func refreshNotificationSettings() async {
        guard let notifier else { return }
        let off = await notifier.bannersAreOff()
        if off != notificationsOff { notificationsOff = off }
    }

    /// Each store's queue and reviews land as soon as they arrive, so one slow server doesn't hold up the others;
    /// readings for a store that discovery dropped meanwhile are discarded.
    private func refreshQueues() async {
        guard !queuesRefreshing else { return }
        queuesRefreshing = true
        defer { queuesRefreshing = false }
        if discovers, Date().timeIntervalSince(lastDiscovery) > Monitor.discoveryInterval {
            lastDiscovery = Date()
            await discover()
        }
        await withTaskGroup(of: (ReviewStore, QueueReading, ReviewsReading).self) { group in
            for store in stores {
                group.addTask {
                    async let queue = readQueue(of: store)
                    async let reviews = readReviews(of: store)
                    return (store, await queue, await reviews)
                }
            }
            for await (store, queue, reviews) in group where stores.contains(store) {
                apply(queue, reviews, to: store)
            }
        }
    }

    private func apply(_ queue: QueueReading, _ reading: ReviewsReading, to store: ReviewStore) {
        if queues[store]?.reading == queue {
            queues[store]?.updated = Date()
        } else {
            queues[store] = QueueState(reading: queue, updated: Date())
        }
        if reviews[store]?.reading == reading {
            reviews[store]?.updated = Date()
        } else {
            reviews[store] = ReviewsState(reading: reading, updated: Date())
        }
        if case let .reviews(active, _) = reading {
            notifier?.post(for: active.reviews, in: store)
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
        reviews = reviews.filter { merged.contains($0.key) }
        UserDefaults.standard.set(merged.map(\.path), forKey: storesKey)
        if case let .queue(store) = selection, !merged.contains(store) { selection = .broker }
    }

    var brokerStatus: BrokerStatus? {
        if case let .status(status) = broker { return status }
        return nil
    }

    var tabs: [Tab] { [.broker, .reviews] + stores.map(Tab.queue) }

    /// Reviews across every repository by what they wait for.
    var reviewCounts: (ready: Int, working: Int, attention: Int) {
        reviews.values.flatMap(\.reviews).reduce((0, 0, 0)) { counts, review in
            switch review.state {
            case .ready: (counts.0 + 1, counts.1, counts.2)
            case .working, .answering: (counts.0, counts.1 + 1, counts.2)
            case .attention: (counts.0, counts.1, counts.2 + 1)
            default: counts
            }
        }
    }

    /// The tab's name: "Merge queue", with the repository's review title when several repositories have queues.
    func tabTitle(of store: ReviewStore) -> String {
        stores.count > 1 ? "Queue · \(title(of: store))" : "Merge queue"
    }

    /// Approvals waiting or merging across every repository, and those that need attention.
    var queueCounts: (pending: Int, attention: Int) {
        queues.values.compactMap(\.queue).reduce((0, 0)) { ($0.0 + $1.pending.count, $0.1 + $1.attention.count) }
    }

    var iconContent: StatusIcon.Content {
        let queue = queueCounts
        return StatusIcon.content(broker: brokerStatus, pending: queue.pending, attention: queue.attention, ready: reviewCounts.ready)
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
