import Foundation

// Use the interpreter beside the engine, including during independent recovery.
// The child must never write bytecode into the sealed application bundle.
enum EngineRunner {
  struct Failure: LocalizedError {
    let errorDescription: String?
    init(_ message: String) { errorDescription = message }
  }

  private static let bridgeCommands: Set<String> = [
    "apply", "restore", "default", "session-restore", "session-cleanup", "dns-reconcile",
    "recovery-restore", "recovery-uninstall-prepare",
  ]

  // Only the app's own engine and standard data location may use its approval.
  // Moved recovery copies, testing directories and command-line use retain the
  // regular macOS prompt. A read or draft save never consults the helper.
  private static func bridgeToken(script: URL, command: String, directory: String) -> String? {
    guard bridgeCommands.contains(command),
      let resources = Bundle.main.resourceURL,
      script.standardizedFileURL.path == resources.appendingPathComponent("network_scenes.py").path,
      script.resolvingSymlinksInPath().path == resources.resolvingSymlinksInPath().appendingPathComponent("network_scenes.py").path,
      directory == NSHomeDirectory() + "/Library/Application Support/NetworkScenes",
      NetworkAccess.shouldBridge
    else { return nil }
    return UUID().uuidString.lowercased().replacingOccurrences(of: "-", with: "")
  }

  // Reject unknown command families at the pipe boundary, before asking the
  // native service to independently decode and validate each typed operation.
  static func accepts(_ rows: [[String]], tools: URL, directory: String) -> Bool {
    guard (1...1024).contains(rows.count) else { return false }
    for row in rows {
      guard (1...258).contains(row.count), row.allSatisfy({ !$0.isEmpty && !$0.utf8.contains(0) }) else { return false }
      switch row[0] {
      case "/usr/sbin/networksetup":
        guard row.count >= 3, row[1] == "-ordernetworkservices" else { return false }
      case "/sbin/route":
        guard (5...7).contains(row.count), row[1] == "-n", row[3] == "-host",
          (row[2] == "delete" && row.count == 5) ||
          (["add", "change"].contains(row[2]) && (row.count == 6 || (row.count == 7 && row[5] == "-interface")))
        else { return false }
      case tools.appendingPathComponent("NetworkScenes").path:
        guard row.count == 3, ["--apply-proxies", "--restore-proxy-preferences"].contains(row[1]),
          Data(base64Encoded: row[2]) != nil else { return false }
      case tools.appendingPathComponent("LuoshuDNS").path:
        guard rows.count == 1, row.count == 4, row[1] == "--start" else { return false }
        let folder = URL(fileURLWithPath: row[2]).deletingLastPathComponent()
        let session = folder.deletingLastPathComponent()
        guard UUID(uuidString: folder.lastPathComponent) != nil, UUID(uuidString: session.lastPathComponent) != nil,
          session.deletingLastPathComponent().path == directory + "/dns-sessions",
          row[2] == folder.appendingPathComponent("lease.json").path,
          row[3] == folder.appendingPathComponent("dns-ready-\(folder.lastPathComponent).json").path
        else { return false }
      default: return false
      }
    }
    return true
  }

  // On private pipes a single engine invocation can request several batches
  // (system changes, DNS, then possibly a rollback). Each acknowledgement is
  // bound to this process and sequence. Only the final JSON reaches the UI.
  static func receive(_ reader: FileHandle, replyingTo writer: FileHandle, token: String,
                      tools: URL, directory: String) throws -> Data {
    let invalid = Failure(L("无法读取网络引擎的返回值。请检查本地配置格式或重新解压安装包。"))
    let session = NetworkAccess.Transaction()
    var buffer = Data(), sequence = 0
    while true {
      let next = reader.availableData
      guard !next.isEmpty else { throw invalid }
      buffer.append(next)
      guard buffer.count <= 16 * 1024 * 1024 else { throw invalid }
      guard next.contains(10) else { continue }
      // The engine waits for a reply before sending any other frame.
      guard buffer.firstIndex(of: 10) == buffer.index(before: buffer.endIndex) else { throw invalid }
      buffer.removeLast()
      guard let object = try? JSONSerialization.jsonObject(with: buffer) as? [String: Any] else { throw invalid }
      if object["ok"] is Bool, object["admin"] == nil { return buffer }
      sequence += 1
      let identifier = "\(token).\(sequence)"
      guard sequence <= 8, buffer.count <= 1024 * 1024, object.count == 2,
        object["admin"] as? String == identifier, let commands = object["commands"] as? [[String]]
      else { throw invalid }
      let status: String
      if accepts(commands, tools: tools, directory: directory) {
        switch session.submit(commands) {
        case .applied: status = "applied"
        case .unavailable: status = "unavailable"
        case .rejected: status = "rejected"
        case .failed: status = "failed"
        case .uncertain: status = "uncertain"
        case .cancelled: status = "cancelled"
        }
      } else {
        status = "rejected"
      }
      var reply = try JSONSerialization.data(withJSONObject: ["admin": identifier, "status": status])
      reply.append(10)
      try writer.write(contentsOf: reply)
      buffer.removeAll(keepingCapacity: true)
    }
  }

  static func execute(script: URL, command: String, directory: String, request: [String: Any]) throws -> Data {
    let executable = script.deletingLastPathComponent().appendingPathComponent("Runtime/bin/python3.13")
    guard FileManager.default.isExecutableFile(atPath: executable.path),
          FileManager.default.isReadableFile(atPath: script.path) else {
      throw Failure(L("找不到随附的网络引擎。请重新解压完整的安装包，或打开独立恢复工具。"))
    }
    let input = Pipe(), output = Pipe()
    let process = Process()
    process.executableURL = executable
    process.arguments = [script.path, command, "--data-dir", directory]
    var environment = ProcessInfo.processInfo.environment.filter { !$0.key.hasPrefix("PYTHON") && !$0.key.hasPrefix("DYLD_") }
    environment["PYTHONNOUSERSITE"] = "1"
    environment["PYTHONDONTWRITEBYTECODE"] = "1"
    environment["PYTHONUTF8"] = "1"
    environment["SSL_CERT_FILE"] = "/etc/ssl/cert.pem"
    environment["LUOSHU_LANGUAGE"] = LanguageStore.shared.choice.resolved.rawValue
    let token = bridgeToken(script: script, command: command, directory: directory)
    // Replace or remove a marker inherited from the launcher.
    environment["LUOSHU_ADMIN_BRIDGE"] = token
    process.environment = environment
    process.standardInput = input
    process.standardOutput = output
    // Diagnostics are unstructured and may include secrets. Only expose JSON errors.
    process.standardError = FileHandle.nullDevice
    var payload = try JSONSerialization.data(withJSONObject: request)
    if token != nil {
      guard payload.count <= 16 * 1024 * 1024 else {
        throw Failure(L("网络引擎未收到完整请求，请刷新状态后重试。"))
      }
      payload.append(10)
      // If the engine exits during a prompt, surface EPIPE instead of killing the app.
      _ = fcntl(input.fileHandleForWriting.fileDescriptor, F_SETNOSIGPIPE, 1)
    }
    try process.run()
    var timeout: DispatchSourceTimer?
    // Never interrupt a write, even if the user takes time to approve it.
    if ["profiles", "inspect", "probe", "plan", "capture", "routing-apps", "routing-status",
        "routing-connections", "recovery-status"].contains(command) {
      let timer = DispatchSource.makeTimerSource(queue: .global(qos: .utility))
      timer.schedule(deadline: .now() + (command == "probe" ? 60 : 35))
      timer.setEventHandler { if process.isRunning { process.terminate() } }
      timer.resume()
      timeout = timer
    }
    defer {
      timeout?.cancel()
      try? input.fileHandleForWriting.close()
      try? output.fileHandleForReading.close()
    }
    do {
      try input.fileHandleForWriting.write(contentsOf: payload)
    } catch {
      throw Failure(L("网络引擎未收到完整请求，请刷新状态后重试。"))
    }
    let data: Data
    if let token {
      let tools = script.resolvingSymlinksInPath().deletingLastPathComponent().deletingLastPathComponent()
        .appendingPathComponent("MacOS")
      data = try receive(output.fileHandleForReading, replyingTo: input.fileHandleForWriting,
                         token: token, tools: tools, directory: directory)
      try? input.fileHandleForWriting.close()
      try? output.fileHandleForReading.close()
    } else {
      try input.fileHandleForWriting.close()
      data = output.fileHandleForReading.readDataToEndOfFile()
    }
    process.waitUntilExit()
    if process.terminationReason == .uncaughtSignal {
      throw Failure(L("操作超时或被中断，请先刷新状态。"))
    }
    return data
  }
}
