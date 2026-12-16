import Foundation
import SystemConfiguration

private enum ProxyPreferenceError: LocalizedError {
  case message(String)
  var errorDescription: String? {
    switch self {
    case .message(let message): return message
    }
  }
}

private func proxyRecord(_ service: SCNetworkService) -> [String: Any] {
  guard let protocolValue = SCNetworkServiceCopyProtocol(service, kSCNetworkProtocolTypeProxies) else {
    return ["hasProtocol": false]
  }
  var record: [String: Any] = [
    "hasProtocol": true,
    "enabled": SCNetworkProtocolGetEnabled(protocolValue),
    "hasConfiguration": false,
  ]
  if let configuration = SCNetworkProtocolGetConfiguration(protocolValue) {
    record["hasConfiguration"] = true
    record["configuration"] = configuration as NSDictionary
  }
  return record
}

func captureProxyPreferences(_ encodedServiceNames: String) throws -> String {
  guard let data = Data(base64Encoded: encodedServiceNames),
    let names = try? JSONDecoder().decode([String].self, from: data),
    let preferences = SCPreferencesCreate(nil, "NetworkScenesRecovery" as CFString, nil),
    let services = SCNetworkServiceCopyAll(preferences) as? [SCNetworkService]
  else { throw ProxyPreferenceError.message(L("无法读取系统代理原始配置。")) }
  let selected = Set(names)
  var records: [String: Any] = [:]
  for service in services {
    guard let id = SCNetworkServiceGetServiceID(service) as String? else { continue }
    let name = SCNetworkServiceGetName(service) as String? ?? ""
    if selected.contains(name) || selected.contains(id) {
      records[id] = proxyRecord(service)
    }
  }
  let snapshot: [String: Any] = ["version": 1, "services": records]
  return try PropertyListSerialization.data(fromPropertyList: snapshot, format: .binary, options: 0)
    .base64EncodedString()
}

func restoreProxyPreferences(_ encodedPlist: String) throws {
  guard let data = Data(base64Encoded: encodedPlist),
    let snapshot = try PropertyListSerialization.propertyList(from: data, options: [], format: nil) as? [String: Any],
    snapshot["version"] as? Int == 1,
    let records = snapshot["services"] as? [String: [String: Any]],
    let preferences = SCPreferencesCreate(nil, "NetworkScenesRecovery" as CFString, nil),
    SCPreferencesLock(preferences, true)
  else { throw ProxyPreferenceError.message(L("系统代理恢复快照无效，或无法锁定网络设置。")) }
  defer { SCPreferencesUnlock(preferences) }
  SCPreferencesSynchronize(preferences)
  guard let services = SCNetworkServiceCopyAll(preferences) as? [SCNetworkService] else {
    throw ProxyPreferenceError.message(L("无法读取待恢复的网络服务。"))
  }
  var changed = false
  for (id, record) in records {
    guard let service = services.first(where: { (SCNetworkServiceGetServiceID($0) as String?) == id }),
      let hasProtocol = record["hasProtocol"] as? Bool
    else { throw ProxyPreferenceError.message(L("原网络服务已移除，请检查恢复记录。")) }
    if NSDictionary(dictionary: proxyRecord(service)).isEqual(to: record) { continue }
    changed = true
    let existing = SCNetworkServiceCopyProtocol(service, kSCNetworkProtocolTypeProxies)
    if !hasProtocol {
      if existing != nil, !SCNetworkServiceRemoveProtocolType(service, kSCNetworkProtocolTypeProxies) {
        throw ProxyPreferenceError.message(L("无法恢复代理协议的原始状态。"))
      }
      continue
    }
    if existing == nil, !SCNetworkServiceAddProtocolType(service, kSCNetworkProtocolTypeProxies) {
      throw ProxyPreferenceError.message(L("无法恢复原代理协议。"))
    }
    guard let protocolValue = SCNetworkServiceCopyProtocol(service, kSCNetworkProtocolTypeProxies),
      let enabled = record["enabled"] as? Bool,
      let hasConfiguration = record["hasConfiguration"] as? Bool
    else { throw ProxyPreferenceError.message(L("代理协议恢复记录不完整。")) }
    let configuration = hasConfiguration ? record["configuration"] as? NSDictionary : nil
    if hasConfiguration && configuration == nil {
      throw ProxyPreferenceError.message(L("原始代理字典无效。"))
    }
    guard SCNetworkProtocolSetConfiguration(protocolValue, configuration),
      SCNetworkProtocolSetEnabled(protocolValue, enabled)
    else { throw ProxyPreferenceError.message(L("系统代理原始配置恢复失败。")) }
  }
  if changed && !(SCPreferencesCommitChanges(preferences) && SCPreferencesApplyChanges(preferences)) {
    throw ProxyPreferenceError.message(L("系统代理恢复提交失败。"))
  }
}

func applyProxySettings(_ payload: String) throws {
  guard let data = Data(base64Encoded: payload) else { throw ProxyPreferenceError.message(L("代理设置编码无效。")) }
  let targets = try JSONDecoder().decode([String: ProxySettings].self, from: data)
  guard let preferences = SCPreferencesCreate(nil, "NetworkScenes" as CFString, nil),
    SCPreferencesLock(preferences, true),
    let services = SCNetworkServiceCopyAll(preferences) as? [SCNetworkService]
  else {
    throw ProxyPreferenceError.message(L("无法锁定系统网络设置。"))
  }
  defer { SCPreferencesUnlock(preferences) }
  for (name, target) in targets {
    guard let service = services.first(where: { (SCNetworkServiceGetName($0) as String?) == name }),
      let proxy = SCNetworkServiceCopyProtocol(service, kSCNetworkProtocolTypeProxies)
    else {
      throw ProxyPreferenceError.message(L("找不到网络服务 ") + name)
    }
    var config = SCNetworkProtocolGetConfiguration(proxy) as? [String: Any] ?? [:]
    for (prefix, endpoint) in [
      ("HTTP", target.http), ("HTTPS", target.https), ("SOCKS", target.socks),
    ] {
      guard endpoint.port >= 0, endpoint.port <= 65535,
        !endpoint.enabled || (!endpoint.server.isEmpty && endpoint.port > 0)
      else {
        throw ProxyPreferenceError.message(L("代理地址或端口无效。"))
      }
      config[prefix + "Enable"] = endpoint.enabled ? 1 : 0
      config[prefix + "Proxy"] = endpoint.server.isEmpty ? nil : endpoint.server
      config[prefix + "Port"] = endpoint.port == 0 ? nil : endpoint.port
    }
    config["ProxyAutoConfigEnable"] = target.pac.enabled ? 1 : 0
    config["ProxyAutoConfigURLString"] = target.pac.url.isEmpty ? nil : target.pac.url
    config["ProxyAutoDiscoveryEnable"] = target.discovery ? 1 : 0
    config["ExceptionsList"] = target.bypass.isEmpty ? nil : target.bypass
    guard SCNetworkProtocolSetConfiguration(proxy, config as CFDictionary) else {
      throw ProxyPreferenceError.message(L("无法设置代理 ") + name)
    }
  }
  guard SCPreferencesCommitChanges(preferences), SCPreferencesApplyChanges(preferences) else {
    throw ProxyPreferenceError.message(L("系统代理提交失败。"))
  }
}
