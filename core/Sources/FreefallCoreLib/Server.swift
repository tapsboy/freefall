import Darwin
import Foundation
import os

/// Context for an incoming RPC call so handlers can identify or subscribe the client.
public struct RPCClientContext: Sendable {
    public let clientID: Int
    private let subscribeAction: @Sendable (Bool) -> Void

    init(clientID: Int, subscribeAction: @escaping @Sendable (Bool) -> Void) {
        self.clientID = clientID
        self.subscribeAction = subscribeAction
    }

    /// Opts this client in/out of high-frequency stream push events (e.g., `capture.frame`).
    public func setStreamSubscribed(_ subscribed: Bool) {
        subscribeAction(subscribed)
    }
}

/// Lightweight, dependency-free Unix Domain Socket newline-delimited JSON-RPC server.
/// Supports multiple concurrent local clients, per-client stream subscriptions,
/// and broadcast push notifications.
public final class UDSServer: @unchecked Sendable {
    public typealias RequestHandler = @Sendable (RPCRequest, RPCClientContext) async -> RPCResponse

    public let socketPath: String
    private let handler: RequestHandler
    private let maxLineBytes = 8 * 1024 * 1024

    private final class ClientConnection: @unchecked Sendable {
        let id: Int
        let fd: Int32
        var readSource: DispatchSourceRead?
        var readBuffer = Data()
        var subscribedToStream = false
        var isClosed = false
        let writeQueue: DispatchQueue

        init(id: Int, fd: Int32) {
            self.id = id
            self.fd = fd
            self.writeQueue = DispatchQueue(label: "freefall.core.uds.write.\(id)", qos: .userInitiated)
        }
    }

    private struct State: @unchecked Sendable {
        var listenFD: Int32 = -1
        var acceptSource: DispatchSourceRead?
        var nextClientID: Int = 1
        var clients: [Int: ClientConnection] = [:]
        var isRunning: Bool = false
    }

    private let ioQueue = DispatchQueue(label: "freefall.core.uds.io", qos: .userInitiated)
    private let lock = OSAllocatedUnfairLock(initialState: State())
    private let encoder: JSONEncoder = {
        let enc = JSONEncoder()
        enc.outputFormatting = [.sortedKeys]
        return enc
    }()
    private let decoder = JSONDecoder()

    private let onDisconnect: @Sendable (Int) -> Void

    func isConnected(_ id: Int) -> Bool {
        lock.withLock { $0.clients[id] != nil }
    }

    public init(socketPath: String, onDisconnect: @escaping @Sendable (Int) -> Void = { _ in }, handler: @escaping RequestHandler) {
        self.socketPath = socketPath
        self.handler = handler
        self.onDisconnect = onDisconnect
    }

    deinit {
        stop()
    }

    /// Starts listening on `socketPath` (creating parent directories and setting `0600` perms).
    public func start() throws {
        // Prevent broken client pipes from terminating the daemon.
        signal(SIGPIPE, SIG_IGN)

        let pathBytes = Array(socketPath.utf8)
        var addr = sockaddr_un()
        let maxPathLen = MemoryLayout.size(ofValue: addr.sun_path)
        guard pathBytes.count < maxPathLen else {
            throw RPCError(
                code: RPCErrorCode.invalidParams,
                message: "Unix socket path exceeds \(maxPathLen - 1) bytes: \(socketPath)"
            )
        }

        let parentURL = URL(fileURLWithPath: socketPath).deletingLastPathComponent()
        try FileManager.default.createDirectory(at: parentURL, withIntermediateDirectories: true)

        // Remove stale socket file if left behind by a prior crash.
        if FileManager.default.fileExists(atPath: socketPath) {
            unlink(socketPath)
        }

        let fd = Darwin.socket(AF_UNIX, SOCK_STREAM, 0)
        guard fd >= 0 else {
            throw RPCError(
                code: RPCErrorCode.internalError,
                message: "socket() failed: \(String(cString: strerror(errno)))"
            )
        }

        // Non-blocking listen socket.
        let flags = fcntl(fd, F_GETFL, 0)
        if flags >= 0 {
            _ = fcntl(fd, F_SETFL, flags | O_NONBLOCK)
        }

        addr.sun_family = sa_family_t(AF_UNIX)
        withUnsafeMutablePointer(to: &addr.sun_path) { ptr in
            ptr.withMemoryRebound(to: UInt8.self, capacity: maxPathLen) { buf in
                for (i, b) in pathBytes.enumerated() {
                    buf[i] = b
                }
                buf[pathBytes.count] = 0
            }
        }

        let bindResult = withUnsafePointer(to: &addr) { ptr in
            ptr.withMemoryRebound(to: sockaddr.self, capacity: 1) { sockPtr in
                Darwin.bind(fd, sockPtr, socklen_t(MemoryLayout<sockaddr_un>.size))
            }
        }
        guard bindResult == 0 else {
            let errMsg = String(cString: strerror(errno))
            Darwin.close(fd)
            throw RPCError(code: RPCErrorCode.internalError, message: "bind(\(socketPath)) failed: \(errMsg)")
        }

        // Restrict socket access strictly to the current local user.
        chmod(socketPath, 0o600)

        guard Darwin.listen(fd, 16) == 0 else {
            let errMsg = String(cString: strerror(errno))
            Darwin.close(fd)
            unlink(socketPath)
            throw RPCError(code: RPCErrorCode.internalError, message: "listen() failed: \(errMsg)")
        }

        let acceptSource = DispatchSource.makeReadSource(fileDescriptor: fd, queue: ioQueue)
        acceptSource.setEventHandler { [weak self] in
            self?.acceptPendingClients()
        }
        acceptSource.setCancelHandler {
            Darwin.close(fd)
        }

        lock.withLock { state in
            state.listenFD = fd
            state.acceptSource = acceptSource
            state.isRunning = true
        }

        acceptSource.resume()
    }

    /// Stops listening, closes all client connections, and unlinks the socket file.
    public func stop() {
        let (acceptSource, clientsToClose, wasRunning) = lock.withLock { state -> (DispatchSourceRead?, [ClientConnection], Bool) in
            let running = state.isRunning
            state.isRunning = false
            state.listenFD = -1
            let src = state.acceptSource
            state.acceptSource = nil
            let allClients = Array(state.clients.values)
            state.clients.removeAll()
            return (src, allClients, running)
        }

        acceptSource?.cancel()
        for client in clientsToClose {
            closeClientConnection(client)
        }
        if wasRunning {
            unlink(socketPath)
        }
    }

    /// Broadcasts an async event to connected clients.
    /// Set `streamSubscribersOnly = true` for high-frequency events like `capture.frame`.
    public func broadcastEvent(_ event: RPCEvent, streamSubscribersOnly: Bool = false) {
        guard let payload = encodeLine(event) else { return }
        let targets: [ClientConnection] = lock.withLock { state in
            state.clients.values.filter { !streamSubscribersOnly || $0.subscribedToStream }
        }
        for client in targets {
            sendData(payload, to: client)
        }
    }

    // MARK: - Connection Lifecycle

    private func acceptPendingClients() {
        let listenFD = lock.withLock { $0.listenFD }
        guard listenFD >= 0 else { return }

        while true {
            var clientAddr = sockaddr_un()
            var addrLen = socklen_t(MemoryLayout<sockaddr_un>.size)
            let clientFD = withUnsafeMutablePointer(to: &clientAddr) { ptr in
                ptr.withMemoryRebound(to: sockaddr.self, capacity: 1) { sockPtr in
                    Darwin.accept(listenFD, sockPtr, &addrLen)
                }
            }

            if clientFD < 0 {
                if errno == EAGAIN || errno == EWOULDBLOCK || errno == EINTR {
                    break
                }
                break
            }

            // Set non-blocking and disable SIGPIPE per socket.
            let flags = fcntl(clientFD, F_GETFL, 0)
            if flags >= 0 {
                _ = fcntl(clientFD, F_SETFL, flags | O_NONBLOCK)
            }
            var one: Int32 = 1
            setsockopt(clientFD, SOL_SOCKET, SO_NOSIGPIPE, &one, socklen_t(MemoryLayout<Int32>.size))

            let client: ClientConnection = lock.withLock { state in
                let cid = state.nextClientID
                state.nextClientID += 1
                let conn = ClientConnection(id: cid, fd: clientFD)
                state.clients[cid] = conn
                return conn
            }

            let readSource = DispatchSource.makeReadSource(fileDescriptor: clientFD, queue: ioQueue)
            readSource.setEventHandler { [weak self] in
                self?.readFromClient(client)
            }
            readSource.setCancelHandler {
                Darwin.close(clientFD)
            }
            client.readSource = readSource
            readSource.resume()
        }
    }

    private func readFromClient(_ client: ClientConnection) {
        var chunk = [UInt8](repeating: 0, count: 16_384)
        while true {
            let n = Darwin.read(client.fd, &chunk, chunk.count)
            if n > 0 {
                client.readBuffer.append(contentsOf: chunk[0..<n])
                if client.readBuffer.count > maxLineBytes {
                    disconnectClient(client.id)
                    return
                }
                drainLines(from: client)
            } else if n == 0 {
                disconnectClient(client.id)
                return
            } else {
                if errno == EAGAIN || errno == EWOULDBLOCK {
                    return
                }
                if errno == EINTR {
                    continue
                }
                disconnectClient(client.id)
                return
            }
        }
    }

    private func drainLines(from client: ClientConnection) {
        let newline = UInt8(0x0A)
        while let nlIndex = client.readBuffer.firstIndex(of: newline) {
            let lineData = Data(client.readBuffer[client.readBuffer.startIndex..<nlIndex])
            client.readBuffer.removeSubrange(client.readBuffer.startIndex...nlIndex)

            let trimmed = lineData.filter { $0 != 0x0D } // strip \r if present
            guard !trimmed.isEmpty else { continue }

            handleLine(trimmed, for: client)
        }
    }

    private func handleLine(_ data: Data, for client: ClientConnection) {
        let request: RPCRequest
        do {
            request = try decoder.decode(RPCRequest.self, from: data)
        } catch {
            let errResp = RPCResponse.failure(
                id: "",
                code: RPCErrorCode.invalidParams,
                message: "Malformed JSON-RPC request: \(error.localizedDescription)"
            )
            if let encoded = encodeLine(errResp) {
                sendData(encoded, to: client)
            }
            return
        }

        let clientID = client.id
        let context = RPCClientContext(clientID: clientID) { [weak self] subscribed in
            self?.lock.withLock { state in
                state.clients[clientID]?.subscribedToStream = subscribed
            }
        }

        let requestHandler = self.handler
        Task { [weak self] in
            let response = await requestHandler(request, context)
            guard let self, let encoded = self.encodeLine(response) else { return }
            self.sendData(encoded, to: client)
        }
    }

    private func disconnectClient(_ clientID: Int) {
        let client: ClientConnection? = lock.withLock { state in
            state.clients.removeValue(forKey: clientID)
        }
        if let client {
            onDisconnect(clientID)
            closeClientConnection(client)
        }
    }

    private func closeClientConnection(_ client: ClientConnection) {
        let alreadyClosed = lock.withLock { _ -> Bool in
            if client.isClosed { return true }
            client.isClosed = true
            return false
        }
        guard !alreadyClosed else { return }
        client.readSource?.cancel()
        client.readSource = nil
    }

    private func encodeLine<T: Encodable>(_ value: T) -> Data? {
        guard var data = try? encoder.encode(value) else { return nil }
        data.append(0x0A)
        return data
    }

    private func sendData(_ data: Data, to client: ClientConnection) {
        client.writeQueue.async { [weak self] in
            guard let self else { return }
            let closed = self.lock.withLock { _ in client.isClosed }
            guard !closed else { return }

            let total = data.count
            var offset = 0

            data.withUnsafeBytes { rawBuf in
                guard let base = rawBuf.baseAddress else { return }
                while offset < total {
                    let written = Darwin.write(client.fd, base.advanced(by: offset), total - offset)
                    if written > 0 {
                        offset += written
                    } else if written < 0 {
                        if errno == EINTR {
                            continue
                        }
                        if errno == EAGAIN || errno == EWOULDBLOCK {
                            var pfd = pollfd(fd: client.fd, events: Int16(POLLOUT), revents: 0)
                            let pr = Darwin.poll(&pfd, 1, 2_000)
                            if pr > 0 {
                                continue
                            }
                        }
                        self.disconnectClient(client.id)
                        return
                    } else {
                        self.disconnectClient(client.id)
                        return
                    }
                }
            }
        }
    }
}
