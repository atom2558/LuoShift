import Darwin
import Foundation
import SystemConfiguration

// The signed app owns the files. The system service only reads a narrowly
// scoped lease and holds a temporary Dynamic Store session, never a user file
// descriptor opened for writing or an executable supplied by the caller.
enum NetworkDNSAccess {
  enum Failure: Error { case invalid, unavailable }

  struct Endpoint: Decodable, Equatable {
    let host: String
    let port: Int
  }

  struct Lease: Decodable, Equatable {
    let version: Int
    let id: String
    let sessionID: String
    let key: String
    let endpoint: Endpoint
    let domains: [String]
    let managerPID: pid_t
    let managerStart: String
    let appBundle: String
  }

  private static let domains = ["chatgpt.com", "openai.com"]
  private static let prefix = "State:/Network/Service/local.cofl.network-scenes.dns."

  private static func home(_ uid: uid_t) throws -> String {
    guard uid != 0 else { throw Failure.invalid }
    var entry = passwd(), result: UnsafeMutablePointer<passwd>?
    var buffer = [CChar](repeating: 0, count: 16_384)
    return try buffer.withUnsafeMutableBufferPointer {
      guard getpwuid_r(uid, &entry, $0.baseAddress!, $0.count, &result) == 0, result != nil,
        let path = entry.pw_dir, path.pointee != 0 else { throw Failure.invalid }
      return String(cString: path)
    }
  }

  struct Location {
    let owner: uid_t
    let pid: pid_t
    let sessionID: String
    let id: String
    let directory: String
    var receipt: String { "dns-ready-\(id).json" }

    init(lease: String, ready: String, home: String, uid: uid_t, pid: pid_t) throws {
      let parts = lease.split(separator: "/").suffix(3).map(String.init)
      guard uid != 0, pid > 1, home.hasPrefix("/"), !home.utf8.contains(0),
        !lease.utf8.contains(0), !ready.utf8.contains(0), parts.count == 3,
        UUID(uuidString: parts[0])?.uuidString.lowercased() == parts[0],
        UUID(uuidString: parts[1])?.uuidString.lowercased() == parts[1]
      else { throw Failure.invalid }
      self.owner = uid
      self.pid = pid
      self.sessionID = parts[0]
      self.id = parts[1]
      self.directory = home + "/Library/Application Support/NetworkScenes/dns-sessions/" + sessionID + "/" + id
      guard lease == directory + "/lease.json", ready == directory + "/" + receipt else { throw Failure.invalid }
    }

    // Each lookup is relative to an already-open directory. Refuse symlinks
    // even if a directory is replaced between validation and reading.
    func withDirectory<T>(_ body: (Int32) throws -> T) throws -> T {
      let flags = O_RDONLY | O_DIRECTORY | O_NOFOLLOW | O_CLOEXEC | O_NONBLOCK
      var fd = open("/", flags)
      guard fd >= 0 else { throw Failure.invalid }
      defer { Darwin.close(fd) }
      let components = directory.split(separator: "/")
      for (i, component) in components.enumerated() {
        guard component != ".", component != ".." else { throw Failure.invalid }
        let next = openat(fd, String(component), flags)
        guard next >= 0 else { throw Failure.invalid }
        Darwin.close(fd)
        fd = next
        if i >= components.count - 4 {
          var info = stat()
          guard fstat(fd, &info) == 0, info.st_uid == owner,
                info.st_mode & 0o022 == 0 else { throw Failure.invalid }
        }
      }
      return try body(fd)
    }

    private func data(named name: String, limit: Int) throws -> Data {
      try withDirectory { dir in
        let fd = openat(dir, name, O_RDONLY | O_NOFOLLOW | O_NONBLOCK | O_CLOEXEC)
        guard fd >= 0 else { throw Failure.invalid }
        let file = FileHandle(fileDescriptor: fd, closeOnDealloc: true)
        defer { try? file.close() }
        var info = stat()
        guard fstat(fd, &info) == 0, info.st_uid == owner, info.st_nlink == 1,
          info.st_mode & S_IFMT == S_IFREG, info.st_mode & 0o7777 == 0o600,
          info.st_size > 0, info.st_size <= limit,
          let data = try file.read(upToCount: limit + 1), data.count == info.st_size
        else { throw Failure.invalid }
        return data
      }
    }

    func read() throws -> Lease {
      let lease = try JSONDecoder().decode(Lease.self, from: data(named: "lease.json", limit: 65_536))
      guard lease.version == 1, lease.id == id, lease.sessionID == sessionID,
        lease.key == prefix + id + "/DNS", lease.domains == domains,
        ["127.0.0.1", "::1"].contains(lease.endpoint.host), (1...65_535).contains(lease.endpoint.port),
        lease.managerPID == pid, !lease.managerStart.isEmpty, lease.appBundle.hasPrefix("/"),
        lease.appBundle.hasSuffix(".app"), !lease.appBundle.utf8.contains(0)
      else { throw Failure.invalid }
      return lease
    }

    func confirmed() -> Bool {
      guard let bytes = try? data(named: receipt, limit: 1_024),
        let record = try? JSONDecoder().decode([String: String].self, from: bytes)
      else { return false }
      return record["status"] == "ready" && record["id"] == id && record["key"] == prefix + id + "/DNS"
        && record["holder"] == "network-helper"
    }
  }

  #if LUOSHU_DAEMON
  private struct Manager: Equatable {
    let seconds: UInt64
    let microseconds: UInt64

    func matchesStart(_ value: String) -> Bool {
      // session_recovery records LC_ALL=C ps(1) lstart, in ctime format.
      var start = time_t(seconds)
      var buffer = [CChar](repeating: 0, count: 32)
      guard ctime_r(&start, &buffer) != nil else { return false }
      return String(cString: buffer).split(whereSeparator: { $0.isWhitespace })
        == value.split(whereSeparator: { $0.isWhitespace })
    }

    init?(_ location: Location, lease: Lease) {
      var info = proc_bsdinfo()
      let size = Int32(MemoryLayout<proc_bsdinfo>.size)
      var path = [CChar](repeating: 0, count: 4096)
      guard proc_pidinfo(location.pid, PROC_PIDTBSDINFO, 0, &info, size) == size,
            info.pbi_uid == location.owner,
            proc_pidpath(location.pid, &path, UInt32(path.count)) > 0,
            String(cString: path) == lease.appBundle + "/Contents/MacOS/NetworkScenes"
      else { return nil }
      seconds = info.pbi_start_tvsec
      microseconds = info.pbi_start_tvusec
    }
  }

  // Restrict the packet to a fixed A query and a numeric loopback socket.
  private static func listening(_ endpoint: Endpoint) -> Bool {
    var hints = addrinfo()
    hints.ai_flags = AI_NUMERICHOST | AI_NUMERICSERV
    hints.ai_socktype = SOCK_DGRAM
    hints.ai_protocol = IPPROTO_UDP
    var resolved: UnsafeMutablePointer<addrinfo>?
    guard getaddrinfo(endpoint.host, String(endpoint.port), &hints, &resolved) == 0, let address = resolved
    else { return false }
    defer { freeaddrinfo(address) }
    let fd = socket(address.pointee.ai_family, SOCK_DGRAM, IPPROTO_UDP)
    guard fd >= 0 else { return false }
    defer { Darwin.close(fd) }
    var timeout = timeval(tv_sec: 1, tv_usec: 0)
    guard setsockopt(fd, SOL_SOCKET, SO_RCVTIMEO, &timeout, socklen_t(MemoryLayout<timeval>.size)) == 0,
          connect(fd, address.pointee.ai_addr, address.pointee.ai_addrlen) == 0 else { return false }
    let id = UInt16.random(in: .min ... .max)
    let packet: [UInt8] = [UInt8(id >> 8), UInt8(id & 255), 1, 0, 0, 1, 0, 0, 0, 0, 0, 0, 7]
      + Array("chatgpt".utf8) + [3] + Array("com".utf8) + [0, 0, 1, 0, 1]
    guard packet.withUnsafeBytes({ send(fd, $0.baseAddress, $0.count, 0) }) == packet.count else { return false }
    var reply = [UInt8](repeating: 0, count: 4096)
    let count = reply.withUnsafeMutableBytes { recv(fd, $0.baseAddress, $0.count, 0) }
    return count >= packet.count && reply[0] == packet[0] && reply[1] == packet[1]
      && reply[2] & 128 != 0 && reply[3] & 15 == 0 && (reply[6] != 0 || reply[7] != 0)
  }

  struct Watch {
    private let confirmBy: TimeInterval
    private var nextCheck: TimeInterval
    private var failures = 0

    init(now: TimeInterval) {
      confirmBy = now + 8
      nextCheck = now + 2
    }

    mutating func keep(now: TimeInterval, live: Bool, confirmed: @autoclosure () -> Bool,
                       responds: @autoclosure () -> Bool) -> Bool {
      // Losing the reply must not leave an unacknowledged DNS override.
      guard live, now < confirmBy || confirmed() else { return false }
      if now >= nextCheck {
        failures = responds() ? 0 : failures + 1
        nextCheck = now + 2
      }
      return failures < 3
    }
  }

  private static let slot = DispatchSemaphore(value: 1)
  static func start(lease: String, ready: String, uid: uid_t, pid: pid_t) throws {
    let location = try Location(lease: lease, ready: ready, home: home(uid), uid: uid, pid: pid)
    let request = try location.read()
    guard let manager = Manager(location, lease: request), manager.matchesStart(request.managerStart),
          !location.confirmed() else { throw Failure.invalid }
    guard slot.wait(timeout: .now()) == .success else { throw Failure.unavailable }
    var transferred = false
    defer { if !transferred { slot.signal() } }
    func active() -> Bool {
      Manager(location, lease: request) == manager && (try? location.read()) == request
    }
    guard listening(request.endpoint), active(),
      let store = SCDynamicStoreCreate(nil, "Luoshu DNS lease" as CFString, nil, nil)
    else { throw Failure.unavailable }
    let key = request.key as CFString
    let config: [String: Any] = [
      kSCPropNetDNSServerAddresses as String: [request.endpoint.host],
      kSCPropNetDNSServerPort as String: request.endpoint.port,
      kSCPropNetDNSSupplementalMatchDomains as String: domains,
      kSCPropNetDNSSupplementalMatchOrders as String: [100, 100],
    ]
    guard SCDynamicStoreAddTemporaryValue(store, key, config as CFDictionary) else { throw Failure.unavailable }
    let process = ProcessInfo.processInfo
    let activity = process.beginActivity(options: [.suddenTerminationDisabled, .automaticTerminationDisabled],
                                         reason: "Temporary DNS session")
    let started = process.systemUptime
    transferred = true
    // Closing the owning session removes only this temporary value. Do not
    // explicitly remove the key if a different session has since replaced it.
    DispatchQueue.global(qos: .utility).async {
      defer { process.endActivity(activity); slot.signal() }
      var watch = Watch(now: started)
      while autoreleasepool(invoking: {
        guard active(), let current = SCDynamicStoreCopyValue(store, key) as? NSDictionary else { return false }
        return watch.keep(now: process.systemUptime, live: current.isEqual(to: config),
                          confirmed: location.confirmed(), responds: listening(request.endpoint))
      }) { Thread.sleep(forTimeInterval: 0.25) }
    }
  }
  #else
  static func confirm(lease: String, ready: String) throws {
    guard getuid() == geteuid(), geteuid() != 0 else { throw Failure.invalid }
    let location = try Location(lease: lease, ready: ready, home: home(getuid()), uid: getuid(), pid: getpid())
    try writeReceipt(location)
  }

  static func writeReceipt(_ location: Location) throws {
    guard getuid() == geteuid(), getuid() != 0, location.owner == getuid(), location.pid == getpid()
    else { throw Failure.invalid }
    let request = try location.read()
    let result: [String: Any] = ["id": request.id, "key": request.key, "status": "ready", "holder": "network-helper"]
    let data = try JSONSerialization.data(withJSONObject: result)
    try location.withDirectory { dir in
      let name = "." + UUID().uuidString
      let fd = openat(dir, name, O_WRONLY | O_CREAT | O_EXCL | O_CLOEXEC | O_NOFOLLOW, 0o600)
      guard fd >= 0 else { throw Failure.invalid }
      defer { Darwin.close(fd); unlinkat(dir, name, 0) }
      let n = data.withUnsafeBytes { Darwin.write(fd, $0.baseAddress, $0.count) }
      guard n == data.count, renameatx_np(dir, name, dir, location.receipt, UInt32(RENAME_EXCL)) == 0
      else { throw Failure.unavailable }
    }
  }
  #endif
}
