import PitcrewMenuBarCore
import SwiftUI

struct BrokerCard: View {
    var reading: BrokerReading?
    var updated: Date?
    @State private var showsAllHolders = false
    @State private var showsAllWaiters = false

    static let rowLimit = 6
    static let brokeredColor = Color.accentColor
    static let otherColor = Color.primary.opacity(0.32)

    var body: some View {
        VStack(alignment: .leading, spacing: 14) {
            switch reading {
            case let .status(status):
                CardHeader(title: "Resource broker", updated: updated, trailing: "Release \(status.release)")
                Divider()
                cpu(status)
                admission(status)
                memory(status)
                if !status.holders.isEmpty || !status.queue.isEmpty { Divider() }
                holders(status)
                waiters(status)
            case let .outdated(release):
                CardHeader(title: "Resource broker", updated: updated, trailing: release.map { "Release \($0)" } ?? "")
                Message(
                    symbol: "arrow.down.circle",
                    text: "This broker release has no JSON status. Run resource-broker/install.sh from a pitcrew checkout with release 3 or newer."
                )
            case let .unavailable(socket):
                CardHeader(title: "Resource broker", updated: updated, trailing: "Not running")
                Message(
                    symbol: "powerplug",
                    text: "No broker answers at \(socket). Commands fall back to file locks until resource-broker/install.sh installs it."
                )
            case nil:
                CardHeader(title: "Resource broker", updated: nil, trailing: "")
            }
        }
    }

    @ViewBuilder
    private func cpu(_ status: BrokerStatus) -> some View {
        if let use = Utilization(status) {
            MeterSection(
                title: "CPU",
                meter: Meter([
                    MeterSegment(fraction: use.brokered / use.capacity, color: Self.brokeredColor),
                    MeterSegment(fraction: use.other / use.capacity, color: Self.otherColor),
                ]),
                leading: "\(Format.cores(use.busy)) of \(Format.cores(use.capacity)) cores busy",
                trailing: "\(Format.cores(use.idle)) idle"
            ) {
                VStack(alignment: .leading, spacing: 3) {
                    Legend(items: [
                        ("Brokered \(Format.cores(use.brokered))", Self.brokeredColor),
                        ("Other \(Format.cores(use.other))", Self.otherColor),
                    ])
                    ForEach(status.levels, id: \.name) { level in
                        LevelRow(level: level)
                    }
                }
                .padding(.top, 2)
            }
        } else {
            MeterSection(title: "CPU", meter: Meter(0), leading: "Measuring…", trailing: "\(Format.cores(status.capacity)) cores")
        }
    }

    private func admission(_ status: BrokerStatus) -> some View {
        MeterSection(
            title: "Admission",
            meter: Meter(
                status.burst > 0 ? status.committed / status.burst : 0,
                color: status.committed > status.base ? .orange : .accentColor
            )
            .marker(status.burst > 0 ? status.base / status.burst : nil),
            leading: "\(Format.cores(status.committed)) of \(Format.cores(status.base)) cores committed",
            trailing: "burst to \(Format.cores(status.burst))"
        )
    }

    @ViewBuilder
    private func memory(_ status: BrokerStatus) -> some View {
        let strainColor: Color = status.pressure == "critical" ? .red : status.isStrained ? .orange : .secondary
        let conditions = ["pressure \(status.pressure)", "thermal \(status.thermal)", status.swapping ? "swapping" : nil]
            .compactMap { $0 }.joined(separator: " · ")
        if let memory = status.memoryUse {
            MeterSection(
                title: "Memory",
                meter: Meter([
                    MeterSegment(fraction: memory.brokered / memory.total, color: Self.brokeredColor),
                    MeterSegment(fraction: (memory.used - memory.brokered) / memory.total, color: Self.otherColor),
                ]),
                leading: "\(Format.gibibytes(memory.used)) of \(Format.gibibytes(memory.total)) used",
                trailing: conditions,
                trailingColor: strainColor
            )
        } else {
            MeterSection(title: "Memory", meter: nil, leading: "Unknown", trailing: conditions, trailingColor: strainColor)
        }
    }

    @ViewBuilder
    private func holders(_ status: BrokerStatus) -> some View {
        if !status.holders.isEmpty {
            ListSection(title: "Running", count: status.holders.count) {
                ForEach(Array(status.holders.prefix(showsAllHolders ? .max : Self.rowLimit).enumerated()), id: \.offset) { _, holder in
                    HolderRow(holder: holder)
                }
                More(hidden: status.holders.count - Self.rowLimit, expanded: $showsAllHolders)
            }
        }
    }

    @ViewBuilder
    private func waiters(_ status: BrokerStatus) -> some View {
        if !status.queue.isEmpty {
            ListSection(title: "Waiting", count: status.queue.count) {
                ForEach(Array(status.queue.prefix(showsAllWaiters ? .max : Self.rowLimit).enumerated()), id: \.offset) { _, waiter in
                    WaiterRow(waiter: waiter)
                }
                More(hidden: status.queue.count - Self.rowLimit, expanded: $showsAllWaiters)
            }
        }
    }
}

private struct Legend: View {
    var items: [(String, Color)]

    var body: some View {
        HStack(spacing: 10) {
            ForEach(items, id: \.0) { item in
                HStack(spacing: 4) {
                    Circle().fill(item.1).frame(width: 6, height: 6)
                    Text(item.0)
                }
            }
        }
        .font(.system(size: 11))
        .foregroundStyle(.secondary)
        .monospacedDigit()
    }
}

private struct LevelRow: View {
    var level: BrokerStatus.Level

    var body: some View {
        HStack(spacing: 8) {
            Text("\(level.cores) \(level.name)")
                .frame(width: 96, alignment: .leading)
            Meter(level.busy.map { $0 / Double(max(level.cores, 1)) } ?? 0, color: Color.primary.opacity(0.45))
                .height(4)
            Text(level.idle.map { "\(Format.cores($0)) idle" } ?? "–")
                .frame(width: 56, alignment: .trailing)
        }
        .font(.system(size: 11))
        .foregroundStyle(.secondary)
        .monospacedDigit()
    }
}

struct ListSection<Content: View>: View {
    var title: String
    var count: Int?
    @ViewBuilder var content: Content

    var body: some View {
        VStack(alignment: .leading, spacing: 4) {
            HStack(spacing: 6) {
                Text(title).font(.system(size: 13, weight: .semibold))
                if let count { Text("\(count)").font(.system(size: 11)).foregroundStyle(.secondary) }
            }
            .padding(.bottom, 2)
            content
        }
    }
}

/// Reveals the rows past the limit, so a long queue stays readable without hiding anyone in it.
struct More: View {
    var hidden: Int
    @Binding var expanded: Bool

    var body: some View {
        if hidden > 0 {
            Button(expanded ? "Show fewer" : "Show \(hidden) more") { expanded.toggle() }
                .buttonStyle(.link)
                .font(.system(size: 11))
        }
    }
}

struct Message: View {
    var symbol: String
    var text: String

    var body: some View {
        HStack(alignment: .top, spacing: 8) {
            Image(systemName: symbol).foregroundStyle(.secondary)
            Text(text).font(.system(size: 11)).foregroundStyle(.secondary).fixedSize(horizontal: false, vertical: true)
        }
    }
}

private struct HolderRow: View {
    var holder: BrokerStatus.Holder

    var body: some View {
        VStack(alignment: .leading, spacing: 2) {
            HStack(spacing: 6) {
                Text(holder.label).font(.system(size: 12, weight: .medium)).lineLimit(1)
                Badge(text: holder.weight)
                if holder.priority == "high" { Badge(text: "high", color: .orange) }
                if holder.ownerGone { Badge(text: "owner gone", color: .orange) }
                Spacer(minLength: 4)
                Text(usage).font(.system(size: 11)).foregroundStyle(.secondary).monospacedDigit()
            }
            Text("\(Format.folder(holder.root)) · \(Format.duration(holder.runningSeconds))")
                .font(.system(size: 11))
                .foregroundStyle(.secondary)
                .lineLimit(1)
                .truncationMode(.middle)
                .help(holder.command)
        }
    }

    private var usage: String {
        guard let cores = holder.usingCores, let footprint = holder.footprint else { return "starting" }
        return "\(Format.coreCount(cores)) · \(Format.gibibytes(footprint))"
    }
}

private struct WaiterRow: View {
    var waiter: BrokerStatus.Waiter

    var body: some View {
        VStack(alignment: .leading, spacing: 2) {
            HStack(spacing: 6) {
                Text(waiter.name).font(.system(size: 12, weight: .medium)).lineLimit(1)
                Badge(text: waiter.weight)
                if waiter.priority == "high" { Badge(text: "high", color: .orange) }
                Spacer(minLength: 4)
                Text(Format.duration(waiter.waitedSeconds)).font(.system(size: 11)).foregroundStyle(.secondary).monospacedDigit()
            }
            Text("\(Format.folder(waiter.root)) · \(reason)")
                .font(.system(size: 11))
                .foregroundStyle(.secondary)
                .lineLimit(2)
                .help(waiter.reason)
        }
    }

    private var reason: String {
        switch waiter.wait {
        case "lock": "waiting for the lock"
        case "slots": "all \(waiter.slots ?? 0) slots taken"
        case "budget":
            waiter.reason.components(separatedBy: "): ").dropFirst().joined(separator: "): ").nonEmpty ?? "waiting for capacity"
        case "behind": waiter.reason.components(separatedBy: ": ").last ?? "queued behind an earlier request"
        case "external": "held outside the broker"
        default: "waiting"
        }
    }
}

private extension String {
    var nonEmpty: String? { isEmpty ? nil : self }
}
