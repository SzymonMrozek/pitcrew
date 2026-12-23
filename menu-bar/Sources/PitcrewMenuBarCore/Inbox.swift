import Foundation

/// One repository's inbox store (`<git common dir>/<name>`), whose `server.json` names the tool as `inbox`.
public struct InboxStore: Sendable, Hashable, Identifiable {
    public var path: String
    public var id: String { path }

    public init(path: String) {
        self.path = path
    }

    /// The repository folder the store belongs to: the main checkout for `<repo>/.git/<name>`.
    public var repositoryName: String { ReviewStore(path: path).repositoryName }

    private var record: [String: Any]? {
        guard let data = FileManager.default.contents(atPath: path + "/server.json") else { return nil }
        return try? JSONSerialization.jsonObject(with: data) as? [String: Any]
    }

    public var exists: Bool { record?["tool"] as? String == "inbox" }

    /// The inbox server the store last recorded, if its process still runs.
    public func server() -> InboxServer? {
        guard let record, record["tool"] as? String == "inbox", let url = record["url"] as? String else { return nil }
        if let pid = record["pid"] as? Int, !processIsAlive(pid_t(pid)) { return nil }
        return InboxServer(url: url)
    }

    /// How to start the store's server again, as the last one recorded it, whether or not it still runs.
    public func startLauncher() -> RestartLauncher? { RestartLauncher(record: record) }

    /// Inbox stores under a Git common directory: each child whose `server.json` names the inbox.
    public static func stores(inCommonDirectory common: String) -> [InboxStore] {
        guard let names = try? FileManager.default.contentsOfDirectory(atPath: common) else { return [] }
        return names.sorted().map { InboxStore(path: common + "/" + $0) }.filter(\.exists)
    }

    public static func stores(forRepository root: String) -> [InboxStore] {
        ReviewStore.gitCommonDirectory(of: root).map(stores(inCommonDirectory:)) ?? []
    }

    /// The inboxes among `candidates` worth a tab: those whose server runs, and stopped ones next to a review store.
    /// Any other stopped inbox is most likely a leftover, such as a demo's, and is found again when its server starts.
    public static func listed(_ candidates: [InboxStore]) -> [InboxStore] {
        Set(candidates).filter { $0.exists && ($0.isNextToReviewStore || $0.isServed) }.sorted { $0.path < $1.path }
    }

    private var commonDirectory: String { URL(fileURLWithPath: path).deletingLastPathComponent().path }

    private var isNextToReviewStore: Bool { !ReviewStore.stores(inCommonDirectory: commonDirectory).isEmpty }

    /// Whether the recorded process is an inbox server of this repository, not another one that got its ID later.
    public var isServed: Bool {
        guard let pid = record?["pid"] as? Int, let root = ProcessScanner.inboxRepository(of: pid_t(pid)),
              let served = ReviewStore.gitCommonDirectory(of: root) else { return false }
        return URL(fileURLWithPath: served).standardizedFileURL == URL(fileURLWithPath: commonDirectory).standardizedFileURL
    }
}

/// A running inbox server, addressed by the URL it printed: `http://127.0.0.1:<port>/#<token>`.
public struct InboxServer: Sendable, Equatable {
    public var origin: URL
    public var token: String

    public init?(url: String) {
        guard let review = ReviewServer(url: url) else { return nil }
        origin = review.origin
        token = review.token
    }

    public var page: URL { URL(string: origin.absoluteString + "#" + token)! }

    /// The inbox page with one item open, as the page itself writes its address.
    public func page(item: String) -> URL {
        let id = item.addingPercentEncoding(withAllowedCharacters: .urlQueryAllowed) ?? item
        return URL(string: origin.absoluteString + "?item=" + id + "#" + token)!
    }

    public var summaryRequest: URLRequest {
        var request = URLRequest(url: origin.appendingPathComponent("api/summary"), timeoutInterval: serverRequestTimeout)
        request.setValue(token, forHTTPHeaderField: "X-Inbox-Token")
        request.cachePolicy = .reloadIgnoringLocalCacheData
        return request
    }
}

/// The inbox's `/api/summary` answer: its groups in the page's order, each with the items worth a click.
public struct InboxSummary: Decodable, Sendable, Equatable {
    public struct Item: Decodable, Sendable, Equatable, Identifiable {
        public var id: String
        public var title: String
        public var state: String
        public var source: String?
        public var score: Double?
        public var detail: String?
        public var since: String?

        public var label: String {
            switch state {
            case "plan-ready": "Plan ready to approve"
            case "needs-you": "Has questions"
            case "split": "Split into subtasks"
            case "failed": "Failed"
            case "covered": "Nothing left to do"
            case "in-review": "In review"
            case "new": "Waiting for research"
            case "triaging": "Researching"
            case "planning": "Planning"
            case "implementing": "Building"
            case "replying": "Claude is answering"
            case "ready": "Ready"
            default: state
            }
        }
    }

    public struct Group: Decodable, Sendable, Equatable {
        public var key: String
        public var count: Int
        public var items: [Item]
    }

    public struct SourceError: Decodable, Sendable, Equatable {
        public var name: String
        public var error: String
    }

    public var repository: String?
    public var auto: Bool
    public var groups: [Group]
    public var sourceErrors: [SourceError]

    public func group(_ key: String) -> Group? { groups.first { $0.key == key } }

    public func count(_ key: String) -> Int { group(key)?.count ?? 0 }

    /// Items that failed, which the tab marks in red apart from the rest of what needs the person.
    public var failed: Int { group("needs-you")?.items.filter { $0.state == "failed" }.count ?? 0 }

    public static func decode(_ data: Data) throws -> InboxSummary {
        try JSONDecoder().decode(InboxSummary.self, from: data)
    }
}

public enum InboxReading: Sendable, Equatable {
    case summary(InboxSummary, InboxServer)
    /// No server process is recorded or the recorded one exited.
    case serverStopped
    /// The running server predates `/api/summary`.
    case unsupported
    /// The server process runs, but its answer didn't arrive or didn't decode.
    case failed(String)

    public var summary: InboxSummary? {
        if case let .summary(summary, _) = self { return summary }
        return nil
    }
}

public func readInbox(of store: InboxStore, session: URLSession = .shared) async -> InboxReading {
    guard let server = store.server() else { return .serverStopped }
    do {
        let (data, response) = try await session.data(for: server.summaryRequest)
        let status = (response as? HTTPURLResponse)?.statusCode ?? 0
        if status == 404 { return .unsupported }
        guard status == 200 else { return .failed("The inbox server answered \(status)") }
        return .summary(try InboxSummary.decode(data), server)
    } catch is DecodingError {
        return .failed("The inbox server answered with a summary this app can't read.")
    } catch {
        return .failed("The inbox server is running but didn't answer: \(error.localizedDescription)")
    }
}
