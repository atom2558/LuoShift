// Offline only. Never invokes the DNS listener, service registration or Dynamic Store.
import Darwin
import Foundation

@main
enum DNSAccessSmoke {
  private static func reject(_ operation: () throws -> Void, line: UInt = #line) {
    do {
      try operation()
      fatalError("Expected a rejected lease", line: line)
    } catch {}
  }

  static func main() throws {
    let fm = FileManager.default
    let home = URL(fileURLWithPath: fm.currentDirectoryPath).appendingPathComponent(".build").appendingPathComponent(UUID().uuidString)
    defer { try? fm.removeItem(at: home) }
    let session = UUID().uuidString.lowercased()
    let id = UUID().uuidString.lowercased()
    let dir = home.appendingPathComponent("Library/Application Support/NetworkScenes/dns-sessions/\(session)/\(id)")
    let lease = dir.appendingPathComponent("lease.json")
    let ready = dir.appendingPathComponent("dns-ready-\(id).json")
    let key = "State:/Network/Service/local.cofl.network-scenes.dns.\(id)/DNS"
    try fm.createDirectory(at: dir, withIntermediateDirectories: true, attributes: [.posixPermissions: 0o700])
    let payload: [String: Any] = [
      "version": 1, "id": id, "sessionID": session, "key": key, "managerPID": getpid(),
      "managerStart": "Sun Dec 13 06:21:15 2026", "appBundle": "/Applications/络枢.app",
      "endpoint": ["host": "127.0.0.1", "port": 1053], "domains": ["chatgpt.com", "openai.com"],
    ]
    func write(_ updates: [String: Any] = [:]) throws {
      let data = try JSONSerialization.data(withJSONObject: payload.merging(updates) { _, new in new })
      try data.write(to: lease, options: .atomic)
      try fm.setAttributes([.posixPermissions: 0o600], ofItemAtPath: lease.path)
    }
    func location(_ path: String, _ receipt: String, _ uid: uid_t = getuid()) throws -> NetworkDNSAccess.Location {
      try NetworkDNSAccess.Location(lease: path, ready: receipt, home: home.path, uid: uid, pid: getpid())
    }
    try write()
    let loc = try location(lease.path, ready.path)
    let original = try loc.read()
    precondition(original.endpoint.port == 1053 && original.key == key && !loc.confirmed())
    reject { _ = try location(lease.path, ready.path, 0) }
    reject { _ = try location(lease.path, ready.path, getuid() + 1).read() }
    reject { _ = try location(lease.path, ready.path + ".other") }
    reject { _ = try location(lease.path + "\0", ready.path) }
    reject { _ = try location(dir.path + "/../\(id)/lease.json", ready.path) }
    reject { _ = try location(lease.path.replacingOccurrences(of: "NetworkScenes", with: "Other"), ready.path) }
    for mismatch: [String: Any] in [
      ["version": 2], ["sessionID": id], ["id": session], ["key": "State:/Network/Global/DNS"],
      ["managerPID": getpid() + 1], ["managerStart": ""], ["appBundle": "relative.app"],
      ["endpoint": ["host": "192.0.2.1", "port": 53]], ["endpoint": ["host": "::1", "port": 0]],
      ["endpoint": ["host": "127.0.0.1", "port": 65536]], ["domains": ["example.org"]],
    ] {
      try write(mismatch)
      reject { _ = try loc.read() }
    }
    try write(["endpoint": ["host": "::1", "port": 8053]])
    let changed = try loc.read()
    precondition(changed != original && changed.endpoint.host == "::1")
    try fm.setAttributes([.posixPermissions: 0o644], ofItemAtPath: lease.path)
    reject { _ = try loc.read() }
    try write()
    let other = home.appendingPathComponent("other")
    try fm.linkItem(at: lease, to: other)
    reject { _ = try loc.read() }
    try fm.removeItem(at: lease)
    try fm.createSymbolicLink(at: lease, withDestinationURL: other)
    reject { _ = try loc.read() }
    try fm.removeItem(at: lease)
    try write()
    let moved = home.appendingPathComponent("moved")
    try fm.moveItem(at: dir, to: moved)
    try fm.createSymbolicLink(at: dir, withDestinationURL: moved)
    reject { _ = try loc.read() }
    try fm.removeItem(at: dir)
    try fm.moveItem(at: moved, to: dir)
    #if LUOSHU_DAEMON
    var watch = NetworkDNSAccess.Watch(now: 0)
    precondition(watch.keep(now: 0, live: true, confirmed: false, responds: false))
    precondition(watch.keep(now: 2, live: true, confirmed: false, responds: false))
    precondition(watch.keep(now: 4, live: true, confirmed: false, responds: false))
    precondition(!watch.keep(now: 6, live: true, confirmed: true, responds: false))
    watch = NetworkDNSAccess.Watch(now: 0)
    precondition(watch.keep(now: 4, live: true, confirmed: false, responds: true))
    precondition(!watch.keep(now: 8, live: true, confirmed: false, responds: true))
    precondition(watch.keep(now: 10, live: true, confirmed: true, responds: true))
    precondition(!watch.keep(now: 11, live: false, confirmed: true, responds: true))
    #else
    // The production entry point rejects a simulated home. Use the isolated writer to test
    // the receipt contract and ensure an existing file or symlink is never overwritten.
    reject { try NetworkDNSAccess.confirm(lease: lease.path, ready: ready.path) }
    try fm.createSymbolicLink(at: ready, withDestinationURL: other)
    let contents = try Data(contentsOf: other)
    reject { try NetworkDNSAccess.writeReceipt(loc) }
    let after = try Data(contentsOf: other)
    precondition(!loc.confirmed() && contents == after)
    try fm.removeItem(at: ready)
    try NetworkDNSAccess.writeReceipt(loc)
    precondition(loc.confirmed())
    reject { try NetworkDNSAccess.writeReceipt(loc) }
    try fm.removeItem(at: ready)
    precondition(!loc.confirmed())
    #endif
    try fm.removeItem(at: lease)
    reject { _ = try loc.read() }
    print("PASS isolated DNS lease, path, owner, domain, endpoint and receipt constraints")
  }
}
