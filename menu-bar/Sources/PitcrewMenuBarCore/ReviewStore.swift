import Darwin
import Foundation

/// One repository's local-review state directory (`<git common dir>/<name>`), which holds `shared-server.json`.
public struct ReviewStore: Sendable, Hashable, Codable, Identifiable {
    public var path: String
    public var id: String { path }

    public init(path: String) {
        self.path = path
    }

    /// The repository folder the store belongs to: the main checkout for `<repo>/.git/<name>`.
    public var repositoryName: String {
        let common = URL(fileURLWithPath: path).deletingLastPathComponent()
        let parent = common.lastPathComponent == ".git" ? common.deletingLastPathComponent() : common
        let name = parent.lastPathComponent
        return name.hasSuffix(".git") ? String(name.dropLast(4)) : name
    }

    public var name: String { URL(fileURLWithPath: path).lastPathComponent }

    public var exists: Bool { FileManager.default.fileExists(atPath: path + "/shared-server.json") }

    /// The shared review server the store last recorded, if its process still runs.
    public func server() -> ReviewServer? {
        guard let data = FileManager.default.contents(atPath: path + "/shared-server.json"),
              let object = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
              let url = object["url"] as? String else { return nil }
        if let pid = object["pid"] as? Int, !processIsAlive(pid_t(pid)) { return nil }
        return ReviewServer(url: url)
    }

    /// Stores under a repository's Git common directory, found from any of its checkouts.
    public static func stores(forRepository root: String) -> [ReviewStore] {
        gitCommonDirectory(of: root).map(stores(inCommonDirectory:)) ?? []
    }

    /// Review stores under a Git common directory: each child that holds a `shared-server.json`.
    public static func stores(inCommonDirectory common: String) -> [ReviewStore] {
        guard let names = try? FileManager.default.contentsOfDirectory(atPath: common) else { return [] }
        return names.sorted().map { ReviewStore(path: common + "/" + $0) }.filter(\.exists)
    }

    /// `git rev-parse --git-common-dir` without starting Git: a checkout's `.git` is the directory itself,
    /// or a file pointing at `<common>/worktrees/<name>`, whose `commondir` leads back.
    public static func gitCommonDirectory(of root: String) -> String? {
        let dotGit = URL(fileURLWithPath: root).appendingPathComponent(".git")
        var isDirectory: ObjCBool = false
        guard FileManager.default.fileExists(atPath: dotGit.path, isDirectory: &isDirectory) else { return nil }
        if isDirectory.boolValue { return dotGit.standardizedFileURL.path }
        guard let text = try? String(contentsOf: dotGit, encoding: .utf8),
              let line = text.split(separator: "\n").first(where: { $0.hasPrefix("gitdir:") }) else { return nil }
        let pointer = line.dropFirst("gitdir:".count).trimmingCharacters(in: .whitespaces)
        let gitDirectory = URL(fileURLWithPath: pointer, relativeTo: URL(fileURLWithPath: root, isDirectory: true))
        let commondir = gitDirectory.appendingPathComponent("commondir")
        guard let relative = try? String(contentsOf: commondir, encoding: .utf8) else {
            return gitDirectory.standardizedFileURL.path
        }
        let trimmed = relative.trimmingCharacters(in: .whitespacesAndNewlines)
        return URL(fileURLWithPath: trimmed, relativeTo: URL(fileURLWithPath: gitDirectory.path, isDirectory: true))
            .standardizedFileURL.path
    }
}

/// A running local-review server, addressed by the URL it printed: `http://127.0.0.1:<port>/#<token>`.
public struct ReviewServer: Sendable, Equatable {
    public var origin: URL
    public var token: String

    public init?(url: String) {
        let parts = url.split(separator: "#", maxSplits: 1).map(String.init)
        guard parts.count == 2, !parts[1].isEmpty, let origin = URL(string: parts[0]), origin.host == "127.0.0.1" else {
            return nil
        }
        self.origin = origin
        token = parts[1]
    }

    /// The queue page; its header links back to a review, so it needs one review's identity when there is one.
    public func queuePage(review: String?) -> URL {
        let query = review.map { "?review=" + ($0.addingPercentEncoding(withAllowedCharacters: .urlQueryAllowed) ?? $0) } ?? ""
        return URL(string: origin.absoluteString + "queue.html" + query + "#" + token)!
    }

    public func reviewPage(for entry: MergeQueue.Entry) -> URL {
        var query = "?merge=" + (entry.id.addingPercentEncoding(withAllowedCharacters: .urlQueryAllowed) ?? entry.id)
        if let session = entry.sessionId { query += "&review=" + session }
        return URL(string: origin.absoluteString + query + "#" + token)!
    }

    /// A review's page, on one interaction when given, as `--finish-iteration` prints its This iteration link.
    public func reviewPage(session: String, iteration: String? = nil) -> URL {
        let encode = { (value: String) in value.addingPercentEncoding(withAllowedCharacters: .urlQueryAllowed) ?? value }
        var query = "?review=" + encode(session)
        if let iteration { query += "&iteration=" + encode(iteration) }
        return URL(string: origin.absoluteString + query + "#" + token)!
    }

    public var queueRequest: URLRequest { apiRequest("api/queue") }

    public var reviewsRequest: URLRequest { apiRequest("api/reviews") }

    private func apiRequest(_ path: String) -> URLRequest {
        var request = URLRequest(url: origin.appendingPathComponent(path), timeoutInterval: serverRequestTimeout)
        request.setValue(token, forHTTPHeaderField: "X-Review-Token")
        request.cachePolicy = .reloadIgnoringLocalCacheData
        return request
    }
}

public enum QueueReading: Sendable, Equatable {
    case queue(MergeQueue, ReviewServer)
    /// No server process is recorded or the recorded one exited.
    case serverStopped
    /// The server process runs, but its answer didn't arrive or didn't decode.
    case failed(String)
}

public func readQueue(of store: ReviewStore, session: URLSession = .shared) async -> QueueReading {
    guard let server = store.server() else { return .serverStopped }
    do {
        let (data, response) = try await session.data(for: server.queueRequest)
        guard (response as? HTTPURLResponse)?.statusCode == 200 else {
            return .failed("The review server answered \((response as? HTTPURLResponse)?.statusCode ?? 0)")
        }
        return .queue(try MergeQueue.decode(data), server)
    } catch is DecodingError {
        return .failed("The review server answered with a queue this app can't read.")
    } catch {
        return .failed("The review server is running but didn't answer: \(error.localizedDescription)")
    }
}

func processIsAlive(_ pid: pid_t) -> Bool {
    pid > 0 && (kill(pid, 0) == 0 || errno == EPERM)
}
