// Compile Sources/{EngineRunner,Localization}.swift and this file with
// -D LUOSHU_BRIDGE_TEST -D LUOSHU_HELPER into an empty .build/bridge-smoke.*
// directory. Run from packaging/macos. Uses the bundled runtime only.
#if LUOSHU_BRIDGE_TEST
import Foundation

enum NetworkAccess {
  enum Result: String { case applied, unavailable, rejected, failed, uncertain, cancelled }
  static var shouldBridge = true
  static var supplied: [Result] = []
  static var submissions: [[[String]]] = []

  static var transactions: [UUID] = []

  final class Transaction {
    private let id = UUID()

    func submit(_ commands: [[String]]) -> NetworkAccess.Result {
      transactions.append(id)
      submissions.append(commands)
      return supplied.removeFirst()
    }
  }
}

@main
struct BridgeSmoke {
  static func main() throws {
    let root = URL(fileURLWithPath: FileManager.default.currentDirectoryPath, isDirectory: true)
    guard let sandbox = Bundle.main.resourceURL?.resolvingSymlinksInPath(),
      sandbox.deletingLastPathComponent().path == root.appendingPathComponent(".build").resolvingSymlinksInPath().path,
      sandbox.lastPathComponent.hasPrefix("bridge-smoke.")
    else { fatalError("Build this isolated test in .build/bridge-smoke.XXXXXX") }
    let script = sandbox.appendingPathComponent("network_scenes.py")
    let runtime = root.appendingPathComponent(".build/Runtime")
    try FileManager.default.createSymbolicLink(at: sandbox.appendingPathComponent("Runtime"), withDestinationURL: runtime)
    let fixture = #"""
    import os, sys
    sys.path.insert(0, os.path.abspath("../../platforms/macos"))
    import network_scenes as engine
    def deny(*args, **kwargs):
        raise AssertionError("unmocked external call")
    def mock(command, payload, store):
        assert "LUOSHU_ADMIN_BRIDGE" not in os.environ
        if not payload.get("batches"):
            return {"bridged": engine.ADMIN_BRIDGE is not None}
        for batch in payload["batches"]:
            engine.admin(batch)
        return {"confirmed": True}
    engine.subprocess.run = deny
    engine.dispatch = mock
    engine.main()
    """#
    try Data(fixture.utf8).write(to: script, options: .withoutOverwriting)
    // The default location is passed as a string only. The fixture does not
    // read/write any settings, touch the network, or launch real helpers.
    let directory = NSHomeDirectory() + "/Library/Application Support/NetworkScenes"
    func run(_ command: String, _ batches: [[[String]]] = [], path: String? = nil) throws -> [String: Any] {
      let data = try EngineRunner.execute(script: script, command: command, directory: path ?? directory,
                                          request: ["batches": batches, "sample": "日本語\n{}"])
      return try JSONSerialization.jsonObject(with: data) as! [String: Any]
    }
    for command in ["save", "inspect", "plan", "profiles", "recovery-status", "client-save", "probe"] {
      let reply = try run(command)
      precondition(reply["bridged"] as? Bool == false)
    }
    for command in ["apply", "restore", "default", "session-restore", "session-cleanup", "dns-reconcile",
                    "recovery-restore", "recovery-uninstall-prepare"] {
      let reply = try run(command)
      precondition(reply["bridged"] as? Bool == true)
    }
    let custom = try run("apply", path: sandbox.path)
    precondition(custom["bridged"] as? Bool == false)
    NetworkAccess.shouldBridge = false
    let disabled = try run("apply")
    precondition(disabled["bridged"] as? Bool == false)
    NetworkAccess.shouldBridge = true
    let change = [["/usr/sbin/networksetup", "-ordernetworkservices", "Wi-Fi", "工位网卡"]]
    let restore = [["/sbin/route", "-n", "delete", "-host", "192.0.2.1"]]
    let bin = sandbox.deletingLastPathComponent().appendingPathComponent("MacOS")
    let snapshot = Data(repeating: 65, count: 70_000).base64EncodedString()
    let proxy = [[bin.appendingPathComponent("NetworkScenes").path, "--restore-proxy-preferences", snapshot]]
    let session = UUID().uuidString.lowercased()
    let lease = UUID().uuidString.lowercased()
    let prefix = directory + "/dns-sessions/" + session + "/" + lease
    let dns = [[bin.appendingPathComponent("LuoshuDNS").path, "--start", prefix + "/lease.json",
                prefix + "/dns-ready-" + lease + ".json"]]
    let batches = [change, proxy, dns, restore]
    NetworkAccess.supplied = Array(repeating: .applied, count: batches.count)
    let result = try run("apply", batches)
    precondition(result["confirmed"] as? Bool == true && NetworkAccess.submissions == batches)
    precondition(Set(NetworkAccess.transactions).count == 1)
    for outcome in [NetworkAccess.Result.rejected, .failed, .uncertain, .cancelled] {
      NetworkAccess.supplied = [outcome]
      let result = try run("apply", [change])
      precondition(result["ok"] as? Bool == false && NetworkAccess.supplied.isEmpty)
    }
    precondition(Set(NetworkAccess.transactions).count == 5)
    let count = NetworkAccess.submissions.count
    for invalid in [[["/tmp/NetworkScenes", "--apply-proxies", "YQ=="]], [["/usr/bin/true"]],
                    [["/usr/sbin/networksetup", "-listallnetworkservices", "Wi-Fi"]]] {
      let denied = try run("apply", [invalid])
      precondition(denied["ok"] as? Bool == false && NetworkAccess.submissions.count == count)
    }
    print("PASS EngineRunner IPC: 7 non-writing commands, 8 write paths, disabled/custom directory, 4 batches, 4 failures, 3 rejected payloads")
  }
}
#endif
