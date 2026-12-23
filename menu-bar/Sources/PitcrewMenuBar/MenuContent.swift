import AppKit
import PitcrewMenuBarCore
import ServiceManagement
import SwiftUI

struct MenuContent: View {
    @Bindable var monitor: Monitor
    @State private var launchAtLogin = SMAppService.mainApp.status == .enabled
    @Environment(\.rendersStatically) private var rendersStatically
    @State private var windowIsOpen: Bool?
    @State private var openHeight: CGFloat?

    static let cardHeight: CGFloat = 440
    static let width: CGFloat = 340

    /// The menu's window stays alive after it closes, and SwiftUI kept laying out and drawing the menu in it on every
    /// poll. While the window is closed the menu gives way to an empty view of the same size that reads nothing.
    var body: some View {
        Group {
            if windowIsOpen != false || rendersStatically || openHeight == nil {
                menu.background(GeometryReader { proxy in
                    Color.clear
                        .onAppear { openHeight = proxy.size.height }
                        .onChange(of: proxy.size.height) { openHeight = $1 }
                })
            } else {
                Color.clear.frame(width: Self.width, height: openHeight)
            }
        }
        .background {
            if !rendersStatically {
                MenuWindowObserver { open in
                    windowIsOpen = open
                    if let open { monitor.menuDidChange(open: open) }
                }
            }
        }
    }

    private var menu: some View {
        VStack(alignment: .leading, spacing: 0) {
            TabSwitcher(monitor: monitor)
                .padding(.horizontal, 10)
                .padding(.top, 10)
                .padding(.bottom, 8)
            Divider().padding(.horizontal, 14)
            cardViewport
            Divider().padding(.horizontal, 14)
            VStack(spacing: 0) {
                MenuRow(title: "Open inbox", systemImage: "tray", shortcut: "⌘I") {
                    if let inboxPage = monitor.inboxPage { NSWorkspace.shared.open(inboxPage) }
                }
                .keyboardShortcut("i")
                .disabled(monitor.inboxPage == nil)
                MenuRow(title: "Open merge queue", systemImage: "arrow.up.forward.app") {
                    if let queuePage { NSWorkspace.shared.open(queuePage) }
                }
                .disabled(queuePage == nil)
                MenuRow(title: "Refresh", systemImage: "arrow.clockwise", shortcut: "⌘R") { monitor.refreshNow() }
                    .keyboardShortcut("r")
                MenuRow(title: monitor.restartAction == .prepare ? "Preparing for restart…" : "Prepare for restart…",
                        systemImage: "pause.circle") { RestartDialogs.prepare(monitor) }
                    .disabled(monitor.restartAction != nil || monitor.restartableStores.isEmpty)
                MenuRow(title: monitor.restartAction == .resume ? "Resuming after restart…" : "Resume after restart",
                        systemImage: "play.circle") { RestartDialogs.resume(monitor) }
                    .disabled(monitor.restartAction != nil || !monitor.canResume)
            }
            .padding(.horizontal, 6)
            .padding(.vertical, 5)
            Divider().padding(.horizontal, 14)
            VStack(spacing: 0) {
                MenuRow(title: monitor.notificationsOff ? "Turn on notifications…" : "Notification settings…",
                        systemImage: monitor.notificationsOff ? "bell.slash" : "bell") { ReviewNotifier.openSettings() }
                MenuRow(title: "Launch at login", checked: launchAtLogin) { toggleLaunchAtLogin() }
                MenuRow(title: "Quit Pitcrew", shortcut: "⌘Q") { NSApp.terminate(nil) }
                    .keyboardShortcut("q")
            }
            .padding(.horizontal, 6)
            .padding(.vertical, 5)
        }
        .frame(width: Self.width)
    }

    /// The selected repository's queue page; the row stays on every tab, disabled without one, so the menu keeps its size.
    private var queuePage: URL? {
        guard case let .queue(store) = monitor.selection, let state = monitor.queues[store], let server = state.server else {
            return nil
        }
        return server.queuePage(review: state.queue?.anyReview)
    }

    /// Every tab shows its card in the same fixed height, scrolling what doesn't fit: the window then keeps one size
    /// while lists grow and shrink between polls and when switching tabs, instead of resizing under the pointer.
    @ViewBuilder
    private var cardViewport: some View {
        let content = card
            .padding(.horizontal, 14)
            .padding(.vertical, 12)
            .frame(maxWidth: .infinity, alignment: .leading)
        if rendersStatically {
            content.frame(minHeight: Self.cardHeight, alignment: .top)
        } else {
            ScrollView(.vertical) { content }
                .frame(height: Self.cardHeight)
                .id(monitor.selection)
        }
    }

    @ViewBuilder
    private var card: some View {
        switch monitor.selection {
        case .broker:
            BrokerCard(reading: monitor.broker, updated: monitor.brokerUpdated)
        case .reviews:
            ReviewsCard(repositories: monitor.stores.map { store in
                ReviewsCard.Repository(store: store, title: monitor.stores.count > 1 ? monitor.title(of: store) : nil,
                                       state: monitor.reviews[store])
            })
        case let .inbox(store):
            InboxCard(title: monitor.tabTitle(of: store), state: monitor.inboxes[store],
                      startFailure: monitor.inboxStartFailures[store])
        case let .queue(store):
            QueueCard(title: monitor.stores.count > 1 ? "Merge queue · \(monitor.title(of: store))" : "Merge queue",
                      state: monitor.queues[store])
        }
    }

    private func toggleLaunchAtLogin() {
        do {
            if launchAtLogin {
                try SMAppService.mainApp.unregister()
            } else {
                try SMAppService.mainApp.register()
            }
        } catch {
            NSSound.beep()
        }
        launchAtLogin = SMAppService.mainApp.status == .enabled
    }
}

/// Reports whether the window holding it is on screen: nil outside a window, true from when the window becomes key,
/// which happens before its first frame, until it resigns key and leaves the screen.
private struct MenuWindowObserver: NSViewRepresentable {
    var onChange: (Bool?) -> Void

    func makeNSView(context: Context) -> ObservingView {
        let view = ObservingView()
        view.onChange = onChange
        return view
    }

    func updateNSView(_ view: ObservingView, context: Context) {
        view.onChange = onChange
    }

    final class ObservingView: NSView {
        var onChange: ((Bool?) -> Void)?
        private var observers: [NSObjectProtocol] = []
        private var reported: Bool??

        override func viewDidMoveToWindow() {
            super.viewDidMoveToWindow()
            observers.forEach(NotificationCenter.default.removeObserver)
            observers = []
            if let window {
                let names: [Notification.Name] = [
                    NSWindow.didBecomeKeyNotification, NSWindow.didResignKeyNotification,
                    NSWindow.didChangeOcclusionStateNotification, NSWindow.willCloseNotification,
                ]
                observers = names.map { name in
                    NotificationCenter.default.addObserver(forName: name, object: window, queue: .main) { [weak self] _ in
                        MainActor.assumeIsolated { self?.report(deferred: false) }
                    }
                }
            }
            report(deferred: true)
        }

        /// A key change arrives before the window's next frame, so it applies at once; moving into a window happens
        /// while SwiftUI updates its views, so that report reads the window once the update has ended.
        private func report(deferred: Bool) {
            if deferred {
                DispatchQueue.main.async { [weak self] in self?.report(deferred: false) }
                return
            }
            let open: Bool? = window.map { window in
                window.isVisible && (window.isKeyWindow || window.occlusionState.contains(.visible))
            }
            guard reported != .some(open) else { return }
            reported = .some(open)
            onChange?(open)
        }
    }
}

extension EnvironmentValues {
    /// Set by `--render`: `ImageRenderer` can't draw a `ScrollView`, so the card is drawn whole, at least as tall as the area.
    @Entry var rendersStatically = false
}

/// CodexBar's provider switcher: one button per source, each with a small live indicator below its title.
private struct TabSwitcher: View {
    @Bindable var monitor: Monitor

    var body: some View {
        HStack(spacing: 4) {
            ForEach(monitor.tabs, id: \.self) { tab in
                TabButton(
                    title: title(tab),
                    systemImage: systemImage(tab),
                    selected: monitor.selection == tab,
                    indicator: indicator(tab)
                ) {
                    monitor.selection = tab
                }
            }
        }
    }

    private func title(_ tab: Tab) -> String {
        switch tab {
        case .broker: "Broker"
        case .reviews: "Reviews"
        case let .inbox(store): monitor.tabTitle(of: store)
        case let .queue(store): monitor.tabTitle(of: store)
        }
    }

    private func systemImage(_ tab: Tab) -> String {
        switch tab {
        case .broker: "cpu"
        case .reviews: "text.bubble"
        case .inbox: "tray"
        case .queue: "arrow.triangle.merge"
        }
    }

    private func indicator(_ tab: Tab) -> TabButton.Indicator {
        switch tab {
        case .broker:
            return .meter(monitor.brokerStatus.flatMap(Utilization.init).map(\.busyFraction) ?? 0)
        case .reviews:
            let counts = monitor.reviewCounts
            return .dots([(.red, counts.attention, 3), (.accentColor, counts.ready, 4), (.orange, counts.working, 3)])
        case let .inbox(store):
            let summary = monitor.inboxes[store]?.reading.summary
            let failed = (summary?.failed ?? 0) + (summary?.sourceErrors.count ?? 0)
            return .dots([(.red, failed, 3), (.accentColor, (summary?.count("needs-you") ?? 0) - (summary?.failed ?? 0), 4),
                          (.orange, summary?.count("working") ?? 0, 3)])
        case let .queue(store):
            let queue = monitor.queues[store]?.queue
            return .dots([(.red, queue?.attention.count ?? 0, 4), (.accentColor, queue?.pending.count ?? 0, 6)])
        }
    }
}

private struct TabButton: View {
    enum Indicator {
        case meter(Double)
        /// Up to `limit` dots of each colour, for `count` items.
        case dots([(color: Color, count: Int, limit: Int)])
    }

    var title: String
    var systemImage: String
    var selected: Bool
    var indicator: Indicator
    var action: () -> Void

    var body: some View {
        Button(action: action) {
            VStack(spacing: 3) {
                Image(systemName: systemImage).font(.system(size: 12))
                Text(title).font(.system(size: 11)).lineLimit(1)
                indicatorView
                    .frame(height: 3)
                    .padding(.horizontal, 8)
                    .padding(.top, 1)
            }
            .padding(.vertical, 5)
            .frame(maxWidth: .infinity)
            .foregroundStyle(selected ? .white : .primary)
            .background(RoundedRectangle(cornerRadius: 7).fill(selected ? Color.accentColor : .clear))
            .contentShape(Rectangle())
        }
        .buttonStyle(.plain)
    }

    @ViewBuilder
    private var indicatorView: some View {
        switch indicator {
        case let .meter(fraction):
            Meter(fraction, color: selected ? .white : .accentColor).height(3)
        case let .dots(kinds):
            HStack(spacing: 3) {
                ForEach(Array(kinds.enumerated()), id: \.offset) { _, kind in
                    ForEach(0..<min(kind.count, kind.limit), id: \.self) { _ in
                        Capsule().fill(selected ? Color.white : kind.color).frame(width: 8)
                    }
                }
                if kinds.allSatisfy({ $0.count == 0 }) {
                    Capsule().fill(selected ? Color.white.opacity(0.4) : Color.primary.opacity(0.15)).frame(width: 8)
                }
            }
        }
    }
}
