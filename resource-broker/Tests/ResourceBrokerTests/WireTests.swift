import Testing
@testable import ResourceBroker

struct WireTests {
    @Test func roundTripsMessagesSplitAcrossReads() {
        let message = Message("hold", ["name": "build", "command": Netstring.encodeList(["sh", "-c", "echo 'a,b:c'\n"])])
        let bytes = message.encoded() + Message("started", ["pid": "42"]).encoded()
        var reader = FrameReader()
        var received: [Message] = []
        for byte in bytes {
            [byte].withUnsafeBytes { reader.append($0) }
            while let next = reader.next() { received.append(next) }
        }
        #expect(received == [message, Message("started", ["pid": "42"])])
        #expect(Netstring.decodeList(received[0]["command"]!) == ["sh", "-c", "echo 'a,b:c'\n"])
    }

    @Test func rejectsCorruptFrames() {
        var reader = FrameReader()
        Array("x5:hello,".utf8).withUnsafeBytes { reader.append($0) }
        #expect(reader.next() == nil)
        #expect(reader.isCorrupt)
    }

    @Test func holderRecordsMatchTheJSONFileLockClientsWrite() {
        let python = #"{"pid": 12, "group": 13, "root": "/work/tree \"x\"", "command": ["xcodebuild", "-scheme", "Appé"], "startedAt": 1764671000.5}"#
        let record = HolderRecord(json: python)
        #expect(record == HolderRecord(pid: 12, group: 13, root: "/work/tree \"x\"", command: ["xcodebuild", "-scheme", "Appé"], startedAt: 1764671000.5))
        #expect(HolderRecord(json: record!.json) == record)
    }

    @Test func findsTheGitCommonDirectoryOfALinkedWorktree() throws {
        let base = try TemporaryDirectory()
        let common = base.path + "/repo/.git"
        let worktree = base.path + "/worktree"
        try base.makeDirectories(common + "/worktrees/feature", worktree + "/sub/dir")
        try base.write(worktree + "/.git", "gitdir: \(common)/worktrees/feature\n")
        try base.write(common + "/worktrees/feature/commondir", "../..\n")
        #expect(FileLocks.gitCommonDirectory(from: worktree + "/sub/dir") == Processes.realPath(common))
        #expect(FileLocks.gitCommonDirectory(from: base.path + "/repo") == base.path + "/repo/.git")
    }
}
