import AppKit
import SwiftUI

private enum RecoveryAction: String, CaseIterable, Identifiable {
  case original, `default`, uninstall
  var id: String { rawValue }
  var explanation: String {
    switch self {
    case .original: return L("按首次接管前的可用快照恢复网络。较晚手动修改的部分设置可能受影响。")
    case .default: return L("将断开受管 VPN、关闭代理并优先使用 Wi-Fi。外部 VPN 请在客户端断开。远程连接可能中断。")
    case .uninstall: return L("先恢复并核验网络，再将应用和本机配置移到废纸篓。恢复失败时保留资料。")
    }
  }
  var title: String {
    switch self {
    case .original: return L("恢复接管前网络")
    case .default: return L("恢复默认联网")
    case .uninstall: return L("恢复并卸载")
    }
  }
}

private struct RecoveryCheck: Identifiable {
  let id = UUID()
  let name: String
  let status: String
  let detail: String
  var label: String {
    switch status {
    case "passed": return L("已核验")
    case "pending", "failed": return L("待完成")
    case "unavailable": return L("未就绪")
    case "not-tested": return L("尚未检测")
    case "skipped": return L("已跳过")
    case "note": return L("已保留")
    default: return L("待核对")
    }
  }
}

private enum RecoveryFailure: LocalizedError {
  case message(String)
  var errorDescription: String? {
    if case .message(let text) = self { return text }
    return nil
  }
}

private func argument(_ key: String) -> String? {
  guard let index = CommandLine.arguments.firstIndex(of: key),
    CommandLine.arguments.indices.contains(index + 1) else { return nil }
  return CommandLine.arguments[index + 1]
}

private final class RecoveryModel: ObservableObject {
  @Published var action = RecoveryAction(rawValue: argument("--action") ?? "original") ?? .original
  @Published var busy = false
  @Published var message = L("正在读取恢复资料…")
  @Published var baselineDescription = ""
  @Published var checks: [RecoveryCheck] = []
  @Published var error: String?
  @Published var receipt: URL?
  @Published var canRetry = false
  @Published var authorizationToken: String?
  @Published var uninstalled = false
  @Published var recoveryCopy: URL?
  var staged = CommandLine.arguments.contains("--staged")
    && Bundle.main.bundleURL.deletingLastPathComponent().lastPathComponent.hasPrefix("luoshu-recovery-")
  let dataDirectory = URL(fileURLWithPath: argument("--data-dir")
    ?? NSHomeDirectory() + "/Library/Application Support/NetworkScenes").standardizedFileURL
  let mainApp: URL

  init() {
    if let path = argument("--main-app") {
      mainApp = URL(fileURLWithPath: path).standardizedFileURL
    } else {
      let directory = URL(fileURLWithPath: argument("--data-dir")
        ?? NSHomeDirectory() + "/Library/Application Support/NetworkScenes")
      let data = try? Data(contentsOf: directory.appendingPathComponent("session.json"))
      let session = data.flatMap { (try? JSONSerialization.jsonObject(with: $0)) as? [String: Any] }
      mainApp = URL(fileURLWithPath: session?["appBundle"] as? String ?? "/Applications/络枢.app").standardizedFileURL
    }
  }

  private func invoke(_ command: String, payload: [String: Any] = [:]) throws -> [String: Any] {
    guard let resources = Bundle.main.resourceURL else {
      throw RecoveryFailure.message(L("恢复组件缺失，请重新解压完整安装包。"))
    }
    var request = payload
    request["emergency"] = true
    request["appBundle"] = mainApp.path
    request["requesterPID"] = ProcessInfo.processInfo.processIdentifier
    let bytes = try EngineRunner.execute(script: resources.appendingPathComponent("network_scenes.py"),
      command: command, directory: dataDirectory.path, request: request)
    guard let result = (try? JSONSerialization.jsonObject(with: bytes)) as? [String: Any] else {
      throw RecoveryFailure.message(L("恢复引擎未返回有效结果，请重新打开完整安装包中的恢复工具。"))
    }
    guard result["ok"] as? Bool == true else {
      throw RecoveryFailure.message(result["error"] as? String ?? L("恢复请求未完成。"))
    }
    return result
  }

  func loadStatus() {
    guard !busy, !uninstalled else { return }
    busy = true
    DispatchQueue.global(qos: .userInitiated).async {
      let result = Result { try self.invoke("recovery-status") }
      DispatchQueue.main.async {
        self.busy = false
        switch result {
        case .success(let value):
          self.error = nil
          self.updateBaseline(value["baseline"] as? [String: Any])
          self.updateAuthorization(value)
          self.message = L("请选择恢复方式，确认后执行。")
        case .failure(let error):
          self.error = error.localizedDescription
          self.message = L("恢复资料读取未完成，可尝试恢复默认联网。")
        }

      }
    }
  }

  private func updateBaseline(_ baseline: [String: Any]?) {
    guard let baseline = baseline else { return }
    var text = baseline["description"] as? String ?? ""
    if let seconds = baseline["capturedAt"] as? Double {
      let format = Date.FormatStyle.dateTime.year().month().day().hour().minute()
        .locale(Locale(identifier: LanguageStore.shared.choice.resolved.rawValue))
      text += L("\n快照时间 ") + Date(timeIntervalSince1970: seconds).formatted(format)
    }
    let limitations = baseline["limitations"] as? [String] ?? []
    baselineDescription = ([text] + limitations).filter { !$0.isEmpty }.joined(separator: "\n")
  }

  private func updateAuthorization(_ value: [String: Any]) {
    if value["needsAuthorizationConfirmation"] as? Bool == false {
      authorizationToken = nil
      return
    }
    if let token = value["pendingOperationToken"] as? String {
      authorizationToken = token
    } else if let operation = value["operation"] as? [String: Any],
      operation["systemWritePending"] as? Bool == true {
      authorizationToken = operation["token"] as? String
    }
  }

  func confirmAndRun(force: Bool = false) {
    guard !busy, !uninstalled else { return }
    let alert = NSAlert()
    alert.messageText = action.title
    if action == .uninstall {
      alert.informativeText = L("程序将先恢复并核验已知接管前状态，成功后关闭络枢，将应用和配置移到废纸篓。恢复结果会另行保留。\n应用 ") + mainApp.path + L("\n配置 ") + dataDirectory.path + "\n\n" + baselineDescription
    } else {
      alert.informativeText = action.explanation + L(" 将暂停自动维护，系统可能要求管理员授权。")
    }
    if force { alert.informativeText += L("\n将尝试停止已确认属于络枢的当前操作，再接管恢复。") }
    alert.alertStyle = .warning
    alert.addButton(withTitle: action.title).keyEquivalent = ""
    alert.addButton(withTitle: L("取消")).keyEquivalent = "\r"
    guard alert.runModal() == .alertFirstButtonReturn else { return }
    run(force: force)
  }

  private func run(force: Bool) {
    let selectedAction = action
    busy = true
    error = nil
    canRetry = false
    authorizationToken = nil
    message = L("正在暂停场景操作、恢复并核验网络设置…")
    DispatchQueue.global(qos: .userInitiated).async {
      let result = Result {
        try self.invoke(selectedAction == .uninstall ? "recovery-uninstall-prepare" : "recovery-restore",
                        payload: ["mode": selectedAction == .default ? "default" : "baseline",
                                  "forceTakeover": force])
      }
      DispatchQueue.main.async {
        self.busy = false
        switch result {
        case .success(let value):
          self.message = value["message"] as? String ?? L("已收到恢复结果。")
          self.checks = (value["checks"] as? [[String: Any]] ?? []).map {
            RecoveryCheck(name: $0["name"] as? String ?? L("恢复项目"),
                          status: $0["status"] as? String ?? "pending",
                          detail: $0["detail"] as? String ?? "")
          }
          self.updateBaseline(value["baseline"] as? [String: Any])
          self.updateAuthorization(value)
          self.canRetry = value["restored"] as? Bool != true
          var receiptSaved = false
          do {
            self.receipt = try self.writeReceipt(value, action: selectedAction, removal: nil)
            receiptSaved = true
          } catch { self.error = L("结果文件保存失败。") + error.localizedDescription }
          if selectedAction == .uninstall, value["restored"] as? Bool == true,
            value["uninstallAllowed"] as? Bool == true {
            if receiptSaved { self.beginRemoval(value) }
            else { self.canRetry = true; self.message = L("网络恢复已核验，保存结果文件后才能清理配置。") }
          }
        case .failure(let error):
          self.error = error.localizedDescription
          self.message = L("恢复尚未完成，资料已保留。")
          self.canRetry = true
          self.refreshAuthorizationAfterFailure()
        }
      }
    }
  }

  private func refreshAuthorizationAfterFailure() {
    DispatchQueue.global(qos: .utility).async {
      if let value = try? self.invoke("recovery-status") {
        DispatchQueue.main.async { self.updateAuthorization(value) }
      }
    }
  }

  func acknowledgeAuthorization() {
    guard let token = authorizationToken, !busy else { return }
    let alert = NSAlert()
    alert.messageText = L("确认原系统授权任务已结束")
    alert.informativeText = L("请先取消原授权窗口，或等待原特权任务完成。确认后，工具会重新核验旧操作身份及状态。")
    alert.addButton(withTitle: L("已结束原授权，重新核验"))
    alert.addButton(withTitle: L("取消"))
    guard alert.runModal() == .alertFirstButtonReturn else { return }
    busy = true
    DispatchQueue.global(qos: .userInitiated).async {
      let result = Result { try self.invoke("recovery-acknowledge", payload: ["confirmed": true, "pendingOperationToken": token]) }
      DispatchQueue.main.async {
        self.busy = false
        switch result {
        case .success(let value):
          if value["acknowledged"] as? Bool == true {
            self.authorizationToken = nil
            self.message = value["message"] as? String ?? L("已重新核验原操作，可重试恢复。")
          } else {
            self.updateAuthorization(value)
            self.error = value["message"] as? String ?? L("原操作仍未确认结束，请完成原系统任务后重试。")
          }
        case .failure(let error): self.error = error.localizedDescription
        }
      }
    }
  }

  private func writeReceipt(_ value: [String: Any], action: RecoveryAction,
                            removal: [String: Any]?) throws -> URL {
    let directory = URL(fileURLWithPath: NSHomeDirectory()).appendingPathComponent("Library/Logs/络枢恢复")
    try FileManager.default.createDirectory(at: directory, withIntermediateDirectories: true,
                                           attributes: [.posixPermissions: 0o700])
    let formatter = DateFormatter()
    formatter.dateFormat = "yyyyMMdd-HHmmss-SSS"
    let url = directory.appendingPathComponent("恢复结果-" + formatter.string(from: Date()) + ".json")
    var record: [String: Any] = ["version": "0.4.0", "time": ISO8601DateFormatter().string(from: Date()),
                                  "action": action.rawValue, "restored": value["restored"] as? Bool ?? false,
                                  "message": value["message"] as? String ?? "",
                                  "checks": value["checks"] as? [[String: Any]] ?? []]
    if let baseline = value["baseline"] { record["baseline"] = baseline }
    if let removal = removal { record["removal"] = removal }
    if let recoveryCopy = recoveryCopy, removal?["complete"] as? Bool != true {
      record["retainedRecoveryCopy"] = recoveryCopy.path
    }
    try JSONSerialization.data(withJSONObject: record, options: [.prettyPrinted, .sortedKeys]).write(to: url, options: .atomic)
    try FileManager.default.setAttributes([.posixPermissions: 0o600], ofItemAtPath: url.path)
    return url
  }

  private func removalURLs(_ value: [String: Any]) throws -> [URL] {
    guard staged else { throw RecoveryFailure.message(L("请重新打开独立恢复工具，准备独立卸载环境后重试。")) }
    guard let paths = value["paths"] as? [String: Any],
      let dataPath = paths["dataDir"] as? String,
      let appPath = paths["mainApp"] as? String else {
      throw RecoveryFailure.message(L("缺少经核验的卸载清单，恢复资料已保留。"))
    }
    let expectedData = URL(fileURLWithPath: NSHomeDirectory()).appendingPathComponent("Library/Application Support/NetworkScenes").standardizedFileURL
    let targetData = URL(fileURLWithPath: dataPath).standardizedFileURL
    guard targetData.path == expectedData.path, targetData.path == dataDirectory.standardizedFileURL.path else {
      throw RecoveryFailure.message(L("自定义数据目录已完成网络恢复，请手动核对后清理该目录。"))
    }
    try requirePlainRemovalPath(targetData)
    let targetApp = URL(fileURLWithPath: appPath).standardizedFileURL
    try requirePlainRemovalPath(targetApp)
    guard targetApp.path == mainApp.standardizedFileURL.path, targetApp.pathExtension == "app",
      !targetData.path.hasPrefix(targetApp.path + "/"), !targetApp.path.hasPrefix(targetData.path + "/") else {
      throw RecoveryFailure.message(L("卸载清单路径不匹配，已保留应用和配置。"))
    }
    var urls: [URL] = []
    if FileManager.default.fileExists(atPath: targetApp.path) {
      guard Bundle(url: targetApp)?.bundleIdentifier == "local.cofl.network-scenes" else {
        throw RecoveryFailure.message(L("目标应用身份不符，已保留文件。"))
      }
      urls.append(targetApp)
    }
    if let source = argument("--source-recovery") {
      let url = URL(fileURLWithPath: source).standardizedFileURL
      if url.deletingLastPathComponent().path == "/Applications",
        Bundle(url: url)?.bundleIdentifier == "local.cofl.network-scenes.recovery-tool" {
        try requirePlainRemovalPath(url)
        urls.append(url)
      }
    }
    // The configuration and baseline are moved only after all application bundles.
    if FileManager.default.fileExists(atPath: targetData.path) { urls.append(targetData) }
    return urls
  }

  private func requirePlainRemovalPath(_ url: URL) throws {
    var current = URL(fileURLWithPath: "/")
    for component in url.pathComponents.dropFirst() {
      current.appendPathComponent(component)
      if let attributes = try? FileManager.default.attributesOfItem(atPath: current.path),
        attributes[.type] as? FileAttributeType == .typeSymbolicLink {
        throw RecoveryFailure.message(L("清理路径包含符号链接，已保留该链接和目标，请手动核对 ") + current.path)
      }
    }
  }

  private func prepareRecoveryCopy() throws {
    guard recoveryCopy == nil, FileManager.default.fileExists(atPath: dataDirectory.path) else { return }
    let directory = URL(fileURLWithPath: NSHomeDirectory()).appendingPathComponent("Library/Application Support/络枢恢复资料")
    try FileManager.default.createDirectory(at: directory, withIntermediateDirectories: true,
                                           attributes: [.posixPermissions: 0o700])
    let copy = directory.appendingPathComponent(UUID().uuidString)
    do { try FileManager.default.copyItem(at: dataDirectory, to: copy) }
    catch { try? FileManager.default.removeItem(at: copy); throw error }
    try FileManager.default.setAttributes([.posixPermissions: 0o700], ofItemAtPath: copy.path)
    recoveryCopy = copy
  }

  private func restoreRecoveryFilesIfNeeded() throws {
    guard !FileManager.default.fileExists(atPath: dataDirectory.path), let copy = recoveryCopy else { return }
    try requirePlainRemovalPath(dataDirectory)
    try FileManager.default.copyItem(at: copy, to: dataDirectory)
  }

  private func recycleNext(_ urls: [URL], index: Int, moved: [[String: String]], value: [String: Any]) {
    guard index < urls.count else {
      do { receipt = try writeReceipt(value, action: .uninstall, removal: ["complete": true, "movedPaths": moved]) }
      catch {
        try? restoreRecoveryFilesIfNeeded()
        busy = false
        canRetry = true
        self.error = L("最终结果保存失败，恢复副本已保留；请核对资料目录后重试。") + error.localizedDescription
        return
      }
      if let copy = recoveryCopy {
        do { try FileManager.default.removeItem(at: copy); recoveryCopy = nil }
        catch {
          self.error = L("网络及应用清理已完成，保留恢复副本待手动核对。") + error.localizedDescription
          receipt = try? writeReceipt(value, action: .uninstall,
                                      removal: ["complete": false, "applicationRemovalComplete": true,
                                                "movedPaths": moved, "backupCleanupPending": copy.path])
        }
      }
      busy = false
      uninstalled = true
      message = L("网络恢复已核验，络枢及配置已移到废纸篓。")
      return
    }
    let target = urls[index]
    NSWorkspace.shared.recycle([target]) { mapping, error in
      DispatchQueue.main.async {
        let destination = mapping.first { $0.key.standardizedFileURL.path == target.standardizedFileURL.path }?.value
        let verified = destination.map {
          !FileManager.default.fileExists(atPath: target.path) && FileManager.default.fileExists(atPath: $0.path)
        } ?? false
        guard verified, let destination = destination else {
          self.busy = false
          self.canRetry = true
          self.message = L("网络恢复已核验，文件清理尚未完成；恢复资料已保留。")
          self.error = error?.localizedDescription ?? L("无法核验该项目已完整移到废纸篓 ") + target.path
          do { try self.restoreRecoveryFilesIfNeeded() }
          catch { self.error = L("文件清理尚未完成，恢复副本已保留；请手动核对资料目录。") + error.localizedDescription }
          self.receipt = try? self.writeReceipt(value, action: .uninstall,
                                               removal: ["complete": false, "movedPaths": moved, "pendingPath": target.path])
          return
        }
        let confirmed = moved + [["from": target.path, "to": destination.path]]
        do {
          self.receipt = try self.writeReceipt(value, action: .uninstall,
                                               removal: ["complete": false, "movedPaths": confirmed,
                                                         "remainingPaths": urls.dropFirst(index + 1).map { $0.path }])
        } catch {
          self.busy = false
          self.canRetry = true
          self.error = L("阶段结果未能保存，已保留剩余文件与恢复副本。") + error.localizedDescription
          try? self.restoreRecoveryFilesIfNeeded()
          return
        }
        if let error = error { self.error = L("文件移动已核验，系统附加提示 ") + error.localizedDescription }
        self.recycleNext(urls, index: index + 1, moved: confirmed, value: value)
      }
    }
  }

  private func beginRemoval(_ value: [String: Any], force: Bool = false) {
    let urls: [URL]
    do { urls = try removalURLs(value) }
    catch { self.error = error.localizedDescription; self.canRetry = true; return }
    let applications = NSWorkspace.shared.runningApplications.filter {
      $0.bundleIdentifier == "local.cofl.network-scenes"
        && $0.bundleURL?.resolvingSymlinksInPath() == mainApp.resolvingSymlinksInPath()
    }
    for app in applications { if force { app.forceTerminate() } else { app.terminate() } }
    busy = true
    message = L("网络恢复已核验，正在退出络枢…")
    DispatchQueue.global(qos: .userInitiated).async {
      let deadline = ProcessInfo.processInfo.systemUptime + 10
      while applications.contains(where: { !$0.isTerminated }) && ProcessInfo.processInfo.systemUptime < deadline {
        Thread.sleep(forTimeInterval: 0.1)
      }
      let stillRunning = applications.contains(where: { !$0.isTerminated })
      let serviceCleared = !stillRunning && NetworkAccess.prepareRemoval(self.mainApp)
      DispatchQueue.main.async {
        if stillRunning {
          self.busy = false
          let alert = NSAlert()
          alert.messageText = L("络枢主程序尚未退出")
          alert.informativeText = L("网络恢复已核验。可以强制结束该应用后继续卸载，或保留文件稍后重试。")
          alert.addButton(withTitle: L("强制结束络枢并继续"))
          alert.addButton(withTitle: L("保留文件"))
          if alert.runModal() == .alertFirstButtonReturn { self.beginRemoval(value, force: true) }
          else { self.message = L("网络恢复已完成，应用和配置已保留。"); self.canRetry = true }
          return
        }
        guard serviceCleared else {
          self.busy = false
          self.canRetry = true
          self.error = L("请先在络枢的「网络授权」中停用后台服务，再重新卸载。应用与配置已保留。")
          return
        }
        self.message = L("正在将已核验的应用和配置移到废纸篓…")
        do { try self.prepareRecoveryCopy() }
        catch {
          self.busy = false
          self.canRetry = true
          self.error = L("恢复资料备份失败，应用和配置已保留。") + error.localizedDescription
          return
        }
        self.recycleNext(urls, index: 0, moved: [], value: value)
      }
    }
  }
}

private struct RecoveryView: View {
  @State private var language = LanguageStore.shared.choice
  @ObservedObject var model: RecoveryModel
  var body: some View {
    VStack(alignment: .leading, spacing: 16) {
      HStack {
        Label(L("络枢恢复工具"), systemImage: "arrow.counterclockwise.circle").font(.title2.bold())
        Spacer()
        LanguagePicker().disabled(model.busy)
      }
      Picker(L("恢复方式"), selection: $model.action) {
        ForEach(RecoveryAction.allCases) { Text($0.title).tag($0) }
      }.pickerStyle(.segmented).labelsHidden().id(language).disabled(model.busy || model.uninstalled)
      Label(model.action.explanation, systemImage: model.action == .uninstall ? "trash" : "arrow.uturn.backward.circle")
        .fixedSize(horizontal: false, vertical: true)
      ScrollView {
        VStack(alignment: .leading, spacing: 10) {
          if !model.baselineDescription.isEmpty {
            Text(model.baselineDescription).font(.callout).foregroundStyle(.secondary).textSelection(.enabled)
          }
          Text(model.message).textSelection(.enabled)
          ForEach(model.checks) { check in
            VStack(alignment: .leading, spacing: 3) {
              Text(check.name + " · " + check.label)
                .font(.headline)
              if !check.detail.isEmpty { Text(check.detail).font(.callout).foregroundStyle(.secondary) }
            }
          }
          if let error = model.error { Text(error).foregroundStyle(.red).textSelection(.enabled) }
        }.frame(maxWidth: .infinity, alignment: .leading)
      }
      if model.busy {
        HStack {
          ProgressView().controlSize(.small)
          Text(L("恢复进行中，完成后可关闭")).font(.callout).foregroundStyle(.secondary)
        }
      }
      HStack {
        Button(L("刷新恢复资料"), action: model.loadStatus).disabled(model.busy || model.uninstalled)
        if let receipt = model.receipt {
          Button(L("查看恢复结果")) { NSWorkspace.shared.activateFileViewerSelecting([receipt]) }
        }
        Spacer()
        Button(model.action.title) { model.confirmAndRun() }.disabled(model.busy || model.uninstalled)
          .keyboardShortcut(.defaultAction)
      }
      if model.canRetry && !model.busy && !model.uninstalled {
        Button(L("停止当前络枢操作并重试")) { model.confirmAndRun(force: true) }
      }
      if model.authorizationToken != nil && !model.busy {
        Button(L("已结束原授权，重新核验"), action: model.acknowledgeAuthorization)
      }
      if let copy = model.recoveryCopy {
        Button(L("查看保留的恢复资料")) { NSWorkspace.shared.activateFileViewerSelecting([copy]) }
      }
      HStack {
        Spacer()
        Button(L("关闭恢复工具")) { NSApp.terminate(nil) }.disabled(model.busy)
      }
    }.padding(24).frame(minWidth: 680, minHeight: 520)
      .environment(\.locale, Locale(identifier: language.resolved.rawValue))
      .onReceive(NotificationCenter.default.publisher(for: .luoshuLanguageChanged)) { _ in
        language = LanguageStore.shared.choice
        if model.checks.isEmpty { model.loadStatus() }
      }
  }
}

private final class RecoveryDelegate: NSObject, NSApplicationDelegate, NSWindowDelegate {
  private let model = RecoveryModel()
  private var window: NSWindow!

  @objc func installMenu() {
    window?.title = L("络枢恢复工具")
    let menu = NSMenu()
    let appItem = NSMenuItem()
    let appMenu = NSMenu()
    appMenu.addItem(withTitle: L("关于络枢恢复工具"), action: #selector(showAbout), keyEquivalent: "").target = self
    appMenu.addItem(.separator())
    appMenu.addItem(withTitle: L("退出恢复工具"), action: #selector(NSApplication.terminate(_:)), keyEquivalent: "q")
    appItem.submenu = appMenu
    menu.addItem(appItem)
    NSApp.mainMenu = menu
  }

  func applicationDidFinishLaunching(_ notification: Notification) {
    installMenu()
    NotificationCenter.default.addObserver(self, selector: #selector(installMenu), name: .luoshuLanguageChanged, object: nil)
    if stageIndependentCopy() { return }
    window = NSWindow(contentRect: NSRect(x: 0, y: 0, width: 740, height: 600),
                      styleMask: [.titled, .closable, .miniaturizable, .resizable], backing: .buffered, defer: false)
    window.title = L("络枢恢复工具")
    window.delegate = self
    window.contentView = NSHostingView(rootView: RecoveryView(model: model))
    window.center()
    window.makeKeyAndOrderFront(nil)
    NSApp.activate(ignoringOtherApps: true)
    model.loadStatus()
  }

  @objc func showAbout() {
    let info = Bundle.main.infoDictionary ?? [:]
    var options: [NSApplication.AboutPanelOptionKey: Any] = [:]
    if let name = (info["CFBundleDisplayName"] as? String) ?? (info["CFBundleName"] as? String) {
      options[.applicationName] = L(name)
    }
    if let version = info["CFBundleShortVersionString"] as? String {
      options[.applicationVersion] = version
    }
    NSApp.activate(ignoringOtherApps: true)
    NSApp.orderFrontStandardAboutPanel(options: options)
  }

  private func stageIndependentCopy() -> Bool {
    guard !model.staged else { return false }
    do {
      let directory = FileManager.default.temporaryDirectory.appendingPathComponent("luoshu-recovery-" + UUID().uuidString)
      try FileManager.default.createDirectory(at: directory, withIntermediateDirectories: true,
                                             attributes: [.posixPermissions: 0o700])
      let copy = directory.appendingPathComponent("络枢恢复工具.app")
      try FileManager.default.copyItem(at: Bundle.main.bundleURL, to: copy)
      let configuration = NSWorkspace.OpenConfiguration()
      configuration.createsNewApplicationInstance = true
      configuration.arguments = ["--staged", "--action", model.action.rawValue,
                                  "--data-dir", model.dataDirectory.path, "--main-app", model.mainApp.path,
                                  "--source-recovery", Bundle.main.bundleURL.path]
      if CommandLine.arguments.contains("--from-main") { configuration.arguments.append("--from-main") }
      NSWorkspace.shared.openApplication(at: copy, configuration: configuration) { _, error in
        DispatchQueue.main.async {
          if let error = error {
            self.model.error = L("独立恢复环境启动失败。") + error.localizedDescription
            self.model.staged = false
            self.showFallbackWindow()
          } else { NSApp.terminate(nil) }
        }
      }
      return true
    } catch {
      model.error = L("独立恢复环境准备失败。") + error.localizedDescription
      return false
    }
  }

  private func showFallbackWindow() {
    window = NSWindow(contentRect: NSRect(x: 0, y: 0, width: 740, height: 600),
                      styleMask: [.titled, .closable, .miniaturizable, .resizable], backing: .buffered, defer: false)
    window.title = L("络枢恢复工具")
    window.delegate = self
    window.contentView = NSHostingView(rootView: RecoveryView(model: model))
    window.center()
    window.makeKeyAndOrderFront(nil)
    NSApp.activate(ignoringOtherApps: true)
  }

  func applicationShouldTerminate(_ sender: NSApplication) -> NSApplication.TerminateReply {
    model.busy ? .terminateCancel : .terminateNow
  }
  func applicationWillTerminate(_ notification: Notification) {
    if model.staged { try? FileManager.default.removeItem(at: Bundle.main.bundleURL.deletingLastPathComponent()) }
  }
  func applicationShouldTerminateAfterLastWindowClosed(_ sender: NSApplication) -> Bool { true }
  func windowShouldClose(_ sender: NSWindow) -> Bool { !model.busy }
}

let application = NSApplication.shared
private let recoveryDelegate = RecoveryDelegate()
application.delegate = recoveryDelegate
application.setActivationPolicy(.regular)
application.run()
