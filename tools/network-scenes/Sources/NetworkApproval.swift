import AppKit
import ServiceManagement
import SwiftUI

// A registered job can still be awaiting macOS approval, or be disabled locally.
// Never turn a status query into an implicit registration.
enum NetworkApprovalState: Equatable {
  case perRequest, awaitingApproval, active, inactive, unavailable, missing

  static func resolve(_ status: SMAppService.Status, optedIn: Bool) -> Self {
    switch status {
    case .notRegistered: return .perRequest
    case .requiresApproval: return .awaitingApproval
    case .enabled: return optedIn ? .active : .inactive
    case .notFound: return .missing
    @unknown default: return .unavailable
    }
  }

  var title: String {
    switch self {
    case .active: return L("后台服务已启用")
    case .awaitingApproval: return L("等待管理员批准")
    case .inactive: return L("已注册，当前未启用")
    case .perRequest: return L("后台服务未启用")
    case .unavailable, .missing: return L("后台服务不可用")
    }
  }

  var explanation: String {
    switch self {
    case .perRequest:
      return L("管理员批准后，后台服务可按需处理网络变更，重新打开应用后也可使用。")
    case .active:
      return L("网络变更优先使用后台服务。停用后可选择短时复用或按次授权。")
    case .awaitingApproval:
      return L("请在系统设置的登录项中允许络枢在后台运行。批准前可继续使用临时授权。")
    case .inactive:
      return L("络枢暂不使用已注册的服务。你可以重新启用或注销该服务。")
    case .unavailable:
      return L("此版本或安装位置无法启用后台服务。请将已正式签名并公证的络枢安装到“应用程序”后再试。")
    case .missing:
      return L("系统未找到后台服务组件。请重新安装完整版本，再刷新状态。")
    }
  }
}

// Dependency injection keeps the isolated UI runner away from ServiceManagement.
struct NetworkApprovalControls {
  var read: () -> NetworkApprovalState
  var register: () throws -> Void
  var unregister: () throws -> Void
  var optIn: (Bool) -> Void
  var openSettings: () -> Void
  var readReuse: () -> Bool
  var setReuse: (Bool) -> Void

  static let system = Self(
    read: {
      guard #available(macOS 13, *), NetworkAccess.canRegister else { return .unavailable }
      return .resolve(NetworkAccess.service.status, optedIn: NetworkAccess.isEnabled)
    },
    register: { try NetworkAccess.service.register() },
    unregister: { try NetworkAccess.service.unregister() },
    optIn: { NetworkAccess.setOptIn($0) },
    openSettings: { SMAppService.openSystemSettingsLoginItems() },
    readReuse: { NetworkAccess.shortReuse },
    setReuse: { NetworkAccess.setShortReuse($0) }
  )

  // Refresh before acting. An approval can change while System Settings is open.
  func change(enabled: Bool) -> (NetworkApprovalState, Bool) {
    let before = read()
    if enabled {
      switch before {
      case .perRequest:
        // ServiceManagement can report a pending approval as an error. The
        // authoritative outcome is the post-registration state.
        do { try register() } catch {
          let status = read()
          guard status == .awaitingApproval || status == .inactive || status == .active else {
            return (status, false)
          }
        }
      case .inactive, .active, .awaitingApproval: break
      case .unavailable, .missing: return (before, false)
      }
      let registered = read()
      guard registered == .inactive || registered == .active || registered == .awaitingApproval else {
        return (registered, false)
      }
      optIn(true)
      let after = read()
      return (after, after == .active || after == .awaitingApproval)
    }

    // Do not resume sending requests if unregister fails or macOS takes time
    // to update its registration. Offer a retry and report the partial state.
    guard before == .active || before == .inactive || before == .awaitingApproval else {
      return (before, before == .perRequest)
    }
    optIn(false)
    do { try unregister() } catch {
      let after = read()
      return (after, after == .perRequest)
    }
    let after = read()
    return (after, after == .perRequest)
  }
}

extension Model {
  var mayShowApproval: Bool {
    !editingBlocked && !refreshing && !routingBusy && !showingPlan && !showingClientSettings &&
      !showingNetworkApproval && !restoringLast
  }

  func refreshApproval() {
    guard !changingApproval else { return }
    approvalState = approvalControls.read()
    reuseAuthorization = approvalControls.readReuse()
    approvalIssue = nil
  }

  func setAuthorizationReuse(_ enabled: Bool) {
    guard approvalState != .active && !changingApproval && !busy && !routingBusy &&
            !recoveryPaused && !terminating else { return }
    approvalControls.setReuse(enabled)
    reuseAuthorization = approvalControls.readReuse()
  }

  func changeApproval(enabled: Bool) {
    // The recovery tool may request a manual unregister before uninstalling.
    // Allow removal, but never start the service while recovery has control.
    guard !editingBlocked && !routingBusy && !(enabled && recoveryPaused) else { return }
    let controls = approvalControls
    changingApproval = true
    approvalIssue = nil
    onChange?()
    DispatchQueue.global(qos: .userInitiated).async {
      let (state, success) = controls.change(enabled: enabled)
      DispatchQueue.main.async {
        self.approvalState = state
        self.reuseAuthorization = controls.readReuse()
        self.changingApproval = false
        if !success {
          self.approvalIssue = enabled
            ? L("未能启用后台服务。请检查安装位置与系统设置后重试。")
            : L("系统尚未确认注销。请刷新状态，若服务仍在列表中，请重试停用。")
        }
        self.onChange?()
      }
    }
  }
}

struct NetworkApprovalView: View {
  @ObservedObject var model: Model
  @Environment(\.dismiss) private var dismiss
  @State private var confirmDisable = false

  private var status: NetworkApprovalState { model.approvalState }
  private var temporaryOnly: Bool { status == .unavailable || status == .missing }

  private var reuseSection: some View {
    VStack(alignment: .leading, spacing: 7) {
      Toggle(L("短时复用管理员授权"), isOn: Binding(
        get: { model.reuseAuthorization }, set: { model.setAuthorizationReuse($0) }))
        .toggleStyle(.switch).controlSize(.small).font(.headline)
        .disabled(model.editingBlocked || model.routingBusy || model.recoveryPaused)
      Text(model.reuseAuthorization
        ? L("首次变更仍需授权。同一进程内通常可复用约 5 分钟，实际以 macOS 提示为准。退出络枢后失效。")
        : L("当前按次授权。每次修改需要管理员权限的网络设置时，络枢都会向 macOS 申请授权。"))
        .foregroundStyle(.secondary).fixedSize(horizontal: false, vertical: true)
    }
  }

  var body: some View {
    VStack(alignment: .leading, spacing: 16) {
      Label(L("网络授权"), systemImage: "lock.shield").font(.title2.bold())
      if temporaryOnly { reuseSection }
      VStack(alignment: .leading, spacing: 12) {
        HStack {
          Label(status.title, systemImage: status == .active ? "checkmark.shield.fill" :
                  status == .awaitingApproval ? "clock" : "person.badge.key")
            .font(.headline).foregroundStyle(.primary, status == .active ? Color.green : Color.accentColor)
          Spacer()
          if model.changingApproval {
            ProgressView().controlSize(.small)
          } else {
            Button { model.refreshApproval() } label: {
              Label(L("刷新状态"), systemImage: "arrow.clockwise")
            }.controlSize(.small)
          }
        }
        Text(status.explanation).fixedSize(horizontal: false, vertical: true)
        HStack {
          if status == .perRequest || status == .inactive {
            Button(L("启用后台服务")) { model.changeApproval(enabled: true) }.buttonStyle(.borderedProminent)
              .disabled(model.recoveryPaused)
          }
          if status == .awaitingApproval {
            Button(L("打开系统设置")) { model.approvalControls.openSettings() }.buttonStyle(.borderedProminent)
              .disabled(model.recoveryPaused)
          }
          if status == .active || status == .inactive || status == .awaitingApproval {
            Button(L("停用并注销…"), role: .destructive) { confirmDisable = true }
          }
        }.disabled(model.editingBlocked || model.routingBusy)
      }
      .padding(16).frame(maxWidth: .infinity, alignment: .leading)
      .background(Color(nsColor: .controlBackgroundColor), in: RoundedRectangle(cornerRadius: 12))
      .overlay(RoundedRectangle(cornerRadius: 12).strokeBorder(.primary.opacity(0.1)))
      if !temporaryOnly && status != .active {
        reuseSection
        Divider()
      }
      Text(L("授权仅用于网络设置变更与恢复，包括网卡优先级、主机路由、DNS 和系统代理。"))
        .fixedSize(horizontal: false, vertical: true)
      Text(L("络枢不保存管理员密码。VPN 登录和验证码仍由原客户端处理。"))
        .font(.callout).foregroundStyle(.secondary).fixedSize(horizontal: false, vertical: true)
      if let issue = model.approvalIssue {
        Text(issue).foregroundStyle(.red).font(.callout).fixedSize(horizontal: false, vertical: true)
      }
      HStack {
        Spacer()
        Button(L("完成")) { dismiss() }.keyboardShortcut(.cancelAction).disabled(model.changingApproval)
      }
    }.padding(24).frame(width: 550)
      .background(Color(nsColor: .windowBackgroundColor))
      .interactiveDismissDisabled(model.changingApproval)
      .onAppear { model.refreshApproval() }
      .onReceive(NotificationCenter.default.publisher(for: NSApplication.didBecomeActiveNotification)) { _ in
        model.refreshApproval()
      }
      .alert(L("停用后台网络服务？"), isPresented: $confirmDisable) {
        Button(L("取消"), role: .cancel) {}
        Button(L("停用并注销"), role: .destructive) { model.changeApproval(enabled: false) }
      } message: {
        Text(L("将从这台 Mac 注销服务并恢复临时授权方式。已保存的场景会保留。"))
      }
  }
}

struct NetworkApprovalHint: View {
  @ObservedObject var model: Model
  @State private var showing = false
  var body: some View {
    HStack(spacing: 12) {
      if model.approvalState == .active {
        Label(L("优先使用已批准的后台服务。"), systemImage: "checkmark.shield")
      } else if model.reuseAuthorization {
        Label(L("可能需要管理员授权，已开启短时复用。"), systemImage: "clock")
      } else {
        Label(L("本次变更需要管理员授权。"), systemImage: "lock")
      }
      Spacer()
      Button(L("网络授权…")) { showing = true }.buttonStyle(.link)
    }
    .onAppear { model.refreshApproval() }
    .onReceive(NotificationCenter.default.publisher(for: NSApplication.didBecomeActiveNotification)) { _ in
      if !showing { model.refreshApproval() }
    }
    .sheet(isPresented: $showing) { NetworkApprovalView(model: model) }
  }
}
