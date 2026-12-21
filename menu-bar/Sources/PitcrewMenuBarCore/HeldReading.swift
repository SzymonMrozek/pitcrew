import Foundation

/// How long a server request waits for its answer. A loaded machine can take several seconds over a store with hundreds
/// of reviews; past this the server is unavailable rather than slow.
public let serverRequestTimeout: TimeInterval = 10

/// A reading a server can fail now and then: failures that arrive within `failureGrace` of the first in a run keep the
/// last answer.
public protocol FallibleReading: Equatable, Sendable {
    /// Whether the server runs but its answer didn't arrive or didn't decode.
    var isFailure: Bool { get }
    /// Whether the server answered with what the card lists.
    var isAnswer: Bool { get }
}

/// What a card shows for one server: its latest reading, unless it is a failure that arrived within `failureGrace` of
/// the first failure in a row and an answer came before them. The grace is checked as readings arrive, so with the
/// closed menu's slower polls a held answer can show for a poll interval longer; its card says how old it is.
public struct HeldReading<Reading: FallibleReading>: Equatable, Sendable {
    /// How long after the first failure in a row a later failure still keeps the last answer.
    public static var failureGrace: TimeInterval { 15 }

    public private(set) var reading: Reading
    /// When `reading` arrived: a held reading keeps its own time, so the card says how old it is.
    public private(set) var updated: Date
    /// When the current run of failures began; nil after a reading that didn't fail.
    public private(set) var failingSince: Date?

    public init(_ reading: Reading, at time: Date) {
        self.reading = reading
        updated = time
        failingSince = reading.isFailure ? time : nil
    }

    /// Takes `next`, read at `time`, unless it is a failure that only began within `failureGrace` of an answer.
    public mutating func apply(_ next: Reading, at time: Date) {
        guard next.isFailure else {
            reading = next
            updated = time
            failingSince = nil
            return
        }
        let since = failingSince ?? time
        failingSince = since
        if reading.isAnswer, time.timeIntervalSince(since) < Self.failureGrace { return }
        reading = next
        updated = time
    }
}

extension QueueReading: FallibleReading {
    public var isFailure: Bool {
        if case .failed = self { return true }
        return false
    }

    public var isAnswer: Bool {
        if case .queue = self { return true }
        return false
    }
}

extension ReviewsReading: FallibleReading {
    public var isFailure: Bool {
        if case .failed = self { return true }
        return false
    }

    public var isAnswer: Bool {
        if case .reviews = self { return true }
        return false
    }
}

extension InboxReading: FallibleReading {
    public var isFailure: Bool {
        if case .failed = self { return true }
        return false
    }

    public var isAnswer: Bool {
        if case .summary = self { return true }
        return false
    }
}
