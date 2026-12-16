import AppKit
import Network
import UniformTypeIdentifiers
import SwiftUI
import SystemConfiguration

struct VPNService: Codable, Identifiable {
  var id: String
  var name: String
  var status: String
}

struct NetworkService: Codable {
  var name: String
  var device: String
  var active: Bool?
  var info: String?
}

struct ClashState: Codable {
  var mode: String
  var tun: Bool
  var port: Int
}

struct NetworkState: Codable {
  var services: [NetworkService]
  var proxies: [String: ProxySettings]
  var vpns: [VPNService]
  var clash: ClashState?
  var routes: String
  var externalTunnels: [VPNService]?
}

struct CheckConfig: Equatable, Codable {
  var url: String
  var enabled: Bool = true
  var dependency: String = "auto"

  init(url: String, enabled: Bool = true, dependency: String = "auto") {
    self.url = url
    self.enabled = enabled
    self.dependency = dependency
  }
  init(from decoder: Decoder) throws {
    if let url = try? decoder.singleValueContainer().decode(String.self) {
      self.init(url: url)
    } else {
      let values = try decoder.container(keyedBy: CodingKeys.self)
      self.init(url: try values.decode(String.self, forKey: .url),
                enabled: try values.decodeIfPresent(Bool.self, forKey: .enabled) ?? true,
                dependency: try values.decodeIfPresent(String.self, forKey: .dependency) ?? "auto")
    }
  }
}

struct Profile: Equatable, Codable, Identifiable {
  var id: String
  var name: String
  var host: String
  var gateway: String
  var dedicated: Bool
  var wifiFirst: Bool
  var proxy: String
  var tun: String
  var clashMode: String
  var vpns: [String: String]
  var vpnNames: [String: String]
  var savedProxies: [String: ProxySettings]
  var checks: [String: CheckConfig]?
  var vpnBindings: [String: String]?
  var vpnActionsByName: [String: String]?
  var companyHost: String?
  var companyRoute: Bool?
  var companyExtraHosts: [String]?
  var dedicatedExtraHosts: [String]?
  var protectDNS: Bool?
}

struct Probe: Decodable, Identifiable {
  var name: String
  var url: String
  var reachable: Bool
  var interface: String
  var gateway: String
  var detail: String
  var status: String?
  var skipped: Bool?
  var reason: String?
  var id: String { name }
}

struct Response: Decodable {
  var ok: Bool
  var error: String?
  var errorCode: String?
  var message: String?
  var changed: Bool?
  var notice: String?
  var profiles: [Profile]?
  var profile: Profile?
  var state: NetworkState?
  var changes: [String]?
  var needsAdmin: Bool?
  var planToken: String?
  var recovery: Recovery?
  var probes: [Probe]?
  var observedVPNs: [VPNService]?
  var observedExternalTunnels: [VPNService]?
  var clientSettings: ClientSettings?
  var recoveryPending: Bool?
  var recoveryError: String?
  var profilesMissing: Bool?
  var profilesRevision: String?
  var clientSettingsError: String?
}

struct ClientSettings: Codable {
  var provider = "flclash"
  var host = "127.0.0.1"
  var httpPort = 7890
  var socksPort = 7890
  var controller = "http://127.0.0.1:9090"
  var secret = ""
  var configPath = ""
}

struct Recovery: Decodable {
  var status: String
  var scene: String
}

enum ToolError: LocalizedError {
  case message(String)
  case busy(String)
  var errorDescription: String? {
    switch self {
    case .message(let message), .busy(let message): return message
    }
  }
}

final class Model: ObservableObject {
  @Published var profiles: [Profile] = []
  private var profilesRevision: String?
  @Published var savedProfiles: [Profile] = []
  @Published var selectedID: String? {
    didSet {
      if oldValue != selectedID { probes = []; section = .overview }
    }
  }
  @Published var section: SceneSection = .overview
  @Published var updatedAt: Date?
  @Published var restoringLast = false
  @Published var loadingProfiles = false
  @Published var routingBusy = false
  @Published var plan: [String] = []
  @Published var planNotice: String?
  @Published var needsAdmin = false
  @Published var showingNetworkApproval = false
  @Published var changingApproval = false
  @Published var reuseAuthorization = false
  @Published var approvalState: NetworkApprovalState = .unavailable
  @Published var approvalIssue: String?
  var approvalControls = NetworkApprovalControls.system
  @Published var firstRun = false
  private var planToken: String?
  var dirty: Bool { profiles != savedProfiles }
  var editingBlocked: Bool { busy || terminating || loadingProfiles || changingApproval }
  var canPreview: Bool {
    networkReady && !editingBlocked && !routingBusy && !showingPlan && !showingClientSettings && !showingNetworkApproval && !restoringLast
  }
  @Published var state: NetworkState?
  @Published var busy = false
  @Published var status = L("正在读取网络状态…")
  @Published var error: String?
  @Published var routingError: String?
  @Published var showingPlan = false
  @Published var recovery: Recovery?
  @Published var lastApplied: String?
  @Published var probes: [Probe] = []
  @Published var clientSettings = ClientSettings()
  @Published var showingClientSettings = false
  @Published var sessionRegistered = false
  @Published var recoveryPending = false
  @Published var recoveryPaused = false
  @Published var refreshing = false
  @Published var refreshTasks = 0
  @Published var networkAvailable = false
  @Published var configurationLoaded = false
  @Published var configurationNotice: String?
  private var refreshAfterOperation = false
  @Published var sleeping = false
  private var refreshGeneration = 0
  var networkReady: Bool { sessionRegistered && networkAvailable && !recoveryPending && !refreshing && !sleeping && !recoveryPaused }

  @Published var terminating = false
  private(set) var plannedProfile: Profile?
  var canRestoreLast: Bool {
    guard let state = recovery?.status else { return false }
    return ["applied", "pending", "failed"].contains(state)
  }
  var onChange: (() -> Void)?
  var onShowAppRouting: (() -> Void)?
  var onOpenRecovery: ((String) -> Void)?

  var dataDirectory: String {
    if let index = CommandLine.arguments.firstIndex(of: "--data-dir"),
      CommandLine.arguments.indices.contains(index + 1)
    {
      return CommandLine.arguments[index + 1]
    }
    return NSHomeDirectory() + "/Library/Application Support/NetworkScenes"
  }

  func invoke(_ command: String, payload: [String: Any] = [:]) throws -> Response {
    guard let resource = Bundle.main.resourceURL else {
      throw ToolError.message(L("应用资源缺失，请重新解压安装包。"))
    }
    var script = resource.appendingPathComponent("network_scenes.py")
    if !FileManager.default.fileExists(atPath: script.path) {
      let directory = URL(fileURLWithPath: dataDirectory)
      if let data = try? Data(contentsOf: directory.appendingPathComponent("session.json")),
        let session = (try? JSONSerialization.jsonObject(with: data)) as? [String: Any]
      {
        if ["session-cleanup", "session-restore"].contains(command), let status = session["status"] as? String,
          ["ready", "restored"].contains(status)
        {
          let result: [String: Any] = ["ok": true, "message": L("接管前网络已恢复。")]
          return try JSONDecoder().decode(Response.self, from: JSONSerialization.data(withJSONObject: result))
        }
        if let id = session["id"] as? String, UUID(uuidString: id) != nil {
          script = directory.appendingPathComponent("recovery/\(id)/网络场景恢复.app/Contents/Resources/network_scenes.py")
        }
      }
    }
    var request = payload
    request["managerPID"] = ProcessInfo.processInfo.processIdentifier
    let data = try EngineRunner.execute(script: script, command: command, directory: dataDirectory, request: request)
    guard let result = try? JSONDecoder().decode(Response.self, from: data) else {
      throw ToolError.message(L("无法读取网络引擎的返回值。请检查本地配置格式或重新解压安装包。"))
    }
    if !result.ok, result.errorCode == "busy" { throw ToolError.busy(result.error ?? L("正在处理…")) }
    if !result.ok { throw ToolError.message(result.error ?? L("操作失败。")) }
    return result
  }

  func dictionary<T: Encodable>(_ value: T) throws -> [String: Any] {
    let data = try JSONEncoder().encode(value)
    guard let dictionary = try JSONSerialization.jsonObject(with: data) as? [String: Any] else {
      throw ToolError.message(L("场景数据编码失败。"))
    }
    return dictionary
  }

  func perform(
    _ message: String, work: @escaping () throws -> Response,
    completed: @escaping (Bool) -> Void = { _ in }, finished: @escaping (Response) -> Void
  ) {
    guard !busy else { return }
    busy = true
    status = message
    error = nil
    onChange?()
    DispatchQueue.global(qos: .userInitiated).async {
      let result = Result { try work() }
      DispatchQueue.main.async {
        self.busy = false
        switch result {
        case .success(let response):
          if let state = response.state {
            self.state = state
            self.updatedAt = Date()
            NotificationCenter.default.post(name: Notification.Name("NetworkScenesRoutingStateChanged"), object: nil)
          }
          if let probes = response.probes { self.probes = probes }
          if let settings = response.clientSettings { self.clientSettings = settings }
          self.status = response.message ?? L("已读取当前状态")
          finished(response)
          completed(true)
        case .failure(let error):
          self.status = L("操作未完成")
          self.error = error.localizedDescription
          completed(false)
        }
        self.onChange?()
        if self.refreshAfterOperation && !self.sleeping && !self.terminating {
          self.refreshAfterOperation = false
          self.refresh()
        }
      }
    }
  }

  private var starterNames: [String: String] = [:]

  // Only auto-generated unsaved names follow a language change. Never infer
  // that a saved scene is a template from its name.
  func languageChanged() {
    for (id, key) in starterNames {
      guard let old = savedProfiles.firstIndex(where: { $0.id == id }),
            let index = profiles.firstIndex(where: { $0.id == id }) else { continue }
      let wasUnedited = profiles[index].name == savedProfiles[old].name
      savedProfiles[old].name = L(key)
      if wasUnedited { profiles[index].name = L(key) }
    }
    probes = []
    if !busy && !refreshing { status = L("已更新界面语言") }
    onChange?()
  }

  func initialize() {
    guard !loadingProfiles, !configurationLoaded, !busy, !terminating else { return }
    loadingProfiles = true
    // Configuration is independent of the network and remains available if recovery fails.
    DispatchQueue.global(qos: .userInitiated).async {
      let result = Result { try self.invoke("profiles") }
      DispatchQueue.main.async {
        self.loadingProfiles = false
        guard !self.terminating else { return }
        switch result {
        case .success(let response):
          self.configurationLoaded = true
          self.configurationNotice = response.notice ?? response.clientSettingsError
          self.profilesRevision = response.profilesRevision
          self.firstRun = response.profilesMissing == true
          self.profiles = response.profiles ?? []
          if self.firstRun {
            self.starterNames = Dictionary(uniqueKeysWithValues: self.profiles.map { ($0.id, $0.name) })
            for index in self.profiles.indices { self.profiles[index].name = L(self.profiles[index].name) }
          }
          self.savedProfiles = self.profiles
          if !self.profiles.contains(where: { $0.id == self.selectedID }) {
            self.selectedID = self.profiles.first?.id
          }
          if let settings = response.clientSettings { self.clientSettings = settings }
          self.recovery = response.recovery
        case .failure(let error):
          self.configurationNotice = L("读取本地配置失败：") + error.localizedDescription
        }
        self.onChange?()
        self.refresh()
      }
    }
  }

  func invalidateRefreshForRecovery() {
    refreshGeneration += 1
    refreshing = false
  }

  func willSleep() {
    sleeping = true
    refreshGeneration += 1
    refreshing = false
    networkAvailable = false
    status = L("电脑休眠，唤醒后将重新检查网络。")
    onChange?()
  }

  func didWake() {
    sleeping = false
    status = L("已唤醒，正在重新检查恢复会话…")
    if busy { refreshAfterOperation = true } else { refresh() }
  }

  func refresh(preservingError: Bool = false) {
    guard !sleeping, !refreshing, !busy, !terminating, !recoveryPaused else { return }
    refreshGeneration += 1
    let generation = refreshGeneration
    refreshing = true
    refreshTasks += 1
    networkAvailable = false
    probes = []
    status = L("正在检查恢复会话和网络状态…")
    if !preservingError { error = nil }
    onChange?()
    DispatchQueue.global(qos: .userInitiated).async {
      let registration = Result { try self.invoke("session-register", payload: [
        "appBundle": Bundle.main.bundlePath,
      ]) }
      let inspection: Result<Response, Error>?
      if case .success(let response) = registration, response.recoveryPending != true {
        inspection = Result { try self.invoke("inspect") }
      } else {
        inspection = nil
      }
      DispatchQueue.main.async {
        self.refreshTasks -= 1
        guard generation == self.refreshGeneration, !self.sleeping else {
          // A stale registration may still have acquired ownership before quit.
          if self.terminating, case .success(let response) = registration {
            self.sessionRegistered = true
            self.recoveryPending = response.recoveryPending == true
          }
          self.onChange?()
          return
        }
        self.refreshing = false
        switch registration {
        case .failure(let error):
          self.status = L("恢复会话不可用，可重试；本地场景仍可编辑。")
          self.error = error.localizedDescription
        case .success(let response):
          self.sessionRegistered = true
          self.recoveryPending = response.recoveryPending == true
          if self.recoveryPending {
            self.status = response.message ?? L("存在待恢复的网络设置，请手动恢复。")
            self.error = response.recoveryError
          } else if let inspection = inspection {
            switch inspection {
            case .success(let state):
              self.networkAvailable = true
              self.updatedAt = Date()
              self.state = state.state
              self.recovery = state.recovery
              if let settings = state.clientSettings { self.clientSettings = settings }
              self.status = state.message ?? L("已读取当前状态")
              NotificationCenter.default.post(name: Notification.Name("NetworkScenesRoutingStateChanged"), object: nil)
            case .failure(let error):
              self.status = L("网络状态读取失败，可重试；本地场景仍可编辑。")
              self.error = error.localizedDescription
              self.networkAvailable = false
            }
          }
        }
        self.onChange?()
      }
    }
  }

  func resumeRecovery() {
    guard recoveryPaused else { return }
    perform(L("正在重新接管网络管理…"), work: { try self.invoke("recovery-resume") }) { _ in
      self.recoveryPaused = false
      self.refresh()
    }
  }

  func cleanupKeepingVPN(completed: @escaping (Bool) -> Void = { _ in }) {
    guard sessionRegistered, !busy, !refreshing, !recoveryPaused else { completed(false); return }
    perform(L("正在清理网络设置，保持 VPN 现状…"), work: { try self.invoke("session-cleanup") },
            completed: completed) { _ in
      self.lastApplied = nil
      self.routingError = nil
      self.probes = []
      self.recoveryPending = false
      if !self.terminating { self.refresh() }
    }
  }

  func restoreOriginal(completed: @escaping (Bool) -> Void = { _ in }) {
    guard sessionRegistered, !refreshing, !sleeping else { completed(false); return }
    perform(L("正在恢复本次接管前的网络设置…"), work: { try self.invoke("session-restore") },
            completed: completed) { _ in
      self.lastApplied = nil
      self.routingError = nil
      self.probes = []
      self.recoveryPending = false
      self.refresh()
    }
  }

  func save() {
    guard configurationLoaded else { status = L("本地场景尚未读取，无法保存。"); return }
    for profile in profiles {
      if let issue = profile.issue {
        selectedID = profile.id
        section = issue.section
        error = L("请检查“{0}”：", profile.name) + issue.message
        return
      }
    }
    let profiles = self.profiles
    guard let revision = profilesRevision else { error = L("场景版本未读取，请重新打开应用。"); return }
    perform(
      L("正在保存场景…"),
      work: {
        try self.invoke("save", payload: ["profiles": profiles.map { try self.dictionary($0) }, "profilesRevision": revision])
      }
    ) { response in
      self.profilesRevision = response.profilesRevision
      self.starterNames = [:]
      self.savedProfiles = profiles
      self.firstRun = false
      self.status = L("已保存全部场景，当前网络未改变")
    }
  }

  func saveClientSettings(_ settings: ClientSettings) {
    perform(
      L("正在保存代理客户端设置…"),
      work: {
        try self.invoke("client-save", payload: ["clientSettings": self.dictionary(settings)])
      }
    ) { _ in
      self.showingClientSettings = false
      self.configurationNotice = nil
      self.refresh()
    }
  }

  func capture() {
    guard networkReady else { status = L("请先刷新恢复会话。"); return }
    perform(L("正在记录当前稳定的网络设置…"), work: { try self.invoke("capture") }) { response in
      guard var profile = response.profile else { return }
      profile.name = self.uniqueName(L("当前网络"))
      self.profiles.append(profile)
      self.selectedID = profile.id
      self.status = L("已记录当前设置，请命名后保存")
    }
  }

  func preview(_ profile: Profile) {
    guard canPreview else { return }
    if let issue = profile.issue { error = issue.message; section = issue.section; return }
    perform(L("正在核对网络与切换计划…"), work: {
      try self.invoke("plan", payload: ["profile": self.dictionary(profile)])
    }) { response in
      self.presentPlan(response, for: profile)
    }
  }

  func presentPlan(_ response: Response, for profile: Profile) {
    guard networkReady, !terminating else { return }
    plannedProfile = profile
    plan = response.changes ?? []
    planNotice = response.notice
    needsAdmin = response.needsAdmin == true
    planToken = response.planToken
    status = plan.isEmpty ? L("当前设置已符合场景") : L("请确认本次变更")
    showingPlan = true
  }

  func applyPlanned() {
    guard showingPlan, let profile = plannedProfile, let token = planToken,
          networkReady, !editingBlocked, !routingBusy, !plan.isEmpty,
          profiles.first(where: { $0.id == selectedID }) == profile else {
      showingPlan = false
      error = L("场景或运行状态已更新，请重新预览。")
      return
    }
    showingPlan = false
    planToken = nil
    probes = []
    perform(L("正在切换到“{0}”…如需认证，请在 VPN 客户端登录。", profile.name), work: {
      try self.invoke("apply", payload: ["profile": self.dictionary(profile), "planToken": token])
    }, completed: { ok in
      if !ok { self.refresh(preservingError: true) }
    }) { response in
      if response.changed == true {
        self.lastApplied = profile.name
        self.recovery = Recovery(status: "applied", scene: profile.name)
      }
    }
  }

  func restore() {
    guard networkReady else { status = L("请先刷新恢复会话。"); return }
    probes = []
    perform(L("正在恢复上次切换前的网络设置…"), work: { try self.invoke("restore") },
      completed: { ok in if !ok { self.refresh(preservingError: true) } }) { _ in
      self.lastApplied = nil
      self.recovery = nil
    }
  }

  func restoreDefault() {
    guard networkReady else { status = L("请先刷新恢复会话。"); return }
    probes = []
    perform(L("正在恢复默认网络，断开 VPN 并关闭代理…"), work: { try self.invoke("default") }) { _ in
      self.lastApplied = L("默认网络")
      self.recovery = Recovery(status: "applied", scene: L("默认网络"))
    }
  }

  func probe(_ profile: Profile) {
    guard configurationLoaded, !busy, !sleeping, !refreshing else { return }
    perform(
      L("正在检测 HTTP/TLS/SSH 响应…"),
      work: {
        try self.invoke("probe", payload: ["profile": self.dictionary(profile)])
      }
    ) { response in
      if let vpns = response.observedVPNs { self.state?.vpns = vpns }
      if let tunnels = response.observedExternalTunnels { self.state?.externalTunnels = tunnels }
    }
  }

  func uniqueName(_ base: String) -> String {
    let names = Set(profiles.map { $0.name })
    if !names.contains(base) { return base }
    var suffix = 2
    while names.contains("\(base) \(suffix)") { suffix += 1 }
    return "\(base) \(suffix)"
  }

  func create(copy: Profile? = nil) {
    guard configurationLoaded, !editingBlocked else { return }
    var draft = copy ?? Profile(id: "", name: "", host: "", gateway: "", dedicated: false,
      wifiFirst: false, proxy: "keep", tun: "keep", clashMode: "keep", vpns: [:], vpnNames: [:],
      savedProxies: [:], checks: [:], companyRoute: false, protectDNS: false)
    draft.id = UUID().uuidString
    draft.name = uniqueName(copy.map { $0.name + L(" 副本") } ?? L("新场景"))
    profiles.append(draft)
    selectedID = draft.id
    status = L("可编辑名称与规则，保存后会在下次启动时保留")
    onChange?()
  }

  func remove(_ id: String) {
    guard configurationLoaded, !editingBlocked else { return }
    profiles.removeAll { $0.id == id }
    selectedID = profiles.first?.id
    status = L("已从草稿移除，保存后生效")
    onChange?()
  }

  func revert() {
    guard !editingBlocked else { return }
    profiles = savedProfiles
    if !profiles.contains(where: { $0.id == selectedID }) { selectedID = profiles.first?.id }
    probes = []
    status = L("已撤销场景编辑，当前网络未改变")
    onChange?()
  }
}

// An address on a tunnel can identify a connection for verification. It must
// never become a service UUID for an automatic start or stop action.
enum VPNRole: String, CaseIterable {
  case primary = "company_vpn", secondary = "anheng_vpn"
  var label: String { self == .primary ? L("主 VPN") : L("副 VPN") }
  var automaticName: String { self == .primary ? "VPN" : "SecGateAccess" }
}

extension Profile {
  mutating func bindVPN(_ id: String, to role: VPNRole) {
    var bindings = vpnBindings ?? [:]
    if id.isEmpty { bindings.removeValue(forKey: role.rawValue) }
    else { bindings[role.rawValue] = id }
    vpnBindings = bindings.isEmpty ? nil : bindings
  }

  var externalPrimary: Bool { vpnBindings?[VPNRole.primary.rawValue]?.hasPrefix("external:") == true }
  var hasExternalBinding: Bool { vpnBindings?.values.contains(where: { $0.hasPrefix("external:") }) == true }
}

struct VPNInventory {
  let profile: Profile
  let state: NetworkState?

  var system: [VPNService] {
    (state?.vpns ?? []).filter { !$0.id.hasPrefix("external:") }
  }

  var tunnels: [VPNService] {
    let candidates = state?.externalTunnels ?? []
    let counts = Dictionary(grouping: candidates, by: \.id)
    return candidates.filter {
      $0.status == "Connected" && $0.id.hasPrefix("external:") && counts[$0.id]?.count == 1 &&
        IPv4Address(String($0.id.dropFirst("external:".count))) != nil
    }
  }

  var actionIDs: [String] {
    let ids = Set(profile.vpns.keys).union(profile.vpnNames.keys)
      .union(profile.vpnBindings?.values.map { $0 } ?? []).union(system.map(\.id))
    return ids.filter { !$0.hasPrefix("external:") }.sorted { lhs, rhs in
      let a = name(lhs), b = name(rhs)
      return a == b ? lhs < rhs : a.localizedStandardCompare(b) == .orderedAscending
    }
  }

  func name(_ id: String) -> String {
    if id.hasPrefix("external:") {
      return tunnels.first { $0.id == id }?.name ?? String(id.dropFirst("external:".count))
    }
    let title = system.first { $0.id == id }?.name ?? profile.vpnNames[id] ?? id
    if system.contains(where: { $0.id != id && $0.name == title }) {
      return title + " · " + id.suffix(6)
    }
    return title
  }

  func isMissing(_ id: String) -> Bool {
    state != nil && !system.contains { $0.id == id } && !tunnels.contains { $0.id == id }
  }

  var staleTunnel: Bool {
    profile.vpnBindings?.values.contains { $0.hasPrefix("external:") && isMissing($0) } == true
  }

  // Match the engine's exact precedence. A saved service ID survives a rename.
  // Do not quietly switch to another service with the same name.
  func automaticID(_ role: VPNRole) -> String? {
    let saved = profile.vpnNames.filter { $0.value == role.automaticName && !$0.key.hasPrefix("external:") }
    if saved.count == 1 { return saved.keys.first }
    let matches = system.filter { $0.name == role.automaticName }
    return matches.count == 1 ? matches.first?.id : nil
  }

  func automaticTitle(_ role: VPNRole) -> String {
    guard state != nil else { return L("自动识别") }
    guard let id = automaticID(role), !isMissing(id) else { return L("自动 · 未匹配") }
    return L("自动 · {0}", name(id))
  }

  var hasUnstableService: Bool {
    system.contains { !["Connected", "Disconnected"].contains($0.status) }
  }

  func status(_ id: String) -> String {
    guard let status = system.first(where: { $0.id == id })?.status else {
      return state == nil ? L("等待检查") : L("当前未发现此服务")
    }
    switch status {
    case "Connected": return L("已连接")
    case "Disconnected": return L("已断开")
    case "Connecting": return L("正在连接")
    case "Disconnecting": return L("正在断开")
    default: return L("状态未确定（{0}）", status)
    }
  }
}

struct ProfileEditor: View {
  @Binding var profile: Profile
  @ObservedObject var model: Model
  @State private var editingCheck: String?
  @State private var checkName = ""

  var body: some View {
    ScrollView {
      VStack(alignment: .leading, spacing: 20) {
        if let issue = profile.issue {
          HStack {
            Label(issue.message, systemImage: "exclamationmark.circle").foregroundStyle(.orange)
            Spacer()
            if model.section != issue.section {
              Button(L("前往修改")) { model.section = issue.section }.buttonStyle(.link)
            }
          }
        }
        switch model.section {
        case .overview: Overview(scene: profile, model: model)
        case .vpn: vpnSection
        case .wired:
          wiredSection
          interfaceSection
        case .proxy: clashSection
        case .checks: checkSection
        }
      }.padding(.horizontal, 24).padding(.top, 6).padding(.bottom, 20)
    }.id(model.section)
      .alert(L("修改检测名称"), isPresented: Binding(get: { editingCheck != nil }, set: { if !$0 { editingCheck = nil } })) {
        TextField(L("检测名称"), text: $checkName)
        Button(L("取消"), role: .cancel) {}
        Button(L("确定")) {
          var checks = profile.checks ?? [:]
          if let old = editingCheck, let item = checks.removeValue(forKey: old) {
            checks[checkName.trimmingCharacters(in: .whitespacesAndNewlines)] = item
            profile.checks = checks
          }
        }.disabled(checkName.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty ||
          profile.checks?[checkName.trimmingCharacters(in: .whitespacesAndNewlines)] != nil)
      }
  }

  private var wiredSection: some View {
    Panel(title: L("网络线路"), icon: "network") {
      Toggle(L("优先使用 Wi-Fi"), isOn: $profile.wifiFirst)
      Divider()
      Toggle(L("指定主机通过有线网关访问"), isOn: $profile.dedicated)
      if profile.dedicated || !profile.host.isEmpty || !profile.gateway.isEmpty {
        HStack {
          Text(L("目标 IPv4"))
          TextField(L("例如 192.0.2.10"), text: $profile.host)
          Text(L("网关"))
          TextField(L("例如 192.0.2.1"), text: $profile.gateway)
        }.textFieldStyle(.roundedBorder)
        HostListEditor(title: L("其他目标"), targets: Binding(
          get: { profile.dedicatedExtraHosts ?? [] }, set: { profile.dedicatedExtraHosts = $0 }))
      }
      Text(L("规则作用于目标的全部端口。关闭后保留现有主机路由，如需撤销已应用的设置，请使用网络恢复。"))
        .font(.callout).foregroundStyle(.secondary).fixedSize(horizontal: false, vertical: true)
    }.toggleStyle(.switch)
  }

  private var inventory: VPNInventory { VPNInventory(profile: profile, state: model.networkReady ? model.state : nil) }

  @ViewBuilder private var vpnSection: some View {
    let vpn = inventory
    Panel(title: L("VPN 连接"), icon: "lock.shield") {
      if vpn.state == nil {
        Label(L("尚未读取最新 VPN 状态，请刷新后再核对。"), systemImage: "clock")
          .foregroundStyle(.secondary)
      } else if vpn.system.isEmpty {
        Label(L("macOS 未列出可自动控制的 VPN 服务"), systemImage: "info.circle")
          .font(.callout.weight(.medium))
      }
      ForEach(vpn.actionIDs, id: \.self) { id in
        vpnServiceRow(id, inventory: vpn)
      }
      if vpn.hasUnstableService {
        Label(L("有服务状态尚未稳定。请在客户端确认连接状态，刷新后再切换。"),
              systemImage: "exclamationmark.triangle").font(.callout).foregroundStyle(.orange)
      }
      VStack(alignment: .leading, spacing: 8) {
        Text(vpn.system.isEmpty
             ? L("在客户端中连接并完成验证，再刷新状态。仅在客户端中可见的 VPN 需手动连接或断开。")
             : L("络枢可请求 macOS 连接或断开所列服务。登录和验证码请在客户端完成。未列出的 VPN 请手动连接后刷新。"))
          .font(.callout).foregroundStyle(.secondary).fixedSize(horizontal: false, vertical: true)
        HStack {
          Button(L("系统 VPN 设置…")) { openVPNSettings() }
          Button(L("打开 VPN 客户端…"), action: openVPNClient)
          Spacer(minLength: 2)
          Button(L("前往连通性")) { model.section = .checks }.buttonStyle(.link)
        }
        DisclosureGroup(L("为什么没有识别我的 VPN？")) {
          VStack(alignment: .leading, spacing: 8) {
            Text(L("IKEv2、OpenVPN、WireGuard 等能否自动切换，取决于客户端是否提供 macOS 可控制的服务。请先在系统设置中检查配置。"))
            Text(L("自动匹配仅查找名称为 VPN 和 SecGateAccess 的服务。名称不同或重复时，请手动指定主、副 VPN。"))
            if let app = NSWorkspace.shared.urlForApplication(withBundleIdentifier: "com.qianxin.SecAccessMacOS") {
              Button(L("打开 SecGate Access")) { NSWorkspace.shared.open(app) }
            }
          }.font(.callout).foregroundStyle(.secondary).padding(.top, 6).frame(maxWidth: .infinity, alignment: .leading)
        }.font(.callout)
      }
    }
    Panel(title: L("为路由和连通性检测指定服务"), icon: "point.3.connected.trianglepath.dotted") {
      ForEach(VPNRole.allCases, id: \.rawValue) { role in
        vpnDependencyPicker(role, inventory: vpn)
      }
      if !vpn.tunnels.isEmpty || profile.hasExternalBinding {
        Label(L("外部隧道按本机 IPv4 识别，也可能是代理 TUN。请与客户端核对地址，地址变化后重新绑定。连接和断开由客户端负责。"),
              systemImage: "info.circle").font(.callout).foregroundStyle(.secondary)
          .fixedSize(horizontal: false, vertical: true)
        if vpn.staleTunnel {
          Label(L("绑定的地址已离线或重复。请连接客户端并刷新，必要时重新选择隧道。"),
                systemImage: "exclamationmark.triangle").font(.callout).foregroundStyle(.orange)
        }
        if profile.hasExternalBinding {
          if profile.vpns.values.contains(where: { $0 == "on" || $0 == "off" }) {
            Label(L("此场景还会操作系统 VPN。需要手动控制的服务，请在上方设为“保持”。"),
                  systemImage: "exclamationmark.triangle").font(.callout).foregroundStyle(.orange)
          }
          Text(L("依赖外部隧道的检测会先核对 IPv4 出口。不匹配时跳过检测。"))
            .font(.caption).foregroundStyle(.secondary)
        }
      } else if vpn.state != nil && vpn.system.isEmpty {
        Text(L("未发现可绑定的外部隧道。请检查客户端是否提供唯一的本机隧道 IPv4 地址。"))
          .font(.callout).foregroundStyle(.secondary)
      }
      Divider()
      Toggle(
        profile.externalPrimary ? L("核验目标是否已通过主 VPN 访问") : L("指定主机通过主 VPN 访问（所有端口）"),
        isOn: Binding(get: { profile.usesVPNRoute }, set: { profile.companyRoute = $0 }))
        .toggleStyle(.switch)
      if profile.externalPrimary {
        Text(L("外部 VPN 只核验已有路由。启用后，目标出口与绑定的隧道不符会阻止切换，请先在客户端配置分流。"))
          .font(.callout).foregroundStyle(.secondary).fixedSize(horizontal: false, vertical: true)
      } else if profile.usesVPNRoute, vpn.state != nil {
        let primary = profile.vpnBindings?[VPNRole.primary.rawValue] ?? vpn.automaticID(.primary)
        if primary.map(vpn.isMissing) ?? true {
          Label(L("主 VPN 路由需要可用的主 VPN。请选择服务或关闭此项。"),
                systemImage: "exclamationmark.triangle").font(.callout).foregroundStyle(.orange)
        }
      }
      if profile.usesVPNRoute || !(profile.companyHost ?? "").isEmpty {
        HStack {
          Text(L("目标 IPv4"))
          TextField(L("例如 198.51.100.10"), text: Binding(
            get: { profile.companyHost ?? "" }, set: { profile.companyHost = $0 }))
            .textFieldStyle(.roundedBorder)
        }
        HostListEditor(title: L("其他目标"), targets: Binding(
          get: { profile.companyExtraHosts ?? [] }, set: { profile.companyExtraHosts = $0 }))
      }
    }
  }

  private func openVPNClient() {
    let panel = NSOpenPanel()
    panel.title = L("打开 VPN 客户端…")
    panel.allowedContentTypes = [.applicationBundle]
    panel.canChooseDirectories = false
    panel.canChooseFiles = true
    panel.allowsMultipleSelection = false
    panel.directoryURL = URL(fileURLWithPath: "/Applications")
    panel.begin { response in
      guard response == .OK, let url = panel.url else { return }
      if !NSWorkspace.shared.open(url) { model.error = L("无法打开所选客户端，请在“应用程序”中检查。") }
    }
  }

  private func vpnServiceRow(_ id: String, inventory vpn: VPNInventory) -> some View {
    let missing = vpn.isMissing(id)
    let candidates = vpn.system.filter { profile.vpns[$0.id] == nil && profile.vpnNames[$0.id] == nil }
    return VStack(alignment: .leading, spacing: 6) {
      HStack {
        VStack(alignment: .leading, spacing: 4) {
          Text(vpn.name(id)).lineLimit(1).help(vpn.name(id) + " · " + id)
          Text(vpn.status(id)).font(.caption).foregroundColor(missing ? .orange : .secondary)
        }
        Spacer()
        Picker(L("动作"), selection: Binding(
          get: { profile.vpns[id] ?? "keep" },
          set: { value in
            profile.vpns[id] = value
            if profile.vpnNames[id] == nil {
              profile.vpnNames[id] = vpn.system.first(where: { $0.id == id })?.name ?? id
            }
          })) {
            Text(L("保持")).tag("keep")
            Text(L("连接")).tag("on")
            Text(L("断开")).tag("off")
          }.labelsHidden().frame(width: 123).disabled(missing)
        if profile.vpns[id] != nil || profile.vpnNames[id] != nil || profile.vpnBindings?.values.contains(id) == true {
          Button(L("移除")) { removeVPN(id) }.buttonStyle(.borderless)
        }
      }
      if missing {
        Text(L("重新安装或更改配置后，服务标识可能已失效。请重新绑定或移除场景中的旧项。"))
          .font(.caption).foregroundStyle(.secondary).fixedSize(horizontal: false, vertical: true)
        if !candidates.isEmpty {
          Picker(L("重新绑定"), selection: Binding(get: { "" }, set: { newID in
            if !newID.isEmpty { rebindVPN(id, to: newID) }
          })) {
            Text(L("重新绑定到…")).tag("")
            ForEach(candidates) { target in Text(vpn.name(target.id)).tag(target.id) }
          }.frame(maxWidth: 400)
        }
      }
    }
  }

  private func vpnDependencyPicker(_ role: VPNRole, inventory vpn: VPNInventory) -> some View {
    let selection = profile.vpnBindings?[role.rawValue] ?? ""
    return HStack {
      Text(role.label).frame(width: 112, alignment: .leading)
      Picker(role.label, selection: Binding(
        get: { profile.vpnBindings?[role.rawValue] ?? "" },
        set: { profile.bindVPN($0, to: role) })) {
          Text(vpn.automaticTitle(role)).tag("")
          if !selection.isEmpty && (vpn.state == nil || vpn.isMissing(selection)) {
            Text(vpn.state == nil ? vpn.name(selection) : L("不可用 · {0}", vpn.name(selection))).tag(selection).disabled(true)
          }
          ForEach(vpn.system) { service in
            Text(vpn.name(service.id)).tag(service.id)
          }
          if !vpn.tunnels.isEmpty {
            Divider()
            ForEach(vpn.tunnels) { tunnel in
              Text(L("外部隧道 · {0}", tunnel.name)).tag(tunnel.id)
            }
          }
        }.labelsHidden().frame(maxWidth: .infinity, alignment: .leading)
    }
  }

  private func removeVPN(_ id: String) {
    if let name = profile.vpnNames[id] { profile.vpnActionsByName?.removeValue(forKey: name) }
    profile.vpns.removeValue(forKey: id)
    profile.vpnNames.removeValue(forKey: id)
    if var bindings = profile.vpnBindings {
      bindings = bindings.filter { $0.value != id }
      profile.vpnBindings = bindings
    }
  }

  private func rebindVPN(_ oldID: String, to newID: String) {
    guard let vpn = model.state?.vpns.first(where: { $0.id == newID }),
      profile.vpns[newID] == nil, profile.vpnNames[newID] == nil else { return }
    let action = profile.vpns[oldID] ?? "keep"
    if let name = profile.vpnNames[oldID] { profile.vpnActionsByName?.removeValue(forKey: name) }
    profile.vpns.removeValue(forKey: oldID)
    profile.vpnNames.removeValue(forKey: oldID)
    profile.vpns[newID] = action
    profile.vpnNames[newID] = vpn.name
    if var bindings = profile.vpnBindings {
      for key in Array(bindings.keys) where bindings[key] == oldID { bindings[key] = newID }
      profile.vpnBindings = bindings
    }
  }

  private var clashSection: some View {
    Panel(title: L("代理策略"), icon: "arrow.triangle.branch") {
      VStack(alignment: .leading, spacing: 12) {
        Picker(L("系统代理"), selection: $profile.proxy) {
          Text(L("保持当前设置")).tag("keep")
          Text(L("关闭代理")).tag("off")
          Text(L("使用配置的代理客户端")).tag("flclash")
          if !profile.savedProxies.isEmpty { Text(L("恢复记录时的代理")).tag("saved") }
        }
        if model.clientSettings.provider != "manual" {
          Picker("TUN", selection: $profile.tun) {
            Text(L("保持")).tag("keep")
            Text(L("关闭")).tag("off")
            Text(L("开启")).tag("on")
          }
          Picker(L("规则模式"), selection: $profile.clashMode) {
            Text(L("保持")).tag("keep")
            Text(L("规则")).tag("rule")
            Text(L("全局")).tag("global")
            Text(L("直连")).tag("direct")
          }
          Divider()
          Toggle(L("临时接管 ChatGPT / OpenAI 域名解析"), isOn: Binding(
            get: { profile.protectDNS ?? true }, set: { profile.protectDNS = $0 }))
          Text(L("仅在受管 TUN 与 VPN 同时启用时生效。会话结束后自动撤销。"))
            .font(.callout).foregroundStyle(.secondary)
        } else {
          Text(L("TUN 和规则模式在代理客户端中管理。恢复默认网络时，请在客户端关闭 TUN。"))
            .font(.caption).foregroundStyle(.secondary)
        }
        Divider()
        HStack {
          Text(clashStatus).font(.callout).foregroundStyle(.secondary)
          Spacer()
          Button(L("代理设置…")) { model.showingClientSettings = true }.disabled(model.refreshing || model.routingBusy)
        }
      }.padding(10)
    }
  }

  private var checkSection: some View {
    Panel(title: L("连通性检测"), icon: "stethoscope") {
      VStack(alignment: .leading, spacing: 12) {
        if profile.checks?.isEmpty != false {
          Text(L("还没有检测地址。添加自己的业务地址，切换后即可核对服务响应。"))
            .foregroundStyle(.secondary)
        }
        ForEach((profile.checks ?? [:]).keys.sorted(), id: \.self) { name in
          VStack(alignment: .leading, spacing: 4) {
            HStack {
              Toggle(name, isOn: Binding(
                get: { (profile.checks ?? [:])[name]?.enabled ?? true },
                set: { value in updateCheck(name) { $0.enabled = value } }))
                .frame(width: 112, alignment: .leading).lineLimit(1).help(name)
              Button {
                checkName = name
                editingCheck = name
              } label: { Image(systemName: "pencil") }
                .buttonStyle(.borderless).accessibilityLabel(L("修改检测名称")).help(L("修改检测名称"))
              TextField(L("业务地址"), text: Binding(
                get: { (profile.checks ?? [:])[name]?.url ?? "" },
                set: { value in updateCheck(name) { $0.url = value } }))
                .textFieldStyle(.roundedBorder)
              Picker(L("依赖"), selection: Binding(
                get: { (profile.checks ?? [:])[name]?.dependency ?? "auto" },
                set: { value in updateCheck(name) { $0.dependency = value } })) {
                  Text(L("自动判断")).tag("auto")
                  Text(L("始终检测")).tag("always")
                  Text(L("主 VPN")).tag("company_vpn")
                  Text(L("副 VPN")).tag("anheng_vpn")
                  Text(L("有线专网")).tag("wired")
                  Text(L("互联网")).tag("internet")
                }.labelsHidden().frame(width: 144)
              Button {
                var checks = profile.checks ?? [:]
                checks.removeValue(forKey: name)
                profile.checks = checks
              } label: { Image(systemName: "minus.circle") }
                .buttonStyle(.borderless).help(L("移除检测地址"))
            }
            if let result = model.probes.first(where: {
              $0.name == name && $0.url == (profile.checks ?? [:])[name]?.url
            }) {
              let skipped = result.skipped == true || result.status == "skipped"
              ProbeLabel(result: result, skipped: skipped)
            }
          }
        }
        HStack {
          Button(L("添加检测地址")) {
            var checks = profile.checks ?? [:]
            var index = checks.count + 1
            while checks[L("检测地址 {0}", index)] != nil { index += 1 }
            checks[L("检测地址 {0}", index)] = CheckConfig(url: "https://")
            profile.checks = checks
          }.disabled((profile.checks?.count ?? 0) >= 12)
          Text("\(profile.checks?.count ?? 0) / 12").font(.caption).foregroundStyle(.secondary)
          Spacer()
          Button(L("检测连通性")) { model.probe(profile) }
            .disabled(!model.configurationLoaded || model.busy || model.sleeping || model.refreshing || model.recoveryPaused || model.recoveryPending || profile.checks?.values.contains(where: { $0.enabled }) != true)
        }
        Text(L("只检测已启用且依赖就绪的 HTTP、HTTPS 或 SSH 地址。收到响应不代表已登录或证书有效。"))
          .font(.caption).foregroundStyle(.secondary)
      }.padding(10)
    }
  }

  private func updateCheck(_ name: String, _ update: (inout CheckConfig) -> Void) {
    var checks = profile.checks ?? [:]
    if var check = checks[name] {
      update(&check)
      checks[name] = check
      profile.checks = checks
    }
  }

  @ViewBuilder private var interfaceSection: some View {
    if let state = model.state, model.networkReady {
      DisclosureGroup(L("当前接口与路由")) {
        VStack(alignment: .leading, spacing: 12) {
          ForEach(state.services.filter { $0.active == true }, id: \.name) { service in
            Text("\(service.name) · \(service.device)\n\(service.info ?? "")")
              .font(.caption).textSelection(.enabled)
          }
          Text(state.routes).font(.system(size: 10, design: .monospaced))
            .textSelection(.enabled)
        }.frame(maxWidth: .infinity, alignment: .leading).padding(.top, 8)
      }.foregroundStyle(.secondary)
    }
  }

  var clashStatus: String {
    let settings = model.clientSettings
    if settings.provider == "manual" {
      return L("配置 · {0} · HTTP {1} · SOCKS {2}", settings.host, settings.httpPort, settings.socksPort)
    }
    guard let state = model.state?.clash else { return L("代理控制接口未连接，请启动客户端并核对代理设置。") }
    let name = settings.provider == "flclash" ? "FlClash" : L("Clash 兼容客户端")
    let tun = state.tun ? L("开启") : L("关闭")
    return L("当前 {0} · {1} · TUN {2}", name, state.mode, tun)
  }
}

struct HostListEditor: View {
  let title: String
  @Binding var targets: [String]
  @State private var pendingHost = ""
  @State private var editingHost: String?

  private var candidate: String {
    pendingHost.trimmingCharacters(in: .whitespacesAndNewlines)
  }

  private var duplicate: Bool {
    targets.contains { $0 != editingHost && $0.caseInsensitiveCompare(candidate) == .orderedSame }
  }

  var body: some View {
    VStack(alignment: .leading, spacing: 8) {
      Text(title).font(.callout.weight(.medium))
      ForEach(targets, id: \.self) { host in
        HStack {
          Text(host).textSelection(.enabled)
          Spacer()
          Button(L("编辑")) {
            pendingHost = host
            editingHost = host
          }.buttonStyle(.borderless)
          Button(L("移除")) {
            targets.removeAll { $0 == host }
            if editingHost == host { cancelEditing() }
          }.buttonStyle(.borderless)
        }
      }
      HStack {
        TextField(L("新增 IPv4 或域名"), text: $pendingHost)
          .textFieldStyle(.roundedBorder).onSubmit(commit)
        Button(editingHost == nil ? L("添加") : L("更新"), action: commit)
          .disabled(candidate.isEmpty || duplicate)
        if editingHost != nil { Button(L("取消编辑"), action: cancelEditing) }
      }
      if duplicate {
        Label(L("禁止重复目标"), systemImage: "exclamationmark.circle").font(.caption).foregroundStyle(.orange)
      }
    }
  }

  private func commit() {
    guard !candidate.isEmpty, !duplicate else { return }
    if let original = editingHost, let index = targets.firstIndex(of: original) {
      targets[index] = candidate
    } else {
      targets.append(candidate)
    }
    cancelEditing()
  }

  private func cancelEditing() {
    pendingHost = ""
    editingHost = nil
  }
}

struct ClientSettingsView: View {
  @ObservedObject var model: Model
  @State private var draft: ClientSettings
  @State private var http: String
  @State private var socks: String
  private var validPorts: Bool {
    guard let h = Int(http), let s = Int(socks), (0...65535).contains(h), (0...65535).contains(s) else { return false }
    return h + s > 0
  }

  init(model: Model, settings: ClientSettings) {
    self.model = model
    _draft = State(initialValue: settings)
    _http = State(initialValue: String(settings.httpPort))
    _socks = State(initialValue: String(settings.socksPort))
  }

  var body: some View {
    VStack(alignment: .leading, spacing: 12) {
      Label(L("代理客户端设置"), systemImage: "slider.horizontal.3").font(.title2.bold())
      Picker(L("连接方式"), selection: $draft.provider) {
        Text(L("FlClash 自动读取")).tag("flclash")
        Text(L("Clash 兼容控制接口")).tag("clash")
        Text(L("通用系统代理")).tag("manual")
      }
      if draft.provider == "flclash" {
        Text(L("自动读取本机 FlClash 的代理端口和控制接口。使用前请启动 FlClash。"))
          .foregroundStyle(.secondary)
      } else {
        portsSection
      }
      if draft.provider == "clash" { controllerSection }
      if draft.provider == "manual" {
        Text(L("系统代理模式共用这里的端口。TUN 在各自的代理客户端中开关，恢复默认网络时也需要关闭该客户端的 TUN。"))
          .font(.callout).foregroundStyle(.secondary)
      }
      Text(L("所有场景共用此设置，仅保存在当前 Mac。"))
        .font(.caption).foregroundStyle(.secondary)
      if let error = model.error { Text(error).font(.caption).foregroundStyle(.red).lineLimit(3).help(error) }
      HStack {
        Button(L("取消")) { model.showingClientSettings = false }.keyboardShortcut(.cancelAction)
        Spacer()
        if model.busy { ProgressView().controlSize(.small) }
        Button(L("保存")) {
          if draft.provider != "flclash", let h = Int(http), let s = Int(socks) {
            draft.httpPort = h
            draft.socksPort = s
          }
          model.saveClientSettings(draft)
        }.disabled(draft.provider != "flclash" && !validPorts)
          .buttonStyle(.borderedProminent).keyboardShortcut(.defaultAction)
      }
    }.padding(24).frame(width: 570).disabled(model.busy).background(Color(nsColor: .windowBackgroundColor))
  }

  private var portsSection: some View {
    GroupBox(L("本机代理端口")) {
      VStack(alignment: .leading, spacing: 8) {
        HStack {
          Text(L("地址")).frame(width: 120, alignment: .leading)
          TextField("127.0.0.1", text: $draft.host)
        }
        HStack {
          Text("HTTP / HTTPS").frame(width: 120, alignment: .leading)
          TextField("7890", text: $http)
        }
        HStack {
          Text("SOCKS").frame(width: 120, alignment: .leading)
          TextField("7890", text: $socks)
        }
        Text(L("端口为 0 至 65535，0 表示关闭。至少启用一个代理端口。"))
          .font(.caption).foregroundStyle(.secondary)
      }.textFieldStyle(.roundedBorder).padding(8)
    }
  }

  private var controllerSection: some View {
    GroupBox(L("Clash / Mihomo 兼容接口")) {
      VStack(alignment: .leading, spacing: 8) {
        TextField("http://127.0.0.1:9090", text: $draft.controller)
        SecureField(L("API 令牌（接口未设置令牌时留空）"), text: $draft.secret)
        HStack {
          TextField(L("完整运行配置 YAML 路径（按应用分流使用）"), text: $draft.configPath)
          Button(L("选择文件")) {
            let panel = NSOpenPanel()
            panel.canChooseDirectories = false
            panel.allowsMultipleSelection = false
            if panel.runModal() == .OK { draft.configPath = panel.url?.path ?? "" }
          }
        }
        Text(L("接口需提供 /configs 的读取与 PATCH 更新能力，用于切换 TUN 和规则模式。令牌保存在当前用户权限为 600 的本机配置文件中。"))
          .font(.caption).foregroundStyle(.secondary)
      }.textFieldStyle(.roundedBorder).padding(8)
    }
  }
}

func openVPNSettings() {
  if let url = URL(string: "x-apple.systempreferences:com.apple.NetworkExtensionSettings") {
    NSWorkspace.shared.open(url)
  }
}

final class AppDelegate: NSObject, NSApplicationDelegate, NSMenuDelegate {
  let model = Model()
  var window: NSWindow!
  var statusItem: NSStatusItem!
  var routingWindow: NSWindow?
  var routingTimer: Timer?
  var recoveryTimer: Timer?
  var routingMaintenanceRunning = false
  var routingOperationRunning = false
  var quitting = false

  static func menuBarIcon() -> NSImage? {
    let icon = Bundle.main.url(forResource: "MenuBar", withExtension: "svg")
      .flatMap { NSImage(contentsOf: $0) }
      ?? NSImage(systemSymbolName: "network", accessibilityDescription: L("络枢"))
    icon?.isTemplate = true
    icon?.size = NSSize(width: 18, height: 18)
    return icon
  }

  private func installMainMenu() {
    let mainMenu = NSMenu()
    let appMenu = NSMenu()
    let appMenuItem = NSMenuItem()
    appMenuItem.submenu = appMenu
    appMenu.addItem(withTitle: L("关于络枢"), action: #selector(showAbout), keyEquivalent: "").target = self
    appMenu.addItem(.separator())
    appMenu.addItem(withTitle: L("打开主窗口"), action: #selector(showWindow), keyEquivalent: "0").target = self
    appMenu.addItem(.separator())
    appMenu.addItem(withTitle: L("退出络枢"), action: #selector(quit), keyEquivalent: "q").target = self
    mainMenu.addItem(appMenuItem)
    let edit = NSMenu(title: L("编辑"))
    let editItem = NSMenuItem()
    editItem.submenu = edit
    mainMenu.addItem(editItem)
    for (title, selector, key) in [(L("撤销"), "undo:", "z"), (L("剪切"), "cut:", "x"),
        (L("复制"), "copy:", "c"), (L("粘贴"), "paste:", "v"), (L("全选"), "selectAll:", "a")] {
      edit.addItem(withTitle: title, action: NSSelectorFromString(selector), keyEquivalent: key)
    }
    NSApp.mainMenu = mainMenu
  }

  @objc func switchLanguage() {
    installMainMenu()
    window.title = L("络枢")
    routingWindow?.title = L("应用分流")
    statusItem.button?.setAccessibilityLabel(L("络枢"))
    statusItem.button?.toolTip = L("络枢 · 打开主窗口与快速切换")
    rebuildMenu()
  }

  func applicationDidFinishLaunching(_ notification: Notification) {
    installMainMenu()
    NotificationCenter.default.addObserver(self, selector: #selector(switchLanguage), name: .luoshuLanguageChanged, object: nil)
    window = NSWindow(
      contentRect: NSRect(x: 0, y: 0, width: 1030, height: 715),
      styleMask: [.titled, .closable, .miniaturizable, .resizable], backing: .buffered, defer: false
    )
    window.title = L("络枢")
    window.contentView = NSHostingView(rootView: MainView(model: model))
    window.isReleasedWhenClosed = false
    window.center()
    statusItem = NSStatusBar.system.statusItem(withLength: NSStatusItem.squareLength)
    statusItem.autosaveName = "NetworkScenesStatusItem"
    statusItem.isVisible = true
    statusItem.button?.image = Self.menuBarIcon()
    statusItem.button?.title = ""
    statusItem.button?.imagePosition = .imageOnly
    statusItem.button?.setAccessibilityLabel(L("络枢"))
    statusItem.button?.toolTip = L("络枢 · 打开主窗口与快速切换")
    model.onChange = { [weak self] in self?.rebuildMenu() }
    model.onShowAppRouting = { [weak self] in self?.showAppRouting() }
    model.onOpenRecovery = { [weak self] action in self?.openRecovery(action) }
    checkExternalRecovery()
    rebuildMenu()
    showWindow()
    model.initialize()
    recoveryTimer = Timer.scheduledTimer(withTimeInterval: 0.5, repeats: true) { [weak self] _ in
      self?.checkExternalRecovery()
    }
    NSWorkspace.shared.notificationCenter.addObserver(
      self, selector: #selector(willSleep(_:)), name: NSWorkspace.willSleepNotification, object: nil)
    NSWorkspace.shared.notificationCenter.addObserver(
      self, selector: #selector(didWake(_:)), name: NSWorkspace.didWakeNotification, object: nil)
    routingTimer = Timer.scheduledTimer(withTimeInterval: 8, repeats: true) { [weak self] _ in
      self?.maintainNetworking()
    }
  }

  func checkExternalRecovery() {
    let marker = URL(fileURLWithPath: model.dataDirectory).appendingPathComponent("recovery-request.json")
    let paused = FileManager.default.fileExists(atPath: marker.path)
    guard paused != model.recoveryPaused else { return }
    model.recoveryPaused = paused
    model.networkAvailable = false
    if paused {
      model.invalidateRefreshForRecovery()
      routingWindow?.orderOut(nil)
      model.status = L("独立恢复工具已接管，网络操作与维护已暂停。")
    } else {
      model.status = L("恢复接管已结束；刷新状态后可继续管理网络。")
    }
    rebuildMenu()
  }

  @objc func willSleep(_ notification: Notification) { model.willSleep() }
  @objc func didWake(_ notification: Notification) { model.didWake() }

  func applicationShouldTerminateAfterLastWindowClosed(_ sender: NSApplication) -> Bool { false }


  func applicationShouldHandleReopen(_ sender: NSApplication, hasVisibleWindows flag: Bool) -> Bool
  {
    showWindow()
    return true
  }

  @objc func showAbout() {
    let info = Bundle.main.infoDictionary ?? [:]
    var options: [NSApplication.AboutPanelOptionKey: Any] = [
      .credits: NSAttributedString(string: L("网络场景管理 · 候选版 RC 6\n配置与恢复记录保存在本机。关闭窗口后，络枢会继续在菜单栏运行。"))
    ]
    if let name = (info["CFBundleDisplayName"] as? String) ?? (info["CFBundleName"] as? String) {
      options[.applicationName] = L(name)
    }
    if let version = info["CFBundleShortVersionString"] as? String {
      options[.applicationVersion] = version
    }
    NSApp.activate(ignoringOtherApps: true)
    NSApp.orderFrontStandardAboutPanel(options: options)
  }

  @objc func showWindow() {
    NSApp.activate(ignoringOtherApps: true)
    window.deminiaturize(nil)
    window.makeKeyAndOrderFront(nil)
  }

  func item(_ title: String, action: Selector, enabled: Bool = true) -> NSMenuItem {
    let item = NSMenuItem(title: title, action: action, keyEquivalent: "")
    item.target = self
    item.isEnabled = enabled
    return item
  }

  func rebuildMenu() {
    let menu = quickMenu()
    menu.delegate = self
    statusItem.menu = menu
  }

  func menuNeedsUpdate(_ menu: NSMenu) {
    let current = quickMenu()
    menu.removeAllItems()
    for item in current.items {
      current.removeItem(item)
      menu.addItem(item)
    }
  }

  func applicationDockMenu(_ sender: NSApplication) -> NSMenu? {
    quickMenu()
  }

  func quickMenu() -> NSMenu {
    let menu = NSMenu()
    menu.autoenablesItems = false
    let busy = model.busy || model.changingApproval || routingOperationRunning || routingMaintenanceRunning
    let canSwitch = model.canPreview && !busy && !quitting
    menu.addItem(item(L("打开主窗口…"), action: #selector(showWindow)))
    menu.addItem(item(L("关于络枢"), action: #selector(showAbout)))
    menu.addItem(.separator())
    let heading = NSMenuItem(title: quitting ? L("正在清理并退出…") : (busy ? L("正在处理…") : L("预览并切换场景")), action: nil, keyEquivalent: "")
    heading.isEnabled = false
    menu.addItem(heading)
    for profile in model.profiles {
      let draft = !model.savedProfiles.contains(profile)
      let entry = item(profile.name + (draft ? L("（未保存）") : ""), action: #selector(applyScene(_:)), enabled: canSwitch)
      entry.representedObject = profile.id
      menu.addItem(entry)
    }
    menu.addItem(.separator())
    let canOpenRecovery = !quitting && !model.changingApproval
    menu.addItem(item(L("恢复接管前网络…"), action: #selector(openOriginalRecovery), enabled: canOpenRecovery))
    menu.addItem(item(L("恢复默认联网…"), action: #selector(openDefaultRecovery), enabled: canOpenRecovery))
    menu.addItem(item(L("恢复并卸载…"), action: #selector(openUninstallRecovery), enabled: canOpenRecovery))
    menu.addItem(item(L("恢复上次设置…"), action: #selector(restore), enabled: canSwitch && model.canRestoreLast))
    menu.addItem(.separator())
    menu.addItem(item(L("代理客户端设置…"), action: #selector(showClientSettings),
      enabled: !busy && !quitting && !model.refreshing && !model.showingPlan && !model.showingNetworkApproval && !model.loadingProfiles))
    menu.addItem(item(L("应用分流…"), action: #selector(showAppRouting), enabled: canSwitch))
    menu.addItem(item(L("网络授权…"), action: #selector(showNetworkApproval), enabled: !busy && !quitting && model.mayShowApproval))
    menu.addItem(.separator())
    menu.addItem(item(L("退出络枢"), action: #selector(quit), enabled: !quitting))
    return menu
  }

  @objc func applyScene(_ sender: NSMenuItem) {
    guard let id = sender.representedObject as? String,
      let profile = model.profiles.first(where: { $0.id == id })
    else { return }
    showWindow()
    guard model.canPreview else { return }
    model.selectedID = profile.id
    model.preview(profile)
  }

  func openRecovery(_ action: String) {
    guard !quitting, !model.changingApproval, ["original", "default", "uninstall"].contains(action) else { return }
    if model.dirty && action == "uninstall" {
      let alert = NSAlert()
      alert.messageText = L("有未保存的场景，卸载会移除全部配置")
      alert.informativeText = L("如需保留，请先保存场景并备份本地配置。")
      alert.addButton(withTitle: L("返回"))
      alert.addButton(withTitle: L("继续打开恢复工具"))
      guard alert.runModal() == .alertSecondButtonReturn else { return }
    }
    let recovery = Bundle.main.bundleURL.appendingPathComponent("Contents/Helpers/络枢恢复工具.app")
    guard FileManager.default.fileExists(atPath: recovery.path) else {
      model.error = L("找不到络枢恢复工具，请使用安装包中的独立恢复工具。")
      showWindow()
      return
    }
    let configuration = NSWorkspace.OpenConfiguration()
    configuration.arguments = ["--from-main", "--action", action, "--data-dir", model.dataDirectory,
                               "--main-app", Bundle.main.bundlePath]
    configuration.createsNewApplicationInstance = true
    NSWorkspace.shared.openApplication(at: recovery, configuration: configuration) { [weak self] _, error in
      guard let error = error else { return }
      DispatchQueue.main.async {
        self?.model.error = L("无法打开恢复工具：") + error.localizedDescription
        self?.showWindow()
      }
    }
  }

  @objc func openOriginalRecovery() { openRecovery("original") }
  @objc func openDefaultRecovery() { openRecovery("default") }
  @objc func openUninstallRecovery() { openRecovery("uninstall") }

  @objc func restore() {
    showWindow()
    guard model.canPreview else { return }
    model.restoringLast = true
  }
  @objc func showNetworkApproval() {
    showWindow()
    guard model.mayShowApproval, !routingMaintenanceRunning, !quitting else { return }
    model.refreshApproval()
    model.showingNetworkApproval = true
  }
  @objc func showClientSettings() {
    showWindow()
    guard !model.showingPlan, !model.showingNetworkApproval, !model.changingApproval, !model.busy, !model.restoringLast else { return }
    model.showingClientSettings = true
  }
  @objc func restoreDefault() {
    showWindow()
    model.restoreDefault()
  }
  @objc func restoreOriginal() {
    showWindow()
    model.restoreOriginal()
  }
  @objc func showAppRouting() {
    guard model.networkReady, !quitting else {
      showWindow()
      return
    }
    if routingWindow == nil {
      let view = AppRoutingView(onBusyChanged: { [weak self] busy in
        self?.routingOperationRunning = busy
        self?.model.routingBusy = busy
        self?.rebuildMenu()
      })
      let newWindow = NSWindow(
        contentRect: NSRect(x: 0, y: 0, width: 1100, height: 800),
        styleMask: [.titled, .closable, .miniaturizable, .resizable],
        backing: .buffered, defer: false)
      newWindow.title = L("应用分流")
      newWindow.contentView = NSHostingView(rootView: view)
      newWindow.isReleasedWhenClosed = false
      newWindow.center()
      routingWindow = newWindow
    }
    NSApp.activate(ignoringOtherApps: true)
    routingWindow?.deminiaturize(nil)
    routingWindow?.makeKeyAndOrderFront(nil)
  }

  func maintainNetworking() {
    guard model.networkReady, !model.busy, !model.showingPlan, !model.showingNetworkApproval, !model.changingApproval, !routingOperationRunning,
      !routingMaintenanceRunning, !quitting, !model.terminating else { return }
    let directory = URL(fileURLWithPath: model.dataDirectory)
    let routingData = try? Data(contentsOf: directory.appendingPathComponent("app-routing.json"))
    let routingSettings = routingData.flatMap { (try? JSONSerialization.jsonObject(with: $0)) as? [String: Any] }
    let rules = routingSettings?["activeRules"] as? [[String: Any]] ?? []
    let maintainRouting = routingSettings?["enabled"] as? Bool == true
      && routingSettings?["suspended"] as? Bool != true && !rules.isEmpty
    let dnsData = try? Data(contentsOf: directory.appendingPathComponent("dns-session.json"))
    let dnsSettings = dnsData.flatMap { (try? JSONSerialization.jsonObject(with: $0)) as? [String: Any] }
    let leases = dnsSettings?["leases"] as? [[String: Any]] ?? []
    let maintainDNS = !leases.isEmpty
    guard maintainDNS || maintainRouting else { return }
    routingMaintenanceRunning = true
    rebuildMenu()
    DispatchQueue.global(qos: .utility).async { [weak self] in
      guard let self = self else { return }
      let dnsResult = maintainDNS ? Result { try self.model.invoke("dns-reconcile") } : nil
      let routingResult = maintainRouting ? Result { try self.model.invoke("routing-reconcile") } : nil
      DispatchQueue.main.async {
        self.routingMaintenanceRunning = false
        self.rebuildMenu()
        var issues: [String] = []
        if let result = dnsResult {
          switch result {
          case .success(let response):
            if response.changed == true, let message = response.message {
              self.model.status = message
              self.model.state?.clash?.tun = false
            }
            if let notice = response.notice { issues.append(notice) }
          case .failure(ToolError.busy):
            break
          case .failure(let error):
            issues.append(L("临时 DNS 维护未完成 ") + error.localizedDescription)
          }
        }
        if let result = routingResult {
          switch result {
          case .success:
            break
          case .failure(ToolError.busy):
            break
          case .failure(let error):
            issues.append(L("应用分流维护未完成 ") + error.localizedDescription)
          }
        }
        self.model.routingError = issues.isEmpty ? nil : issues.joined(separator: "\n")
      }
    }
  }
  @objc func quit() { NSApp.terminate(nil) }

  func applicationShouldTerminate(_ sender: NSApplication) -> NSApplication.TerminateReply {
    guard !quitting else { return .terminateCancel }
    checkExternalRecovery()
    if model.dirty && !model.recoveryPaused && !model.terminating {
      let alert = NSAlert()
      alert.messageText = L("还有未保存的场景")
      alert.informativeText = L("退出会丢弃本次编辑，VPN 将保持当前状态。")
      alert.addButton(withTitle: L("返回编辑"))
      alert.addButton(withTitle: L("放弃更改并退出"))
      guard alert.runModal() == .alertSecondButtonReturn else { showWindow(); return .terminateCancel }
    }
    quitting = true
    model.terminating = true
    routingWindow?.orderOut(nil)
    if model.busy || model.changingApproval || model.refreshTasks > 0 || routingOperationRunning || routingMaintenanceRunning {
      model.status = L("正在等待当前操作完成，随后退出…")
      showWindow()
    }
    rebuildMenu()
    DispatchQueue.main.async { self.finishTerminationWhenReady() }
    return .terminateLater
  }

  func finishTerminationWhenReady() {
    guard quitting else { return }
    if model.busy || model.changingApproval || model.refreshTasks > 0 || routingOperationRunning || routingMaintenanceRunning {
      DispatchQueue.main.asyncAfter(deadline: .now() + 0.1) { self.finishTerminationWhenReady() }
      return
    }
    checkExternalRecovery()
    guard model.sessionRegistered, !model.recoveryPaused else {
      NSApp.reply(toApplicationShouldTerminate: true)
      return
    }
    model.cleanupKeepingVPN { cleaned in
      if !cleaned {
        let alert = NSAlert()
        alert.alertStyle = .warning
        alert.messageText = L("网络设置尚未清理完成")
        alert.informativeText = [self.model.error, L("退出可能留下代理、路由或 DNS 设置，影响联网。可稍后重新打开络枢继续清理。")]
          .compactMap { $0 }.joined(separator: "\n\n")
        alert.addButton(withTitle: L("返回络枢"))
        alert.addButton(withTitle: L("保留记录并退出"))
        if alert.runModal() != .alertSecondButtonReturn {
          self.quitting = false
          self.model.terminating = false
          self.rebuildMenu()
          self.showWindow()
          NSApp.reply(toApplicationShouldTerminate: false)
          self.model.refresh(preservingError: true)
          return
        }
      }
      NSApp.reply(toApplicationShouldTerminate: true)
    }
  }
}

if CommandLine.arguments.count == 3 && CommandLine.arguments[1] == "--apply-proxies" {
  do {
    try applyProxySettings(CommandLine.arguments[2])
    exit(0)
  } catch {
    FileHandle.standardError.write(Data((error.localizedDescription + "\n").utf8))
    exit(1)
  }
}

if CommandLine.arguments.count == 3 && CommandLine.arguments[1] == "--capture-proxies" {
  do {
    print(try captureProxyPreferences(CommandLine.arguments[2]))
    exit(0)
  } catch {
    FileHandle.standardError.write(Data((error.localizedDescription + "\n").utf8))
    exit(1)
  }
}

if CommandLine.arguments.count == 3 && CommandLine.arguments[1] == "--restore-proxy-preferences" {
  do {
    try restoreProxyPreferences(CommandLine.arguments[2])
    exit(0)
  } catch {
    FileHandle.standardError.write(Data((error.localizedDescription + "\n").utf8))
    exit(1)
  }
}

if CommandLine.arguments.count == 2 && CommandLine.arguments[1] == "--unregister-network-helper" {
  exit(NetworkAccess.unregisterForRemoval() ? 0 : 1)
}

let application = NSApplication.shared
let delegate = AppDelegate()
application.delegate = delegate
application.setActivationPolicy(.regular)
application.run()
