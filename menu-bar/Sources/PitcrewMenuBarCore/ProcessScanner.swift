import Darwin
import Foundation

/// Finds local-review stores from running shared review servers: `python3 …/server.py --serve --repo <root> …`.
///
/// The server writes its stderr to `<store>/shared-server.log`, which names the store even after the worktree in
/// `--repo` that launched it was removed; the repository argument is the fallback.
public enum ProcessScanner {
    public static func reviewStores() -> [ReviewStore] {
        var stores = Set<ReviewStore>()
        for pid in allProcessIDs() {
            guard let arguments = arguments(of: pid), let root = reviewRepository(arguments) else { continue }
            if let log = openFilePath(pid: pid, descriptor: 2), log.hasSuffix("/shared-server.log") {
                stores.insert(ReviewStore(path: URL(fileURLWithPath: log).deletingLastPathComponent().path))
            } else {
                stores.formUnion(ReviewStore.stores(forRepository: root))
            }
        }
        return stores.sorted { $0.path < $1.path }
    }

    public static func reviewRepository(_ arguments: [String]) -> String? {
        guard arguments.contains(where: { $0.hasSuffix("/server.py") || $0 == "server.py" }),
              arguments.contains("--serve"),
              let index = arguments.firstIndex(of: "--repo"), index + 1 < arguments.count else { return nil }
        return arguments[index + 1]
    }

    static func openFilePath(pid: pid_t, descriptor: Int32) -> String? {
        var info = vnode_fdinfowithpath()
        let size = Int32(MemoryLayout<vnode_fdinfowithpath>.size)
        guard proc_pidfdinfo(pid, descriptor, PROC_PIDFDVNODEPATHINFO, &info, size) == size else { return nil }
        return withUnsafeBytes(of: info.pvip.vip_path) { buffer in
            String(decoding: buffer.prefix { $0 != 0 }, as: UTF8.self)
        }
    }

    static func allProcessIDs() -> [pid_t] {
        let count = proc_listallpids(nil, 0)
        guard count > 0 else { return [] }
        var pids = [pid_t](repeating: 0, count: Int(count) + 64)
        let filled = pids.withUnsafeMutableBytes { proc_listallpids($0.baseAddress, Int32($0.count)) }
        return Array(pids.prefix(Int(max(filled, 0)))).filter { $0 > 0 }
    }

    /// The process's argv from `KERN_PROCARGS2`: an argument count, the executable path, padding, then the arguments.
    static func arguments(of pid: pid_t) -> [String]? {
        var mib: [Int32] = [CTL_KERN, KERN_PROCARGS2, pid]
        var size = 0
        guard sysctl(&mib, 3, nil, &size, nil, 0) == 0, size > MemoryLayout<Int32>.size else { return nil }
        var buffer = [UInt8](repeating: 0, count: size)
        guard sysctl(&mib, 3, &buffer, &size, nil, 0) == 0 else { return nil }
        return parseProcessArguments(Array(buffer.prefix(size)))
    }

    public static func parseProcessArguments(_ buffer: [UInt8]) -> [String]? {
        let header = MemoryLayout<Int32>.size
        guard buffer.count > header else { return nil }
        let count = buffer.withUnsafeBytes { $0.loadUnaligned(as: Int32.self) }
        var index = header
        while index < buffer.count, buffer[index] != 0 { index += 1 }
        while index < buffer.count, buffer[index] == 0 { index += 1 }
        var arguments: [String] = []
        while arguments.count < count, index < buffer.count {
            let start = index
            while index < buffer.count, buffer[index] != 0 { index += 1 }
            arguments.append(String(decoding: buffer[start..<index], as: UTF8.self))
            index += 1
        }
        return arguments.count == count ? arguments : nil
    }
}
