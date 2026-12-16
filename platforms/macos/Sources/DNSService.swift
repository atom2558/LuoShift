import Darwin
import Foundation
import SystemConfiguration

private let managedDomains = ["chatgpt.com", "openai.com"]
private let keyPrefix = "State:/Network/Service/local.cofl.network-scenes.dns."

private struct ServiceError: LocalizedError {
  let message: String
  var errorDescription: String? { message }
}

private struct Endpoint: Decodable {
  let host: String
  let port: Int
}

private struct Lease: Decodable {
  let version: Int
  let id: String
  let sessionID: String
  let key: String
  let endpoint: Endpoint
  let domains: [String]
  let managerPID: Int32
  let managerStart: String
  let appBundle: String
}

private struct ManagerIdentity: Equatable {
  let seconds: UInt64
  let microseconds: UInt64
  let uid: uid_t
}

private struct LeaseFile {
  let value: Lease
  let bytes: Data
  let owner: uid_t
}

private func canonicalUUID(_ text: String) -> Bool {
  UUID(uuidString: text)?.uuidString.lowercased() == text
}

private func validateKey(_ key: String) throws {
  guard key.hasPrefix(keyPrefix), key.hasSuffix("/DNS") else {
    throw ServiceError(message: L("DNS 服务标识无效。"))
  }
  let identifier = String(key.dropFirst(keyPrefix.count).dropLast(4))
  guard canonicalUUID(identifier) else {
    throw ServiceError(message: L("DNS 服务标识无效。"))
  }
}

private func requirePlainPath(_ url: URL) throws {
  guard url.path.hasPrefix("/"), url.standardizedFileURL.path == url.path else {
    throw ServiceError(message: L("DNS 会话路径无效。"))
  }
  var current = URL(fileURLWithPath: "/", isDirectory: true)
  for component in url.pathComponents.dropFirst() {
    current.appendPathComponent(component)
    var information = stat()
    guard lstat(current.path, &information) == 0,
      information.st_mode & mode_t(S_IFMT) != mode_t(S_IFLNK)
    else {
      throw ServiceError(message: L("DNS 会话路径需要使用现有常规目录。"))
    }
  }
}

private func readLease(_ url: URL) throws -> LeaseFile {
  try requirePlainPath(url.deletingLastPathComponent())
  let descriptor = open(url.path, O_RDONLY | O_NOFOLLOW)
  guard descriptor >= 0 else { throw ServiceError(message: L("DNS 会话文件不可用。")) }
  let file = FileHandle(fileDescriptor: descriptor, closeOnDealloc: true)
  defer { try? file.close() }
  var information = stat()
  guard fstat(descriptor, &information) == 0,
    information.st_mode & mode_t(S_IFMT) == mode_t(S_IFREG),
    information.st_mode & 0o777 == 0o600,
    information.st_size > 0, information.st_size <= 65_536
  else { throw ServiceError(message: L("DNS 会话文件需要为权限 600 的常规文件。")) }
  let bytes = try file.readToEnd() ?? Data()
  let lease = try JSONDecoder().decode(Lease.self, from: bytes)
  try validateKey(lease.key)
  guard lease.version == 1, canonicalUUID(lease.id), canonicalUUID(lease.sessionID),
    lease.key == keyPrefix + lease.id + "/DNS", lease.domains == managedDomains,
    ["127.0.0.1", "::1"].contains(lease.endpoint.host),
    (1...65_535).contains(lease.endpoint.port), lease.managerPID > 1,
    !lease.managerStart.isEmpty,
    lease.appBundle.hasPrefix("/"),
    URL(fileURLWithPath: lease.appBundle).standardizedFileURL.path == lease.appBundle,
    url.lastPathComponent == "lease.json",
    url.deletingLastPathComponent().lastPathComponent == lease.id,
    url.deletingLastPathComponent().deletingLastPathComponent().lastPathComponent == lease.sessionID,
    url.deletingLastPathComponent().deletingLastPathComponent().deletingLastPathComponent()
      .lastPathComponent == "dns-sessions"
  else { throw ServiceError(message: L("DNS 会话内容无效。")) }
  return LeaseFile(value: lease, bytes: bytes, owner: information.st_uid)
}

private func managerIdentity(_ pid: Int32) -> ManagerIdentity? {
  var information = proc_bsdinfo()
  let size = Int32(MemoryLayout<proc_bsdinfo>.size)
  guard proc_pidinfo(pid, PROC_PIDTBSDINFO, 0, &information, size) == size else { return nil }
  return ManagerIdentity(seconds: information.pbi_start_tvsec,
                         microseconds: information.pbi_start_tvusec, uid: information.pbi_uid)
}

private func managerStart(_ pid: Int32) throws -> String {
  let process = Process()
  let output = Pipe()
  process.executableURL = URL(fileURLWithPath: "/bin/ps")
  process.arguments = ["-p", String(pid), "-o", "lstart="]
  var environment = ProcessInfo.processInfo.environment
  environment["LC_ALL"] = "C"
  process.environment = environment
  process.standardInput = FileHandle.nullDevice
  process.standardOutput = output
  process.standardError = FileHandle.nullDevice
  try process.run()
  let deadline = ProcessInfo.processInfo.systemUptime + 2
  while process.isRunning && ProcessInfo.processInfo.systemUptime < deadline {
    Thread.sleep(forTimeInterval: 0.02)
  }
  if process.isRunning {
    process.terminate()
    throw ServiceError(message: L("读取应用进程标识超时。"))
  }
  let data = output.fileHandleForReading.readDataToEndOfFile()
  guard process.terminationStatus == 0 else { throw ServiceError(message: L("应用进程已经结束。")) }
  return String(data: data, encoding: .utf8)?.trimmingCharacters(in: .whitespacesAndNewlines) ?? ""
}

private func appExists(_ lease: Lease) -> Bool {
  FileManager.default.fileExists(atPath: lease.appBundle + "/Contents/Resources/network_scenes.py")
}

private func active(_ expected: LeaseFile, at url: URL, manager: ManagerIdentity) -> Bool {
  guard let current = try? readLease(url), current.bytes == expected.bytes,
    current.owner == expected.owner, managerIdentity(expected.value.managerPID) == manager,
    appExists(expected.value)
  else { return false }
  return true
}

private func probeDNS(_ endpoint: Endpoint) -> Bool {
  var hints = addrinfo()
  hints.ai_flags = AI_NUMERICHOST
  hints.ai_family = AF_UNSPEC
  hints.ai_socktype = SOCK_DGRAM
  hints.ai_protocol = IPPROTO_UDP
  var address: UnsafeMutablePointer<addrinfo>?
  guard getaddrinfo(endpoint.host, String(endpoint.port), &hints, &address) == 0,
    let address = address
  else { return false }
  defer { freeaddrinfo(address) }
  let descriptor = socket(address.pointee.ai_family, SOCK_DGRAM, IPPROTO_UDP)
  guard descriptor >= 0 else { return false }
  defer { Darwin.close(descriptor) }
  var timeout = timeval(tv_sec: 1, tv_usec: 0)
  guard setsockopt(descriptor, SOL_SOCKET, SO_RCVTIMEO, &timeout,
                  socklen_t(MemoryLayout<timeval>.size)) == 0,
    connect(descriptor, address.pointee.ai_addr, address.pointee.ai_addrlen) == 0
  else { return false }
  let identifier = UInt16.random(in: 0...UInt16.max)
  var packet: [UInt8] = [UInt8(identifier >> 8), UInt8(identifier & 255),
                         1, 0, 0, 1, 0, 0, 0, 0, 0, 0, 7]
  packet.append(contentsOf: "chatgpt".utf8)
  packet.append(3)
  packet.append(contentsOf: "com".utf8)
  packet.append(contentsOf: [0, 0, 1, 0, 1])
  let sent = packet.withUnsafeBytes { send(descriptor, $0.baseAddress, $0.count, 0) }
  guard sent == packet.count else { return false }
  var response = [UInt8](repeating: 0, count: 4096)
  let received = response.withUnsafeMutableBytes { recv(descriptor, $0.baseAddress, $0.count, 0) }
  return received >= 12 && response[0] == packet[0] && response[1] == packet[1]
    && response[2] & 128 != 0 && response[3] & 15 == 0
    && (response[6] != 0 || response[7] != 0)
}

private func readyURL(for leaseURL: URL, lease: Lease, argument: String) throws -> URL {
  let result = URL(fileURLWithPath: argument)
  let expected = leaseURL.deletingLastPathComponent().appendingPathComponent("dns-ready-" + lease.id + ".json")
  guard result.path == expected.path else { throw ServiceError(message: L("DNS 就绪文件路径无效。")) }
  return result
}

private func writeReady(_ url: URL, lease: Lease, status: String, error: String? = nil) throws {
  try requirePlainPath(url.deletingLastPathComponent())
  var information = stat()
  if lstat(url.path, &information) == 0 {
    guard information.st_mode & mode_t(S_IFMT) == mode_t(S_IFREG),
      let previous = try JSONSerialization.jsonObject(with: Data(contentsOf: url)) as? [String: Any],
      previous["id"] as? String == lease.id, previous["key"] as? String == lease.key
    else { throw ServiceError(message: L("DNS 就绪文件已被其他程序占用。")) }
  } else if errno != ENOENT {
    throw ServiceError(message: L("DNS 就绪文件无法读取。"))
  }
  var document: [String: Any] = ["id": lease.id, "key": lease.key,
                                 "pid": ProcessInfo.processInfo.processIdentifier, "status": status]
  if let error = error { document["error"] = error }
  try JSONSerialization.data(withJSONObject: document).write(to: url, options: .atomic)
  try FileManager.default.setAttributes([.posixPermissions: 0o644], ofItemAtPath: url.path)
}

private func dynamicStore() throws -> SCDynamicStore {
  guard let store = SCDynamicStoreCreate(nil, "络枢 DNS" as CFString, nil, nil) else {
    throw ServiceError(message: L("无法连接 macOS 动态网络配置服务。"))
  }
  return store
}

private func holder(leaseURL: URL, readyArgument: String) throws {
  let leaseFile = try readLease(leaseURL)
  let lease = leaseFile.value
  let ready = try readyURL(for: leaseURL, lease: lease, argument: readyArgument)
  guard let manager = managerIdentity(lease.managerPID), manager.uid == leaseFile.owner,
    try managerStart(lease.managerPID) == lease.managerStart,
    active(leaseFile, at: leaseURL, manager: manager)
  else { throw ServiceError(message: L("DNS 会话所属应用已经结束。")) }
  try writeReady(ready, lease: lease, status: "starting")
  do {
    guard probeDNS(lease.endpoint), active(leaseFile, at: leaseURL, manager: manager) else {
      throw ServiceError(message: L("本机 DNS 监听或应用恢复会话不可用。"))
    }
    let store = try dynamicStore()
    let value: [String: Any] = [kSCPropNetDNSServerAddresses as String: [lease.endpoint.host],
                                kSCPropNetDNSServerPort as String: lease.endpoint.port,
                                kSCPropNetDNSSupplementalMatchDomains as String: managedDomains,
                                kSCPropNetDNSSupplementalMatchOrders as String: [100, 100]]
    try withExtendedLifetime(store) {
      guard active(leaseFile, at: leaseURL, manager: manager),
        SCDynamicStoreAddTemporaryValue(store, lease.key as CFString, value as CFDictionary)
      else { throw ServiceError(message: L("macOS 临时 DNS 服务未能创建。")) }
      defer {
        if let current = SCDynamicStoreCopyValue(store, lease.key as CFString) as? [String: Any],
          NSDictionary(dictionary: current).isEqual(to: value)
        { SCDynamicStoreRemoveValue(store, lease.key as CFString) }
      }
      guard active(leaseFile, at: leaseURL, manager: manager) else { return }
      try writeReady(ready, lease: lease, status: "ready")
      var failures = 0
      var nextProbe = ProcessInfo.processInfo.systemUptime + 2
      while active(leaseFile, at: leaseURL, manager: manager) {
        guard let current = SCDynamicStoreCopyValue(store, lease.key as CFString) as? [String: Any],
          NSDictionary(dictionary: current).isEqual(to: value)
        else { break }
        if ProcessInfo.processInfo.systemUptime >= nextProbe {
          failures = probeDNS(lease.endpoint) ? 0 : failures + 1
          if failures >= 3 { break }
          nextProbe = ProcessInfo.processInfo.systemUptime + 2
        }
        Thread.sleep(forTimeInterval: 0.2)
      }
    }
    try writeReady(ready, lease: lease, status: "stopped")
  } catch {
    try? writeReady(ready, lease: lease, status: "failed", error: error.localizedDescription)
    throw error
  }
}

private func start(leaseURL: URL, readyArgument: String) throws {
  let expected = try readLease(leaseURL)
  let ready = try readyURL(for: leaseURL, lease: expected.value, argument: readyArgument)
  guard let manager = managerIdentity(expected.value.managerPID), manager.uid == expected.owner,
    try managerStart(expected.value.managerPID) == expected.value.managerStart,
    active(expected, at: leaseURL, manager: manager)
  else { throw ServiceError(message: L("DNS 会话所属应用已经结束。")) }
  let process = Process()
  process.executableURL = URL(fileURLWithPath: CommandLine.arguments[0]).standardizedFileURL
  process.arguments = ["--run", leaseURL.path, ready.path]
  process.standardInput = FileHandle.nullDevice
  process.standardOutput = FileHandle.nullDevice
  process.standardError = FileHandle.nullDevice
  guard active(expected, at: leaseURL, manager: manager) else { return }
  try process.run()
  let deadline = ProcessInfo.processInfo.systemUptime + 8
  while process.isRunning && ProcessInfo.processInfo.systemUptime < deadline {
    if let data = try? Data(contentsOf: ready),
      let document = (try? JSONSerialization.jsonObject(with: data)) as? [String: Any],
      document["id"] as? String == expected.value.id,
      document["key"] as? String == expected.value.key,
      (document["pid"] as? NSNumber)?.int32Value == process.processIdentifier
    {
      if document["status"] as? String == "ready" { return }
      if document["status"] as? String == "failed" {
        throw ServiceError(message: document["error"] as? String ?? L("临时 DNS 服务启动失败。"))
      }
    }
    guard active(expected, at: leaseURL, manager: manager) else {
      throw ServiceError(message: L("DNS 会话已经撤销。"))
    }
    Thread.sleep(forTimeInterval: 0.05)
  }
  throw ServiceError(message: L("临时 DNS 服务尚未就绪，请重试或恢复网络。"))
}

do {
  let arguments = CommandLine.arguments
  if arguments.count == 2 && arguments[1] == "--owned-status" {
    let store = try dynamicStore()
    let uuidPattern = "[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"
    let pattern = "^" + NSRegularExpression.escapedPattern(for: keyPrefix) + uuidPattern + "/DNS$"
    guard let keys = SCDynamicStoreCopyKeyList(store, pattern as CFString) as? [String] else {
      throw ServiceError(message: L("无法枚举本工具临时 DNS；未将读取失败视为空。"))
    }
    for key in keys { try validateKey(key) }
    let data = try JSONSerialization.data(withJSONObject: ["keys": keys.sorted(), "present": !keys.isEmpty])
    FileHandle.standardOutput.write(data)
    FileHandle.standardOutput.write(Data([10]))
  } else if arguments.count == 3 && arguments[1] == "--status" {
    try validateKey(arguments[2])
    let store = try dynamicStore()
    let value = SCDynamicStoreCopyValue(store, arguments[2] as CFString)
    let error = SCError()
    guard value != nil || error == kSCStatusOK || error == kSCStatusNoKey else {
      throw ServiceError(message: L("无法核对 macOS 临时 DNS 状态。"))
    }
    let data = try JSONSerialization.data(withJSONObject: ["present": value != nil])
    FileHandle.standardOutput.write(data)
    FileHandle.standardOutput.write(Data([10]))
  } else if arguments.count == 4 && arguments[1] == "--start" {
    try start(leaseURL: URL(fileURLWithPath: arguments[2]), readyArgument: arguments[3])
  } else if arguments.count == 4 && arguments[1] == "--run" {
    try holder(leaseURL: URL(fileURLWithPath: arguments[2]), readyArgument: arguments[3])
  } else {
    throw ServiceError(message: L("DNS 服务参数无效。"))
  }
} catch {
  FileHandle.standardError.write(Data((error.localizedDescription + "\n").utf8))
  exit(1)
}
