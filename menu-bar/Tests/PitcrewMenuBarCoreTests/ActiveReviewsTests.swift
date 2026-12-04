import Foundation
import PitcrewMenuBarCore
import Testing

struct ActiveReviewsTests {
    static let json = """
    {"reviews": [
       {"sessionId": "aaaa", "branch": "agent/answered", "target": "main", "repo": "/work/app-answered",
        "title": "feat(feed): add filters", "provider": "claude", "state": "ready", "iterations": 2,
        "latest": {"id": "two", "number": 2, "summary": "Moved the filter row\\nand more", "startedAt": "2026-12-04T10:05:00+00:00",
                   "finishedAt": "2026-12-04T10:20:00.123456+00:00", "answersReview": true},
        "pending": null,
        "handoff": {"id": "h1", "status": "finished", "sentAt": "2026-12-04T10:04:00+00:00", "finishedAt": "2026-12-04T10:21:00+00:00", "summary": "Done"},
        "merge": null, "openComments": 1, "activityAt": "2026-12-04T10:20:00.123456+00:00"},
       {"sessionId": "bbbb", "branch": "agent/first", "target": "main", "title": "", "state": "ready", "iterations": 1,
        "latest": {"id": "one", "number": 1, "summary": "First pass", "startedAt": "2026-12-04T09:00:00+00:00",
                   "finishedAt": "2026-12-04T09:30:00+00:00", "answersReview": false},
        "pending": null, "handoff": null, "merge": null, "openComments": 0, "activityAt": "2026-12-04T09:30:00+00:00"},
       {"sessionId": "cccc", "branch": "agent/working", "state": "working", "iterations": 0, "latest": null,
        "pending": {"id": "one", "request": "Add a switch", "startedAt": "2026-12-04T10:00:00+00:00"},
        "handoff": null, "merge": null, "openComments": 0, "activityAt": "2026-12-04T10:00:00+00:00"},
       {"sessionId": "dddd", "branch": "agent/failed", "state": "attention", "iterations": 1,
        "latest": {"id": "one", "finishedAt": "2026-12-04T08:00:00+00:00"},
        "handoff": {"id": "h2", "status": "failed", "sentAt": "2026-12-04T10:10:00+00:00", "finishedAt": "2026-12-04T10:11:00+00:00",
                    "summary": "Agent offline"},
        "merge": null, "activityAt": "2026-12-04T10:10:00+00:00"},
       {"sessionId": "eeee", "branch": "agent/new-state", "state": "someday", "iterations": 0}]}
    """

    static let reviews = try! ActiveReviews.decode(Data(json.utf8)).reviews
    static let beforeAll = Timestamp.parse("2026-12-04T07:00:00+00:00")!

    @Test func decodesEachReviewAndTellsAnAnsweredReviewFromAChatRequest() {
        #expect(Self.reviews.map(\.state) == [.ready, .ready, .working, .attention, .unknown])
        #expect(Self.reviews.map(\.displayTitle) == ["feat(feed): add filters", "agent/first", "agent/working", "agent/failed", "agent/new-state"])
        #expect(Self.reviews.map(\.latestAnswersReview) == [true, false, false, false, false])
    }

    @Test func notifiesReadyInteractionsOnceAndOnlyAfterLaunch() {
        let due = ReviewNotification.due(in: Self.reviews, since: Self.beforeAll, notified: [])
        #expect(due.map(\.key) == ["aaaa/iteration/two", "bbbb/iteration/one"], "A failed handoff stays on the card without a notification")
        #expect(due.map(\.title) == ["Agent answered your review", "New iteration ready to review"])
        #expect(due.map(\.body) == ["feat(feed): add filters\nMoved the filter row", "agent/first\nFirst pass"])

        #expect(ReviewNotification.due(in: Self.reviews, since: Self.beforeAll, notified: Set(due.map(\.key))).isEmpty)
        let launch = Timestamp.parse("2026-12-04T10:00:00+00:00")!
        #expect(ReviewNotification.due(in: Self.reviews, since: launch, notified: []).map(\.key) == ["aaaa/iteration/two"],
                "An interaction that finished before launch was there to see when the app started")
    }

    @Test func linksAReviewAndOneOfItsInteractions() throws {
        let server = try #require(ReviewServer(url: "http://127.0.0.1:8733/#secret-token"))
        #expect(server.reviewsRequest.url?.absoluteString == "http://127.0.0.1:8733/api/reviews")
        #expect(server.reviewsRequest.value(forHTTPHeaderField: "X-Review-Token") == "secret-token")
        #expect(server.reviewPage(session: "aaaa").absoluteString == "http://127.0.0.1:8733/?review=aaaa#secret-token")
        #expect(server.reviewPage(session: "aaaa", iteration: "two").absoluteString
            == "http://127.0.0.1:8733/?review=aaaa&iteration=two#secret-token")
    }

    @Test func readsNoReviewsFromAStoreWhoseServerStopped() async throws {
        let root = FileManager.default.temporaryDirectory.appendingPathComponent("pitcrew-reviews-\(UUID().uuidString)")
        defer { try? FileManager.default.removeItem(at: root) }
        let store = root.appendingPathComponent("app/.git/review")
        try FileManager.default.createDirectory(at: store, withIntermediateDirectories: true)
        try "{\"url\": \"http://127.0.0.1:8733/#t\", \"pid\": 999999}".write(to: store.appendingPathComponent("shared-server.json"),
                                                                          atomically: true, encoding: .utf8)
        #expect(await readReviews(of: ReviewStore(path: store.path)) == .serverStopped)
    }
}
