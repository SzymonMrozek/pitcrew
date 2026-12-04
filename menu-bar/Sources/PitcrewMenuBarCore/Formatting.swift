import Foundation

public enum Format {
    /// "45s", "12m", "3h 12m", "2d 4h".
    public static func duration(_ seconds: Double) -> String {
        let total = max(Int(seconds.rounded()), 0)
        let days = total / 86400, hours = total % 86400 / 3600, minutes = total % 3600 / 60
        if days > 0 { return hours > 0 ? "\(days)d \(hours)h" : "\(days)d" }
        if hours > 0 { return minutes > 0 ? "\(hours)h \(minutes)m" : "\(hours)h" }
        if minutes > 0 { return "\(minutes)m" }
        return "\(total)s"
    }

    /// "just now", "12m ago".
    public static func ago(_ date: Date?, now: Date = Date()) -> String {
        guard let date else { return "" }
        let seconds = now.timeIntervalSince(date)
        return seconds < 10 ? "just now" : duration(seconds) + " ago"
    }

    /// One decimal, without a trailing ".0": "9", "2.5".
    public static func cores(_ value: Double) -> String {
        let tenths = (value * 10).rounded() / 10
        return tenths == tenths.rounded() ? String(Int(tenths)) : String(format: "%.1f", tenths)
    }

    /// "1 core", "2.5 cores".
    public static func coreCount(_ value: Double) -> String {
        let text = cores(value)
        return text == "1" ? "1 core" : "\(text) cores"
    }

    public static func gibibytes(_ bytes: Double) -> String {
        let value = bytes / 1_073_741_824
        return value >= 10 ? String(format: "%.0f GiB", value) : String(format: "%.1f GiB", value)
    }

    /// The last path component, which names the worktree a command came from.
    public static func folder(_ path: String) -> String {
        URL(fileURLWithPath: path).lastPathComponent
    }
}
