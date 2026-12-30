import AppKit
import PitcrewMenuBarCore
import UserNotifications

/// Posts a notification when a review's agent finishes an interaction, and when the check of a merge target's latest
/// commit fails; clicking it opens that interaction, or the queue page.
///
/// Only interactions that finish after launch are posted, each once: the keys macOS accepted are kept across launches,
/// and one it refused, as before notifications are allowed, is tried again on the next poll.
@MainActor
final class ReviewNotifier: NSObject, UNUserNotificationCenterDelegate {
    private let launched = Date()
    private let center: UNUserNotificationCenter
    private let defaults: UserDefaults
    private var notified: [String]
    private var posting: Set<String> = []
    private let notifiedKey = "notifiedReviews"
    private static let notifiedLimit = 500

    /// The page's address carries the server's token, so a notification names the review and the store and the
    /// address is built when it is clicked, keeping the token out of the notification history.
    private enum Payload {
        static let store = "store"
        static let session = "session"
        static let iteration = "iteration"
    }

    /// Nil outside an app bundle, as under `swift run`, where the notification center can't be used.
    init?(defaults: UserDefaults = .standard) {
        guard Bundle.main.bundleIdentifier != nil else { return nil }
        center = .current()
        self.defaults = defaults
        notified = defaults.stringArray(forKey: notifiedKey) ?? []
        super.init()
        center.delegate = self
        center.requestAuthorization(options: [.alert, .sound]) { _, _ in }
    }

    /// macOS accepts a notification even then, and only lists it in Notification Center.
    func bannersAreOff() async -> Bool {
        let settings = await center.notificationSettings()
        return settings.authorizationStatus != .authorized || settings.alertStyle == .none
    }

    static func openSettings() {
        let pane = "x-apple.systempreferences:com.apple.Notifications-Settings.extension"
        guard let identifier = Bundle.main.bundleIdentifier, let url = URL(string: "\(pane)?id=\(identifier)") else { return }
        NSWorkspace.shared.open(url)
    }

    func post(for reviews: [ActiveReviews.Review], in store: ReviewStore) {
        let due = ReviewNotification.due(in: reviews, since: launched, notified: Set(notified).union(posting))
        for notification in due {
            posting.insert(notification.key)
            let content = UNMutableNotificationContent()
            content.title = notification.title
            content.subtitle = notification.review.branch
            content.body = notification.body
            content.sound = .default
            content.threadIdentifier = notification.review.sessionId
            content.userInfo = [Payload.store: store.path, Payload.session: notification.review.sessionId,
                                Payload.iteration: notification.iteration.id]
            add(content, key: notification.key)
        }
    }

    /// Once per commit: a failed check that is repeated and fails again is no news.
    func post(for check: MergeQueue.TargetCheck, in store: ReviewStore) {
        let key = "\(store.path)/check/\(check.commit)"
        guard check.failed, !notified.contains(key), !posting.contains(key) else { return }
        posting.insert(key)
        let content = UNMutableNotificationContent()
        content.title = "\(check.target) can't be pushed"
        content.body = check.headline
        content.sound = .default
        content.threadIdentifier = "\(store.path)/check"
        content.userInfo = [Payload.store: store.path]
        add(content, key: key)
    }

    private func add(_ content: UNNotificationContent, key: String) {
        let request = UNNotificationRequest(identifier: key, content: content, trigger: nil)
        Task {
            let accepted = (try? await center.add(request)) != nil
            posting.remove(key)
            if accepted { remember(key) }
        }
    }

    private func remember(_ key: String) {
        notified = Array((notified + [key]).suffix(Self.notifiedLimit))
        defaults.set(notified, forKey: notifiedKey)
    }

    nonisolated func userNotificationCenter(_ center: UNUserNotificationCenter, didReceive response: UNNotificationResponse) async {
        let info = response.notification.request.content.userInfo
        guard let path = info[Payload.store] as? String, let server = ReviewStore(path: path).server() else { return }
        let url = (info[Payload.session] as? String).map { server.reviewPage(session: $0, iteration: info[Payload.iteration] as? String) }
            ?? server.queuePage(review: nil)
        await MainActor.run { _ = NSWorkspace.shared.open(url) }
    }

    /// An accessory app counts as active while its menu is open; show the banner then too.
    nonisolated func userNotificationCenter(_ center: UNUserNotificationCenter, willPresent notification: UNNotification) async
        -> UNNotificationPresentationOptions {
        [.banner, .sound]
    }
}
