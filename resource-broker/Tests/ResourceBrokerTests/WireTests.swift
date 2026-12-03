import Foundation
import ResourceBrokerCore
import Testing

struct WireTests {
    @Test func truncatesTextWithoutSplittingACharacter() {
        func truncated(_ text: String, _ limit: Int) -> String {
            let copy = strdup(text)!
            defer { free(copy) }
            rb_utf8_truncate(copy, limit)
            return String(cString: copy)
        }
        #expect(truncated("ab\u{00e9}cd", 3) == "ab")
        #expect(truncated("ab\u{00e9}cd", 4) == "ab\u{00e9}")
        #expect(truncated("ab\u{1F680}", 5) == "ab")
        #expect(truncated("short", 300) == "short")
    }

    @Test func roundTripsMessagesSplitAcrossReads() {
        let message = Message("hold", ["name": "build", "command": netstringList(["sh", "-c", "echo 'a,b:c'\n"])])
        let started = Message("started", ["pid": "42"])
        var reader = rb_reader()
        defer { rb_reader_free(&reader) }
        var received: [Message] = []
        for byte in message.encoded + started.encoded {
            [byte].withUnsafeBytes { rb_reader_append(&reader, $0.baseAddress, 1) }
            while let next = rb_reader_next(&reader) {
                received.append(Message(next))
                rb_message_free(next)
            }
        }
        #expect(received == [message, started])
        #expect(decodeNetstrings(received[0]["command"]!) == ["sh", "-c", "echo 'a,b:c'\n"])
    }

    @Test func rejectsCorruptFrames() {
        var reader = rb_reader()
        defer { rb_reader_free(&reader) }
        Array("x5:hello,".utf8).withUnsafeBytes { rb_reader_append(&reader, $0.baseAddress, $0.count) }
        #expect(rb_reader_next(&reader) == nil)
        #expect(reader.corrupt)
    }

    @Test func holderRecordsMatchTheJSONFileLockClientsWrite() {
        let python = #"{"pid": 12, "group": 13, "root": "/work/tree \"x\"", "command": ["xcodebuild", "-scheme", "Appé 🚀"], "startedAt": 1764671000.5}"#
        var holder = rb_holder()
        defer { rb_holder_free(&holder) }
        #expect(rb_holder_parse(python, &holder))
        #expect(holder.pid == 12)
        #expect(holder.group == 13)
        #expect(String(cString: holder.root) == "/work/tree \"x\"")
        #expect(strings(holder.command) == ["xcodebuild", "-scheme", "Appé 🚀"])
        #expect(holder.started_at == 1764671000.5)

        let json = rb_holder_json(&holder)!
        defer { free(json) }
        var again = rb_holder()
        defer { rb_holder_free(&again) }
        #expect(rb_holder_parse(json, &again))
        #expect(strings(again.command) == strings(holder.command))
        #expect(again.started_at == holder.started_at)
        #expect(!rb_holder_parse(#"{"pid": 1}"#, &again))
    }

    @Test func findsTheGitCommonDirectoryOfALinkedWorktree() throws {
        let base = try TemporaryDirectory()
        let common = base.path + "/repo/.git"
        let worktree = base.path + "/worktree"
        try base.makeDirectories(common + "/worktrees/feature", worktree + "/sub/dir")
        try base.write(worktree + "/.git", "gitdir: \(common)/worktrees/feature\n")
        try base.write(common + "/worktrees/feature/commondir", "../..\n")
        func commonDirectory(_ start: String) -> String? {
            guard let path = rb_git_common_directory(start) else { return nil }
            defer { free(path) }
            return String(cString: path)
        }
        #expect(commonDirectory(worktree + "/sub/dir") == common)
        #expect(commonDirectory(base.path + "/repo") == common)
    }
}
