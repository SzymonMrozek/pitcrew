import Foundation
import Observation
import PitcrewMenuBarCore

enum Tab: Hashable {
    case broker
    case reviews
    case inbox(InboxStore)
    case queue(ReviewStore)
}

struct InboxState: Equatable {
    var held: HeldReading<InboxReading>
    /// The server its store records, kept apart from the reading so the page opens while a summary fails.
    var server: InboxServer?

    var reading: InboxReading { held.reading }
    var updated: Date { held.updated }
}

struct QueueState: Equatable {
    var held: HeldReading<QueueReading>

    var reading: QueueReading { held.reading }
    var updated: Date { held.updated }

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
    var held: HeldReading<ReviewsReading>

    var reading: ReviewsReading { held.reading }
    var updated: Date { held.updated }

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
    private(set) var inboxStores: [InboxStore] = []
    private(set) var inboxes: [InboxStore: InboxState] = [:]
    /// Whether macOS keeps the app's notifications from showing as banners.
    private(set) var notificationsOff = false
    /// The restart action running now; the menu shows it and allows one at a time.
    private(set) var restartAction: RestartAction?
    var selection: Tab = .broker

    @ObservationIgnored private let client: BrokerClient
    @ObservationIgnored private let notifier: ReviewNotifier?
    @ObservationIgnored private let discovers: Bool
    @ObservationIgnored private var polling: [Task<Void, Never>] = []
    @ObservationIgnored private var waits: [UUID: Task<Void, Never>] = [:]
    /// Whether the menu's window is on screen; while it isn't, only the icon and notifications need fresh readings.
    @ObservationIgnored private(set) var menuIsOpen = false
    @ObservationIgnored private var brokerRefreshing = false
    @ObservationIgnored private var queuesRefreshing = false
    @ObservationIgnored private var inboxesRefreshing = false
    @ObservationIgnored private var lastDiscovery = Date.distantPast
    @ObservationIgnored private let storesKey = "reviewStores"
    @ObservationIgnored private let inboxStoresKey = "inboxStores"

    static let interval: Duration = .seconds(2)
    static let closedBrokerInterval: Duration = .seconds(5)
    static let closedServersInterval: Duration = .seconds(15)
    static let discoveryInterval: TimeInterval = 30

    /// Watches `stores` and `inboxStores` alone when given; otherwise the stores saved last time and those discovery
    /// finds. Posts a notification through `notifier` when a review's new interaction is ready or a sent review fails.
    init(client: BrokerClient = BrokerClient(), stores: [ReviewStore]? = nil, inboxStores: [InboxStore] = [],
         notifier: ReviewNotifier? = nil) {
        self.client = client
        self.notifier = notifier
        discovers = stores == nil
        if let stores {
            self.stores = stores
            self.inboxStores = inboxStores
        } else {
            let saved = UserDefaults.standard.stringArray(forKey: storesKey) ?? []
            self.stores = saved.map(ReviewStore.init(path:)).filter(\.exists)
            let savedInboxes = UserDefaults.standard.stringArray(forKey: inboxStoresKey) ?? []
            self.inboxStores = savedInboxes.map(InboxStore.init(path:)).filter(\.exists)
        }
    }

    func start() {
        guard polling.isEmpty else { return }
        polling = [
            poll(every: \.brokerInterval) { await $0.refreshBroker() },
            poll(every: \.serversInterval) { await $0.refreshQueues() },
            poll(every: \.serversInterval) { await $0.refreshInboxes() },
        ]
        Task { await refreshNotificationSettings() }
    }

    /// Reads at once, then again after each wait, which `menuDidChange` cuts short when the menu opens.
    private func poll(every interval: KeyPath<Monitor, Duration>, _ read: @escaping @MainActor (Monitor) async -> Void)
        -> Task<Void, Never> {
        let id = UUID()
        return Task { [weak self] in
            while !Task.isCancelled, let self {
                await read(self)
                let wait = Task { [duration = self[keyPath: interval]] in _ = try? await Task.sleep(for: duration) }
                waits[id] = wait
                await wait.value
            }
        }
    }

    var brokerInterval: Duration { menuIsOpen ? Monitor.interval : Monitor.closedBrokerInterval }

    /// Review and inbox servers: a review server spends a fifth of a second of CPU on each queue or reviews request.
    var serversInterval: Duration { menuIsOpen ? Monitor.interval : Monitor.closedServersInterval }

    /// Opening the menu reads every source and the notification settings at once and polls at the open pace again;
    /// closing it lets the polls slow down after their current wait. Only waits are cut short: cancelling a read that
    /// is under way would show its running server as unavailable.
    func menuDidChange(open: Bool) {
        guard open != menuIsOpen else { return }
        menuIsOpen = open
        guard open else { return }
        waits.values.forEach { $0.cancel() }
        Task { await refreshNotificationSettings() }
    }

    /// Reads every source at once; each applies its own result when it arrives. Queues go first: their pass
    /// discovers the inboxes.
    func refresh() async {
        async let broker: Void = refreshBroker()
        await refreshQueues()
        await refreshInboxes()
        _ = await broker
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
        await withTaskGroup(of: (ReviewStore, StoreReading).self) { group in
            for store in stores {
                group.addTask { (store, .queue(await readQueue(of: store))) }
                group.addTask { (store, .reviews(await readReviews(of: store))) }
            }
            for await (store, reading) in group where stores.contains(store) {
                switch reading {
                case let .queue(queue): apply(queue, to: store)
                case let .reviews(reviews): apply(reviews, to: store)
                }
            }
        }
    }

    /// One of a review server's two answers, applied as soon as it arrives so a slow one doesn't hold back the other.
    private enum StoreReading: Sendable {
        case queue(QueueReading)
        case reviews(ReviewsReading)
    }

    private func apply(_ queue: QueueReading, to store: ReviewStore) {
        let now = Date()
        if queues[store] == nil {
            queues[store] = QueueState(held: HeldReading(queue, at: now))
        } else {
            queues[store]?.held.apply(queue, at: now)
        }
    }

    private func apply(_ reading: ReviewsReading, to store: ReviewStore) {
        let now = Date()
        if reviews[store] == nil {
            reviews[store] = ReviewsState(held: HeldReading(reading, at: now))
        } else {
            reviews[store]?.held.apply(reading, at: now)
        }
        if case let .reviews(active, _) = reading {
            notifier?.post(for: active.reviews, in: store)
        }
    }

    private func refreshInboxes() async {
        guard !inboxesRefreshing else { return }
        inboxesRefreshing = true
        defer { inboxesRefreshing = false }
        await withTaskGroup(of: (InboxStore, InboxServer?, InboxReading).self) { group in
            for store in inboxStores {
                group.addTask { (store, store.server(), await readInbox(of: store)) }
            }
            for await (store, server, reading) in group where inboxStores.contains(store) {
                if inboxes[store] == nil {
                    inboxes[store] = InboxState(held: HeldReading(reading, at: Date()), server: server)
                } else {
                    inboxes[store]?.held.apply(reading, at: Date())
                    if inboxes[store]?.server != server { inboxes[store]?.server = server }
                }
            }
        }
    }

    /// Review stores from running review servers; inbox stores from running inbox servers and from the Git common
    /// directories that hold a review store, so an inbox whose server stopped stays listed, saying so.
    private func discover() async {
        let known = stores
        let (found, foundInboxes) = await Task.detached(priority: .utility) {
            let reviewStores = ProcessScanner.reviewStores()
            let commons = Set((known + reviewStores).map { URL(fileURLWithPath: $0.path).deletingLastPathComponent().path })
            return (reviewStores, ProcessScanner.inboxStores() + commons.flatMap(InboxStore.stores(inCommonDirectory:)))
        }.value
        let merged = Array(Set(stores + found)).filter(\.exists).sorted { $0.path < $1.path }
        if merged != stores {
            stores = merged
            queues = queues.filter { merged.contains($0.key) }
            reviews = reviews.filter { merged.contains($0.key) }
            UserDefaults.standard.set(merged.map(\.path), forKey: storesKey)
            if case let .queue(store) = selection, !merged.contains(store) { selection = .broker }
        }
        let mergedInboxes = Array(Set(inboxStores + foundInboxes)).filter(\.exists).sorted { $0.path < $1.path }
        if mergedInboxes != inboxStores {
            inboxStores = mergedInboxes
            inboxes = inboxes.filter { mergedInboxes.contains($0.key) }
            UserDefaults.standard.set(mergedInboxes.map(\.path), forKey: inboxStoresKey)
            if case let .inbox(store) = selection, !mergedInboxes.contains(store) { selection = .broker }
        }
    }

    /// Reviews whose agent works now: the ones Prepare for restart asks to pause.
    var workingReviews: [ActiveReviews.Review] {
        stores.flatMap { reviews[$0]?.reviews ?? [] }.filter { $0.state == .working || $0.state == .answering }
    }

    /// Repositories whose review launcher is known, whether or not their server runs.
    var restartableStores: [ReviewStore] { stores.filter { $0.restartLauncher() != nil } }

    /// Runs the action in every repository whose launcher is known, then reads every source again.
    func restart(_ action: RestartAction) async -> [(store: ReviewStore, result: Result<RestartReport, RestartRunner.Failure>)] {
        guard restartAction == nil else { return [] }
        restartAction = action
        defer { restartAction = nil }
        let launchers = stores.compactMap { store in store.restartLauncher().map { (store, $0) } }
        var outcomes: [(store: ReviewStore, result: Result<RestartReport, RestartRunner.Failure>)] = []
        for (store, launcher) in launchers {
            outcomes.append((store, await RestartRunner.run(action, with: launcher)))
        }
        lastDiscovery = .distantPast
        await refresh()
        return outcomes
    }

    var brokerStatus: BrokerStatus? {
        if case let .status(status) = broker { return status }
        return nil
    }

    var tabs: [Tab] { [.broker, .reviews] + inboxStores.map(Tab.inbox) + stores.map(Tab.queue) }

    /// "Inbox", with the repository's folder when several repositories have one.
    func tabTitle(of store: InboxStore) -> String {
        inboxStores.count > 1 ? "Inbox · \(store.repositoryName)" : "Inbox"
    }

    /// The inbox the Open inbox row opens: on an Inbox tab that repository's alone, elsewhere the first whose server
    /// runs, whether or not its last summary arrived.
    var inboxPage: URL? {
        if case let .inbox(store) = selection { return inboxes[store]?.server?.page }
        return inboxStores.lazy.compactMap { self.inboxes[$0]?.server?.page }.first
    }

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
