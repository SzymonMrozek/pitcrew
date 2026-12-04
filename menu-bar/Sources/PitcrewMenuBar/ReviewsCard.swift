import PitcrewMenuBarCore
import SwiftUI

/// Every review that hasn't merged, grouped by what it waits for, across each repository with a review server.
struct ReviewsCard: View {
    struct Repository: Identifiable {
        var store: ReviewStore
        /// Shown above the repository's reviews when there are several repositories.
        var title: String?
        var state: ReviewsState?

        var id: ReviewStore { store }
    }

    var repositories: [Repository]

    var body: some View {
        VStack(alignment: .leading, spacing: 14) {
            CardHeader(title: "Active reviews", updated: updated, trailing: summary)
            Divider()
            if repositories.isEmpty {
                Message(symbol: "magnifyingglass", text: "No review server found yet. Reviews show up once a review command runs in a repository.")
            }
            ForEach(repositories) { repository in
                if let title = repository.title {
                    Text(title).font(.system(size: 11, weight: .semibold)).foregroundStyle(.secondary).textCase(.uppercase)
                }
                content(repository.state)
            }
        }
    }

    private var updated: Date? {
        repositories.compactMap(\.state?.updated).max()
    }

    private var summary: String {
        let reviews = repositories.flatMap { $0.state?.reviews ?? [] }
        guard !reviews.isEmpty else { return repositories.contains { $0.state != nil } ? "None" : "" }
        let ready = reviews.filter { $0.state == .ready }.count
        let working = reviews.filter { $0.state == .working || $0.state == .answering }.count
        let parts = [ready > 0 ? "\(ready) ready" : nil, working > 0 ? "\(working) working" : nil].compactMap { $0 }
        return parts.isEmpty ? "\(reviews.count) open" : parts.joined(separator: " · ")
    }

    @ViewBuilder
    private func content(_ state: ReviewsState?) -> some View {
        switch state?.reading {
        case let .reviews(active, server):
            if active.reviews.isEmpty {
                Message(symbol: "checkmark.circle", text: "No active reviews.")
            } else {
                ForEach(Group.allCases, id: \.self) { group in
                    let reviews = active.reviews.filter { group.contains($0.state) }
                    if !reviews.isEmpty {
                        ListSection(title: group.title, count: reviews.count) {
                            ForEach(reviews) { review in
                                LinkRow(url: page(of: review, on: server)) {
                                    EntryRow(title: review.displayTitle, symbol: group.symbol, color: group.color,
                                             detail: detail(of: review), active: group == .working)
                                }
                            }
                        }
                    }
                }
            }
        case .serverStopped:
            Message(symbol: "pause.circle",
                    text: "The shared review server isn't running. It starts again with the next review command in this repository.")
        case .unsupported:
            Message(symbol: "arrow.up.circle",
                    text: "This review server predates active reviews. It upgrades with the next review command run from a checkout with local-review 0.24.0 or newer.")
        case let .failed(message):
            Message(symbol: "exclamationmark.triangle", text: message)
        case nil:
            EmptyView()
        }
    }

    /// A ready review opens on its new interaction; any other on the whole branch.
    private func page(of review: ActiveReviews.Review, on server: ReviewServer) -> URL {
        server.reviewPage(session: review.sessionId, iteration: review.state == .ready ? review.latest?.id : nil)
    }

    private func detail(of review: ActiveReviews.Review) -> String {
        let iteration = review.latest.map { "Iteration \($0.number ?? review.iterations)" }
        let parts: [String?] = switch review.state {
        case .ready:
            [review.latestAnswersReview ? "Answered your review" : iteration,
             Timestamp.parse(review.latest?.finishedAt).map { "finished \(Format.ago($0))" }, review.branch]
        case .working:
            [Timestamp.parse(review.pending?.startedAt).map { "Agent started \(Format.ago($0))" } ?? "Agent working", review.branch]
        case .answering:
            [Timestamp.parse(review.handoff?.sentAt).map { "Review sent \(Format.ago($0))" } ?? "Review sent", review.branch]
        case .merging:
            ["Approved", review.branch]
        case .attention:
            [(review.merge?.status == "blocked" ? review.merge?.summary : review.handoff?.summary)?.firstLine ?? review.branch]
        case .open, .unknown:
            [iteration, openComments(review), review.branch]
        }
        return parts.compactMap { $0 }.joined(separator: " · ")
    }

    private func openComments(_ review: ActiveReviews.Review) -> String? {
        guard let count = review.openComments, count > 0 else { return nil }
        return count == 1 ? "1 open comment" : "\(count) open comments"
    }

    /// The card's sections, in the order they show.
    enum Group: CaseIterable {
        case ready, attention, working, merging, open

        func contains(_ state: ActiveReviews.Review.State) -> Bool {
            switch self {
            case .ready: state == .ready
            case .attention: state == .attention
            case .working: state == .working || state == .answering
            case .merging: state == .merging
            case .open: state == .open || state == .unknown
            }
        }

        var title: String {
            switch self {
            case .ready: "Ready for review"
            case .attention: "Needs attention"
            case .working: "Agent working"
            case .merging: "In merge queue"
            case .open: "Waiting for you"
            }
        }

        var symbol: String {
            switch self {
            case .ready: "sparkles"
            case .attention: "exclamationmark.circle.fill"
            case .working: "ellipsis.circle.fill"
            case .merging: "arrow.triangle.merge"
            case .open: "eye.circle"
            }
        }

        var color: Color {
            switch self {
            case .ready: .accentColor
            case .attention: .red
            case .working: .orange
            case .merging: .secondary
            case .open: .secondary
            }
        }
    }
}

private extension String {
    var firstLine: String? {
        split(separator: "\n").first.map { $0.trimmingCharacters(in: .whitespaces) }.flatMap { $0.isEmpty ? nil : $0 }
    }
}
