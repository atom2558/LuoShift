"""Persistent recovery baselines and explicit, independently callable recovery.

No uninstall is performed here. A successful prepare response is a prerequisite
for the native tool's separate, user-confirmed removal operation.
"""
import copy
from contextlib import contextmanager
import fcntl
import hashlib
import json
import os
from pathlib import Path
import plistlib
import re
import socket
import subprocess
import time
import uuid
from urllib.parse import urlsplit

import session_recovery

BASELINE = "baseline.json"
HISTORY = "managed-history.json"
REQUEST = "recovery-request.json"
RESULT = "recovery-result.json"
RECOVERY_SESSION = "recovery-session.json"


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False,
                                     separators=(",", ":")).encode()).hexdigest()


def read_recovery_json(store, name, default, issues=None):
    try:
        value = store.read(name, default)
        if not isinstance(value, type(default)):
            raise ValueError("记录格式不符")
        return value
    except Exception as error:
        if issues is not None:
            issues.append(name + " 损坏，已保留原文件；该记录涵盖的原始状态或归属仍需核对。" + str(error))
        return copy.deepcopy(default)


def read_baseline(engine, store):
    record = store.read(BASELINE)
    if record is None:
        return None
    signed = {key: value for key, value in record.items() if key != "checksum"}
    if record.get("schema") != 1 or record.get("checksum") != digest(signed):
        raise engine.SceneError("持久恢复基线校验失败，已保留原文件；请勿覆盖或删除恢复资料。")
    snapshot = record.get("snapshot", {})
    if not isinstance(snapshot.get("networkBefore"), dict) or not snapshot.get("settingsBefore"):
        raise engine.SceneError("持久恢复基线不完整，已停止依赖该基线的操作。")
    return record


def ensure_baseline(engine, store, session, provenance="legacy-session"):
    existing = read_baseline(engine, store)
    if existing:
        return existing
    if (session.get("status") == "armed" or session.get("interruptedPreparation") or session.get("unmodifiedPreparation")) and not session.get("clients"):
        # Preparation captures the network before the client snapshot exists.
        # It is not a completed first-change baseline and no mutation occurred.
        return None
    if not session.get("networkBefore") or not session.get("settingsBefore"):
        return None
    fields = ("networkBefore", "rawProxyPreferences", "settingsBefore", "clients", "routes",
              "vpnInterfacesBefore", "registryBefore")
    snapshot = {key: copy.deepcopy(session[key]) for key in fields if key in session}
    scope = ["系统代理", "服务顺序", "已管理主机路由", "VPN 状态", "已捕获代理核心运行设置"]
    incomplete = []
    if not snapshot.get("rawProxyPreferences"):
        incomplete.append("旧记录没有系统代理原始字典，只能恢复已知代理字段。")
    if any(entry.get("routingUnavailable") or entry.get("clashUnavailable") for entry in snapshot.get("clients", [])):
        incomplete.append("部分代理核心最初不可访问，仅恢复已捕获设置。")
    created = time.time()
    record = {"schema": 1, "appVersion": "0.4.0", "createdAt": created,
              "capturedAt": session.get("time") or (created if provenance == "first-managed-change" else None),
              "sourceCapturedAt": session.get("time"),
              "sourceSessionID": session.get("id"), "provenance": provenance,
              "scope": scope, "limitations": incomplete, "snapshot": snapshot}
    record["checksum"] = digest(record)
    store.write(BASELINE, record)
    return record


def track_changes(engine, store, session):
    """Preserve first per-client snapshots and managed hosts across sessions."""
    history = store.read(HISTORY, {"schema": 1, "clients": [], "hosts": []})
    known = {entry.get("key") or digest(entry.get("settings", {})) for entry in history["clients"]}
    for entry in session.get("clients", []):
        key = entry.get("key") or digest(entry.get("settings", {}))
        if key not in known:
            history["clients"].append(copy.deepcopy(entry))
            known.add(key)
    history["hosts"] = sorted(set(history["hosts"]) | set(session.get("routes", {})))
    store.write(HISTORY, history)


def baseline_summary(record):
    if not record:
        return {"available": False, "provenance": "legacy-unknown", "description": "尚无可验证的接管前基线；不会把当前状态声称为首次安装前状态。"}
    descriptions = {"first-managed-change": "首次受此版本保护的网络修改前快照（本工具管理范围）。",
                    "legacy-session": "从历史会话迁移的已知接管前状态，不能证明首次安装前完整状态。",
                    "current-known-state": "升级后首次可确认的当前状态，不能证明旧版本修改前状态。"}
    return {"available": True, "provenance": record["provenance"], "capturedAt": record["capturedAt"],
            "description": descriptions.get(record["provenance"], "已保存的已知状态。"),
            "limitations": record.get("limitations", [])}


def status(engine, store):
    # Reading status can migrate a complete old journal, without inspecting or
    # modifying the network. This runs before a new registration replaces it.
    warnings = []
    def read_optional(name, default=None):
        try:
            return store.read(name, default)
        except Exception as error:
            warnings.append(name + " 无法读取：" + str(error))
            return default
    operation = read_optional("operation.json", {})
    if not isinstance(operation, dict):
        operation = {}
        warnings.append("操作记录格式异常，恢复资料已保留。")
    record = None
    try:
        record = read_baseline(engine, store)
        if record is None and not operation.get("systemWritePending"):
            with store.locked(operation="recovery-status"):
                record = ensure_baseline(engine, store, store.read(session_recovery.SESSION_FILE, {}))
    except Exception as error:
        warnings.append(str(error))
    summary = baseline_summary(record)
    if warnings:
        summary["description"] += "\n" + "\n".join(warnings)
    request = read_optional(REQUEST)
    result = read_optional(RESULT)
    return {"baseline": summary, "maintenancePaused": (store.directory / REQUEST).exists(),
            "recoveryRequest": request, "recoveryResult": result,
            "needsAuthorizationConfirmation": bool(operation.get("systemWritePending")),
            "pendingOperationToken": operation.get("token") if operation.get("systemWritePending") else None}


class RecoveryStore:
    """Run the existing verifier against an isolated recovery journal."""
    def __init__(self, store):
        self.store, self.directory = store, store.directory

    def read(self, name, default=None):
        return self.store.read(RECOVERY_SESSION if name == session_recovery.SESSION_FILE else name, default)

    def write(self, name, value):
        self.store.write(RECOVERY_SESSION if name == session_recovery.SESSION_FILE else name, value)


def restore_baseline(engine, store):
    record = read_baseline(engine, store)
    if not record:
        raise engine.SceneError("没有可验证的接管前基线；可选择“恢复默认联网”，原始资料会保留。")
    current = store.read(session_recovery.SESSION_FILE, {})
    history = store.read(HISTORY, {})
    snapshot = copy.deepcopy(record["snapshot"])
    merged = {**current, **snapshot, "status": "dirty"}
    merged.pop("interruptedPreparation", None)
    merged.setdefault("id", str(uuid.uuid4()))
    merged.setdefault("appBundle", str(Path(engine.__file__).resolve().parent.parent.parent))
    merged.setdefault("registryBefore", {})
    merged.setdefault("clients", [])
    keys = {entry.get("key") or digest(entry.get("settings", {})) for entry in merged["clients"]}
    for entry in history.get("clients", []) + current.get("clients", []):
        key = entry.get("key") or digest(entry.get("settings", {}))
        if key not in keys:
            merged["clients"].append(copy.deepcopy(entry))
            keys.add(key)
    hosts = set(history.get("hosts", [])) | set(current.get("routes", {})) | set(store.read("managed-routes.json", {}))
    hosts.update(snapshot.get("routes", {}))
    merged["routes"] = {host: engine.exact_route(host, snapshot["networkBefore"].get("routes", "")) for host in hosts}
    # Legacy session route captures can be more precise than their route table.
    merged["routes"].update(snapshot.get("routes", {}))
    recovery_store = RecoveryStore(store)
    recovery_store.write(session_recovery.SESSION_FILE, merged)
    return session_recovery.restore(engine, recovery_store)


def capture_current(engine, store, payload):
    issues = []
    session = read_recovery_json(store, session_recovery.SESSION_FILE, {}, issues)
    settings, _ = recovery_settings(engine, store)
    state = engine.inspect(all_proxies=True, client_settings=settings)
    bundle = payload.get("appBundle") or session.get("appBundle")
    helper = session_recovery.native_helper(store, session, bundle)
    snapshot = {"id": str(uuid.uuid4()), "status": "dirty", "networkBefore": state,
                "settingsBefore": settings, "rawProxyPreferences": engine.capture_proxy_preferences(helper, list(state["proxies"])),
                "clients": [], "routes": {}, "registryBefore": read_recovery_json(store, "managed-routes.json", {}, issues),
                "vpnInterfacesBefore": {vpn["id"]: engine.vpn_interface(vpn["id"]) for vpn in state["vpns"] if vpn["status"] == "Connected"}}
    if bundle:
        snapshot["appBundle"] = str(bundle)
    entry = {"key": digest(settings), "settings": settings, "clash": state.get("clash")}
    try:
        import app_routing
        if settings.get("provider") != "manual":
            entry["routing"] = app_routing.session_snapshot(settings, str(store.directory))
    except Exception as error:
        entry["routingUnavailable"] = str(error)
    snapshot["clients"] = [entry]
    history = read_recovery_json(store, HISTORY, {}, issues)
    hosts = set(snapshot["registryBefore"]) | set(session.get("routes", {})) | set(history.get("hosts", []))
    snapshot["routes"] = {host: engine.exact_route(host, state.get("routes", "")) for host in hosts}
    snapshot["recoveryReadIssues"] = issues
    return snapshot


def recovery_settings(engine, store):
    notes = []
    try:
        return engine.validate_client_settings(store.read("proxy-client.json", copy.deepcopy(engine.DEFAULT_CLIENT_SETTINGS))), notes
    except Exception as error:
        notes.append("当前代理配置不可读，使用已知恢复设置：" + str(error))
    candidates = [read_recovery_json(store, session_recovery.SESSION_FILE, {}, notes).get("settingsBefore")]
    candidates.extend(entry.get("settings") for entry in read_recovery_json(store, HISTORY, {}, notes).get("clients", []) if isinstance(entry, dict))
    for candidate in candidates:
        if candidate:
            try:
                return engine.validate_client_settings(candidate), notes
            except Exception:
                pass
    notes.append("没有已知客户端设置，仅尝试默认本机客户端；系统代理、VPN 和路由仍独立清理。")
    return copy.deepcopy(engine.DEFAULT_CLIENT_SETTINGS), notes


def client_inactive(engine, settings):
    """Conservative evidence: no known core process, local listener or IPv4 TUN."""
    try:
        processes = engine.run(["/bin/ps", "-axo", "comm="])
        if any(re.search(r"(?:clash|mihomo|sing-box|surge)", Path(line.strip()).name, re.I) for line in processes.splitlines()):
            return False
        routes = engine.run(["/usr/sbin/netstat", "-rn", "-f", "inet"])
        if re.search(r"\b(?:utun|tun)\d+\b", routes):
            return False
        ports = {settings.get("httpPort"), settings.get("socksPort")}
        parsed = urlsplit(settings.get("controller", ""))
        if parsed.port:
            ports.add(parsed.port)
        try:
            import app_routing
            actual = urlsplit(app_routing.Controller(settings).url)
            if actual.port:
                ports.add(actual.port)
        except Exception:
            pass
        for port in ports:
            if type(port) is int and 0 < port <= 65535:
                try:
                    with socket.create_connection((settings.get("host", "127.0.0.1"), port), timeout=0.2):
                        return False
                except ConnectionRefusedError:
                    continue
                except OSError:
                    return False
        return True
    except Exception:
        return False


def repair_empty_dns_journal(engine, store):
    """Repair only after a successful native, read-only empty-namespace proof."""
    import network_dns
    try:
        proof = json.loads(engine.run([str(network_dns.HELPER), "--owned-status"]))
    except Exception as error:
        raise engine.SceneError("无法核验本工具 DNS 内核状态；损坏记录和租约已保留。" + str(error))
    if (not isinstance(proof, dict) or type(proof.get("present")) is not bool or
            not isinstance(proof.get("keys"), list) or proof["present"] != bool(proof["keys"])):
        raise engine.SceneError("本工具 DNS 状态证明无效；未将未知状态视为空。")
    if proof["present"]:
        raise engine.SceneError("本工具临时 DNS 仍存在。请先退出络枢，让原生租约随所属应用结束自动撤销，再重试；不会删除其他 DNS 服务。")
    damaged = store.directory / network_dns.JOURNAL
    original = damaged.read_bytes()
    backup = store.directory / "recovery-damaged" / (str(uuid.uuid4()) + ".dns-session.json")
    backup.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    descriptor = os.open(backup, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(descriptor, "wb") as file:
        file.write(original)
        file.flush()
        os.fsync(file.fileno())
    store.write(network_dns.JOURNAL, {"version": 1, "endpoint": None, "leases": [], "status": "applied",
                                     "recoveredFrom": str(backup), "emptyKernelProof": proof, "recoveredAt": time.time()})
    return backup


def restore_default(engine, store):
    import app_routing
    import network_dns
    checks, errors, inactive_rechecks = [], [], []
    read_recovery_json(store, session_recovery.SESSION_FILE, {}, errors)
    history = read_recovery_json(store, HISTORY, {}, errors)
    registry = read_recovery_json(store, "managed-routes.json", {}, errors)
    registry_valid = not any(error.startswith("managed-routes.json ") for error in errors)
    checks.extend({"name": "恢复资料", "status": "pending", "detail": error} for error in errors)

    def stage(name, operation, inactive_client=None, confirm_inactive=None):
        try:
            value = operation()
            checks.append({"name": name, "status": "passed", "detail": "已清理并核对。"})
            return True, value
        except Exception as error:
            message = name + "：" + str(error)
            check = {"name": name, "status": "pending", "detail": str(error)}
            errors.append(message)
            checks.append(check)
            if inactive_client is not None:
                inactive_rechecks.append((inactive_client, confirm_inactive, check, message))
            return False, None

    def cleanup_dns():
        dns_issues = []
        read_recovery_json(store, network_dns.JOURNAL, {}, dns_issues)
        if dns_issues:
            try:
                backup = repair_empty_dns_journal(engine, store)
            except Exception as error:
                raise engine.SceneError("dns-session.json 损坏，无法确认租约归属。已保留原文件与 dns-sessions/；" + str(error))
            checks.append({"name": "DNS 记录修复", "status": "note", "detail": "内核已确认本工具 DNS namespace 为空；损坏文件已原样备份到 " + str(backup)})
        network_dns.sync(engine, store, None)
    dns_ok, _ = stage("临时 DNS", cleanup_dns)
    settings, notes = recovery_settings(engine, store)
    checks.extend({"name": "恢复设置来源", "status": "note", "detail": note} for note in notes)
    routing_store = app_routing.Storage(str(store.directory))
    def pause_routing():
        document = app_routing.state_document(routing_store)
        document.update({"enabled": False, "suspended": True})
        routing_store.write(app_routing.STATE_FILE, document)
    stage("应用分流维护", pause_routing)
    stage("应用代理进程", lambda: app_routing.stop_relays(routing_store))
    def mark_overlay_inactive():
        runtime = routing_store.read(app_routing.RUNTIME_FILE, {})
        runtime.update({"status": "reset", "inactiveVerifiedAt": time.time()})
        routing_store.write(app_routing.RUNTIME_FILE, runtime)
    def remove_overlay():
        try:
            app_routing.remove_overlay(routing_store, settings)
        except Exception:
            if not client_inactive(engine, settings):
                raise
            mark_overlay_inactive()
    stage("应用分流", remove_overlay, settings, mark_overlay_inactive)
    vpn_ok, vpns = stage("企业 VPN 列表", engine.vpn_services)
    if vpn_ok:
        # Same all-current-service semantics as default_profile(exclusive=True),
        # so renamed enterprise services are not missed by a display-name test.
        for vpn in vpns:
            stage(vpn["name"], lambda vpn=vpn: engine.switch_vpn(vpn["id"], False))
    clients = [settings] + [entry["settings"] for entry in history.get("clients", []) if isinstance(entry, dict) and isinstance(entry.get("settings"), dict)]
    seen = set()
    if dns_ok:
        for client in clients:
            key = digest(client)
            if key in seen or client.get("provider") == "manual":
                continue
            seen.add(key)
            def stop_tun(client=client):
                try:
                    engine.Clash(client).set_state({"tun": False})
                except Exception:
                    if not client_inactive(engine, client):
                        raise
            stage("代理 TUN " + client.get("provider", "flclash"), stop_tun, client)
    else:
        errors.append("临时 DNS 尚未撤销，保留代理核心以避免指向已关闭 DNS。")
    def system_cleanup():
        current = engine.inspect(all_proxies=True, client_settings=settings)
        proxies = copy.deepcopy(current["proxies"])
        for proxy in proxies.values():
            for key in ("http", "https", "socks", "pac"):
                proxy[key]["enabled"] = False
            proxy["discovery"] = False
        routes = []
        active = {item["device"] for item in current["services"] if item.get("active")}
        for host, record in registry.items():
            if engine.exact_route(host) != record.get("applied"):
                checks.append({"name": "主机路由 " + host, "status": "note", "detail": "当前路由已被其他操作改变，保留其现值。"})
                continue
            original = copy.deepcopy(record.get("before"))
            if original and original.get("interface") not in active:
                original = None
            routes.append({"host": host, "route": original})
        order = sorted(current["services"], key=lambda item: 0 if engine.is_wifi(item) else 1)
        target = {"host": "127.0.0.1", "manageRoute": False, "route": None,
                  "order": [item["name"] for item in order], "proxies": proxies,
                  "clash": {}, "vpns": {}, "extraRoutes": routes,
                  "allProxies": True, "clientSettings": settings}
        engine.admin(engine.system_commands(target, current))
        state = engine.verify(target)
        if registry_valid:
            store.write("managed-routes.json", {})
        return state

    _, state = stage("系统代理与已管理主机路由", system_cleanup)
    # VPN shutdown and owned-route cleanup can remove the earlier ambiguous
    # tunnel. Re-read evidence once; do not repeat a network mutation or login.
    for client, confirm, check, message in inactive_rechecks:
        if not client_inactive(engine, client):
            continue
        try:
            if confirm:
                confirm()
        except Exception:
            continue
        errors.remove(message)
        check.update({"status": "passed", "detail": "最终复核：客户端已关闭，未发现活动核心、本机监听或 IPv4 TUN；无需重新启动客户端。"})
    if state and not any(item.get("active") for item in state["services"]):
        checks.append({"name": "物理网络", "status": "unavailable", "detail": "当前没有已连接网络接口；设置清理与互联网连通性是不同检查。"})
    checks.append({"name": "互联网连通性", "status": "not-tested", "detail": "未用外部网站探测替代设置恢复核验；请连接 Wi-Fi 或有线网络后检查。"})
    return {"restored": not errors, "checks": checks, "state": state,
            "message": "已恢复默认联网设置。" if not errors else "已清理可用部分；仍需重试：" + "\n".join(errors)}


def perform(engine, store, command, payload, request):
    baseline_warning = None
    try:
        baseline = ensure_baseline(engine, store, store.read(session_recovery.SESSION_FILE, {}))
    except Exception as error:
        if request["mode"] != "default":
            raise
        baseline, baseline_warning = None, str(error)
    if request["mode"] == "default":
        # Save the exact pre-action state before explicit recovery itself changes
        # networking. Existing immutable baselines are never overwritten.
        try:
            before = capture_current(engine, store, payload)
            engine.Store(store.directory / "recovery-actions").write(request["id"] + ".json", before)
            if not store.read("default-recovery-before.json"):
                store.write("default-recovery-before.json", before)
            if baseline is None and not baseline_warning:
                baseline = ensure_baseline(engine, store, before, "current-known-state")
            track_changes(engine, store, before)
        except Exception as error:
            if baseline is None and not store.read("default-recovery-before.json"):
                raise
            baseline_warning = (baseline_warning or "") + " 本次网络快照暂不可读，沿用已有恢复资料：" + str(error)
        result = restore_default(engine, store)
        if baseline_warning:
            result["checks"].append({"name": "原始基线", "status": "note", "detail": baseline_warning + " 已保留原始文件，默认联网独立核验可用部分。"})
    else:
        value = restore_baseline(engine, store)
        result = {**value, "restored": True, "checks": [{"name": "已知接管前设置", "status": "passed", "detail": value["message"]},
                  {"name": "互联网连通性", "status": "not-tested", "detail": "设置核验通过不代表外部网络可达。"}]}
    result.update({"baseline": baseline_summary(baseline), "maintenancePaused": True, "uninstallAllowed": False})
    if result["restored"]:
        session = store.read(session_recovery.SESSION_FILE, {})
        if session:
            session.update({"status": "restored", "restoredAt": time.time()})
            session.pop("error", None)
            store.write(session_recovery.SESSION_FILE, session)
    if result["restored"] and command == "recovery-uninstall-prepare":
        try:
            paths = uninstall_paths(engine, store, payload)
            verify_uninstall_cleanup(engine, store)
            result["paths"] = paths
            result["uninstallAllowed"] = True
            result["checks"].append({"name": "本工具后台组件", "status": "passed", "detail": "临时 DNS、应用分流、relay 与恢复守护已清理并核对。"})
        except Exception as error:
            result["restored"] = False
            result["message"] += "\n卸载准备未完成：" + str(error)
            result["checks"].append({"name": "卸载准备", "status": "pending", "detail": str(error)})
    return result


def guard_jobs(store):
    jobs = []
    base = store.directory.resolve()
    for path in (Path.home() / "Library/LaunchAgents").glob("local.cofl.network-scenes.recovery.*.plist"):
        try:
            content = plistlib.loads(path.read_bytes())
            args = content.get("ProgramArguments", [])
            index = args.index("--data-dir")
            if Path(args[index + 1]).resolve() != base:
                continue
            identifier = args[args.index("--session-id") + 1]
            if str(uuid.UUID(identifier)) != identifier:
                continue
            label = "local.cofl.network-scenes.recovery." + identifier
            if content.get("Label") == label and path.name == label + ".plist":
                jobs.append((identifier, label, path))
        except (OSError, ValueError, TypeError, IndexError, plistlib.InvalidFileException):
            continue
    return jobs


def uninstall_paths(engine, store, payload):
    data = store.directory.resolve()
    session = store.read(session_recovery.SESSION_FILE, {})
    requested = payload.get("appBundle") or session.get("appBundle")
    if not requested:
        raise engine.SceneError("缺少主应用路径，恢复资料保留；请在独立恢复工具中选择原应用。")
    app = Path(requested).expanduser().resolve()
    if data in (Path("/"), Path.home().resolve()) or app.suffix != ".app" or data == app or data in app.parents or app in data.parents:
        raise engine.SceneError("卸载路径约束不满足，未生成清理计划。")
    try:
        info = plistlib.loads((app / "Contents/Info.plist").read_bytes())
        identified = info.get("CFBundleIdentifier") == "local.cofl.network-scenes"
    except (OSError, ValueError, plistlib.InvalidFileException):
        identified = False
    if app.exists() and not identified:
        raise engine.SceneError("无法确认所选主应用属于络枢，未生成卸载计划。")
    artifacts = [str(path) for _, _, path in guard_jobs(store)]
    if (data / "recovery").is_dir():
        artifacts.append(str(data / "recovery"))
    return {"mainApp": str(app), "dataDir": str(data), "recoveryArtifacts": artifacts,
            "preserveUntilRemoved": [BASELINE, HISTORY, RESULT, session_recovery.SESSION_FILE]}


def verify_uninstall_cleanup(engine, store):
    import app_routing
    import network_dns
    network_dns.sync(engine, store, None)
    if store.read(network_dns.JOURNAL, {}).get("leases"):
        raise engine.SceneError("仍有本工具临时 DNS 租约。")
    settings, _ = recovery_settings(engine, store)
    routing = app_routing.Storage(str(store.directory))
    document = app_routing.state_document(routing)
    document.update({"enabled": False, "suspended": True})
    routing.write(app_routing.STATE_FILE, document)
    app_routing.stop_relays(routing)
    try:
        app_routing.remove_overlay(routing, settings)
    except Exception:
        if not client_inactive(engine, settings):
            raise
        runtime = routing.read(app_routing.RUNTIME_FILE, {})
        runtime.update({"status": "reset", "inactiveVerifiedAt": time.time()})
        routing.write(app_routing.RUNTIME_FILE, runtime)
    if routing.read(app_routing.RELAY_STATE_FILE, []):
        raise engine.SceneError("仍有本工具代理进程记录未清理。")
    runtime = routing.read(app_routing.RUNTIME_FILE, {})
    if runtime.get("expectedRules") and runtime.get("status") != "reset":
        raise engine.SceneError("应用分流规则尚未确认移除。")
    # Select only this exact data directory's jobs. Keep copied recovery files
    # until the native shell moves the complete data directory to Trash.
    for identifier, label, path in guard_jobs(store):
        subprocess.run(["/bin/launchctl", "remove", label], capture_output=True, timeout=10)
        check = subprocess.run(["/bin/launchctl", "print", "gui/" + str(os.getuid()) + "/" + label], capture_output=True, timeout=10)
        marker = store.directory / "recovery" / identifier / "ready"
        if check.returncode == 0 or session_recovery.guard_alive(marker):
            raise engine.SceneError("恢复守护仍在运行，已保留资料，请重试。")
        path.unlink(missing_ok=True)


@contextmanager
def request_locked(engine, store, payload=None):
    store.directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    with (store.directory / "recovery-request.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            payload = payload or {}
            if payload.get("emergency") is not True or payload.get("forceTakeover") is not True:
                raise engine.SceneError("另一个恢复工具正在处理请求，请等待其完成后再重试。")
            operation = store.read("operation.json", {})
            if operation.get("operation") not in ("recovery-restore", "recovery-uninstall-prepare", "recovery-resume"):
                raise engine.SceneError("恢复请求仍被占用，无法确认可安全停止的恢复进程；请等待或关闭原恢复工具后重试。")
            outcome = engine.stop_active_operation(store)
            if outcome.get("pending"):
                raise engine.SceneError(outcome["message"])
            deadline = time.monotonic() + 2
            while True:
                try:
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if time.monotonic() >= deadline:
                        raise engine.SceneError("已请求结束原恢复进程，但请求锁尚未释放；原请求已保留，请稍后重试。")
                    time.sleep(0.05)
        yield


def dispatch(engine, store, command, payload):
    if command in ("recovery-restore", "recovery-uninstall-prepare", "recovery-resume"):
        with request_locked(engine, store, payload):
            return dispatch_locked(engine, store, command, payload)
    return dispatch_locked(engine, store, command, payload)


def dispatch_locked(engine, store, command, payload):
    if command == "recovery-acknowledge":
        return engine.acknowledge_system_write(store, payload.get("token") or payload.get("pendingOperationToken"), payload.get("confirmed", False))
    if command == "recovery-status":
        return status(engine, store)
    if command == "recovery-resume":
        with store.locked(operation=command, payload=payload):
            request = store.read(REQUEST, {})
            if request and request.get("status") != "complete":
                raise engine.SceneError("恢复尚未完成，请先重试恢复；恢复资料与维护暂停状态已保留。")
            (store.directory / REQUEST).unlink(missing_ok=True)
        return {"maintenancePaused": False, "message": "可以重新接管网络；尚未应用任何网络更改。"}
    if command not in ("recovery-restore", "recovery-uninstall-prepare"):
        raise engine.SceneError("未知恢复操作。")
    mode = payload.get("mode", "baseline")
    if mode not in ("baseline", "default"):
        raise engine.SceneError("请选择接管前状态或默认联网。")
    if command == "recovery-uninstall-prepare":
        mode = "baseline"
    if not payload.get("emergency"):
        engine.require_session_owner(payload, store)
    request = {"id": str(uuid.uuid4()), "status": "requested", "mode": mode,
               "emergency": bool(payload.get("emergency")), "requestedAt": time.time()}
    store.write(REQUEST, request)
    if payload.get("emergency") and payload.get("forceTakeover"):
        stopped = engine.stop_active_operation(store)
        if stopped.get("pending"):
            raise engine.SceneError(stopped["message"])
    try:
        with store.locked(operation=command, payload=payload):
            operation = store.read("operation.json", {})
            if operation.get("systemWritePending"):
                raise engine.SceneError("旧系统授权或特权写入尚未确认结束，请取消原授权窗口或等待原任务完成后重试。")
            request["status"] = "running"
            store.write(REQUEST, request)
            try:
                result = perform(engine, store, command, payload, request)
            except Exception as error:
                result = {"restored": False, "uninstallAllowed": False, "maintenancePaused": True,
                          "message": str(error), "checks": [{"name": "恢复", "status": "pending", "detail": str(error)}]}
            request.update({"status": "complete" if result["restored"] else "failed", "finishedAt": time.time()})
            store.write(RESULT, {**result, "requestID": request["id"], "finishedAt": request["finishedAt"]})
            store.write(REQUEST, request)
            return result
    except engine.SceneError as error:
        raise engine.SceneError("恢复请求已登记，网络维护已暂停；现有操作尚未释放，请等待或在独立工具中接管后重试。" + str(error))
