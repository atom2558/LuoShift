import AppKit
import SwiftUI
import Network

enum SceneSection: String, CaseIterable, Identifiable {
  case overview = "概览", wired = "网络线路", vpn = "VPN", proxy = "代理", checks = "连通性"
  var id: String { rawValue }
}

extension Profile {
  var usesVPNRoute: Bool { companyRoute ?? !(companyHost ?? "").isEmpty }
  var issue: (section: SceneSection, message: String)? {
    if name.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty || name.rangeOfCharacter(from: .controlCharacters) != nil {
      return (.overview, L("请填写单行场景名称。"))
    }
    if (dedicated || !host.isEmpty) && IPv4Address(host) == nil { return (.wired, L("请填写有效的专网目标 IPv4 地址。")) }
    if (dedicated || !gateway.isEmpty) && IPv4Address(gateway) == nil { return (.wired, L("请填写有效的有线网关 IPv4 地址。")) }
    if !host.isEmpty && host == gateway { return (.wired, L("目标和网关不能相同。")) }
    if (usesVPNRoute || !(companyHost ?? "").isEmpty) && IPv4Address(companyHost ?? "") == nil {
      return (.vpn, L("请填写有效的主 VPN 目标 IPv4 地址。"))
    }
    if (checks?.count ?? 0) > 12 { return (.checks, L("每个场景最多支持 12 个检测地址。")) }
    for (key, item) in checks ?? [:] {
      let scheme = item.url.split(separator: ":").first?.lowercased() ?? ""
      if !["http", "https", "ssh"].contains(scheme) || !item.url.contains("://") ||
          item.url.components(separatedBy: "://").last?.isEmpty != false ||
          item.url.rangeOfCharacter(from: .whitespacesAndNewlines) != nil {
        return (.checks, L("请补全“{0}”的 HTTP、HTTPS 或 SSH 地址。", key))
      }
    }
    return nil
  }

  var symbol: String {
    if vpns.values.contains("on") || usesVPNRoute { return "lock.shield" }
    if dedicated { return "cable.connector" }
    if proxy == "flclash" { return "point.3.connected.trianglepath.dotted" }
    if proxy == "off" { return "arrow.up.right" }
    if proxy == "saved" { return "bookmark" }
    return "network"
  }

  var proxyLabel: String {
    ["keep":L("保持现状"), "flclash":L("使用本机代理"), "off":L("关闭系统代理"), "saved":L("恢复已记录的代理")][proxy] ?? proxy
  }
  var routeLabel: String {
    let wired = dedicated ? L("有线专网") : ""
    let priority = wifiFirst ? L("Wi-Fi 优先") : ""
    let result = [wired, priority].filter { !$0.isEmpty }.joined(separator: " · ")
    return result.isEmpty ? L("保持现状") : result
  }
  var vpnLabel: String {
    let on = vpns.values.filter { $0 == "on" }.count
    let off = vpns.values.filter { $0 == "off" }.count
    let route = externalPrimary && usesVPNRoute ? L("核验外部出口") :
      (usesVPNRoute ? L("主 VPN 路由") : (hasExternalBinding ? L("外部隧道") : ""))
    let list = [on > 0 ? L("连接 {0} 项", on) : "", off > 0 ? L("断开 {0} 项", off) : "", route]
      .filter { !$0.isEmpty }
    return list.isEmpty ? L("保持现状") : list.joined(separator: " · ")
  }
  var shortLabel: String {
    if vpnLabel != L("保持现状") { return vpnLabel }
    if routeLabel != L("保持现状") { return routeLabel }
    return proxyLabel
  }
}

struct Panel<Content: View>: View {
  let title: String
  let icon: String
  @ViewBuilder var content: () -> Content

  var body: some View {
    VStack(alignment: .leading, spacing: 14) {
      Label(title, systemImage: icon).font(.headline)
        .foregroundStyle(.primary, Color.accentColor)
      content()
    }
    .padding(18).frame(maxWidth: .infinity, alignment: .leading)
    .background(Color(nsColor: .controlBackgroundColor), in: RoundedRectangle(cornerRadius: 12))
    .overlay(RoundedRectangle(cornerRadius: 12).strokeBorder(.primary.opacity(0.09)))
  }
}

struct MainView: View {
  @ObservedObject var model: Model
  @State private var language = LanguageStore.shared.choice
  @State private var pendingRemoval: Profile?
  @State private var confirmingRevert = false
  @State private var details = false
  @FocusState private var editingName: Bool

  private var profile: Profile? { model.profiles.first { $0.id == model.selectedID } }

  var body: some View {
    HStack(spacing: 0) {
      sidebar.frame(width: 224).background(.regularMaterial)
      Divider()
      VStack(spacing: 0) {
        if let selected = profile {
          // Resolve by ID, as SwiftUI can read the binding after removing the last row.
          let draft = Binding<Profile>(get: {
            model.profiles.first { $0.id == selected.id } ?? selected
          }, set: { value in
            if let index = model.profiles.firstIndex(where: { $0.id == selected.id }) {
              model.profiles[index] = value
              model.probes = []
            }
          })
          header(draft)
          ProfileEditor(profile: draft, model: model)
            .disabled(model.editingBlocked)
            .id(selected.id)
        } else {
          emptyState
        }
        Divider()
        footer
      }.background(Color(nsColor: .windowBackgroundColor))
    }
    .environment(\.locale, Locale(identifier: language.resolved.rawValue))
    .onReceive(NotificationCenter.default.publisher(for: .luoshuLanguageChanged)) { _ in
      language = LanguageStore.shared.choice
      model.languageChanged()
    }
    .frame(minWidth: 842, minHeight: 550)
    .disabled(model.terminating)
    .onChange(of: model.recoveryPaused) { paused in
      if paused { model.showingPlan = false; model.probes = [] }
    }
    .sheet(isPresented: $model.showingPlan) { PlanView(model: model) }
    .sheet(isPresented: $model.showingNetworkApproval) { NetworkApprovalView(model: model) }
    .sheet(isPresented: $model.showingClientSettings) {
      ClientSettingsView(model: model, settings: model.clientSettings)
    }
    .sheet(isPresented: $details) {
      VStack(alignment: .leading, spacing: 18) {
        Text(L("操作详情")).font(.title2.bold())
        ScrollView {
          Text(([model.status] + messages).joined(separator: "\n\n"))
            .textSelection(.enabled).frame(maxWidth: .infinity, alignment: .leading)
        }
        Button(L("完成")) { details = false }.keyboardShortcut(.cancelAction)
      }.padding(24).frame(width: 540, height: 310)
    }
    .alert(L("从场景列表中移除？"), isPresented: Binding(get: { pendingRemoval != nil },
      set: { if !$0 { pendingRemoval = nil } }), presenting: pendingRemoval) { scene in
      Button(L("取消"), role: .cancel) {}
      Button(L("移除"), role: .destructive) { model.remove(scene.id) }
    } message: { scene in
      Text(L("保存后将删除“{0}”。当前网络不受影响。", scene.name))
    }
    .alert(L("放弃所有未保存的场景修改？"), isPresented: $confirmingRevert) {
      Button(L("取消"), role: .cancel) {}
      Button(L("放弃修改"), role: .destructive) { model.revert() }
    } message: { Text(L("将恢复到上次保存的场景列表，当前网络不受影响。")) }
    .alert(L("恢复上次切换前的网络？"), isPresented: $model.restoringLast) {
      Button(L("取消"), role: .cancel) {}
      Button(L("恢复上次设置")) { model.restore() }
    } message: { Text(L("可能会断开当前 VPN 或远程连接。需要时请完成系统授权。")) }
  }

  private var sidebar: some View {
    VStack(alignment: .leading, spacing: 0) {
      HStack(spacing: 10) {
        Image(nsImage: NSApp.applicationIconImage).resizable().frame(width: 42, height: 42)
        VStack(alignment: .leading, spacing: 3) {
          Text(L("络枢")).font(.system(size: 19, weight: .semibold))
          Text(L("网络场景管理")).font(.caption).lineLimit(1).minimumScaleFactor(0.8).foregroundStyle(.secondary)
        }
      }.padding(18)
      HStack {
        Text(L("我的场景")).font(.subheadline.weight(.semibold)).foregroundStyle(.secondary)
        Spacer()
        Menu {
          Button(L("新建空白场景")) { model.create() }.keyboardShortcut("n")
          Button(L("记录当前配置"), action: model.capture).disabled(!model.canPreview)
          if let current = profile {
            Button(L("复制选中场景")) { model.create(copy: current) }
          }
        } label: { Image(systemName: "plus.circle").font(.title3) }
          .menuStyle(.borderlessButton).menuIndicator(.hidden).fixedSize().help(L("添加场景"))
          .accessibilityLabel(L("添加场景")).disabled(!model.configurationLoaded || model.editingBlocked)
      }.padding(.horizontal, 20).padding(.bottom, 6)
      List(selection: $model.selectedID) {
        ForEach(model.profiles) { scene in
          HStack(spacing: 11) {
            Image(systemName: scene.symbol).font(.system(size: 16, weight: .medium)).frame(width: 22)
            VStack(alignment: .leading, spacing: 4) {
              Text(scene.name.isEmpty ? L("未命名") : scene.name).font(.body.weight(.medium))
              Text(scene.shortLabel).font(.caption).foregroundStyle(.secondary)
            }.lineLimit(1)
            Spacer(minLength: 0)
            if !model.savedProfiles.contains(scene) {
              Circle().frame(width: 6, height: 6).accessibilityLabel(L("未保存"))
            }
          }.padding(.vertical, 8).tag(scene.id).help(scene.name)
          .contextMenu {
            Button(L("复制场景")) { model.create(copy: scene) }
            Button(L("移除场景…"), role: .destructive) { pendingRemoval = scene }
          }
        }
      }.listStyle(.sidebar).scrollContentBackground(.hidden).disabled(model.editingBlocked)
      Divider().padding(.horizontal, 16)
      VStack(alignment: .leading, spacing: 14) {
        Button { model.showingClientSettings = true } label: { Label(L("代理设置"), systemImage: "slider.horizontal.3") }
          .disabled(model.editingBlocked || model.refreshing || model.routingBusy)
        Button { model.onShowAppRouting?() } label: { Label(L("应用分流"), systemImage: "square.grid.2x2") }
          .disabled(!model.canPreview)
        Button {
          model.refreshApproval()
          model.showingNetworkApproval = true
        } label: { Label(L("网络授权"), systemImage: "lock.shield") }
        .disabled(!model.mayShowApproval)
        Menu {
          Button(L("恢复上次设置…")) { model.restoringLast = true }.disabled(!model.canPreview || !model.canRestoreLast)
          Button(L("恢复接管前网络…")) { model.onOpenRecovery?("original") }
          Button(L("恢复默认联网…")) { model.onOpenRecovery?("default") }
          Divider()
          Button(L("恢复并卸载…"), role: .destructive) { model.onOpenRecovery?("uninstall") }
        } label: { Label(L("网络恢复"), systemImage: "arrow.counterclockwise") }
          .menuStyle(.borderlessButton).fixedSize()
        LanguagePicker().disabled(model.editingBlocked || model.refreshing || model.routingBusy)
      }.buttonStyle(.plain).padding(22)
    }
  }

  private func header(_ scene: Binding<Profile>) -> some View {
    VStack(spacing: 16) {
      HStack(spacing: 10) {
        TextField(L("场景名称"), text: scene.name).font(.system(size: 23, weight: .semibold))
          .textFieldStyle(.plain).focused($editingName).onSubmit { editingName = false }
          .disabled(model.editingBlocked).help(L("点击修改名称"))
        if !model.savedProfiles.contains(scene.wrappedValue) {
          Text(L("未保存")).font(.caption).foregroundStyle(.secondary)
        }
        Menu {
          Button(L("重命名")) { editingName = true }
          Button(L("复制场景")) { model.create(copy: scene.wrappedValue) }.keyboardShortcut("d")
          Divider()
          Button(L("移除场景…"), role: .destructive) { pendingRemoval = scene.wrappedValue }
        } label: { Image(systemName: "ellipsis.circle").font(.title3) }
          .menuStyle(.borderlessButton).menuIndicator(.hidden).fixedSize()
          .accessibilityLabel(L("场景选项")).disabled(model.editingBlocked)
      }
      Picker(L("场景设置"), selection: $model.section) {
        ForEach(SceneSection.allCases) { section in Text(L(section.rawValue)).tag(section) }
      }.pickerStyle(.segmented).labelsHidden().id(language)
    }.padding(.horizontal, 24).padding(.top, 22).padding(.bottom, 12)
  }

  private var emptyState: some View {
    VStack(spacing: 14) {
      if model.configurationLoaded {
        Image(systemName: "rectangle.stack.badge.plus").font(.largeTitle).foregroundStyle(.secondary)
        Text(model.profiles.isEmpty ? L("创建第一个网络场景") : L("选择一个场景")).font(.title2.weight(.semibold))
        Text(L("可以从空白开始，也可以记录当前 VPN 和代理设置。")).foregroundStyle(.secondary)
        HStack {
          Button(L("新建场景")) { model.create() }.buttonStyle(.borderedProminent)
          Button(L("记录当前配置"), action: model.capture).disabled(!model.canPreview)
        }.disabled(model.editingBlocked)
      } else if model.loadingProfiles {
        ProgressView(L("正在读取本地场景…"))
      } else {
        Text(L("未能读取场景，原文件已保留。"))
        Button(L("重新读取"), action: model.initialize).disabled(model.refreshing)
      }
    }.frame(maxWidth: .infinity, maxHeight: .infinity)
  }

  private var messages: [String] {
    var lines = [model.error, model.configurationNotice, model.routingError].compactMap { $0 }.filter { !$0.isEmpty }
    if let recovery = model.recovery, ["pending","failed"].contains(recovery.status) {
      lines.append(L("上次切换尚未完成，请在“网络恢复”中重试。"))
    }
    return lines
  }

  private var footer: some View {
    VStack(alignment: .leading, spacing: 13) {
      HStack(spacing: 8) {
        if model.busy || model.refreshing { ProgressView().controlSize(.small) }
        else if !messages.isEmpty { Image(systemName: "exclamationmark.triangle.fill").foregroundStyle(.orange) }
        else { Image(systemName: "info.circle").foregroundStyle(.secondary) }
        Button { details = true } label: {
          Text((model.busy || model.refreshing) ? model.status : (messages.first ?? model.status))
            .lineLimit(2).multilineTextAlignment(.leading)
        }.buttonStyle(.plain).font(.callout).help(L("查看操作详情"))
        Spacer(minLength: 0)
        if !messages.isEmpty { Button(L("详情")) { details = true }.buttonStyle(.link) }
        if model.recoveryPaused {
          Button(L("重新接管"), action: model.resumeRecovery).disabled(model.busy)
        } else if model.recoveryPending {
          Button(L("保留 VPN 并清理")) { model.cleanupKeepingVPN() }
            .disabled(model.editingBlocked || model.refreshing || model.sleeping || model.routingBusy)
            .help(L("清理本次接管的网络设置，不连接或断开 VPN。"))
          Button(L("打开恢复工具…")) { model.onOpenRecovery?("original") }
        }
      }
      HStack {
        Button { model.refresh() } label: { Label(L("刷新状态"), systemImage: "arrow.clockwise") }
          .disabled(model.refreshing || model.editingBlocked || model.sleeping || model.recoveryPaused || model.routingBusy)
          .keyboardShortcut("r")
        Spacer()
        if model.dirty {
          Button(L("撤销修改…")) { confirmingRevert = true }.disabled(model.editingBlocked)
        }
        Button(L("保存场景"), action: model.save).keyboardShortcut("s")
          .disabled(model.editingBlocked || !model.configurationLoaded || (!model.dirty && !model.firstRun))
        Button(L("预览并切换…")) { if let profile { model.preview(profile) } }
          .buttonStyle(.borderedProminent).disabled(profile == nil || !model.canPreview)
      }.controlSize(.regular)
    }.padding(.vertical, 14).padding(.horizontal, 24)
      .background(Color(nsColor: .controlBackgroundColor).opacity(0.65))
  }
}

struct PlanView: View {
  @ObservedObject var model: Model
  var body: some View {
    VStack(alignment: .leading, spacing: 16) {
      let targetName = model.plannedProfile?.name ?? ""
      Label(L("切换到“{0}”", targetName), systemImage: "arrow.triangle.2.circlepath")
        .font(.title2.bold()).lineLimit(2)
      Text(model.plan.isEmpty ? L("当前网络已符合该场景，无需再次应用。") : L("请核对以下变更。切换可能中断 VPN、下载或远程会话。"))
        .foregroundStyle(.secondary)
      ScrollView {
        VStack(alignment: .leading, spacing: 14) {
          ForEach(model.plan.indices, id: \.self) { index in
            HStack(alignment: .firstTextBaseline, spacing: 14) {
              Text("\(index + 1)").monospacedDigit().foregroundStyle(.secondary)
              Text(model.plan[index]).textSelection(.enabled).fixedSize(horizontal: false, vertical: true)
            }
            Divider()
          }
        }.frame(maxWidth: .infinity, alignment: .leading)
      }
      if let notice = model.planNotice, !notice.isEmpty { Text(notice).foregroundStyle(.secondary) }
      if model.needsAdmin { NetworkApprovalHint(model: model) }
      if let scene = model.plannedProfile, !model.savedProfiles.contains(scene) {
        Text(L("应用本次草稿不会自动保存场景。")).foregroundStyle(.secondary)
      }
      HStack {
        Button(model.plan.isEmpty ? L("完成") : L("取消")) { model.showingPlan = false }.keyboardShortcut(.cancelAction)
        Spacer()
        if !model.plan.isEmpty {
          Button(L("确认切换"), action: model.applyPlanned).buttonStyle(.borderedProminent)
            .disabled(!model.networkReady || model.editingBlocked || model.routingBusy)
        }
      }.controlSize(.large)
    }.padding(24).frame(width: 586, height: 435).background(Color(nsColor: .windowBackgroundColor))
  }
}

struct Overview: View {
  let scene: Profile
  @ObservedObject var model: Model
  private var services: [NetworkService] {
    model.state?.services.filter { $0.active == true } ?? []
  }
  private var vpns: [VPNService] { model.state?.vpns.filter { $0.status == "Connected" } ?? [] }
  private var proxyCount: Int {
    model.state?.proxies.values.filter {
      $0.http.enabled || $0.https.enabled || $0.socks.enabled || $0.pac.enabled || $0.discovery
    }.count ?? 0
  }
  private var stateLabel: String {
    if model.recoveryPaused { return L("已暂停管理") }
    if model.recoveryPending { return L("等待恢复") }
    if model.refreshing { return L("正在刷新") }
    if model.networkReady { return L("当前网络") }
    return L("等待检查")
  }
  private var checksLabel: String {
    let count = scene.checks?.values.filter { $0.enabled }.count ?? 0
    if !model.probes.isEmpty {
      let certificates = model.probes.filter { $0.status == "certificate" }.count
      if certificates > 0 { return L("{0} 项证书待核验", certificates) }
      return L("已响应 {0} / {1}", model.probes.filter { $0.reachable }.count, model.probes.count)
    }
    return count == 0 ? L("未启用检测") : L("已启用 {0} 项检测", count)
  }
  private var proxyLabel: String {
    var items = scene.proxy == "keep" ? [] : [scene.proxyLabel]
    if scene.tun != "keep" { items.append(scene.tun == "on" ? L("打开 TUN") : L("关闭 TUN")) }
    if scene.clashMode != "keep" { items.append(["rule":L("规则"), "global":L("全局"), "direct":L("直连")][scene.clashMode] ?? scene.clashMode) }
    return items.isEmpty ? scene.proxyLabel : items.joined(separator: " · ")
  }

  var body: some View {
    VStack(alignment: .leading, spacing: 15) {
      VStack(alignment: .leading, spacing: 20) {
        HStack {
          Label(stateLabel, systemImage: model.networkReady ? "waveform.path.ecg" : "clock").font(.headline)
          Spacer()
          if let time = model.updatedAt, model.networkReady {
            Text(L("更新于 {0}", time.formatted(.dateTime.hour().minute().second().locale(Locale(identifier: LanguageStore.shared.choice.resolved.rawValue))))).font(.caption)
          }
        }
        HStack(spacing: 14) {
          metric(L("活动接口"), services.map(\.name).joined(separator: LanguageStore.shared.choice.resolved == .english ? ", " : "、"), fallback: L("未发现"))
          Divider().overlay(.white.opacity(0.25))
          metric(L("已连接 VPN"), vpns.map(\.name).joined(separator: LanguageStore.shared.choice.resolved == .english ? ", " : "、"), fallback: L("未连接"))
          Divider().overlay(.white.opacity(0.25))
          metric(L("系统代理"), proxyCount == 0 ? "" : L("{0} 项已启用", proxyCount),
            fallback: model.state?.proxies.isEmpty == false ? L("未启用") : L("无活动服务"))
        }
      }.padding(20).foregroundStyle(.white)
        .background(LinearGradient(colors: [Color(red: 0.065, green: 0.22, blue: 0.41),
          Color(red: 0.03, green: 0.38, blue: 0.43)], startPoint: .leading, endPoint: .trailing),
          in: RoundedRectangle(cornerRadius: 14))
      if model.firstRun {
        HStack(spacing: 12) {
          Image(systemName: "lightbulb").foregroundStyle(Color.accentColor)
          Text(L("首次使用可以先记录当前配置，再按需调整。保存场景不会切换网络。"))
            .font(.callout).fixedSize(horizontal: false, vertical: true)
          Spacer(minLength: 0)
          Button(L("记录当前配置"), action: model.capture).disabled(!model.canPreview)
        }.padding(.horizontal, 4)
      }
      Panel(title: L("场景设置"), icon: "slider.horizontal.3") {
        row(.wired, "cable.connector", scene.routeLabel)
        Divider()
        row(.vpn, "lock.shield", scene.vpnLabel)
        Divider()
        row(.proxy, "arrow.triangle.branch", proxyLabel)
        Divider()
        row(.checks, "stethoscope", checksLabel)
      }
      if let last = model.lastApplied {
        Text(L("本次会话上次切换到“{0}”。网络可能随后发生变化，可刷新状态核对。", last)).font(.caption).foregroundStyle(.secondary)
      }
    }
  }

  private func metric(_ title: String, _ value: String, fallback: String) -> some View {
    let text = model.networkReady ? (value.isEmpty ? fallback : value) : "—"
    return VStack(alignment: .leading, spacing: 6) {
      Text(title).font(.callout).opacity(0.84)
      Text(text).font(.system(size: 17, weight: .semibold)).lineLimit(1).help(text)
    }.frame(maxWidth: .infinity, alignment: .leading)
  }

  private func row(_ section: SceneSection, _ icon: String, _ value: String) -> some View {
    Button { model.section = section } label: {
      HStack(spacing: 12) {
        Image(systemName: icon).frame(width: 21).foregroundStyle(.secondary)
        Text(L(section.rawValue))
        Spacer()
        Text(value).foregroundStyle(.secondary).lineLimit(1)
        Image(systemName: "chevron.right").font(.caption.weight(.semibold)).foregroundStyle(.tertiary)
      }.contentShape(Rectangle())
    }.buttonStyle(.plain)
  }
}

struct ProbeLabel: View {
  let result: Probe
  let skipped: Bool
  private var certificate: Bool { result.status == "certificate" }

  var body: some View {
    let label = skipped ? L("已跳过") : (certificate ? L("证书待核验") : (result.reachable ? L("已响应") : L("未连通")))
    let route = [result.interface, result.gateway].filter { !$0.isEmpty }.joined(separator: " → ")
    let color: Color = skipped ? .secondary : (certificate || !result.reachable ? .orange : .primary)
    VStack(alignment: .leading, spacing: 4) {
      Label(label + " · " + result.detail, systemImage: skipped ? "minus.circle" :
        (certificate || !result.reachable ? "exclamationmark.triangle" : "checkmark.circle"))
        .foregroundStyle(color).fixedSize(horizontal: false, vertical: true)
      if !route.isEmpty { Text(L("出口  ") + route).foregroundStyle(.secondary) }
    }.font(.callout).textSelection(.enabled)
  }
}
