// Both targets are offline. Never call submit() with live commands, register
// a service, execute the production AppleScript or write system preferences.
import Foundation

private func reject<T>(_ body: () throws -> T, line: UInt = #line) {
  do { _ = try body(); fatalError("Accepted invalid request", line: line) } catch {}
}

#if !LUOSHU_DAEMON
import AppKit
import ServiceManagement

private final class FakePeer: NSObject, NetworkServiceProtocol {
  var version: Int? = NetworkIdentity.version
  var answer: String? = "applied"
  var attempts = 0
  func check(_ reply: @escaping (Int) -> Void) { if let version { reply(version) } }
  func apply(_ payload: Data, reply: @escaping (String) -> Void) {
    attempts += 1
    if let answer { reply(answer) }
  }
}

private func testDelivery() {
  let service = FakePeer()
  func send() -> NetworkAccess.Result { NetworkAccess.transact(Data(), service: service, timeout: 0) }
  service.version = nil
  precondition(send() == .unavailable)
  service.version = -1
  precondition(send() == .unavailable)
  service.version = -2
  precondition(send() == .rejected)
  service.version = 99
  precondition(send() == .rejected && service.attempts == 0)
  service.version = NetworkIdentity.version
  precondition(send() == .applied)
  service.answer = "failed"
  precondition(send() == .failed)
  service.answer = "rejected"
  precondition(send() == .rejected)
  service.answer = "unknown"
  precondition(send() == .uncertain)
  service.answer = nil
  precondition(send() == .uncertain && service.attempts == 5)

  let tx = NetworkAccess.Transaction()
  let forbidden: () -> NetworkAccess.Result = { fatalError("Changed authority or repeated a write") }
  precondition(tx.dispatch(viaService: { .applied }, viaScript: forbidden) == .applied)
  precondition(tx.dispatch(viaService: { .unavailable }, viaScript: forbidden) == .rejected)
  let other = NetworkAccess.Transaction()
  precondition(other.dispatch(viaService: { .unavailable }, viaScript: { .failed }) == .failed)
  precondition(other.dispatch(viaService: forbidden, viaScript: { .applied }) == .applied)
  precondition(other.dispatch(viaService: forbidden, viaScript: { .cancelled }) == .cancelled)
  precondition(other.dispatch(viaService: forbidden, viaScript: forbidden) == .cancelled)
  let lost = NetworkAccess.Transaction()
  precondition(lost.dispatch(viaService: { .uncertain }, viaScript: forbidden) == .uncertain)
  precondition(lost.dispatch(viaService: forbidden, viaScript: forbidden) == .uncertain)
  print("PASS fake XPC, signature refusal, no replay, same-path rollback and cancellation")
}

private func testRemoval() {
  var state = SMAppService.Status.enabled
  let read = { state }
  let unexpected = { () -> Void in fatalError("Unexpected removal") }
  precondition(!NetworkAccess.confirmRemoval(status: read, unregister: {}))
  precondition(!NetworkAccess.confirmRemoval(status: read, unregister: { throw NetworkWrite.Invalid.request }))
  state = .notFound
  precondition(!NetworkAccess.confirmRemoval(status: read, unregister: unexpected))
  state = .requiresApproval
  precondition(NetworkAccess.confirmRemoval(status: read, unregister: { state = .notRegistered }))
  precondition(NetworkAccess.confirmRemoval(status: read, unregister: unexpected))
  print("PASS uninstall gate for delayed/failed removal, missing bundle, pending approval and absent service")
}

private func testSession() throws {
  typealias Session = SessionAuthorization
  let text = Session.quotedBatch([["/usr/sbin/networksetup", "-ordernetworkservices", "泊 ' Studio $(locale)"]])
  precondition(text == "set -e\n'/usr/sbin/networksetup' '-ordernetworkservices' '泊 '\\'' Studio $(locale)'")
  var error: NSDictionary?
  let echo = NSAppleScript(source: "on applybatch(batchText)\nreturn batchText\nend applybatch")!
  let result = echo.executeAppleEvent(Session.request(text), error: &error)
  guard error == nil, result.stringValue == text else {
    throw NSError(domain: "HandlerEcho", code: 1, userInfo: [NSLocalizedDescriptionKey: "\(String(describing: error))"])
  }
  guard Session.productionHandlerCompiles() else { throw NSError(domain: "CompileOnly", code: 1) }
  // This script only returns constants or raises synthetic AppleScript errors.
  Session.testSource = """
    on applybatch(batchText)
      if batchText contains "cancel" then error number -128
      if batchText contains "partial" then error number 1
      if batchText contains "timeout" then error number -1712
      return "applied"
    end applybatch
    """
  Session.now = 100
  precondition(Session.run([["ok"]]) == .applied)
  let first = Session.activeScript!
  Session.now = 399
  precondition(Session.run([["partial"]]) == .failed && Session.activeScript === first)
  precondition(Session.run([["ok"]]) == .applied && Session.activeScript === first)
  Session.now = 400
  precondition(Session.run([["ok"]]) == .applied && Session.activeScript !== first)
  precondition(Session.run([["cancel"]]) == .cancelled && Session.activeScript == nil)
  precondition(Session.run([["timeout"]]) == .uncertain && Session.activeScript == nil)
  precondition(Session.run([["ok"]]) == .applied)
  Session.clear()
  precondition(Session.activeScript == nil)
  print("PASS production handler compile only, inert AppleScript round trip, expiry, rollback, cancel, clear")
}

// The bridge smoke test creates a bundled engine fixture with subprocess.run
// disabled. Exercise two separate engine processes through a single UI host.
private func testConsecutiveSwitches() throws {
  let parent = URL(fileURLWithPath: FileManager.default.currentDirectoryPath).appendingPathComponent(".build")
  guard let base = Bundle.main.resourceURL?.resolvingSymlinksInPath(),
        base.deletingLastPathComponent().path == parent.resolvingSymlinksInPath().path,
        base.lastPathComponent.hasPrefix("bridge-smoke.") else { fatalError("Missing bridge test fixture") }
  let fixture = base.appendingPathComponent("network_scenes.py")
  let directory = NSHomeDirectory() + "/Library/Application Support/NetworkScenes"
  func run(_ command: String, _ tag: String) throws -> Bool {
    let order = ["/usr/sbin/networksetup", "-ordernetworkservices", "Wi-Fi", tag]
    let data = try EngineRunner.execute(script: fixture, command: command, directory: directory,
                                        request: ["batches": [[order]]])
    return (try JSONSerialization.jsonObject(with: data) as? [String: Any])?["confirmed"] as? Bool == true
  }
  let one = try run("apply", "Test LAN")
  guard let current = SessionAuthorization.activeScript, one else { fatalError("First fixture failed") }
  let two = try run("restore", "Test LAN 2")
  precondition(two && current === SessionAuthorization.activeScript)
  let aborted = try run("default", "cancel")
  precondition(!aborted && SessionAuthorization.activeScript == nil)
  print("PASS separate engine invocations via shared UI session with inert script and cancellation")
}
#endif

@main
enum NetworkAccessSmoke {
  static func main() throws {
    precondition(NetworkIdentity.team == nil)
    let ids = [NetworkIdentity.app, NetworkIdentity.recovery]
    precondition(NetworkIdentity.requirement(team: "ABC123DEF4", ids: ids) != nil)
    precondition(NetworkIdentity.requirement(team: "ABC123DEF4", ids: ["x"]) == nil)
    precondition(NetworkIdentity.requirement(team: "ABC\"23DEF4", ids: ids) == nil)
    let route = NetworkWrite.route(.add, host: "192.0.2.1", gateway: "192.0.2.254", interface: nil)
    let viaTunnel = NetworkWrite.route(.change, host: "203.0.113.8", gateway: nil, interface: "utun12")
    let order = NetworkWrite.order(["Wi-Fi", "Ethernet ' A"])
    let endpoint = ProxyEndpoint(enabled: true, server: "127.0.0.1", port: 8080, authenticated: false)
    let target = ProxySettings(http: endpoint, https: endpoint, socks: endpoint, pac: PAC(enabled: false, url: ""),
                               discovery: false, bypass: ["*.local", "localhost"])
    let encoded = try JSONEncoder().encode(["Wi-Fi": target]).base64EncodedString()
    let records: [String: Any] = ["version": 1, "services": ["id": ["hasProtocol": false]]]
    let snapshot = try PropertyListSerialization.data(fromPropertyList: records, format: .binary, options: 0).base64EncodedString()
    let id = UUID().uuidString.lowercased()
    let dir = "/fixture/dns-sessions/\(UUID().uuidString.lowercased())/\(id)"
    let dns = NetworkWrite.dns(lease: dir + "/lease.json", ready: dir + "/dns-ready-\(id).json")
    let valid: [NetworkWrite] = [order, route, viaTunnel, .proxies(encoded)]
    try NetworkWrite.validate(valid)
    try NetworkWrite.validate([.restore(snapshot)])
    try NetworkWrite.validate([dns])
    try NetworkWrite.validate([.route(.change, host: "192.0.2.9", gateway: "127.0.0.1", interface: nil)])
    var many = target
    many.bypass = (0...4096).map { "test-\($0).example" }
    try NetworkWrite.validate([.proxies(try JSONEncoder().encode(["LAN": many]).base64EncodedString())])
    let invalid: [[NetworkWrite]] = [
      [], [order, order], [.order(["-help"])], [.order(["a", "a"])], [.order(["en0\n"])],
      [.route(.add, host: "224.0.0.1", gateway: nil, interface: "en0")],
      [.route(.add, host: "127.0.0.1", gateway: nil, interface: "en0")],
      [.route(.add, host: "255.255.255.255", gateway: nil, interface: "en0")],
      [route, route], [.route(.delete, host: "default", gateway: nil, interface: nil)],
      [.route(.delete, host: "192.0.2.8", gateway: "192.0.2.1", interface: nil)],
      [.route(.change, host: "192.0.2.8", gateway: nil, interface: "en0;false")],
      [.route(.add, host: "192.0.2.8", gateway: nil, interface: nil)],
      [.route(.add, host: "0.0.0.0", gateway: nil, interface: "en0")],
      [.proxies(snapshot)], [.restore(encoded)], [.restore(snapshot), .proxies(encoded)],
      [dns, order], [.dns(lease: dir + "/lease.json", ready: "/tmp/other")],
    ]
    for batch in invalid { reject { try NetworkWrite.validate(batch) } }
    #if LUOSHU_DAEMON
    let verified = try NetworkDaemon.decode(JSONEncoder().encode(valid))
    precondition(verified == valid)
    precondition(!NetworkDaemon.isConsoleUser(0))
    for batch in invalid { reject { try NetworkDaemon.decode(JSONEncoder().encode(batch)) } }
    reject { try NetworkDaemon.decode(Data(repeating: 0, count: 1_048_577)) }
    reject { try NetworkDaemon.decode(Data(#"[{"run":{"_0":"cmd"}}]"#.utf8)) }
    print("PASS daemon request decoding, bounds, malformed batches and root refusal")
    #else
    let bin = URL(fileURLWithPath: "/fixture")
    let rows = [
      ["/usr/sbin/networksetup", "-ordernetworkservices", "Wi-Fi", "Ethernet ' A"],
      ["/sbin/route", "-n", "add", "-host", "192.0.2.1", "192.0.2.254"],
      ["/sbin/route", "-n", "change", "-host", "203.0.113.8", "-interface", "utun12"],
      ["/fixture/NetworkScenes", "--apply-proxies", encoded],
    ]
    let parsed = try NetworkWrite.parse(rows, bin: bin)
    precondition(parsed == valid)
    reject { try NetworkWrite.parse([["/bin/sh", "-c", "true"]], bin: bin) }
    reject { try NetworkWrite.parse([["/other/NetworkScenes", "--apply-proxies", encoded]], bin: bin) }
    reject { try NetworkWrite.parse([["/sbin/route", "-n", "add", "-net", "192.0.2.1", "192.0.2.254"]], bin: bin) }
    precondition(!NetworkAccess.canRegister && !NetworkAccess.isEnabled)
    print("PASS client signing rules, local registration guard, typed operation allowlist")
    testDelivery()
    testRemoval()
    try testSession()
    try testConsecutiveSwitches()
    #endif
  }
}
