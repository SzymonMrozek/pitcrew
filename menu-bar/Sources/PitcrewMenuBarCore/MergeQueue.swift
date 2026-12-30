import Foundation

/// local-review's `/api/queue` answer, the same JSON `review --queue` prints.
public struct MergeQueue: Decodable, Sendable, Equatable {
    public struct Entry: Decodable, Sendable, Equatable, Identifiable {
        public var id: String
        public var branch: String?
        public var target: String?
        public var repo: String?
        public var requestedAt: String?
        public var finishedAt: String?
        public var title: String?
        public var sessionId: String?
        public var status: String
        public var phase: String
        public var provider: String?
        public var summary: String?
        public var position: Int?

        public var displayTitle: String {
            if let title, !title.isEmpty { return title }
            return branch ?? id
        }

        /// The queue page's label for each phase.
        public var phaseLabel: String {
            switch phase {
            case "waiting": "Waiting to be prepared"
            case "preparing": "Preparing"
            case "ready": "Ready · #\(position ?? 0)"
            case "stopped": "Merge stopped · agent fixing it"
            case "batching": "Validating batch"
            case "merging": "Validating & merging"
            case "merged": "Merged"
            case "blocked": "Needs attention"
            default: phase
            }
        }

        public var isActive: Bool { phase != "waiting" && (status == "pending" || status == "working") }
    }

    public struct Push: Decodable, Sendable, Equatable {
        public var status: String
        public var target: String?
        public var remote: String?
        public var branch: String?
        public var after: String?
        public var afterTitle: String?
        public var finishedAt: String?
        /// Why a due push has not gone out yet: the target's check has not passed.
        public var waitingFor: String?

        public var summary: String? {
            let destination = [target, [remote, branch].compactMap { $0 }.joined(separator: "/")]
                .compactMap { $0 }.filter { !$0.isEmpty }.joined(separator: " to ")
            switch status {
            case "scheduled":
                if waitingFor != nil { return "Pushes \(destination) as soon as its check passes" }
                if let afterTitle { return "Pushes \(destination) after \(afterTitle) leaves the queue" }
                return "Pushes \(destination) once the queue is empty"
            case "pushing": return "Pushing \(destination)…"
            case "failed": return "Push of \(destination) failed"
            default: return nil
            }
        }
    }

    /// What the repository's own check says about the target's latest commit, which is pushed only once it passed.
    public struct TargetCheck: Decodable, Sendable, Equatable {
        public var target: String
        public var commit: String
        public var status: String
        public var summary: String

        public var failed: Bool { status != "passed" && status != "running" }
        public var headline: String { summary.split(separator: "\n").first.map(String.init) ?? "\(target)'s check \(status)" }
    }

    public struct Tool: Decodable, Sendable, Equatable {
        public var title: String?
    }

    public var pending: [Entry]
    public var attention: [Entry]
    public var recent: [Entry]
    public var current: String?
    public var push: Push?
    public var targetCheck: TargetCheck?
    public var tool: Tool?

    /// A review to name on the queue page: the first approval in the queue, else the latest one.
    public var anyReview: String? {
        (pending + attention + recent).lazy.compactMap(\.sessionId).first
    }

    public static func decode(_ data: Data) throws -> MergeQueue {
        try JSONDecoder().decode(MergeQueue.self, from: data)
    }
}

public enum Timestamp {
    nonisolated(unsafe) private static let fractional: ISO8601DateFormatter = {
        let formatter = ISO8601DateFormatter()
        formatter.formatOptions = [.withInternetDateTime, .withFractionalSeconds]
        return formatter
    }()

    nonisolated(unsafe) private static let whole = ISO8601DateFormatter()

    /// Python's `isoformat()` writes microseconds, which ISO8601DateFormatter refuses beyond milliseconds.
    public static func parse(_ text: String?) -> Date? {
        guard let text else { return nil }
        if let date = whole.date(from: text) { return date }
        let trimmed = text.replacingOccurrences(of: #"(\.\d{3})\d+"#, with: "$1", options: .regularExpression)
        return fractional.date(from: trimmed)
    }
}
