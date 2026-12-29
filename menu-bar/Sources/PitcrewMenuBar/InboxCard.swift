import PitcrewMenuBarCore
import SwiftUI

/// One repository's inbox at a glance: what waits for the person, what is in review, what agents work on, and the
/// best-scored items ready to start. A row opens the item on the inbox page.
struct InboxCard: View {
    var title: String
    var state: InboxState?
    var startFailure: String?

    var body: some View {
        VStack(alignment: .leading, spacing: 14) {
            CardHeader(title: title, updated: state?.updated, trailing: trailing)
            Divider()
            content
        }
    }

    private var trailing: String {
        guard let summary = state?.reading.summary else { return "" }
        return summary.auto ? "Auto-start on" : "Auto-start off"
    }

    @ViewBuilder
    private var content: some View {
        switch state?.reading {
        case let .summary(summary, server):
            ForEach(summary.sourceErrors, id: \.name) { source in
                Message(symbol: "exclamationmark.triangle", text: "\(Self.sourceName(source.name)) can't be read: \(source.error)")
            }
            if summary.groups.allSatisfy({ $0.count == 0 }) {
                Message(symbol: "checkmark.circle", text: "Nothing in the inbox.")
            }
            ForEach(Section.allCases, id: \.self) { section in
                if let group = summary.group(section.key), group.count > 0 {
                    ListSection(title: section.title, count: group.count) {
                        ForEach(group.items) { item in
                            LinkRow(url: server.page(item: item.id)) {
                                EntryRow(title: item.title, symbol: Self.symbol(of: item), color: Self.color(of: item),
                                         detail: Self.detail(of: item), active: section == .working)
                            }
                        }
                        if group.count > group.items.count {
                            Text("\(group.count - group.items.count) more on the inbox page")
                                .font(.system(size: 11)).foregroundStyle(.secondary)
                        }
                    }
                }
            }
        case .serverStopped:
            Message(symbol: "pause.circle", text: Self.stoppedText(startFailure: startFailure, canStart: state?.canStart == true))
        case .unsupported:
            Message(symbol: "arrow.up.circle", text: "This inbox server predates the menu bar summary. Restart it from a checkout with the newer inbox.")
        case let .failed(message):
            Message(symbol: "exclamationmark.triangle", text: message)
        case nil:
            EmptyView()
        }
    }

    static func stoppedText(startFailure: String?, canStart: Bool) -> String {
        if let startFailure { return "The inbox server didn't start. \(startFailure)" }
        return canStart ? "The inbox server isn't running. Resume after restart starts it."
            : "The inbox server isn't running. Start it once with inbox/server.py start; after that Pitcrew starts it."
    }

    /// The card's sections, in the page's order.
    enum Section: CaseIterable {
        case needsYou, review, working, ready

        var key: String {
            switch self {
            case .needsYou: "needs-you"
            case .review: "review"
            case .working: "working"
            case .ready: "ready"
            }
        }

        var title: String {
            switch self {
            case .needsYou: "Needs you"
            case .review: "In review"
            case .working: "Agent working"
            case .ready: "Ready to start"
            }
        }
    }

    static func symbol(of item: InboxSummary.Item) -> String {
        switch item.state {
        case "plan-ready": "doc.text.magnifyingglass"
        case "needs-you": "questionmark.circle.fill"
        case "split": "square.split.2x1"
        case "failed": "exclamationmark.circle.fill"
        case "covered": "checkmark.circle"
        case "in-review": "eye.circle"
        case "planning", "implementing", "replying", "triaging": "ellipsis.circle.fill"
        case "new": "circle.dashed"
        default: "circle"
        }
    }

    static func color(of item: InboxSummary.Item) -> Color {
        switch item.state {
        case "failed": .red
        case "plan-ready", "needs-you", "split": .accentColor
        case "planning", "implementing", "replying", "triaging": .orange
        default: .secondary
        }
    }

    /// "Plan ready to approve · claude/inbox-…", "Building · 12m · claude/inbox-…", "Ready · 80%": the elapsed time
    /// comes before the branch, which the row truncates.
    static func detail(of item: InboxSummary.Item, now: Date = Date()) -> String {
        var parts = [item.label]
        if ["planning", "implementing", "replying", "triaging"].contains(item.state), let since = Timestamp.parse(item.since) {
            parts.append(Format.duration(now.timeIntervalSince(since)))
        }
        if let detail = item.detail, !detail.isEmpty { parts.append(detail) }
        if item.state == "ready", let score = item.score { parts.append("\(Int((score * 100).rounded()))%") }
        if item.state == "failed" || item.state == "needs-you" { parts.removeFirst() }
        return parts.joined(separator: " · ")
    }

    static func sourceName(_ name: String) -> String {
        switch name {
        case "sentry": "Sentry"
        case "superwhisper": "Meeting notes"
        case "gitlab": "GitLab"
        default: name
        }
    }
}
