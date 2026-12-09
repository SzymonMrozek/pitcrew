import AppKit
import PitcrewMenuBarCore
import UserNotifications

/// Posts a notification when a review's agent finishes an interaction; clicking it opens that interaction.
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
            let request = UNNotificationRequest(identifier: notification.key, content: content, trigger: nil)
            Task {
                let accepted = (try? await center.add(request)) != nil
                posting.remove(notification.key)
                if accepted { remember(notification.key) }
            }
        }
    }

    private func remember(_ key: String) {
        notified = Array((notified + [key]).suffix(Self.notifiedLimit))
        defaults.set(notified, forKey: notifiedKey)
    }

    nonisolated func userNotificationCenter(_ center: UNUserNotificationCenter, didReceive response: UNNotificationResponse) async {
        let info = response.notification.request.content.userInfo
        guard let path = info[Payload.store] as? String, let session = info[Payload.session] as? String,
              let server = ReviewStore(path: path).server() else { return }
        let url = server.reviewPage(session: session, iteration: info[Payload.iteration] as? String)
        await MainActor.run { _ = NSWorkspace.shared.open(url) }
    }

    /// An accessory app counts as active while its menu is open; show the banner then too.
    nonisolated func userNotificationCenter(_ center: UNUserNotificationCenter, willPresent notification: UNNotification) async
        -> UNNotificationPresentationOptions {
        [.banner, .sound]
    }
}
