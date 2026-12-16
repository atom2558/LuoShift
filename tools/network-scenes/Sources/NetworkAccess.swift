import AppKit
import ServiceManagement
import Security

// Only the GUI process talks to the system service. The Python engine cannot
// register the daemon, select a service name or send arbitrary RPC arguments.
enum NetworkAccess {
  enum Result: Equatable { case applied, unavailable, rejected, failed, uncertain, cancelled }
  static let plistName = NetworkIdentity.helper + ".plist"
  static let service = SMAppService.daemon(plistName: plistName)
  private static let prefs = UserDefaults(suiteName: NetworkIdentity.app) ?? .standard
  private static let approval = "LuoshuManagedNetworkApproval"
  private static let reuse = "LuoshuShortAuthorizationReuse"
  private static let mainBundle = Bundle.main.bundleIdentifier == NetworkIdentity.app
  static var canRegister: Bool {
    guard mainBundle, NetworkIdentity.team != nil else { return false }
    let bundle = Bundle.main.bundleURL.resolvingSymlinksInPath()
    return bundle.deletingLastPathComponent().path == "/Applications" &&
      FileManager.default.fileExists(atPath: bundle.appendingPathComponent("Contents/Library/LaunchDaemons/" + plistName).path)
  }
  static var isEnabled: Bool {
    guard prefs.bool(forKey: approval), NetworkIdentity.team != nil else { return false }
    if mainBundle { return canRegister && service.status == .enabled }
    // The independently staged recovery app cannot register its sibling's
    // plist. It must still complete a signed handshake before sending a write.
    return Bundle.main.bundleIdentifier == NetworkIdentity.recovery
  }
  static var shortReuse: Bool { prefs.object(forKey: reuse) as? Bool ?? true }
  static var shouldBridge: Bool { isEnabled || shortReuse }
  static func setOptIn(_ enabled: Bool) {
    prefs.set(enabled, forKey: approval)
    SessionAuthorization.clear()
  }
  static func setShortReuse(_ enabled: Bool) {
    prefs.set(enabled, forKey: reuse)
    if !enabled { SessionAuthorization.clear() }
  }

  // Keep a batch and its rollback on the same path. A lost response cannot
  // trigger another system prompt or replay a request that might have run.
  final class Transaction {
    private enum Path { case undecided, service, script }
    private var path: Path = .undecided
    private var stopped: Result?

    func submit(_ commands: [[String]]) -> Result {
      guard let executable = Bundle.main.executableURL else { return .rejected }
      let bin = executable.resolvingSymlinksInPath().deletingLastPathComponent()
      guard let writes = try? NetworkWrite.parse(commands, bin: bin),
            let payload = try? JSONEncoder().encode(writes),
            payload.count <= NetworkIdentity.maxBytes else { return .rejected }
      return dispatch(viaService: {
        guard isEnabled, let team = NetworkIdentity.team,
              let requirement = NetworkIdentity.requirement(team: team, ids: [NetworkIdentity.helper])
        else { return .unavailable }
        let result = send(payload, requirement: requirement)
        if result == .applied, case let .dns(lease, ready) = writes.first {
          do { try NetworkDNSAccess.confirm(lease: lease, ready: ready) }
          catch { return .failed }
        }
        return result
      }, viaScript: {
        return shortReuse ? SessionAuthorization.run(commands) : .unavailable
      })
    }

    func dispatch(viaService: () -> Result, viaScript: () -> Result) -> Result {
      if let stopped { return stopped }
      var result: Result = .unavailable
      if path != .script {
        result = viaService()
        if result != .unavailable { path = .service }
      }
      if path != .service {
        result = viaScript()
        if result != .unavailable { path = .script }
      }
      if result == .unavailable && path != .undecided { result = .rejected }
      if result != .applied && result != .failed { stopped = result }
      return result
    }
  }

  // XPC invalidation after submission is ambiguous, including daemon upgrades.
  // The engine must leave its pending journal intact instead of submitting twice.
  private final class Response {
    private let lock = NSLock()
    private var first: Result?
    private let ready = DispatchSemaphore(value: 0)
    func receive(_ result: Result) {
      lock.lock()
      defer { lock.unlock() }
      guard first == nil else { return }
      first = result
      ready.signal()
    }
    func wait(seconds: Int, otherwise: Result) -> Result {
      guard ready.wait(timeout: .now() + .seconds(seconds)) == .success else { return otherwise }
      lock.lock()
      defer { lock.unlock() }
      return first ?? otherwise
    }
  }

  static func transact(_ payload: Data, service: NetworkServiceProtocol, timeout: Int = 120) -> Result {
    let checked = Response()
    service.check { checked.receive($0 == -1 ? .unavailable : ($0 == NetworkIdentity.version ? .applied : .rejected)) }
    let status = checked.wait(seconds: min(5, timeout), otherwise: .unavailable)
    guard status == .applied else { return status }
    let applied = Response()
    service.apply(payload) { value in
      switch value {
      case "applied": applied.receive(.applied)
      case "rejected": applied.receive(.rejected)
      case "failed": applied.receive(.failed)
      default: applied.receive(.uncertain)
      }
    }
    return applied.wait(seconds: timeout, otherwise: .uncertain)
  }

  private static func send(_ payload: Data, requirement: String) -> Result {
    let connection = NSXPCConnection(machServiceName: NetworkIdentity.helper, options: .privileged)
    connection.remoteObjectInterface = NSXPCInterface(with: NetworkServiceProtocol.self)
    connection.setCodeSigningRequirement(requirement)
    connection.resume()
    defer { connection.invalidate() }
    // An error before a write can use the ordinary system prompt. Once the
    // operation has been dispatched the only safe result on disconnect is unknown.
    let peer = ConnectionPeer(connection: connection)
    return transact(payload, service: peer)
  }

  private final class ConnectionPeer: NSObject, NetworkServiceProtocol {
    let connection: NSXPCConnection
    init(connection: NSXPCConnection) { self.connection = connection }
    func check(_ reply: @escaping (Int) -> Void) {
      guard let remote = connection.remoteObjectProxyWithErrorHandler({ error in
        let failure = error as NSError
        let invalidSignature = failure.domain == NSCocoaErrorDomain && failure.code == NSXPCConnectionCodeSigningRequirementFailure
        reply(invalidSignature ? -2 : -1)
      }) as? NetworkServiceProtocol
      else { reply(-1); return }
      remote.check(reply)
    }
    func apply(_ payload: Data, reply: @escaping (String) -> Void) {
      guard let remote = connection.remoteObjectProxyWithErrorHandler({ _ in reply("uncertain") }) as? NetworkServiceProtocol
      else { reply("uncertain"); return }
      remote.apply(payload, reply: reply)
    }
  }

  // Unregister from the owning app before the separate recovery utility moves
  // the bundle. A staged app cannot use its own SMAppService to manage a sibling.
  static func unregisterForRemoval() -> Bool {
    guard mainBundle else { return false }
    guard NetworkIdentity.team != nil else { return !prefs.bool(forKey: approval) }
    let cleared = confirmRemoval(status: { service.status }, unregister: { try service.unregister() })
    if cleared { setOptIn(false) }
    return cleared
  }

  static func confirmRemoval(status: () -> SMAppService.Status, unregister: () throws -> Void) -> Bool {
    switch status() {
    case .notRegistered: return true
    case .enabled, .requiresApproval:
      do { try unregister() } catch { return false }
      return status() == .notRegistered
    default: return false
    }
  }

  static func prepareRemoval(_ target: URL) -> Bool {
    let optedIn = prefs.bool(forKey: approval)
    guard let team = NetworkIdentity.team, let rule = NetworkIdentity.requirement(team: team, ids: [NetworkIdentity.app]),
          let requirement = NetworkIdentity.parsed(rule) else { return !optedIn }
    let plist = target.appendingPathComponent("Contents/Library/LaunchDaemons/" + plistName)
    guard FileManager.default.fileExists(atPath: plist.path) else { return !optedIn }
    var code: SecStaticCode?
    guard SecStaticCodeCreateWithPath(target as CFURL, [], &code) == errSecSuccess,
      let code = code, SecStaticCodeCheckValidity(code, [], requirement) == errSecSuccess,
      let exe = Bundle(url: target)?.executableURL else { return false }
    let process = Process()
    process.executableURL = exe
    process.arguments = ["--unregister-network-helper"]
    process.standardInput = FileHandle.nullDevice
    process.standardOutput = FileHandle.nullDevice
    process.standardError = FileHandle.nullDevice
    let exited = DispatchSemaphore(value: 0)
    process.terminationHandler = { _ in exited.signal() }
    do { try process.run() } catch { return false }
    // If unregistration is delayed, leave the app and configuration in place.
    guard exited.wait(timeout: .now() + 20) == .success else { return false }
    return process.terminationReason == .exit && process.terminationStatus == 0
  }
}
