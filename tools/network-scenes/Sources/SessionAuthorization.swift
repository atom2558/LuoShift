import AppKit

// A compiled AppleScript owns its own system authentication grace period.
// No password, authorization reference, or reusable script is written to disk.
// AppleScript must be invoked on the main thread. The handler is fixed, and
// validated command arguments are passed as data, never as AppleScript source.
enum SessionAuthorization {
  private static let source = """
    on applybatch(batchText)
      do shell script batchText with administrator privileges
      return "applied"
    end applybatch
    """
  #if LUOSHU_ACCESS_TEST
  // The test target cannot execute an administrator request.
  static var testSource = ""
  static var now: TimeInterval = 0
  private static let enabled = true
  static func productionHandlerCompiles() -> Bool {
    var error: NSDictionary?
    let result = NSAppleScript(source: source)?.compileAndReturnError(&error) == true
    if let error { FileHandle.standardError.write(Data("\(error)\n".utf8)) }
    return result
  }
  static var activeScript: NSAppleScript? { cached }
  private static var handler: String { testSource }
  #else
  private static var enabled: Bool { NetworkAccess.shortReuse }
  private static var handler: String { source }
  private static var now: TimeInterval { Date().timeIntervalSinceReferenceDate }
  #endif
  private static var cached: NSAppleScript?
  private static var deadline: TimeInterval = 0
  private static var expiry: DispatchWorkItem?
  private static var executing = false

  static func clear() {
    if !Thread.isMainThread { DispatchQueue.main.sync { clear() }; return }
    expiry?.cancel()
    expiry = nil
    cached = nil
    deadline = 0
  }

  static func quotedBatch(_ commands: [[String]]) -> String {
    let rows = commands.map { row in
      row.map { "'" + $0.replacingOccurrences(of: "'", with: "'\\''") + "'" }.joined(separator: " ")
    }
    return "set -e\n" + rows.joined(separator: "\n")
  }

  static func request(_ text: String) -> NSAppleEventDescriptor {
    // 'ascr', 'psbr', 'snam', '----': the AppleScript subroutine event.
    let event = NSAppleEventDescriptor(eventClass: 0x61736372, eventID: 0x70736272,
                                      targetDescriptor: nil, returnID: -1, transactionID: 0)
    event.setParam(NSAppleEventDescriptor(string: "applybatch"), forKeyword: 0x736e616d)
    let args = NSAppleEventDescriptor.list()
    args.insert(NSAppleEventDescriptor(string: text), at: 1)
    event.setParam(args, forKeyword: 0x2d2d2d2d)
    return event
  }

  static func run(_ commands: [[String]]) -> NetworkAccess.Result {
    if !Thread.isMainThread { return DispatchQueue.main.sync { run(commands) } }
    guard !executing, enabled else { return .rejected }
    executing = true
    defer { executing = false }
    if now >= deadline || now < deadline - 300 { clear() }
    var info: NSDictionary?
    guard let script = cached ?? NSAppleScript(source: handler),
          script.isCompiled || script.compileAndReturnError(&info) else { return .unavailable }
    let reply = script.executeAppleEvent(request(quotedBatch(commands)), error: &info)
    let outcome: NetworkAccess.Result
    if info == nil, reply.stringValue == "applied" { outcome = .applied }
    else {
      switch info?[NSAppleScript.errorNumber] as? Int {
      case -128, -60006: clear(); return .cancelled
      case -1712, -609, nil: clear(); return .uncertain
      // A nonzero command exit can follow a partial write. Keep the same
      // authenticated instance available for the engine's immediate rollback.
      case .some(1...255): outcome = .failed
      default: clear(); return .failed
      }
    }
    if cached == nil && enabled {
      // Never extend the window on repeated calls. macOS can always ask again.
      cached = script
      deadline = now + 300
      let old = deadline
      let item = DispatchWorkItem { if deadline == old { clear() } }
      expiry = item
      DispatchQueue.main.asyncAfter(deadline: .now() + 300, execute: item)
    }
    return outcome
  }
}
