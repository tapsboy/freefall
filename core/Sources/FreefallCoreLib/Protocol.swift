import Foundation

/// A strictly-typed, Sendable JSON value used across the UDS JSON-RPC boundary.
public enum JSONValue: Sendable, Equatable, Codable {
    case null
    case bool(Bool)
    case int(Int)
    case double(Double)
    case string(String)
    case array([JSONValue])
    case object([String: JSONValue])

    public init(from decoder: Decoder) throws {
        let container = try decoder.singleValueContainer()
        if container.decodeNil() {
            self = .null
        } else if let b = try? container.decode(Bool.self) {
            self = .bool(b)
        } else if let i = try? container.decode(Int.self) {
            self = .int(i)
        } else if let d = try? container.decode(Double.self) {
            self = .double(d)
        } else if let s = try? container.decode(String.self) {
            self = .string(s)
        } else if let a = try? container.decode([JSONValue].self) {
            self = .array(a)
        } else if let o = try? container.decode([String: JSONValue].self) {
            self = .object(o)
        } else {
            throw DecodingError.dataCorruptedError(
                in: container,
                debugDescription: "Unsupported JSON value"
            )
        }
    }

    public func encode(to encoder: Encoder) throws {
        var container = encoder.singleValueContainer()
        switch self {
        case .null:
            try container.encodeNil()
        case .bool(let b):
            try container.encode(b)
        case .int(let i):
            try container.encode(i)
        case .double(let d):
            try container.encode(d)
        case .string(let s):
            try container.encode(s)
        case .array(let a):
            try container.encode(a)
        case .object(let o):
            try container.encode(o)
        }
    }

    public var stringValue: String? {
        if case .string(let s) = self { return s }
        return nil
    }

    public var boolValue: Bool? {
        if case .bool(let b) = self { return b }
        return nil
    }

    public var intValue: Int? {
        switch self {
        case .int(let i): return i
        case .double(let d): return Int(d)
        default: return nil
        }
    }

    public var doubleValue: Double? {
        switch self {
        case .double(let d): return d
        case .int(let i): return Double(i)
        default: return nil
        }
    }

    public var arrayValue: [JSONValue]? {
        if case .array(let a) = self { return a }
        return nil
    }

    public var objectValue: [String: JSONValue]? {
        if case .object(let o) = self { return o }
        return nil
    }

    /// Encodes any `Encodable` struct into a `JSONValue`.
    public static func fromEncodable<T: Encodable>(_ value: T) throws -> JSONValue {
        let data = try JSONEncoder().encode(value)
        return try JSONDecoder().decode(JSONValue.self, from: data)
    }
}

public extension Dictionary where Key == String, Value == JSONValue {
    func string(_ key: String) -> String? { self[key]?.stringValue }
    func bool(_ key: String) -> Bool? { self[key]?.boolValue }
    func int(_ key: String) -> Int? { self[key]?.intValue }
    func double(_ key: String) -> Double? { self[key]?.doubleValue }
    func object(_ key: String) -> [String: JSONValue]? { self[key]?.objectValue }
    func stringArray(_ key: String) -> [String]? {
        guard let arr = self[key]?.arrayValue else { return nil }
        return arr.compactMap { $0.stringValue }
    }
}

/// Incoming client RPC request (newline-delimited JSON).
public struct RPCRequest: Sendable, Codable, Equatable {
    public let id: String
    public let method: String
    public let params: [String: JSONValue]?

    public init(id: String, method: String, params: [String: JSONValue]? = nil) {
        self.id = id
        self.method = method
        self.params = params
    }
}

/// Structured RPC error payload.
public struct RPCError: Sendable, Codable, Equatable, Error {
    public let code: String
    public let message: String

    public init(code: String, message: String) {
        self.code = code
        self.message = message
    }
}

/// Outgoing response matched to a client request `id`.
public struct RPCResponse: Sendable, Codable, Equatable {
    public let id: String
    public let ok: Bool
    public let result: JSONValue?
    public let error: RPCError?

    public static func success(id: String, result: JSONValue = .object([:])) -> RPCResponse {
        RPCResponse(id: id, ok: true, result: result, error: nil)
    }

    public static func failure(id: String, code: String, message: String) -> RPCResponse {
        RPCResponse(id: id, ok: false, result: nil, error: RPCError(code: code, message: message))
    }

    public static func failure(id: String, error: RPCError) -> RPCResponse {
        RPCResponse(id: id, ok: false, result: nil, error: error)
    }
}

/// Asynchronous server-pushed notification (no request `id`).
public struct RPCEvent: Sendable, Codable, Equatable {
    public let event: String
    public let data: JSONValue

    public init(event: String, data: JSONValue) {
        self.event = event
        self.data = data
    }
}

/// Canonical error codes returned across the UDS boundary.
public enum RPCErrorCode {
    public static let invalidParams = "INVALID_PARAMS"
    public static let unknownMethod = "UNKNOWN_METHOD"
    public static let permissionDenied = "PERMISSION_DENIED"
    public static let yielded = "YIELDED"
    public static let stopped = "STOPPED"
    public static let captureFailed = "CAPTURE_FAILED"
    public static let axFailed = "AX_FAILED"
    public static let inputFailed = "INPUT_FAILED"
    public static let internalError = "INTERNAL_ERROR"
    /// The approved target changed before dispatch (Phase III-B). Nothing was injected.
    public static let targetChanged = "TARGET_CHANGED"
    /// The approved target could not be re-observed, so the action was refused.
    public static let targetUnverified = "TARGET_UNVERIFIED"
}
