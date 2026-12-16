import Foundation
import Network
import Darwin

private enum RelayError: Error {
    case arguments(String)
}

private struct Options {
    let listenPort: UInt16
    let upstreamHost: String
    let upstreamPort: UInt16

    init(_ arguments: [String]) throws {
        var values: [String: String] = [:]
        var index = 1
        let allowed = ["--listen-port", "--upstream-host", "--upstream-port"]
        while index < arguments.count {
            let key = arguments[index]
            guard allowed.contains(key), index + 1 < arguments.count, values[key] == nil else {
                throw RelayError.arguments("Invalid relay arguments")
            }
            values[key] = arguments[index + 1]
            index += 2
        }
        guard let listen = UInt16(values["--listen-port"] ?? ""), listen > 0,
              let upstream = UInt16(values["--upstream-port"] ?? ""), upstream > 0 else {
            throw RelayError.arguments("Ports must be integers from 1 to 65535")
        }
        let host = values["--upstream-host"] ?? "127.0.0.1"
        guard ["127.0.0.1", "localhost", "::1"].contains(host) else {
            throw RelayError.arguments("Upstream must be a loopback address")
        }
        let normalized = host == "localhost" ? "127.0.0.1" : host
        guard normalized != "127.0.0.1" || listen != upstream else {
            throw RelayError.arguments("Relay cannot forward to itself")
        }
        listenPort = listen
        upstreamHost = normalized
        upstreamPort = upstream
    }
}

private final class PipePair {
    let client: NWConnection
    let upstream: NWConnection
    let queue: DispatchQueue
    var onClose: (() -> Void)?
    private var closed = false
    private var ended = Set<Int>()

    init(client: NWConnection, options: Options, queue: DispatchQueue) {
        self.client = client
        self.queue = queue
        upstream = NWConnection(host: NWEndpoint.Host(options.upstreamHost),
                                port: NWEndpoint.Port(rawValue: options.upstreamPort)!, using: .tcp)
    }

    func start() {
        client.stateUpdateHandler = { [weak self] state in
            if case .failed = state { self?.close() }
        }
        upstream.stateUpdateHandler = { [weak self] state in
            guard let self = self, !self.closed else { return }
            switch state {
            case .ready:
                self.forward(self.client, to: self.upstream, direction: 0)
                self.forward(self.upstream, to: self.client, direction: 1)
            case .waiting, .failed:
                self.close()
            default:
                break
            }
        }
        client.start(queue: queue)
        upstream.start(queue: queue)
    }

    private func forward(_ source: NWConnection, to destination: NWConnection, direction: Int) {
        guard !closed else { return }
        source.receive(minimumIncompleteLength: 1, maximumLength: 65536) { [weak self] data, _, complete, error in
            guard let self = self, !self.closed else { return }
            guard error == nil else { self.close(); return }
            let afterSend: (NWError?) -> Void = { [weak self] error in
                guard let self = self, !self.closed else { return }
                guard error == nil else { self.close(); return }
                if complete {
                    self.finishWriting(destination, direction: direction)
                } else {
                    self.forward(source, to: destination, direction: direction)
                }
            }
            if let data = data, !data.isEmpty {
                destination.send(content: data, completion: .contentProcessed(afterSend))
            } else {
                afterSend(nil)
            }
        }
    }

    private func finishWriting(_ destination: NWConnection, direction: Int) {
        destination.send(content: nil, contentContext: .finalMessage, isComplete: true,
                         completion: .contentProcessed { [weak self] error in
            guard let self = self, !self.closed else { return }
            guard error == nil else { self.close(); return }
            self.ended.insert(direction)
            if self.ended.count == 2 { self.close() }
        })
    }

    func close() {
        guard !closed else { return }
        closed = true
        client.stateUpdateHandler = nil
        upstream.stateUpdateHandler = nil
        client.cancel()
        upstream.cancel()
        let callback = onClose
        onClose = nil
        callback?()
    }
}

private final class RelayServer {
    let queue = DispatchQueue(label: "local.network-scenes.proxy-relay")
    let listener: NWListener
    let options: Options
    private var pairs: [UUID: PipePair] = [:]
    private var signals: [DispatchSourceSignal] = []

    init(options: Options) throws {
        self.options = options
        let parameters = NWParameters.tcp
        parameters.requiredLocalEndpoint = .hostPort(host: "127.0.0.1",
            port: NWEndpoint.Port(rawValue: options.listenPort)!)
        parameters.allowLocalEndpointReuse = true
        listener = try NWListener(using: parameters)
    }

    func start() {
        listener.newConnectionHandler = { [weak self] connection in
            guard let self = self else { connection.cancel(); return }
            let id = UUID()
            let pair = PipePair(client: connection, options: self.options, queue: self.queue)
            pair.onClose = { [weak self] in self?.pairs.removeValue(forKey: id) }
            self.pairs[id] = pair
            pair.start()
        }
        listener.stateUpdateHandler = { [weak self] state in
            switch state {
            case .ready:
                FileHandle.standardOutput.write(Data("READY\n".utf8))
            case .waiting, .failed:
                self?.stop()
                exit(1)
            default:
                break
            }
        }
        for number in [SIGTERM, SIGINT] {
            signal(number, SIG_IGN)
            let source = DispatchSource.makeSignalSource(signal: number, queue: queue)
            source.setEventHandler { [weak self] in self?.stop(); exit(0) }
            source.resume()
            signals.append(source)
        }
        signal(SIGPIPE, SIG_IGN)
        listener.start(queue: queue)
    }

    private func stop() {
        listener.cancel()
        let active = Array(pairs.values)
        for pair in active { pair.close() }
        pairs.removeAll()
    }
}

do {
    let options = try Options(CommandLine.arguments)
    let server = try RelayServer(options: options)
    server.start()
    withExtendedLifetime(server) { dispatchMain() }
} catch {
    FileHandle.standardError.write(Data("Proxy relay could not start.\n".utf8))
    exit(2)
}
