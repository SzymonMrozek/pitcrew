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
                CardHeader(title: "\(title) merge queue", updated: state?.updated, trailing: summary(queue))
                Divider()
                pending(queue, server)
                attention(queue, server)
                recent(queue, server)
                if let push = queue.push?.summary {
                    Message(symbol: "arrow.up.circle", text: push)
                }
            case .serverStopped:
                CardHeader(title: "\(title) merge queue", updated: state?.updated, trailing: "Server stopped")
                Message(
                    symbol: "pause.circle",
                    text: "The shared review server isn't running. It starts again with the next review command in this repository."
                )
            case let .failed(message):
                CardHeader(title: "\(title) merge queue", updated: state?.updated, trailing: "Unavailable")
                Message(symbol: "exclamationmark.triangle", text: message)
            case nil:
                CardHeader(title: "\(title) merge queue", updated: nil, trailing: "")
            }
        }
    }

    private func summary(_ queue: MergeQueue) -> String {
        if queue.pending.isEmpty { return queue.attention.isEmpty ? "Empty" : "\(queue.attention.count) blocked" }
        return "\(queue.pending.count) pending"
    }

    @ViewBuilder
    private func pending(_ queue: MergeQueue, _ server: ReviewServer) -> some View {
        if queue.pending.isEmpty {
            Message(symbol: "checkmark.circle", text: "Queue is empty.")
        } else {
            ListSection(title: "Current queue", count: queue.pending.count) {
                ForEach(queue.pending) { entry in
                    LinkRow(url: server.reviewPage(for: entry)) {
                        EntryRow(entry: entry, symbol: symbol(for: entry), color: entry.isActive ? .accentColor : .secondary,
                                 detail: detail(for: entry))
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
                        EntryRow(entry: entry, symbol: "exclamationmark.circle.fill", color: .red,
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
                        EntryRow(entry: entry, symbol: "checkmark.circle.fill", color: .green,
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
        default: entry.position.map { $0 <= 50 ? "\($0).circle" : "circle" } ?? "circle"
        }
    }

    private func detail(for entry: MergeQueue.Entry) -> String {
        let requested = Timestamp.parse(entry.requestedAt).map { "approved \(Format.ago($0))" }
        return [entry.phaseLabel, entry.branch, requested].compactMap { $0 }.joined(separator: " · ")
    }
}

private struct EntryRow: View {
    var entry: MergeQueue.Entry
    var symbol: String
    var color: Color
    var detail: String

    var body: some View {
        HStack(alignment: .firstTextBaseline, spacing: 8) {
            Image(systemName: symbol)
                .foregroundStyle(color)
                .font(.system(size: 12))
                .frame(width: 14)
                .symbolEffect(.pulse, isActive: entry.isActive)
            VStack(alignment: .leading, spacing: 2) {
                Text(entry.displayTitle).font(.system(size: 12, weight: .medium)).lineLimit(1).truncationMode(.tail)
                Text(detail).font(.system(size: 11)).foregroundStyle(.secondary).lineLimit(1).help(detail)
            }
            Spacer(minLength: 0)
        }
        .help(entry.displayTitle)
    }
}

private extension String {
    var nonBlank: String? { trimmingCharacters(in: .whitespacesAndNewlines).isEmpty ? nil : self }
}
