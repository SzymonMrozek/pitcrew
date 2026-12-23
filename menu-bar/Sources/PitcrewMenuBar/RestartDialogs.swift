import AppKit
import PitcrewMenuBarCore

/// The alerts around Prepare for restart and Resume after restart: a confirmation before agents are messaged, and
/// what each agent was told afterwards.
@MainActor
enum RestartDialogs {
    static func prepare(_ monitor: Monitor) {
        let working = monitor.workingReviews
        let merging = monitor.stores.flatMap { monitor.reviews[$0]?.reviews ?? [] }.filter { $0.state == .merging }
        let alert = NSAlert()
        if working.isEmpty {
            alert.messageText = "Check for working agents and pause them?"
            alert.informativeText = "The menu shows no agent working right now, but it may not have read a review that just "
                + "started or whose server stopped. Pitcrew checks every repository and pauses any agent it finds."
                + mergingNote(merging)
        } else {
            alert.messageText = working.count == 1 ? "Pause 1 working agent for a restart?"
                : "Pause \(working.count) working agents for a restart?"
            alert.informativeText = bulleted(working.map(title)) + "\n\nEach stops at a safe point and leaves a note of what remains. "
                + "A Claude session gets the notice after its next tool call. After the restart, Resume after restart "
                + "starts the review servers and asks each of them to continue." + mergingNote(merging)
        }
        alert.addButton(withTitle: "Pause Agents")
        alert.addButton(withTitle: "Cancel")
        guard show(alert) == .alertFirstButtonReturn else { return }
        Task {
            report(await monitor.restart(.prepare), action: .prepare)
        }
    }

    static func resume(_ monitor: Monitor) {
        Task {
            report(await monitor.restart(.resume), action: .resume)
        }
    }

    private static func report(_ result: (reviews: [(store: ReviewStore, result: Result<RestartReport, RestartRunner.Failure>)],
                                          inboxes: [InboxStart]), action: RestartAction) {
        let (outcomes, inboxes) = result
        guard !outcomes.isEmpty || !inboxes.isEmpty else { return }
        var lines: [String] = []
        var failed = false
        for (store, result) in outcomes {
            let name = outcomes.count > 1 ? "\(store.repositoryName): " : ""
            switch result {
            case let .failure(failure):
                failed = true
                lines.append(name + failure.message)
            case let .success(report):
                let sessions = report.restart?.sessions ?? []
                if action == .resume {
                    lines.append(name + (report.server.map { "The review server runs at \($0)." } ?? "The review server runs."))
                }
                if sessions.isEmpty {
                    lines.append(name + (action == .prepare ? "No agent was working." : "No paused agents are waiting to continue."))
                }
                for session in sessions {
                    let delivery = action == .prepare ? session.pause : session.resume
                    failed = failed || ["failed", "unreachable"].contains(delivery?.status)
                    lines.append("• \(session.displayTitle): \(delivery?.summary ?? delivery?.status ?? "not sent")")
                }
                if let merging = report.merging, !merging.isEmpty {
                    lines.append(name + "Still merging: " + merging.joined(separator: ", "))
                }
            }
        }
        for (store, result) in inboxes {
            let name = inboxes.count > 1 ? "\(store.repositoryName): " : ""
            switch result {
            case let .failure(failure):
                failed = true
                lines.append(name + failure.message)
            case .success:
                lines.append(name + "The inbox server runs again.")
            }
        }
        lines.append(action == .prepare
            ? "\nChoose Prepare for restart again to see which agents have read the notice."
            : "\nChoose Resume after restart again to retry the ones that failed.")
        let alert = NSAlert()
        alert.alertStyle = failed ? .warning : .informational
        alert.messageText = switch (action, failed) {
        case (.prepare, false): "Agents asked to pause"
        case (.prepare, true): "Some agents could not be asked to pause"
        case (.resume, false): "Agents asked to continue"
        case (.resume, true): "Not everything could be resumed"
        }
        alert.informativeText = lines.joined(separator: "\n")
        show(alert)
    }

    private static func title(_ review: ActiveReviews.Review) -> String {
        if let title = review.title, !title.isEmpty { return title }
        return review.branch
    }

    private static func bulleted(_ items: [String]) -> String {
        items.prefix(12).map { "• \($0)" }.joined(separator: "\n") + (items.count > 12 ? "\n• and \(items.count - 12) more" : "")
    }

    private static func mergingNote(_ merging: [ActiveReviews.Review]) -> String {
        guard !merging.isEmpty else { return "" }
        return "\n\nStill merging, which a restart interrupts:\n" + bulleted(merging.map(title))
    }

    @discardableResult
    private static func show(_ alert: NSAlert) -> NSApplication.ModalResponse {
        NSApp.activate(ignoringOtherApps: true)
        return alert.runModal()
    }
}
