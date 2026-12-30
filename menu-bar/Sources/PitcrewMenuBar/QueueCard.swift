import PitcrewMenuBarCore
import SwiftUI

struct QueueCard: View {
    var title: String
    var state: QueueState?

    static let recentLimit = 3

    var body: some View {
        VStack(alignment: .leading, spacing: 14) {
            switch state?.reading {
            case let .queue(queue, server):
                CardHeader(title: title, updated: state?.updated, trailing: summary(queue))
                Divider()
                targetCheck(queue, server)
                pending(queue, server)
                attention(queue, server)
                recent(queue, server)
                if let push = queue.push?.summary {
                    Message(symbol: "arrow.up.circle", text: push)
                }
            case .serverStopped:
                CardHeader(title: title, updated: state?.updated, trailing: "Server stopped")
                Message(
                    symbol: "pause.circle",
                    text: "The shared review server isn't running. It starts again with the next review command in this repository."
                )
            case let .failed(message):
                CardHeader(title: title, updated: state?.updated, trailing: "Unavailable")
                Message(symbol: "exclamationmark.triangle", text: message)
            case nil:
                CardHeader(title: title, updated: nil, trailing: "")
            }
        }
    }

    private func summary(_ queue: MergeQueue) -> String {
        if queue.pending.isEmpty { return queue.attention.isEmpty ? "Empty" : "\(queue.attention.count) blocked" }
        return "\(queue.pending.count) pending"
    }

    @ViewBuilder
    private func targetCheck(_ queue: MergeQueue, _ server: ReviewServer) -> some View {
        if let check = queue.targetCheck {
            if check.failed {
                LinkRow(url: server.queuePage(review: queue.anyReview)) {
                    EntryRow(title: "\(check.target) can't be pushed", symbol: "exclamationmark.triangle.fill", color: .red, detail: check.headline)
                }
            } else {
                Message(symbol: check.status == "passed" ? "checkmark.seal" : "clock", text: check.headline)
            }
        }
    }

    @ViewBuilder
    private func pending(_ queue: MergeQueue, _ server: ReviewServer) -> some View {
        if queue.pending.isEmpty {
            Message(symbol: "checkmark.circle", text: "Queue is empty.")
        } else {
            ListSection(title: "Current queue", count: queue.pending.count) {
                ForEach(queue.pending) { entry in
                    LinkRow(url: server.reviewPage(for: entry)) {
                        EntryRow(title: entry.displayTitle, symbol: symbol(for: entry), color: entry.isActive ? .accentColor : .secondary,
                                 detail: detail(for: entry), active: entry.isActive)
                    }
                }
            }
        }
    }

    @ViewBuilder
    private func attention(_ queue: MergeQueue, _ server: ReviewServer) -> some View {
        if !queue.attention.isEmpty {
            ListSection(title: "Needs attention", count: queue.attention.count) {
                ForEach(queue.attention) { entry in
                    LinkRow(url: server.reviewPage(for: entry)) {
                        EntryRow(title: entry.displayTitle, symbol: "exclamationmark.circle.fill", color: .red,
                                 detail: entry.summary?.nonBlank ?? entry.branch ?? "")
                    }
                }
            }
        }
    }

    @ViewBuilder
    private func recent(_ queue: MergeQueue, _ server: ReviewServer) -> some View {
        if !queue.recent.isEmpty {
            ListSection(title: "Recently merged", count: nil) {
                ForEach(queue.recent.prefix(Self.recentLimit)) { entry in
                    LinkRow(url: server.reviewPage(for: entry)) {
                        EntryRow(title: entry.displayTitle, symbol: "checkmark.circle.fill", color: .green,
                                 detail: "merged \(Format.ago(Timestamp.parse(entry.finishedAt)))")
                    }
                }
            }
        }
    }

    private func symbol(for entry: MergeQueue.Entry) -> String {
        switch entry.phase {
        case "merging": "arrow.triangle.merge"
        case "batching": "square.stack.3d.up.fill"
        case "preparing": "hammer.fill"
        case "stopped": "exclamationmark.triangle"
        default: entry.position.map { $0 <= 50 ? "\($0).circle" : "circle" } ?? "circle"
        }
    }

    private func detail(for entry: MergeQueue.Entry) -> String {
        let requested = Timestamp.parse(entry.requestedAt).map { "approved \(Format.ago($0))" }
        return [entry.phaseLabel, entry.branch, requested].compactMap { $0 }.joined(separator: " · ")
    }
}

private extension String {
    var nonBlank: String? { trimmingCharacters(in: .whitespacesAndNewlines).isEmpty ? nil : self }
}
