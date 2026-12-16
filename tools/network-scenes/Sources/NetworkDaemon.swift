import Darwin
import Foundation
import SystemConfiguration

// Errors in the shared proxy code never cross the privilege boundary.
func L(_ text: String) -> String { text }

enum NetworkDaemon {
  static func isConsoleUser(_ user: uid_t) -> Bool {
    var uid: uid_t = 0, gid: gid_t = 0
    return user != 0 && SCDynamicStoreCopyConsoleUser(nil, &uid, &gid) != nil && uid == user
  }

  static func decode(_ payload: Data) throws -> [NetworkWrite] {
    guard !payload.isEmpty, payload.count <= NetworkIdentity.maxBytes else { throw NetworkWrite.Invalid.request }
    let operations = try JSONDecoder().decode([NetworkWrite].self, from: payload)
    try NetworkWrite.validate(operations)
    return operations
  }

  enum Failure: Error { case failed, uncertain }

  // Only two fixed system binaries can be launched. No shell, search path,
  // executable from an app bundle, inherited environment or writable logs.
  private static func run(_ executable: String, _ args: [String], until deadline: DispatchTime) throws {
    let task = Process(), exited = DispatchSemaphore(value: 0)
    task.executableURL = URL(fileURLWithPath: executable)
    task.arguments = args
    task.environment = ["PATH": "/usr/bin:/bin:/usr/sbin:/sbin", "LANG": "C"]
    task.currentDirectoryURL = URL(fileURLWithPath: "/")
    task.standardInput = FileHandle.nullDevice
    task.standardOutput = FileHandle.nullDevice
    task.standardError = FileHandle.nullDevice
    task.terminationHandler = { _ in exited.signal() }
    try task.run()
    guard exited.wait(timeout: min(deadline, .now() + 20)) == .success else {
      if task.isRunning { task.terminate() }
      throw Failure.uncertain
    }
    guard task.terminationReason == .exit, task.terminationStatus == 0 else { throw Failure.failed }
  }

  static func execute(_ write: NetworkWrite, uid: uid_t, pid: pid_t, until deadline: DispatchTime) throws {
    switch write {
    case .order(let names):
      try run("/usr/sbin/networksetup", ["-ordernetworkservices"] + names, until: deadline)
    case let .route(verb, host, gateway, device):
      var arguments = ["-n", verb.rawValue, "-host", host]
      if let ip = gateway { arguments.append(ip) }
      if let name = device {
        guard if_nametoindex(name) != 0 else { throw Failure.failed }
        arguments += ["-interface", name]
      }
      try run("/sbin/route", arguments, until: deadline)
    case .proxies(let data): try applyProxySettings(data)
    case .restore(let data): try restoreProxyPreferences(data)
    case let .dns(lease, ready):
      try NetworkDNSAccess.start(lease: lease, ready: ready, uid: uid, pid: pid)
    }
  }
}

private final class NetworkWriter: NSObject, NetworkServiceProtocol {
  private static let exclusive = DispatchSemaphore(value: 1)
  let uid: uid_t
  let pid: pid_t
  init(uid: uid_t, pid: pid_t) { self.uid = uid; self.pid = pid }

  func check(_ reply: @escaping (Int) -> Void) {
    reply(NetworkDaemon.isConsoleUser(uid) ? NetworkIdentity.version : 0)
  }

  func apply(_ payload: Data, reply: @escaping (String) -> Void) {
    // Do not queue a stale mutation behind another change. Validate the
    // complete batch before allowing even its first operation to run.
    guard NetworkDaemon.isConsoleUser(uid), let writes = try? NetworkDaemon.decode(payload),
          Self.exclusive.wait(timeout: .now()) == .success else { reply("rejected"); return }
    let deadline = DispatchTime.now() + 90
    let result: String
    do {
      for write in writes {
        guard DispatchTime.now() < deadline, NetworkDaemon.isConsoleUser(uid) else { throw NetworkDaemon.Failure.failed }
        try NetworkDaemon.execute(write, uid: uid, pid: pid, until: deadline)
      }
      result = "applied"
    } catch NetworkDaemon.Failure.uncertain { result = "uncertain" }
    catch { result = "failed" }
    Self.exclusive.signal()
    reply(result)
  }
}

private final class Listener: NSObject, NSXPCListenerDelegate {
  let rule: String
  init(rule: String) { self.rule = rule }

  func listener(_ listener: NSXPCListener, shouldAcceptNewConnection connection: NSXPCConnection) -> Bool {
    let uid = connection.effectiveUserIdentifier, pid = connection.processIdentifier
    guard pid > 1, NetworkDaemon.isConsoleUser(uid) else { return false }
    connection.setCodeSigningRequirement(rule)
    connection.exportedInterface = NSXPCInterface(with: NetworkServiceProtocol.self)
    connection.exportedObject = NetworkWriter(uid: uid, pid: pid)
    connection.resume()
    return true
  }
}

#if !LUOSHU_ACCESS_TEST
@main
struct NetworkServiceMain {
  static func main() {
    guard geteuid() == 0, let team = NetworkIdentity.team,
      let rule = NetworkIdentity.requirement(team: team, ids: [NetworkIdentity.app, NetworkIdentity.recovery])
    else { exit(EX_NOPERM) }
    let listener = NSXPCListener(machServiceName: NetworkIdentity.helper)
    let delegate = Listener(rule: rule)
    listener.delegate = delegate
    listener.resume()
    withExtendedLifetime((listener, delegate)) { dispatchMain() }
  }
}
#endif
