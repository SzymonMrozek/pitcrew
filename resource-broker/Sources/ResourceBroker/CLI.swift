import Darwin
import Dispatch

public enum CLI {
    static let usage = """
    usage:
      resource-broker lock  [--weight W] [--priority P] <name> [--] <command...>
      resource-broker slot  [--weight W] [--priority P] <name> <count> [--] <command...>
      resource-broker share [--weight W] [--priority P] <name> [--] <command...>
      resource-broker stop <name...>
      resource-broker status
      resource-broker round-trips [count]
      resource-broker serve [--socket PATH] [--launchd] [--idle-exit SECONDS] [--capacity CORES] [--ignore-host-signals]
      resource-broker install | uninstall | version

    W is heavy, medium, light or a number of cores; P is normal or high.
    """

    public static func main(_ arguments: [String]) -> Int32 {
        guard let command = arguments.first else {
            fputs(usage + "\n", stderr)
            return 2
        }
        let rest = Array(arguments.dropFirst())
        switch command {
        case "lock", "slot", "share":
            guard let request = parseHold(command, rest) else {
                fputs(usage + "\n", stderr)
                return 2
            }
            return Client().run(request)
        case "stop":
            return Client().stop(names: rest)
        case "status":
            return Client().status()
        case "ping":
            return Client().ping()
        case "round-trips":
            return Client().measureRoundTrips(rest.first.flatMap { Int($0) } ?? 1000)
        case "serve":
            return serve(rest)
        case "install":
            do {
                return try LaunchAgent.install { print($0) }
            } catch {
                fputs("error: \(error)\n", stderr)
                return 1
            }
        case "uninstall":
            return LaunchAgent.uninstall { print($0) }
        case "version", "--version":
            print(currentRelease)
            return 0
        case "help", "--help", "-h":
            print(usage)
            return 0
        default:
            fputs("error: Unknown command: \(command)\n\(usage)\n", stderr)
            return 2
        }
    }

    static func parseHold(_ command: String, _ arguments: [String]) -> HoldRequest? {
        var weight = command == "share" ? "medium" : "light"
        var priority = Processes.environment("RESOURCE_BROKER_PRIORITY") ?? "normal"
        var index = 0
        while index < arguments.count, arguments[index].hasPrefix("--"), arguments[index] != "--" {
            guard index + 1 < arguments.count else { return nil }
            switch arguments[index] {
            case "--weight": weight = arguments[index + 1]
            case "--priority": priority = arguments[index + 1]
            default: return nil
            }
            index += 2
        }
        guard index < arguments.count else { return nil }
        let name = arguments[index]
        index += 1
        var slots = 1
        if command == "slot" {
            guard index < arguments.count, let count = Int(arguments[index]) else { return nil }
            slots = count
            index += 1
        }
        if index < arguments.count, arguments[index] == "--" { index += 1 }
        guard let kind = HoldRequest.Kind(rawValue: command) else { return nil }
        return HoldRequest(kind: kind, name: name, slots: slots, weight: weight, priority: priority,
                           command: Array(arguments[index...]))
    }

    static func serve(_ arguments: [String]) -> Int32 {
        var options = Broker.Options()
        var socket = Paths.socket
        var launchd = false
        var index = 0
        while index < arguments.count {
            let value = index + 1 < arguments.count ? arguments[index + 1] : nil
            switch arguments[index] {
            case "--launchd":
                launchd = true
                index += 1
                continue
            case "--ignore-host-signals":
                options.hostState = { HostState(capacity: $0) }
                index += 1
                continue
            case "--socket": socket = value ?? socket
            case "--idle-exit": options.idleExitSeconds = value.flatMap { Double($0) }
            case "--capacity": options.capacity = value.flatMap { Double($0) }
            default:
                fputs("error: unknown option \(arguments[index])\n", stderr)
                return 2
            }
            index += 2
        }
        signal(SIGPIPE, SIG_IGN)
        let broker = Broker(socketPath: socket, options: options)
        do {
            try broker.start(launchd: launchd)
        } catch {
            fputs("error: \(error)\n", stderr)
            return 1
        }
        for signal in [SIGINT, SIGTERM] {
            Darwin.signal(signal, SIG_IGN)
            let source = DispatchSource.makeSignalSource(signal: signal, queue: broker.queue)
            source.setEventHandler {
                if !launchd { unlink(socket) }
                exit(0)
            }
            source.activate()
            retained.append(source)
        }
        dispatchMain()
    }

    nonisolated(unsafe) static var retained: [DispatchSourceSignal] = []
}
