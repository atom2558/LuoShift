import Darwin
import Foundation
import Security

// Version the wire format separately from the app. Never send an executable,
// shell script, arbitrary command line or output destination across XPC.
enum NetworkWrite: Codable, Equatable {
  enum Verb: String, Codable { case add, change, delete }
  case order([String])
  case route(Verb, host: String, gateway: String?, interface: String?)
  case proxies(String)
  case restore(String)
  case dns(lease: String, ready: String)

  enum Invalid: Error { case request }
  private static func text(_ value: String, limit: Int = 1024) -> Bool {
    !value.isEmpty && value.utf8.count <= limit &&
      value.rangeOfCharacter(from: .controlCharacters) == nil
  }

  private static func ipv4(_ address: String) -> Bool {
    var ip = in_addr()
    guard text(address, limit: 15), inet_pton(AF_INET, address, &ip) == 1 else { return false }
    let number = UInt32(bigEndian: ip.s_addr)
    let first = number >> 24
    // Match the engine's IPv4 profile validation, including unusual networks
    // preserved in existing profiles. Only individual host routes are allowed.
    return number != 0 && number != UInt32.max && first != 127 && !(224...239).contains(first)
  }

  private static func validateSettings(_ encoded: String) -> Bool {
    guard let data = Data(base64Encoded: encoded),
      let map = try? JSONDecoder().decode([String: ProxySettings].self, from: data),
      map.count == 1, let (name, settings) = map.first, text(name),
      settings.bypass.allSatisfy({ text($0) }),
      settings.pac.url.isEmpty || text(settings.pac.url, limit: 8192),
      !settings.pac.enabled || !settings.pac.url.isEmpty else { return false }
    return [settings.http, settings.https, settings.socks].allSatisfy {
      (0...65535).contains($0.port) && ($0.server.isEmpty || text($0.server)) &&
        (!$0.enabled || ($0.port > 0 && !$0.server.isEmpty))
    }
  }

  // Replaying a previously captured record can change only the proxy protocol
  // of an existing service. Never use its dictionary as general SCPreferences.
  private static func validateSnapshot(_ value: String) -> Bool {
    guard let data = Data(base64Encoded: value),
          let snapshot = try? PropertyListSerialization.propertyList(from: data, format: nil) as? [String: Any],
          snapshot["version"] as? Int == 1,
          let records = snapshot["services"] as? [String: [String: Any]], records.count <= 256 else { return false }
    for (key, record) in records {
      guard text(key), let present = record["hasProtocol"] as? Bool else { return false }
      if !present { continue }
      guard record["enabled"] is Bool, let configured = record["hasConfiguration"] as? Bool else { return false }
      if configured {
        guard let fields = record["configuration"] as? [String: Any], fields.count <= 256,
              fields.keys.allSatisfy({ text($0) }) else { return false }
      }
    }
    return true
  }

  static func validate(_ writes: [NetworkWrite]) throws {
    guard !writes.isEmpty, writes.count <= 1024 else { throw Invalid.request }
    var hasOrder = false, restore = false, proxies = false
    var destinations = Set<String>()
    for write in writes {
      switch write {
      case .order(let names):
        guard !hasOrder, (1...256).contains(names.count), Set(names).count == names.count,
          names.allSatisfy({ text($0) && !$0.hasPrefix("-") }) else { throw Invalid.request }
        hasOrder = true
      case let .route(verb, host, gateway, device):
        guard ipv4(host), destinations.insert(host).inserted else { throw Invalid.request }
        switch (verb, gateway, device) {
        case (.delete, nil, nil): break
        case (.delete, _, _): throw Invalid.request
        case (_, .some(let ip), nil):
          // Older routes may use a loopback gateway or the peer itself.
          // New profile creation still rejects those combinations in the engine.
          guard ipv4(ip) || ip == "127.0.0.1" else { throw Invalid.request }
        case (_, nil, .some(let name)):
          guard text(name, limit: 15),
            name.range(of: #"^[A-Za-z][A-Za-z0-9_.-]{0,14}$"#, options: .regularExpression) != nil
          else { throw Invalid.request }
        default: throw Invalid.request
        }
      case .proxies(let data):
        guard !restore, validateSettings(data) else { throw Invalid.request }
        proxies = true
      case .restore(let data):
        guard !proxies, !restore, validateSnapshot(data) else { throw Invalid.request }
        restore = true
      case let .dns(lease, ready):
        let url = URL(fileURLWithPath: lease)
        let id = url.deletingLastPathComponent()
        let session = id.deletingLastPathComponent()
        guard writes.count == 1, text(lease, limit: 4096), text(ready, limit: 4096),
          lease.hasPrefix("/"), url.standardizedFileURL.path == lease,
          url.lastPathComponent == "lease.json",
          UUID(uuidString: id.lastPathComponent)?.uuidString.lowercased() == id.lastPathComponent,
          UUID(uuidString: session.lastPathComponent)?.uuidString.lowercased() == session.lastPathComponent,
          session.deletingLastPathComponent().lastPathComponent == "dns-sessions",
          ready == id.appendingPathComponent("dns-ready-" + id.lastPathComponent + ".json").path
        else { throw Invalid.request }
      }
    }
  }

  #if !LUOSHU_DAEMON
  static func parse(_ commands: [[String]], bin: URL) throws -> [NetworkWrite] {
    let proxy = bin.appendingPathComponent("NetworkScenes").path
    let dns = bin.appendingPathComponent("LuoshuDNS").path
    guard !commands.isEmpty, commands.count <= 1024 else { throw Invalid.request }
    let writes = try commands.map { cmd -> NetworkWrite in
      guard cmd.count >= 3 else { throw Invalid.request }
      switch cmd[0] {
      case "/usr/sbin/networksetup" where cmd[1] == "-ordernetworkservices":
        return .order(Array(cmd.dropFirst(2)))
      case "/sbin/route" where (5...7).contains(cmd.count) && cmd[1] == "-n" && cmd[3] == "-host":
        guard let verb = Verb(rawValue: cmd[2]), cmd.count != 7 || cmd[5] == "-interface" else { throw Invalid.request }
        return .route(verb, host: cmd[4], gateway: cmd.count == 6 ? cmd[5] : nil,
                      interface: cmd.count == 7 ? cmd[6] : nil)
      case proxy where cmd.count == 3 && cmd[1] == "--apply-proxies": return .proxies(cmd[2])
      case proxy where cmd.count == 3 && cmd[1] == "--restore-proxy-preferences": return .restore(cmd[2])
      case dns where cmd.count == 4 && cmd[1] == "--start": return .dns(lease: cmd[2], ready: cmd[3])
      default: throw Invalid.request
      }
    }
    try validate(writes)
    return writes
  }
  #endif
}

@objc(LuoshuNetworkServiceV1)
protocol NetworkServiceProtocol {
  func check(_ reply: @escaping (Int) -> Void)
  func apply(_ payload: Data, reply: @escaping (String) -> Void)
}

enum NetworkIdentity {
  static let app = "local.cofl.network-scenes"
  static let recovery = app + ".recovery-tool"
  static let helper = app + ".network-helper"
  static let version = 1
  static let maxBytes = 1_048_576

  // Resolve the team from our own verified Developer ID signature. No stored
  // certificate, user-provided identity, bare PID or ad-hoc ID is trusted.
  static func requirement(team: String, ids: [String]) -> String? {
    guard team.utf8.count == 10, team.utf8.allSatisfy({ (65...90).contains($0) || (48...57).contains($0) }),
      !ids.isEmpty, ids.allSatisfy({ [app, recovery, helper].contains($0) }) else { return nil }
    let targets = ids.map { "identifier \"" + $0 + "\"" }.joined(separator: " or ")
    let rule = "anchor apple generic and certificate 1[field.1.2.840.113635.100.6.2.6] exists " +
      "and certificate leaf[field.1.2.840.113635.100.6.1.13] exists " +
      "and certificate leaf[subject.OU] = \"" + team + "\" and (" + targets + ")"
    return parsed(rule) == nil ? nil : rule
  }

  static func parsed(_ rule: String) -> SecRequirement? {
    var req: SecRequirement?
    guard SecRequirementCreateWithString(rule as CFString, [], &req) == errSecSuccess else { return nil }
    return req
  }

  static let team: String? = {
    var code: SecCode?
    var staticCode: SecStaticCode?
    var info: CFDictionary?
    #if LUOSHU_DAEMON
    let allowed = [helper]
    #else
    let allowed = [app, recovery]
    #endif
    guard SecCodeCopySelf([], &code) == errSecSuccess, let code = code,
      SecCodeCopyStaticCode(code, [], &staticCode) == errSecSuccess, let staticCode = staticCode,
      SecCodeCopySigningInformation(staticCode, SecCSFlags(rawValue: kSecCSSigningInformation), &info) == errSecSuccess,
      let team = (info as? [String: Any])?[kSecCodeInfoTeamIdentifier as String] as? String,
      let rule = requirement(team: team, ids: allowed), let req = parsed(rule),
      SecCodeCheckValidity(code, [], req) == errSecSuccess else { return nil }
    return team
  }()
}
