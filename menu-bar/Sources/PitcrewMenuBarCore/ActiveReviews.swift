import Foundation

/// local-review's `/api/reviews` answer: every review whose worktree still has its branch and that hasn't merged.
public struct ActiveReviews: Decodable, Sendable, Equatable {
    public struct Review: Decodable, Sendable, Equatable, Identifiable {
        public enum State: String, Decodable, Sendable {
            /// The agent has an interaction open.
            case working
            /// A review sent from the page is on its way to the agent.
            case answering
            /// The latest interaction finished and no review page was active since.
            case ready
            /// The latest interaction was looked at; the review waits for the person.
            case open
            /// An approval waits or merges in the queue.
            case merging
            /// The approval or the review sent to the agent failed.
            case attention
            case unknown

            public init(from decoder: Decoder) throws {
                self = State(rawValue: try decoder.singleValueContainer().decode(String.self)) ?? .unknown
            }
        }

        public struct Iteration: Decodable, Sendable, Equatable {
            public var id: String
            public var number: Int?
            public var summary: String?
            public var startedAt: String?
            public var finishedAt: String?
            /// Whether the interaction began after a review sent from the page and before any other interaction.
            public var answersReview: Bool?
        }

        public struct Pending: Decodable, Sendable, Equatable {
            public var id: String
            public var request: String?
            public var startedAt: String?
        }

        public struct Handoff: Decodable, Sendable, Equatable {
            public var id: String
            public var status: String
            public var sentAt: String?
            public var finishedAt: String?
            public var summary: String?
        }

        public struct Merge: Decodable, Sendable, Equatable {
            public var id: String
            public var status: String
            public var summary: String?
        }

        public var sessionId: String
        public var branch: String
        public var target: String?
        public var repo: String?
        public var title: String?
        public var provider: String?
        public var state: State
        public var iterations: Int
        public var latest: Iteration?
        public var pending: Pending?
        public var handoff: Handoff?
        public var merge: Merge?
        public var openComments: Int?
        public var activityAt: String?

        public var id: String { sessionId }

        public var displayTitle: String {
            if let title, !title.isEmpty { return title }
            return branch
        }

        /// Whether the latest interaction answers a review sent from the page rather than a request typed in the chat.
        public var latestAnswersReview: Bool { latest?.answersReview ?? false }
    }

    public var reviews: [Review]

    public static func decode(_ data: Data) throws -> ActiveReviews {
        try JSONDecoder().decode(ActiveReviews.self, from: data)
    }
}

public enum ReviewsReading: Sendable, Equatable {
    case reviews(ActiveReviews, ReviewServer)
    /// No server process is recorded or the recorded one exited.
    case serverStopped
    /// The running server predates `/api/reviews`.
    case unsupported
    /// The server process runs, but its answer didn't arrive or didn't decode.
    case failed(String)
}

public func readReviews(of store: ReviewStore, session: URLSession = .shared) async -> ReviewsReading {
    guard let server = store.server() else { return .serverStopped }
    do {
        let (data, response) = try await session.data(for: server.reviewsRequest)
        let status = (response as? HTTPURLResponse)?.statusCode ?? 0
        if status == 400 || status == 404 { return .unsupported }
        guard status == 200 else { return .failed("The review server answered \(status)") }
        return .reviews(try ActiveReviews.decode(data), server)
    } catch is DecodingError {
        return .failed("The review server answered with reviews this app can't read.")
    } catch {
        return .failed("The review server is running but didn't answer: \(error.localizedDescription)")
    }
}

/// A notification to post when a review's agent finished an interaction nobody has looked at yet.
public struct ReviewNotification: Sendable, Equatable {
    /// Identifies the interaction, so it is posted once even across launches.
    public var key: String
    public var review: ActiveReviews.Review
    public var iteration: ActiveReviews.Review.Iteration

    /// What to post for `reviews`: ready interactions that finished after `since` and aren't in `notified`.
    public static func due(in reviews: [ActiveReviews.Review], since: Date, notified: Set<String>) -> [ReviewNotification] {
        reviews.compactMap { review in
            guard review.state == .ready, let latest = review.latest,
                  let finished = Timestamp.parse(latest.finishedAt), finished > since else { return nil }
            let key = "\(review.sessionId)/iteration/\(latest.id)"
            return notified.contains(key) ? nil : ReviewNotification(key: key, review: review, iteration: latest)
        }
    }

    public var title: String {
        review.latestAnswersReview ? "Agent answered your review" : "New iteration ready to review"
    }

    public var body: String {
        let summary = iteration.summary?.split(separator: "\n").first.map(String.init)
        return [review.displayTitle, summary].compactMap { $0 }.filter { !$0.isEmpty }.joined(separator: "\n")
    }
}
