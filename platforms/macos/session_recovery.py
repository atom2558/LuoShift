"""Session baseline and an independent, per-session macOS recovery agent."""
import copy
import base64
import hashlib
import json
import os
from pathlib import Path
import plistlib
import shutil
import subprocess
import time
import uuid


SESSION_FILE = "session.json"
PENDING_STATUSES = ("armed", "dirty", "failed")


def process_start(pid):
    result = subprocess.run(["/bin/ps", "-p", str(pid), "-o", "lstart="],
                            capture_output=True, text=True, timeout=5,
                            env={**os.environ, "LC_ALL": "C"})
    return result.stdout.strip() if result.returncode == 0 else ""


def manager_alive(session):
    pid, started = session.get("managerPID"), session.get("managerStart")
    if type(pid) is not int or pid <= 1 or not started:
        return False
    try:
        observed = process_start(pid)
        if observed:
            return observed == started
    except (OSError, subprocess.TimeoutExpired):
        pass
    # A timed out/denied ps during wake is not evidence that the owner exited.
    # In uncertainty keep its journal; only a confirmed missing PID is abandoned.
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def registration_result(session):
    pending = session.get("status") == "failed"
    return {"message": "恢复记录已保留，可查看和编辑场景；请恢复接管前网络后再应用场景。" if pending else "网络恢复会话已就绪。",
            "recoveryPending": pending, "recoveryError": session.get("error") if pending else None}


def native_helper(store, session, app_bundle=None):
    # A staged independent recovery app owns a complete native helper. Prefer it
    # over old copies or a damaged/deleted main application.
    bundled = Path(__file__).resolve().parent.parent / "MacOS/NetworkScenes"
    recovery = store.directory / "recovery" / str(session.get("id", "")) / "网络场景恢复.app/Contents/MacOS/NetworkScenes"
    installed = Path(app_bundle or session.get("appBundle") or "") / "Contents/MacOS/NetworkScenes"
    return next((path for path in (bundled, recovery, installed) if path.is_file()), bundled)


def register(engine, store, payload):
    previous = store.read(SESSION_FILE, {})
    import recovery_actions
    recovery_actions.ensure_baseline(engine, store, previous)
    if previous.get("managerPID") and manager_alive(previous):
        if previous["managerPID"] != payload.get("managerPID"):
            raise engine.SceneError("另一个络枢实例正在管理网络，请使用已打开的实例。")
        ensure_guard(engine, store, previous)
        return registration_result(previous)
    pid = payload.get("managerPID")
    bundle = Path(str(payload.get("appBundle", ""))).resolve()
    started = process_start(pid) if type(pid) is int and pid > 1 else ""
    if not started or not (bundle / "Contents/MacOS/NetworkScenes").is_file():
        raise engine.SceneError("无法建立应用恢复会话，请重新打开络枢。")
    if previous.get("status") in PENDING_STATUSES:
        # Binding a UI must never initiate VPN login or block local configuration.
        # Keep every original baseline and the existing independent guard intact.
        if previous.get("status") == "armed":
            previous["interruptedPreparation"] = True
        previous.update({"status": "failed", "managerPID": pid, "managerStart": started,
                         "appBundle": str(bundle),
                         "error": previous.get("error") or "上次接管尚未完成恢复，请点击“恢复接管前网络”。"})
        if not previous.get("cleanupRequestedAt"):
            previous.pop("automaticRecoveryAttemptedAt", None)
        previous.pop("automaticRecoveryMayRetry", None)
        store.write(SESSION_FILE, previous)
        ensure_guard(engine, store, previous)
        return registration_result(previous)
    provenance = "current-known-state" if previous or store.read("profiles.json") or store.read("app-routing.json") else "first-managed-change"
    store.write(SESSION_FILE, {"id": str(uuid.uuid4()), "status": "ready", "managerPID": pid,
                               "managerStart": started, "appBundle": str(bundle), "baselineProvenance": provenance})
    return {"message": "网络恢复会话已就绪。"}


def guard_alive(marker):
    try:
        identity = json.loads(marker.read_text())
        if isinstance(identity, dict):
            return manager_alive({"managerPID": identity.get("pid"), "managerStart": identity.get("start")})
        # Existing 0.2.5 guards have a plain PID marker.
        return type(identity) is int and identity > 1 and bool(process_start(identity))
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return False


def ensure_guard(engine, store, session):
    if session.get("status") not in PENDING_STATUSES:
        return
    marker = store.directory / "recovery" / session["id"] / "ready"
    if guard_alive(marker):
        return
    try:
        cleanup(store, session["id"])
        install_guard(engine, store, session)
    except Exception as error:
        session.update({"status": "failed", "error": "恢复守护尚未就绪，恢复记录已保留。" + str(error)})
        store.write(SESSION_FILE, session)


def install_guard(engine, store, session):
    recovery = store.directory / "recovery" / session["id"]
    bundle = recovery / "网络场景恢复.app"
    resources = bundle / "Contents/Resources"
    binary = bundle / "Contents/MacOS/NetworkScenes"
    resources.mkdir(parents=True, mode=0o700)
    binary.parent.mkdir(parents=True, mode=0o700)
    source = Path(__file__).resolve().parent
    for name in ("network_scenes.py", "engine_text.py", "app_routing.py", "ghostty_adapter.py", "network_dns.py", "session_recovery.py", "recovery_actions.py", "recovery_watchdog.py"):
        shutil.copy2(source / name, resources / name)
    # Preserve the ABI paired with this copy of the engine across app upgrades.
    frameworks = bundle / "Contents/Frameworks"
    frameworks.mkdir(mode=0o700)
    shutil.copy2(engine._core_path(), frameworks)
    # A removed main bundle must not take the recovery interpreter with it.
    interpreter = resources / "Runtime/bin/python3.13"
    shutil.copytree(source / "Runtime", resources / "Runtime")
    if not os.access(interpreter, os.X_OK):
        raise engine.SceneError("恢复引擎副本不完整，已停止网络修改。")
    # The main executable acquires a seal for its own Info.plist at bundle signing.
    # Copy the independently signed helper instead, so the watchdog has no such dependency.
    standalone = (Path(session["appBundle"]) / "Contents/Helpers/络枢恢复工具.app/Contents/MacOS/NetworkScenes")
    shutil.copy2(standalone, binary)
    shutil.copy2(Path(session["appBundle"]) / "Contents/MacOS/NetworkProxyRelay", binary.parent / "NetworkProxyRelay")
    shutil.copy2(Path(session["appBundle"]) / "Contents/MacOS/LuoshuDNS", binary.parent / "LuoshuDNS")
    host = binary.parent / "络枢恢复"
    shutil.copy2(Path(session["appBundle"]) / "Contents/MacOS/NetworkScenesService", host)
    shutil.copy2(Path(session["appBundle"]) / "Contents/Resources/AppIcon.icns", resources / "AppIcon.icns")
    with (bundle / "Contents/Info.plist").open("wb") as file:
        plistlib.dump({"CFBundleIdentifier": "local.cofl.network-scenes.recovery", "CFBundleName": "络枢恢复",
                      "CFBundleDisplayName": "络枢恢复", "CFBundleExecutable": "络枢恢复",
                      "CFBundlePackageType": "APPL", "CFBundleIconFile": "AppIcon.icns", "LSUIElement": True}, file)
    engine.run(["/usr/bin/codesign", "--force", "--sign", "-", str(bundle)])
    engine.run(["/usr/bin/codesign", "--verify", "--strict", "--deep", str(bundle)])
    label = "local.cofl.network-scenes.recovery." + session["id"]
    agents = Path.home() / "Library/LaunchAgents"
    agents.mkdir(parents=True, exist_ok=True)
    path = agents / (label + ".plist")
    content = {"Label": label, "RunAtLoad": True, "KeepAlive": {"SuccessfulExit": False},
               "EnvironmentVariables": {"PYTHONNOUSERSITE": "1", "PYTHONDONTWRITEBYTECODE": "1",
                                        "PYTHONUTF8": "1", "SSL_CERT_FILE": "/etc/ssl/cert.pem"},
               "ProcessType": "Background", "ThrottleInterval": 30,
               "AssociatedBundleIdentifiers": ["local.cofl.network-scenes"],
               "ProgramArguments": [str(host), str(interpreter), str(resources / "recovery_watchdog.py"),
                                    "--data-dir", str(store.directory), "--session-id", session["id"]]}
    with path.open("wb") as file:
        plistlib.dump(content, file)
    path.chmod(0o600)
    result = subprocess.run(["/bin/launchctl", "bootstrap", "gui/" + str(os.getuid()), str(path)],
                            capture_output=True, text=True, timeout=10)
    if result.returncode:
        path.unlink(missing_ok=True)
        shutil.rmtree(recovery)
        raise engine.SceneError("异常退出恢复进程未能启动，已停止网络修改。" + result.stderr.strip()[:300])
    deadline = time.monotonic() + 8
    while time.monotonic() < deadline:
        if guard_alive(recovery / "ready"):
            return
        time.sleep(0.1)
    raise engine.SceneError("恢复进程尚未就绪，已停止网络修改，请重试。")


def begin(engine, store, target=None):
    session = store.read(SESSION_FILE, {})
    if not session.get("managerPID"):
        return
    if not manager_alive(session):
        raise engine.SceneError("应用恢复会话已失效，请重新打开络枢。")
    if not (Path(session["appBundle"]) / "Contents/Resources/network_scenes.py").is_file():
        raise engine.SceneError("应用文件已经移走，请先恢复接管前网络并重新打开络枢。")
    import recovery_actions
    recovery_actions.ensure_baseline(engine, store, session)
    if session.get("status") in ("ready", "restored"):
        previous = copy.deepcopy(session)
        state = engine.inspect(all_proxies=True)
        helper = Path(session["appBundle"]) / "Contents/MacOS/NetworkScenes"
        session.update({"id": str(uuid.uuid4()), "status": "armed", "networkBefore": state,
                        "rawProxyPreferences": engine.capture_proxy_preferences(helper, list(state["proxies"])),
                        "settingsBefore": copy.deepcopy(engine.CLIENT_SETTINGS), "clients": [], "routes": {}, "managedVPNs": [],
                        "vpnInterfacesBefore": {vpn["id"]: engine.vpn_interface(vpn["id"]) for vpn in state["vpns"]
                                                if vpn["status"] == "Connected"},
                        "registryBefore": store.read("managed-routes.json", {}), "time": time.time()})
        for field in ("unmodifiedPreparation", "cleanupRequestedAt", "automaticRecoveryAttemptedAt", "automaticRecoveryMayRetry"):
            session.pop(field, None)
        store.write(SESSION_FILE, session)
        try:
            install_guard(engine, store, session)
        except Exception:
            store.write(SESSION_FILE, previous)
            try:
                cleanup(store, session["id"])
            except (OSError, subprocess.TimeoutExpired):
                pass
            raise
    if session.get("status") == "failed":
        raise engine.SceneError("接管前网络尚未恢复，请先点击“恢复接管前网络”。")
    marker = store.directory / "recovery" / session["id"] / "ready"
    if not guard_alive(marker):
        ensure_guard(engine, store, session)
        if session.get("status") == "failed" or not guard_alive(marker):
            raise engine.SceneError("恢复进程已停止，恢复记录已保留；请重试或恢复接管前网络。")
    settings = copy.deepcopy(engine.CLIENT_SETTINGS)
    key = hashlib.sha256(json.dumps(settings, sort_keys=True).encode()).hexdigest()
    if not any(item["key"] == key for item in session["clients"]):
        entry = {"key": key, "settings": settings, "clash": None}
        try:
            if settings["provider"] != "manual":
                entry["clash"] = engine.Clash(settings).state()
        except Exception as error:
            entry["clashUnavailable"] = str(error)
        try:
            import app_routing
            entry["routing"] = app_routing.session_snapshot(settings, str(store.directory))
        except Exception as error:
            entry["routingUnavailable"] = str(error)
        session["clients"].append(entry)
    if target:
        if "managedVPNs" in session:
            touched = target.get("managedVPNs", target.get("vpns", {}))
            session["managedVPNs"] = sorted(set(session["managedVPNs"]).union(touched))
        for route in engine.managed_routes(target):
            if route["host"] not in session["routes"]:
                session["routes"][route["host"]] = engine.exact_route(route["host"], session["networkBefore"]["routes"])
    recovery_actions.ensure_baseline(engine, store, session, session.get("baselineProvenance", "current-known-state"))
    recovery_actions.track_changes(engine, store, session)
    session["status"] = "dirty"
    store.write(SESSION_FILE, session)


def restore(engine, store, automatic=False, *, keep_vpns=False):
    session = store.read(SESSION_FILE, {})
    if keep_vpns and session.get("status") in PENDING_STATUSES:
        # Persist intent before any cleanup or authorization. Even a legacy
        # guard must not retry full recovery once the user elects to quit.
        session["automaticRecoveryAttemptedAt"] = session["cleanupRequestedAt"] = time.time()
        session.pop("automaticRecoveryMayRetry", None)
        store.write(SESSION_FILE, session)
    if automatic:
        session["automaticRecoveryMayRetry"] = True
        store.write(SESSION_FILE, session)
    try:
        import network_dns
        network_dns.sync(engine, store, None)
    except Exception as error:
        if session.get("status") in ("armed", "dirty", "failed"):
            session.update({"status": "failed", "error": "临时 DNS 恢复未完成 " + str(error)})
            store.write(SESSION_FILE, session)
        raise engine.SceneError("临时 DNS 恢复未完成，恢复记录已保留。" + str(error))
    if session.get("status") not in ("armed", "dirty", "failed"):
        return {"message": "本次会话没有待恢复的网络修改。"}
    if session["status"] == "armed" or session.get("interruptedPreparation"):
        session.update({"status": "restored", "restoredAt": time.time(), "unmodifiedPreparation": True})
        session.pop("interruptedPreparation", None)
        session.pop("error", None)
        store.write(SESSION_FILE, session)
        return {"message": "恢复会话准备阶段已结束，本次尚未修改网络。"}
    before = session["networkBefore"]
    settings = session["settingsBefore"]
    errors = []
    notes = []
    for entry in reversed(session["clients"]):
        try:
            if entry.get("routing"):
                import app_routing
                app_routing.restore_session(entry["routing"], entry["settings"], str(store.directory))
            elif entry.get("clash"):
                engine.Clash(entry["settings"]).set_state({key: entry["clash"][key] for key in ("mode", "tun")})
        except Exception as error:
            import recovery_actions
            if recovery_actions.client_inactive(engine, entry["settings"]):
                notes.append("原代理客户端已关闭，已核对没有活动核心、监听或 IPv4 TUN；不自动重新启动客户端。")
            else:
                errors.append("代理核心恢复未完成 " + str(error))
    try:
        available_vpns = {} if keep_vpns else {vpn["id"]: vpn for vpn in engine.vpn_services()}
    except Exception as error:
        available_vpns = None
        errors.append("VPN 列表暂时不可用 " + str(error))
    vpn_targets = {}
    for vpn in ([] if keep_vpns else before["vpns"]):
        # Active sessions track explicit actions only. Legacy journals and a
        # user-requested full baseline restore retain their original semantics.
        if "managedVPNs" in session and vpn["id"] not in session["managedVPNs"]:
            continue
        if available_vpns is None:
            continue
        if vpn["id"] not in available_vpns:
            notes.append(vpn["name"] + " 已移除，已跳过其连接状态。")
            continue
        connected = vpn["status"] == "Connected"
        current_status = available_vpns[vpn["id"]]["status"]
        current_connected = current_status == "Connected"
        change = engine.should_restore_vpn(automatic, connected, current_connected)
        if automatic and connected and not current_connected:
            session["automaticRecoveryMayRetry"] = False
            errors.append(vpn["name"] + " 当前已断开，自动恢复未重新连接；请手动恢复或完成 VPN 登录。")
            continue
        try:
            # A transient state still needs the platform's live status check.
            if change or current_status not in ("Connected", "Disconnected"):
                engine.switch_vpn(vpn["id"], connected)
            vpn_targets[vpn["id"]] = connected
        except Exception as error:
            errors.append(vpn["name"] + " 恢复未完成 " + str(error))
    try:
        current = engine.inspect(all_proxies=True, client_settings=settings, include_vpns=not keep_vpns)
        available = {item["name"] for item in current["services"]}
        order = [item["name"] for item in before["services"] if item["name"] in available]
        order.extend(item["name"] for item in current["services"] if item["name"] not in order)
        routes = []
        active = {item["device"] for item in current["services"] if item.get("active")}
        for host, original in session["routes"].items():
            route = copy.deepcopy(original)
            if route:
                service_id = next((key for key, interface in session.get("vpnInterfacesBefore", {}).items()
                                   if interface and route["interface"] == interface), None)
                if service_id:
                    interface = engine.vpn_interface(service_id)
                    if not interface:
                        notes.append(host + " 的原 VPN 接口不可用，已清除本次主机路由。")
                        route = None
                    else:
                        route["interface"] = interface
                elif route["interface"].startswith(("utun", "ppp")):
                    # A recycled utun/ppp number is not an identity. Old journals
                    # without a VPN mapping must not bind to an unrelated tunnel.
                    notes.append(host + " 的原隧道无法确认，已清除本次主机路由。")
                    route = None
            if route and not route["interface"].startswith(("utun", "ppp")) and route["interface"] not in active:
                notes.append(host + " 的原网络接口未连接，已清除本次主机路由。")
                route = None
            routes.append({"host": host, "route": route})
        target = {"host": "127.0.0.1", "manageRoute": False, "route": None, "order": order,
                  "proxies": {name: value for name, value in before["proxies"].items() if name in current["proxies"]},
                  "clash": {}, "vpns": vpn_targets,
                  "extraRoutes": routes, "allProxies": True, "clientSettings": settings}
        commands_target = copy.deepcopy(target)
        raw_before = session.get("rawProxyPreferences")
        helper = native_helper(store, session)
        commands = []
        if raw_before:
            snapshot = plistlib.loads(base64.b64decode(raw_before))
            names = list(snapshot.get("services", {})) or list(before["proxies"])
            raw_current = engine.capture_proxy_preferences(helper, names)
            current_snapshot = plistlib.loads(base64.b64decode(raw_current))
            if "services" in snapshot and "services" in current_snapshot:
                missing = set(snapshot["services"]) - set(current_snapshot["services"])
                if missing:
                    notes.append("原网络服务已移除，已跳过 " + str(len(missing)) + " 项代理设置；原始快照仍保留。")
                    snapshot["services"] = {key: value for key, value in snapshot["services"].items() if key not in missing}
                    raw_before = base64.b64encode(plistlib.dumps(snapshot)).decode()
            if snapshot != current_snapshot:
                commands.append([str(helper), "--restore-proxy-preferences", raw_before])
            commands_target["proxies"] = {}
            # Raw records are verified by stable service ID below. A reused
            # service name must not make a new adapter inherit the old snapshot.
            target["proxies"] = {}
        commands.extend(engine.system_commands(commands_target, current))
        if automatic and commands:
            session["automaticRecoveryMayRetry"] = False
            store.write(SESSION_FILE, session)
        engine.admin(commands)
        state = engine.verify(target, include_vpns=not keep_vpns)
        if raw_before:
            raw_current = engine.capture_proxy_preferences(helper, names)
            if plistlib.loads(base64.b64decode(raw_before)) != plistlib.loads(base64.b64decode(raw_current)):
                raise engine.SceneError("系统代理原始配置尚未恢复，请重试。")
    except Exception as error:
        errors.append("系统网络恢复未完成 " + str(error))
        state = None
    if errors:
        session.update({"status": "failed", "error": "\n".join(errors), "recoveryNotes": notes})
        store.write(SESSION_FILE, session)
        raise engine.SceneError(session["error"] + "\n恢复记录已保留，可点击“恢复接管前网络”重试。")
    store.write("managed-routes.json", session["registryBefore"])
    session.update({"status": "restored", "restoredAt": time.time(), "recoveryNotes": notes})
    session.pop("error", None)
    store.write(SESSION_FILE, session)
    if keep_vpns:
        # The inspection deliberately omitted VPNs. Do not publish an empty
        # VPN list as live state to the UI.
        return {"message": "已清理本次网络设置，VPN 保持当前状态。" + " ".join(notes)}
    return {"state": state, "message": "已恢复并核对当前可用网络中的系统代理、服务顺序、主机路由、VPN 和代理核心设置。" + " ".join(notes)}


def cleanup(store, session_id):
    label = "local.cofl.network-scenes.recovery." + session_id
    path = Path.home() / "Library/LaunchAgents" / (label + ".plist")
    path.unlink(missing_ok=True)
    shutil.rmtree(store.directory / "recovery" / session_id, ignore_errors=True)
    subprocess.run(["/bin/launchctl", "remove", label], capture_output=True, timeout=5)


def abandoned(session):
    return not manager_alive(session) or not (Path(session["appBundle"]) / "Contents/Resources/network_scenes.py").is_file()


def restore_abandoned(engine, store, session_id):
    if (store.directory / "recovery-request.json").exists():
        return False
    with store.locked():
        if (store.directory / "recovery-request.json").exists():
            return False
        current = store.read(SESSION_FILE, {})
        if current.get("id") != session_id or current.get("status") not in ("armed", "dirty", "failed"):
            return False
        if not abandoned(current):
            return False
        if current.get("automaticRecoveryAttemptedAt"):
            return False
        # Persist before launching any authorization/login work. A watchdog or
        # login restart must not produce another dialog after an interrupted try.
        current["automaticRecoveryAttemptedAt"] = time.time()
        store.write(SESSION_FILE, current)
        try:
            restore(engine, store, automatic=True)
        except Exception:
            latest = store.read(SESSION_FILE, {})
            if latest.get("id") == session_id and latest.get("automaticRecoveryMayRetry"):
                latest.pop("automaticRecoveryAttemptedAt", None)
                store.write(SESSION_FILE, latest)
            raise
        return True
