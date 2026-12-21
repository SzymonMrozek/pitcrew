import Foundation
import PitcrewMenuBarCore
import Testing

struct HeldReadingTests {
    private let start = Date(timeIntervalSince1970: 1_000)
    private let server = ReviewServer(url: "http://127.0.0.1:8733/#token")!
    private var good: ReviewsReading { .reviews(try! ActiveReviews.decode(Data(#"{"reviews": []}"#.utf8)), server) }
    private let timedOut = ReviewsReading.failed("The review server is running but didn't answer: The request timed out.")
    private let grace = HeldReading<ReviewsReading>.failureGrace

    @Test func aFailureRightAfterAGoodReadingKeepsTheGoodReadingAndItsTime() {
        var held = HeldReading(good, at: start)
        held.apply(timedOut, at: start + 3)
        held.apply(timedOut, at: start + grace - 1)
        #expect(held.reading == good)
        #expect(held.updated == start)
    }

    @Test func failuresLastingTheGraceReplaceTheGoodReading() {
        var held = HeldReading(good, at: start)
        held.apply(timedOut, at: start + 3)
        held.apply(timedOut, at: start + 3 + grace)
        #expect(held.reading == timedOut)
        #expect(held.updated == start + 3 + grace)
    }

    @Test func aFailureWithNoGoodReadingBeforeItShowsAtOnce() {
        var held = HeldReading(ReviewsReading.serverStopped, at: start)
        held.apply(timedOut, at: start + 2)
        #expect(held.reading == timedOut)
        #expect(HeldReading(timedOut, at: start).reading == timedOut)
    }

    @Test func aGoodReadingEndsTheRunOfFailures() {
        var held = HeldReading(good, at: start)
        held.apply(timedOut, at: start + 2)
        held.apply(good, at: start + grace - 1)
        held.apply(timedOut, at: start + grace + 2)
        #expect(held.reading == good)
        #expect(held.updated == start + grace - 1)
    }

    @Test func aStoppedServerReplacesTheGoodReadingAtOnce() {
        var held = HeldReading(good, at: start)
        held.apply(.serverStopped, at: start + 2)
        #expect(held.reading == .serverStopped)
    }
}
