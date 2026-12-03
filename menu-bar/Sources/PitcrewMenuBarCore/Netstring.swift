import Foundation

/// The resource broker's wire format: each frame is one netstring holding alternating key and value netstrings.
public enum Netstring {
    public static func encode(_ bytes: Data) -> Data {
        var result = Data("\(bytes.count):".utf8)
        result.append(bytes)
        result.append(UInt8(ascii: ","))
        return result
    }

    public static func encodeMessage(_ fields: [String: String]) -> Data {
        var body = Data()
        for key in fields.keys.sorted() {
            body.append(encode(Data(key.utf8)))
            body.append(encode(Data(fields[key, default: ""].utf8)))
        }
        return encode(body)
    }

    public enum Parse: Equatable {
        case incomplete
        case invalid
        case item(Data, consumed: Int)
    }

    /// The first netstring at the start of `bytes`.
    public static func parse(_ bytes: Data) -> Parse {
        let bytes = Data(bytes)
        var length = 0
        var index = 0
        while index < bytes.count, bytes[index] != UInt8(ascii: ":") {
            let byte = bytes[index]
            guard (UInt8(ascii: "0")...UInt8(ascii: "9")).contains(byte), index < 9 else { return .invalid }
            length = length * 10 + Int(byte - UInt8(ascii: "0"))
            index += 1
        }
        if index == bytes.count { return .incomplete }
        if index == 0 { return .invalid }
        let start = index + 1
        guard start + length < bytes.count else { return .incomplete }
        guard bytes[start + length] == UInt8(ascii: ",") else { return .invalid }
        return .item(bytes.subdata(in: start..<start + length), consumed: start + length + 1)
    }

    /// The fields of one frame's body, or nil when it is not a whole list of key and value pairs.
    public static func decodeMessage(_ body: Data) -> [String: String]? {
        var items: [String] = []
        var rest = Data(body)
        while !rest.isEmpty {
            guard case let .item(item, consumed) = parse(rest) else { return nil }
            items.append(String(decoding: item, as: UTF8.self))
            rest = rest.subdata(in: consumed..<rest.count)
        }
        guard items.count.isMultiple(of: 2) else { return nil }
        var fields: [String: String] = [:]
        for index in stride(from: 0, to: items.count, by: 2) {
            fields[items[index]] = items[index + 1]
        }
        return fields
    }
}
