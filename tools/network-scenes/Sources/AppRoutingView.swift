import AppKit
import SwiftUI
import UniformTypeIdentifiers

struct AppRouteRule: Codable, Identifiable {
  var id: String
  var appPath: String
  var appName: String
  var processPaths: [String]
  var outboundType: String
  var outboundName: String
  var enabled: Bool

  var isGhostty: Bool { appRouteScopeName(name: appName, path: appPath) == "Ghostty" }
  var displayName: String { appRouteScopeName(name: appName, path: appPath) ?? appName }
}

struct AppRouteApplication: Decodable, Identifiable {
  var name: String
  var path: String
  var processPaths: [String]?
  var bundleID: String?
  var id: String { path }
  var scopeName: String? { appRouteScopeName(name: name, path: path, bundleID: bundleID) }

  private enum CodingKeys: String, CodingKey {
    case name, path, processPaths
    case bundleID = "id"
  }
}

private func appRouteScopeName(name: String, path: String, bundleID: String? = nil) -> String? {
  let identifiers = [
    "com.openai.chat": "ChatGPT", "com.openai.codex": "ChatGPT",
    "com.google.geminimacos": "Gemini", "com.anysphere.sand": "Grokbot",
    "com.mitchellh.ghostty": "Ghostty",
  ]
  if let bundleID = bundleID, let scopedName = identifiers[bundleID.lowercased()] {
    return scopedName
  }
  let names = [
    "chatgpt": "ChatGPT", "gemini": "Gemini", "grokbot": "Grokbot", "ghostty": "Ghostty",
  ]
  let fileName = URL(fileURLWithPath: path).deletingPathExtension().lastPathComponent
  for value in [name, fileName] {
    let normalized = value.lowercased().filter { $0.isLetter || $0.isNumber }
    if let scopedName = names[normalized] { return scopedName }
  }
  return nil
}

struct AppRouteInterface: Decodable, Identifiable {
  var id: String
  var name: String
  var kind: String
  var supported: Bool
  var detail: String?
}

struct AppRouteCapabilities: Decodable {
  var canApply: Bool?
  var reason: String?
  var processMode: String?
  var tunEnabled: Bool?
  var configPath: String?
  var notes: [String]?
}

struct AppRouteConnection: Decodable, Identifiable {
  var id: String
  var process: String?
  var processPath: String?
  var host: String?
  var destinationIP: String?
  var destinationPort: String
  var rule: String?
  var rulePayload: String?
  var chains: [String]?
  var appPath: String?
  var ruleID: String?
  var routingRuleID: String?

  private enum CodingKeys: String, CodingKey {
    case id, process, processPath, host, destinationIP, destinationPort, rule, rulePayload, chains
    case appPath, matchedAppPath, ruleID, routingRuleID
  }

  init(from decoder: Decoder) throws {
    let values = try decoder.container(keyedBy: CodingKeys.self)
    id = try values.decode(String.self, forKey: .id)
    process = try values.decodeIfPresent(String.self, forKey: .process)
    processPath = try values.decodeIfPresent(String.self, forKey: .processPath)
    host = try values.decodeIfPresent(String.self, forKey: .host)
    destinationIP = try values.decodeIfPresent(String.self, forKey: .destinationIP)
    destinationPort =
      (try? values.decode(String.self, forKey: .destinationPort))
      ?? (try? String(values.decode(Int.self, forKey: .destinationPort))) ?? ""
    rule = try values.decodeIfPresent(String.self, forKey: .rule)
    rulePayload = try values.decodeIfPresent(String.self, forKey: .rulePayload)
    chains = try values.decodeIfPresent([String].self, forKey: .chains)
    appPath =
      try values.decodeIfPresent(String.self, forKey: .appPath)
      ?? values.decodeIfPresent(String.self, forKey: .matchedAppPath)
    ruleID = try values.decodeIfPresent(String.self, forKey: .ruleID)
    routingRuleID = try values.decodeIfPresent(String.self, forKey: .routingRuleID)
  }

  var targetLabel: String {
    let address: String
    if let host = host, !host.isEmpty {
      address = host
    } else {
      address = destinationIP ?? ""
    }
    return destinationPort.isEmpty ? address : "\(address):\(destinationPort)"
  }

  var ruleLabel: String {
    [rule, rulePayload].compactMap { $0 }.filter { !$0.isEmpty }.joined(separator: " · ")
  }

  var applicationMatchLabel: String {
    if let routingRuleID = routingRuleID, !routingRuleID.isEmpty { return L("已命中") }
    return rule?.isEmpty == false ? L("其他规则") : L("待读取")
  }
}

private struct AppRouteResponse: Decodable {
  var ok: Bool
  var error: String?
  var message: String?
  var rules: [AppRouteRule]?
  var enabled: Bool?
  var suspended: Bool?
  var applied: Bool?
  var activeRules: [AppRouteRule]?
  var apps: [AppRouteApplication]?
  var proxyGroups: [String]?
  var interfaces: [AppRouteInterface]?
  var capabilities: AppRouteCapabilities?
  var connections: [AppRouteConnection]?
}

private enum AppRouteError: LocalizedError {
  case message(String)
  var errorDescription: String? {
    switch self {
    case .message(let message): return message
    }
  }
}

final class AppRoutingModel: ObservableObject {
  @Published var rules: [AppRouteRule] = []
  @Published var selectedID: String?
  @Published var applications: [AppRouteApplication] = []
  @Published var proxyGroups: [String] = []
  @Published var interfaces: [AppRouteInterface] = []
  @Published var capabilities: AppRouteCapabilities?
  @Published var connections: [AppRouteConnection] = []
  @Published var enabled = false
  @Published var suspended = false
  @Published var applied = false
  @Published var activeRules: [AppRouteRule] = []
  @Published var busy = false {
    didSet { onBusyChanged?(busy) }
  }
  @Published var status = L("正在读取应用分流状态…")
  @Published var error: String?
  var onBusyChanged: ((Bool) -> Void)?
  private var pendingStatusRefresh = false

  private var dataDirectory: String {
    let arguments = CommandLine.arguments
    if let index = arguments.firstIndex(of: "--data-dir"), arguments.indices.contains(index + 1) {
      return arguments[index + 1]
    }
    return NSHomeDirectory() + "/Library/Application Support/NetworkScenes"
  }

  private func invoke(_ command: String, payload: [String: Any] = [:]) throws -> AppRouteResponse {
    guard let resources = Bundle.main.resourceURL else {
      throw AppRouteError.message(L("应用资源缺失，请重新解压安装包。"))
    }
    var request = payload
    request["managerPID"] = ProcessInfo.processInfo.processIdentifier
    let data = try EngineRunner.execute(script: resources.appendingPathComponent("network_scenes.py"),
      command: command, directory: dataDirectory, request: request)
    guard let response = try? JSONDecoder().decode(AppRouteResponse.self, from: data) else {
      throw AppRouteError.message(L("应用分流引擎未返回有效结果。请刷新出口后重试。"))
    }
    guard response.ok else { throw AppRouteError.message(response.error ?? L("操作未完成。")) }
    return response
  }

  private func perform(
    _ message: String, work: @escaping () throws -> AppRouteResponse,
    finished: @escaping (AppRouteResponse) -> Void = { _ in }
  ) {
    guard !busy else { return }
    busy = true
    status = message
    error = nil
    DispatchQueue.global(qos: .userInitiated).async {
      let result = Result { try work() }
      DispatchQueue.main.async {
        switch result {
        case .success(let response):
          if let enabled = response.enabled { self.enabled = enabled }
          if let suspended = response.suspended { self.suspended = suspended }
          if let applied = response.applied { self.applied = applied }
          if let rules = response.activeRules { self.activeRules = rules }
          if let groups = response.proxyGroups { self.proxyGroups = groups }
          if let interfaces = response.interfaces { self.interfaces = interfaces }
          if let capabilities = response.capabilities { self.capabilities = capabilities }
          if let connections = response.connections { self.connections = connections }
          self.status = response.message ?? L("操作已完成")
          finished(response)
        case .failure(let error):
          self.status = L("操作未完成")
          self.error = error.localizedDescription
        }
        self.busy = false
        if self.pendingStatusRefresh {
          self.pendingStatusRefresh = false
          self.refreshCapabilities()
        }
      }
    }
  }

  func load() {
    perform(
      L("正在读取应用分流与可用出口…"),
      work: {
        try self.invoke("routing-status", payload: ["discover": true])
      }
    ) { response in
      self.rules = response.rules ?? []
      self.selectedID = self.rules.first?.id
    }
  }

  func refreshCapabilities() {
    perform(
      L("正在刷新可用出口…"),
      work: {
        try self.invoke("routing-status", payload: ["discover": true])
      })
  }

  func networkStateChanged() {
    if busy {
      pendingStatusRefresh = true
    } else {
      refreshCapabilities()
    }
  }

  func loadApplications() {
    perform(L("正在读取可选应用与候选进程路径…"), work: { try self.invoke("routing-apps") }) { response in
      self.applications = response.apps ?? []
    }
  }

  func inspectApplication(_ path: String, finished: @escaping () -> Void) {
    perform(
      L("正在读取应用的候选进程路径…"),
      work: {
        try self.invoke("routing-apps", payload: ["appPath": path])
      }
    ) { response in
      guard let application = response.apps?.first else {
        self.error = L("未能读取所选应用的可执行文件。")
        return
      }
      self.add(application)
      finished()
    }
  }

  func add(_ application: AppRouteApplication) {
    guard let scopedName = application.scopeName else {
      error = L("当前应用分流范围为 ChatGPT、Gemini、Grokbot 和 Ghostty。")
      return
    }
    if let existing = rules.first(where: { $0.appPath == application.path }) {
      selectedID = existing.id
      status = L("已选择该应用的现有规则")
      return
    }
    let rule = AppRouteRule(
      id: UUID().uuidString, appPath: application.path,
      appName: scopedName, processPaths: application.processPaths ?? [],
      outboundType: "proxy", outboundName: proxyGroups.first ?? "", enabled: true)
    rules.append(rule)
    selectedID = rule.id
    status = L("已添加 {0}，请选择出口并保存", scopedName)
  }

  func removeSelected() {
    rules.removeAll { $0.id == selectedID }
    selectedID = rules.first?.id
    status = L("规则已从编辑列表移除，保存并启用后生效")
  }

  private func rulePayload() throws -> [String: Any] {
    let normalized = rules.map { rule -> AppRouteRule in
      var copy = rule
      copy.processPaths = rule.processPaths.map {
        $0.trimmingCharacters(in: .whitespacesAndNewlines)
      }.filter { !$0.isEmpty }
      return copy
    }
    let encoded = try JSONEncoder().encode(normalized)
    return ["rules": try JSONSerialization.jsonObject(with: encoded)]
  }

  func save(apply: Bool) {
    let payload: [String: Any]
    do { payload = try rulePayload() } catch {
      self.error = error.localizedDescription
      return
    }
    perform(
      apply ? L("正在保存并启用应用分流…") : L("正在保存应用规则…"),
      work: {
        let saved = try self.invoke("routing-save", payload: payload)
        return apply ? try self.invoke("routing-apply") : saved
      }
    ) { response in
      if let rules = response.rules {
        let selectedPath = self.rules.first(where: { $0.id == self.selectedID })?.appPath
        self.rules = rules
        if !rules.contains(where: { $0.id == self.selectedID }) {
          self.selectedID =
            rules.first(where: { $0.appPath == selectedPath })?.id ?? rules.first?.id
        }
      }
    }
  }

  func reset() {
    perform(L("正在恢复分流前的代理规则…"), work: { try self.invoke("routing-reset") })
  }

  func reconcile() {
    perform(L("正在核对订阅重载后的应用规则…"), work: { try self.invoke("routing-reconcile") })
  }

  func refreshConnections() {
    perform(L("正在读取代理内核的真实连接记录…"), work: { try self.invoke("routing-connections") })
  }

  func launchGhostty(_ rule: AppRouteRule) {
    perform(
      L("正在启动已配置出口的 Ghostty 新终端…"),
      work: {
        try self.invoke("routing-launch-ghostty", payload: ["ruleID": rule.id])
      })
  }

  func canLaunchGhostty(_ rule: AppRouteRule) -> Bool {
    guard rule.isGhostty, rule.enabled, applied, !suspended, capabilities?.canApply == true else {
      return false
    }
    return activeRules.contains {
      $0.appPath == rule.appPath && $0.enabled && $0.outboundType == rule.outboundType
        && $0.outboundName == rule.outboundName
    }
  }

  var stateLabel: String {
    if suspended && applied { return L("已请求暂停，核心仍检测到应用规则") }
    if applied { return enabled ? L("应用规则已加载") : L("核心检测到待恢复规则") }
    if suspended { return L("应用分流已暂停") }
    return enabled ? L("已启用，等待重新应用") : L("应用分流待启用")
  }

  func interfaces(for kind: String) -> [AppRouteInterface] {
    interfaces.filter { $0.kind == kind }
  }

  func supports(_ kind: String) -> Bool {
    kind == "proxy" ? !proxyGroups.isEmpty : interfaces(for: kind).contains { $0.supported }
  }

  func defaultOutbound(for kind: String) -> String {
    kind == "proxy"
      ? proxyGroups.first ?? "" : interfaces(for: kind).first(where: { $0.supported })?.id ?? ""
  }
}

struct AppRoutingView: View {
  @StateObject private var model = AppRoutingModel()
  @State private var language = LanguageStore.shared.choice
  @State private var choosingApplication = false
  @State private var confirmApply = false
  @State private var confirmReset = false
  @State private var showAllConnections = false
  private let onBusyChanged: ((Bool) -> Void)?

  init(onBusyChanged: ((Bool) -> Void)? = nil) {
    self.onBusyChanged = onBusyChanged
  }

  var body: some View {
    VStack(alignment: .leading, spacing: 0) {
      header
      Divider()
      HSplitView {
        ruleSidebar
        if choosingApplication {
          AppRoutingApplicationPicker(
            model: model,
            choose: { application in
              model.add(application)
              choosingApplication = false
            }, browse: browseApplication, cancel: { choosingApplication = false })
        } else if let index = model.rules.firstIndex(where: { $0.id == model.selectedID }) {
          let selected = model.rules[index]
          AppRoutingRuleEditor(rule: Binding(get: {
            model.rules.first { $0.id == selected.id } ?? selected
          }, set: { value in
            if let index = model.rules.firstIndex(where: { $0.id == selected.id }) { model.rules[index] = value }
          }), model: model).id(model.selectedID)
        } else {
          Text(L("选择 ChatGPT、Gemini、Grokbot 或 Ghostty 后设置网络出口。"))
            .foregroundStyle(.secondary).frame(maxWidth: .infinity, maxHeight: .infinity)
        }
      }.frame(minHeight: 218)
      Divider()
      connectionsPanel
      Divider()
      footer
    }
    .environment(\.locale, Locale(identifier: language.resolved.rawValue))
    .onReceive(NotificationCenter.default.publisher(for: .luoshuLanguageChanged)) { _ in
      language = LanguageStore.shared.choice
      if !model.busy && model.error == nil { model.status = L("已更新界面语言") }
    }
    .frame(minWidth: 850, minHeight: 594)
    .alert(L("启用应用分流？"), isPresented: $confirmApply) {
      Button(L("取消"), role: .cancel) {}
      Button(L("保存并启用")) { model.save(apply: true) }
    } message: { Text(L("将重载代理配置并使用规则模式。已有连接可能继续使用原有出口，请在应用建立新连接后核对。")) }
    .alert(L("恢复分流前的代理规则？"), isPresented: $confirmReset) {
      Button(L("取消"), role: .cancel) {}
      Button(L("恢复原规则")) { model.reset() }
    } message: { Text(L("依赖络枢转发的终端可能需要重新启动。")) }
    .onAppear {
      model.onBusyChanged = onBusyChanged
      onBusyChanged?(model.busy)
      model.load()
    }
    .onReceive(
      NotificationCenter.default.publisher(
        for: Notification.Name("NetworkScenesRoutingStateChanged"))
    ) { _ in
      model.networkStateChanged()
    }
  }

  private var header: some View {
    HStack {
      VStack(alignment: .leading, spacing: 5) {
        Label(L("应用分流"), systemImage: "square.grid.2x2").font(.title2.bold())
        Text(model.stateLabel).font(.caption).foregroundStyle(.secondary)
        Text("ChatGPT · Gemini · Grokbot · Ghostty").font(.caption).foregroundStyle(.secondary)
        if let capabilities = model.capabilities {
          Text(
            L("进程识别 {0} · TUN {1}", processModeLabel(capabilities.processMode), tunLabel(capabilities.tunEnabled))
          )
          .font(.caption).foregroundStyle(.secondary)
        }
      }
      Spacer()
      Button(L("添加应用规则")) {
        choosingApplication = true
        model.loadApplications()
      }
      Button(L("刷新出口"), action: model.refreshCapabilities)
    }.padding(18).disabled(model.busy)
  }

  private var ruleSidebar: some View {
    VStack(alignment: .leading, spacing: 10) {
      List(selection: $model.selectedID) {
        ForEach(model.rules) { rule in
          VStack(alignment: .leading, spacing: 4) {
            Text(rule.displayName).font(.body.weight(.medium))
            Text(rule.enabled ? outboundLabel(rule) : L("此规则已停用"))
              .font(.caption).foregroundStyle(.secondary)
          }.padding(.vertical, 4).tag(rule.id)
        }
      }
      Button(L("移除选中规则"), action: model.removeSelected)
        .disabled(model.selectedID == nil || model.busy).padding(.horizontal, 12)
    }.padding(.vertical, 12).frame(minWidth: 195, idealWidth: 220, maxWidth: 270)
      .disabled(model.busy)
  }

  private var connectionsPanel: some View {
    VStack(alignment: .leading, spacing: 8) {
      HStack {
        Text(L("实际连接记录")).font(.headline)
        Toggle(L("全部应用"), isOn: $showAllConnections).toggleStyle(.checkbox)
        Spacer()
        Button(L("刷新连接"), action: model.refreshConnections).disabled(model.busy)
      }
      Table(visibleConnections) {
        TableColumn(L("进程")) { connection in
          Text(connection.process ?? "").help(connection.processPath ?? "")
        }.width(min: 110, ideal: 155)
        TableColumn(L("目标")) { connection in Text(connection.targetLabel).textSelection(.enabled) }
        TableColumn(L("命中规则")) { connection in Text(connection.ruleLabel).textSelection(.enabled) }
        TableColumn(L("应用分流")) { connection in
          Text(connection.applicationMatchLabel).help(connection.routingRuleID ?? "")
        }.width(104)
        TableColumn(L("内核出口链")) { connection in
          Text((connection.chains ?? []).joined(separator: " / ")).textSelection(.enabled)
        }
      }.frame(minHeight: 80, idealHeight: 144, maxHeight: 210)
      if visibleConnections.isEmpty {
        Text(L("使用所选应用联网后刷新，可核对真实命中和出口。连接记录显示进入代理转发层的流量。"))
          .font(.caption).foregroundStyle(.secondary)
      }
    }.padding(.horizontal, 18).padding(.vertical, 12)
  }

  private var footer: some View {
    VStack(alignment: .leading, spacing: 8) {
      if !model.busy && model.error == nil && model.capabilities?.canApply != true {
        Text(model.capabilities?.reason ?? L("当前代理设置尚未提供应用分流能力，请配置兼容控制接口。"))
          .font(.callout).foregroundStyle(.orange)
      }
      if let error = model.error { Text(error).foregroundStyle(.red).lineLimit(2).help(error).textSelection(.enabled) }
      HStack {
        if model.busy { ProgressView().controlSize(.small) }
        Text(model.status).font(.callout).textSelection(.enabled)
        Spacer()
      }
      HStack {
        Button(L("保存规则")) { model.save(apply: false) }
        Button(L("保存并启用…")) { confirmApply = true }
          .buttonStyle(.borderedProminent)
          .disabled(model.capabilities?.canApply != true)
        Spacer()
        Button(L("重载后恢复分流"), action: model.reconcile)
          .disabled(!model.enabled || model.suspended || model.capabilities?.canApply != true)
        Button(L("恢复原规则…")) { confirmReset = true }.disabled(!model.enabled && !model.applied)
      }.disabled(model.busy)
    }.padding(18)
  }

  private var visibleConnections: [AppRouteConnection] {
    guard !showAllConnections,
      let rule = model.rules.first(where: { $0.id == model.selectedID })
    else { return model.connections }
    return model.connections.filter { connection in
      if connection.appPath == rule.appPath || connection.ruleID == rule.id { return true }
      if rule.isGhostty { return false }
      let path = connection.processPath ?? ""
      let payload = connection.rulePayload ?? ""
      return
        (!path.isEmpty && (path.hasPrefix(rule.appPath + "/") || rule.processPaths.contains(path)))
        || (!payload.isEmpty
          && (payload.hasPrefix(rule.appPath + "/") || rule.processPaths.contains(payload)))
    }
  }

  private func tunLabel(_ enabled: Bool?) -> String {
    guard let enabled = enabled else { return L("待读取") }
    return enabled ? L("开启") : L("关闭")
  }

  private func processModeLabel(_ mode: String?) -> String {
    switch mode {
    case "always": return L("持续识别")
    case "strict": return L("按需识别")
    case "off": return L("关闭")
    case .some(let value): return value
    case .none: return L("待读取")
    }
  }

  private func outboundLabel(_ rule: AppRouteRule) -> String {
    let name =
      ["proxy": L("代理组"), "wifi": "Wi-Fi", "wired": L("有线"), "company": L("公司 VPN"), "anheng": "SecGate Access VPN"][
        rule.outboundType] ?? rule.outboundType
    return rule.outboundName.isEmpty ? name : "\(name) · \(rule.outboundName)"
  }

  private func browseApplication() {
    let panel = NSOpenPanel()
    panel.title = L("定位 ChatGPT、Gemini、Grokbot 或 Ghostty")
    panel.allowedContentTypes = [.applicationBundle]
    panel.canChooseDirectories = false
    panel.canChooseFiles = true
    panel.allowsMultipleSelection = false
    panel.directoryURL = URL(fileURLWithPath: "/Applications")
    panel.begin { response in
      guard response == .OK, let path = panel.url?.path else { return }
      model.inspectApplication(path) { choosingApplication = false }
    }
  }
}

private struct AppRoutingRuleEditor: View {
  @Binding var rule: AppRouteRule
  @ObservedObject var model: AppRoutingModel

  var body: some View {
    ScrollView {
      VStack(alignment: .leading, spacing: 16) {
        HStack {
          Image(nsImage: NSWorkspace.shared.icon(forFile: rule.appPath)).resizable().frame(
            width: 38, height: 38)
          VStack(alignment: .leading, spacing: 4) {
            Text(rule.displayName).font(.title3.bold())
            Text(rule.appPath).font(.caption).foregroundStyle(.secondary).textSelection(.enabled)
          }
          Spacer()
          Toggle(L("启用此规则"), isOn: $rule.enabled)
        }
        outletSection
        if rule.isGhostty {
          ghosttySection
        } else {
          GroupBox(L("主进程与辅助进程候选路径")) {
            VStack(alignment: .leading, spacing: 8) {
              TextEditor(
                text: Binding(
                  get: { rule.processPaths.joined(separator: "\n") },
                  set: { rule.processPaths = $0.components(separatedBy: "\n") })
              )
              .font(.system(.caption, design: .monospaced)).frame(minHeight: 85)
              Text(L("包含应用主进程与已发现的辅助进程路径。联网后通过连接记录核对实际进程和规则命中。"))
                .font(.caption).foregroundStyle(.secondary)
            }.padding(8)
          }
        }
        Text(L("内网主机路由会影响流量能否进入代理转发层。已有专网与公司目标的实际出口可在络枢主窗口核对。"))
          .font(.caption).foregroundStyle(.secondary)
        if let notes = model.capabilities?.notes {
          ForEach(notes, id: \.self) { note in Text(note).font(.caption).foregroundStyle(.secondary)
          }
        }
      }.padding(18)
    }.disabled(model.busy)
  }

  private var ghosttySection: some View {
    GroupBox(L("Ghostty 新终端")) {
      VStack(alignment: .leading, spacing: 10) {
        Text(L("保存并启用此规则后，可启动使用选定出口的新终端。该方案覆盖读取 HTTP_PROXY、HTTPS_PROXY 或 ALL_PROXY 等环境变量的命令。"))
          .font(.callout)
        Text(L("现有终端中的任务可在新终端重新运行。OpenSSH 等工具需要自身代理配置，或使用网络场景中的主机路由。"))
          .font(.caption).foregroundStyle(.secondary)
        Text(L("连接记录按 Ghostty 专用入口归属，核心进程可能显示 NetworkProxyRelay，可结合真实命中与出口链核对。"))
          .font(.caption).foregroundStyle(.secondary)
        Button(L("启动代理终端")) { model.launchGhostty(rule) }
          .disabled(!model.canLaunchGhostty(rule))
        if !model.canLaunchGhostty(rule) {
          Text(L("先保存并启用当前出口，再启动代理终端。"))
            .font(.caption).foregroundStyle(.secondary)
        }
      }.padding(8)
    }
  }

  private var outletSection: some View {
    GroupBox(L("网络出口")) {
      VStack(alignment: .leading, spacing: 12) {
        Picker(L("出口类型"), selection: $rule.outboundType) {
          Text(L("代理组")).tag("proxy").disabled(!model.supports("proxy"))
          Text("Wi-Fi").tag("wifi").disabled(!model.supports("wifi"))
          Text(L("有线专网")).tag("wired").disabled(!model.supports("wired"))
          Text(L("公司 VPN（待验证）")).tag("company").disabled(!model.supports("company"))
          Text(L("SecGate Access VPN（待验证）")).tag("anheng").disabled(!model.supports("anheng"))
        }.onChange(of: rule.outboundType) { kind in
          rule.outboundName = model.defaultOutbound(for: kind)
        }
        Picker(L("具体出口"), selection: $rule.outboundName) {
          if rule.outboundType == "proxy" {
            ForEach(model.proxyGroups, id: \.self) { group in Text(group).tag(group) }
          } else {
            ForEach(model.interfaces(for: rule.outboundType)) { item in
              Text("\(item.name) · \(item.id)").tag(item.id).disabled(!item.supported)
            }
          }
        }
        if rule.outboundType != "proxy" {
          ForEach(model.interfaces(for: rule.outboundType)) { item in
            Text(item.detail ?? (item.supported ? L("出口可配置，启用后需要核对实际连接。") : L("当前出口待验证或未连接。")))
              .font(.caption).foregroundStyle(item.supported ? Color.secondary : Color.orange)
          }
        }
      }.padding(8)
    }
  }
}

private struct AppRoutingApplicationPicker: View {
  @ObservedObject var model: AppRoutingModel
  let choose: (AppRouteApplication) -> Void
  let browse: () -> Void
  let cancel: () -> Void
  @State private var search = ""

  var body: some View {
    VStack(alignment: .leading, spacing: 12) {
      HStack {
        Text(L("选择 ChatGPT、Gemini、Grokbot 或 Ghostty")).font(.title3.bold())
        Spacer()
        Button(L("定位指定应用…"), action: browse)
        Button(L("取消"), action: cancel)
      }
      TextField(L("搜索这四个应用"), text: $search).textFieldStyle(.roundedBorder)
      List(filteredApplications) { application in
        Button {
          choose(application)
        } label: {
          HStack {
            Image(nsImage: NSWorkspace.shared.icon(forFile: application.path)).resizable().frame(
              width: 30, height: 30)
            VStack(alignment: .leading, spacing: 4) {
              Text(application.scopeName ?? application.name)
              Text(application.path).font(.caption).foregroundStyle(.secondary)
            }
            Spacer()
          }.padding(.vertical, 3)
        }.buttonStyle(.plain)
      }
    }.padding(18).disabled(model.busy)
  }

  private var filteredApplications: [AppRouteApplication] {
    let supported = model.applications.filter { $0.scopeName != nil }
    guard !search.isEmpty else { return supported }
    return supported.filter {
      $0.name.localizedCaseInsensitiveContains(search)
        || $0.path.localizedCaseInsensitiveContains(search)
    }
  }
}
