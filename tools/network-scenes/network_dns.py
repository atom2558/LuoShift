"""Short-lived SystemConfiguration DNS leases owned by a managed app session."""
import copy
import json
import os
from pathlib import Path
import re
import socket
import struct
import time
import uuid
from urllib.parse import urlsplit


JOURNAL = "dns-session.json"
DOMAINS = ("chatgpt.com", "openai.com")
HELPER = Path(__file__).resolve().parent.parent / "MacOS/LuoshuDNS"


class DNSError(Exception):
    pass


def validate_endpoint(endpoint):
    if (not isinstance(endpoint, dict) or endpoint.get("host") not in ("127.0.0.1", "::1") or
            type(endpoint.get("port")) is not int or not 1 <= endpoint["port"] <= 65535):
        raise DNSError("ChatGPT 专用 DNS 需要代理客户端提供本机回环 DNS 地址和有效端口。")


def listener_ready(endpoint):
    validate_endpoint(endpoint)
    identifier = os.urandom(2)
    packet = identifier + struct.pack("!HHHHH", 0x0100, 1, 0, 0, 0) + b"\x07chatgpt\x03com\x00\x00\x01\x00\x01"
    family = socket.AF_INET6 if endpoint["host"] == "::1" else socket.AF_INET
    try:
        with socket.socket(family, socket.SOCK_DGRAM) as connection:
            connection.settimeout(2)
            connection.connect((endpoint["host"], endpoint["port"]))
            connection.send(packet)
            response = connection.recv(4096)
        if len(response) < 12 or response[:2] != identifier:
            raise ValueError("Invalid DNS response")
        flags, _, answers = struct.unpack("!HHH", response[2:8])
        if not flags & 0x8000 or flags & 0x000F or not answers:
            raise ValueError("DNS query did not return an answer")
    except (OSError, ValueError) as error:
        raise DNSError("代理客户端本机 DNS 未响应，请保持客户端与 DNS 监听开启后重试。" + str(error))


def dns_endpoint(settings):
    import app_routing
    try:
        source = app_routing.Controller(settings).source()
        try:
            dns = json.loads(source).get("dns", {})
        except ValueError:
            lines = source.splitlines()
            span = app_routing.section_span(lines, "dns")
            dns = {}
            if span:
                tail = lines[span[0]].split(":", 1)[1].strip()
                if tail.startswith("{"):
                    dns = json.loads(tail)
                else:
                    entries = [match for line in lines[span[0] + 1:span[1]]
                               for match in [re.match(r"^(\s+)(enable|listen):\s*(.*)$", line)] if match]
                    indent = min((len(match[1]) for match in entries), default=0)
                    dns = {match[2]: app_routing.yaml_scalar(match[3]) for match in entries if len(match[1]) == indent}
        if str(dns.get("enable")).lower() != "true":
            raise DNSError("代理客户端尚未启用本机 DNS。")
        parsed = urlsplit("dns://" + str(dns.get("listen", "")))
        endpoint = {"host": {"0.0.0.0": "127.0.0.1", "::": "::1"}.get(parsed.hostname, parsed.hostname), "port": parsed.port}
        validate_endpoint(endpoint)
        listener_ready(endpoint)
        return endpoint
    except (app_routing.RoutingError, ValueError, TypeError, AttributeError) as error:
        raise DNSError("无法读取代理客户端的本机 DNS 监听配置，" + str(error))


def target_endpoint(target, store):
    if not target.get("dnsRequired"):
        return None
    if not store.read("session.json", {}).get("managerPID"):
        target["dnsNote"] = "当前命令行会话未启用 ChatGPT 临时 DNS，保护功能需要络枢应用的恢复会话。"
        return None
    try:
        return dns_endpoint(target["clientSettings"])
    except DNSError as error:
        if target["clientSettings"].get("provider", "flclash") == "flclash":
            raise
        target["dnsNote"] = "当前兼容客户端未启用 ChatGPT 临时 DNS，" + str(error)
        return None


def snapshot(store):
    journal = store.read(JOURNAL, {})
    return copy.deepcopy(journal.get("endpoint")) if journal.get("leases") else None


def lease_paths(store, record):
    for key in ("id", "sessionID"):
        try:
            if str(uuid.UUID(record[key])) != record[key]:
                raise ValueError("Noncanonical ID")
        except (KeyError, ValueError, TypeError, AttributeError):
            raise DNSError("临时 DNS 恢复记录的会话标识无效。")
    expected_key = "State:/Network/Service/local.cofl.network-scenes.dns." + record["id"] + "/DNS"
    if record.get("key") != expected_key:
        raise DNSError("临时 DNS 恢复记录包含未受管理的系统配置键。")
    directory = store.directory / "dns-sessions" / record["sessionID"] / record["id"]
    return directory / "lease.json", directory / ("dns-ready-" + record["id"] + ".json")


def key_present(engine, record):
    try:
        result = json.loads(engine.run([str(HELPER), "--status", record["key"]]))
        if type(result.get("present")) is not bool:
            raise ValueError("Invalid DNS status")
        return result["present"]
    except (KeyError, ValueError, TypeError) as error:
        raise DNSError("无法核对临时 DNS 系统配置，恢复记录已保留。" + str(error))


def wait_for_resolvers(engine, endpoint):
    deadline = time.monotonic() + 8
    while True:
        output = engine.run(["/usr/sbin/scutil", "--dns"])
        matching = set()
        for resolver in re.split(r"(?m)^resolver #\d+", output):
            domain = re.search(r"(?m)^\s*domain\s*:\s*(\S+)\s*$", resolver)
            server = re.search(r"(?m)^\s*nameserver\[0\]\s*:\s*(\S+)\s*$", resolver)
            port = re.search(r"(?m)^\s*port\s*:\s*(\d+)\s*$", resolver)
            resolver_port = int(port[1]) if port else 53
            if domain and server and server[1] == endpoint["host"] and resolver_port == endpoint["port"]:
                matching.add(domain[1])
        if set(DOMAINS).issubset(matching):
            return
        if time.monotonic() >= deadline:
            raise DNSError("系统尚未采用 ChatGPT 临时 DNS，恢复记录已保留。")
        time.sleep(0.1)


def stop_lease(engine, store, record):
    lease, ready = lease_paths(store, record)
    if lease.is_symlink() or ready.is_symlink():
        raise DNSError("临时 DNS 租约文件被替换，已保留，请核对恢复记录。")
    if lease.exists():
        if json.loads(lease.read_text()) != record:
            raise DNSError("临时 DNS 租约已被人工或其他程序修改，已保留，请核对后重试。")
        lease.unlink()
    deadline = time.monotonic() + 8
    absent_since = None
    while True:
        present = key_present(engine, record)
        holder_alive = False
        if ready.is_file():
            status = json.loads(ready.read_text())
            if status.get("id") != record["id"] or status.get("key") != record["key"]:
                raise DNSError("临时 DNS 状态文件被替换，恢复记录已保留。")
            pid = status.get("pid")
            if type(pid) is int and pid > 1:
                executable = engine.run(["/bin/ps", "-p", str(pid), "-o", "comm="], check=False).strip()
                holder_alive = bool(executable) and Path(executable).name == "LuoshuDNS"
        if not present and not holder_alive:
            absent_since = absent_since or time.monotonic()
            if time.monotonic() - absent_since >= 0.5:
                break
        else:
            absent_since = None
        if time.monotonic() >= deadline:
            raise DNSError("临时 DNS 尚未撤销或已被其他程序修改，恢复记录已保留。")
        time.sleep(0.1)
    ready.unlink(missing_ok=True)
    try:
        lease.parent.rmdir()
    except OSError:
        pass


def sync(engine, store, endpoint):
    journal = store.read(JOURNAL, {})
    previous = journal.get("leases", [])
    if not endpoint and not previous:
        return
    if not Path(HELPER).is_file():
        raise DNSError("临时 DNS 恢复组件缺失，请恢复完整的络枢应用后重试。")
    if endpoint:
        validate_endpoint(endpoint)
        session = store.read("session.json", {})
        marker = store.directory / "recovery" / str(session.get("id", "")) / "ready"
        if session.get("status") != "dirty" or not session.get("managerPID") or not marker.is_file():
            raise DNSError("ChatGPT 专用 DNS 需要已启动恢复守护的应用会话，请重新打开络枢。")
        listener_ready(endpoint)
        if (journal.get("status") == "applied" and journal.get("endpoint") == endpoint and len(previous) == 1 and
                previous[0].get("sessionID") == session["id"]):
            lease, ready = lease_paths(store, previous[0])
            if (lease.is_file() and not lease.is_symlink() and json.loads(lease.read_text()) == previous[0] and
                    ready.is_file() and not ready.is_symlink() and key_present(engine, previous[0])):
                status = json.loads(ready.read_text())
                if status.get("id") == previous[0]["id"] and status.get("key") == previous[0]["key"] and status.get("status") == "ready":
                    wait_for_resolvers(engine, endpoint)
                    return
    pending = {"version": 1, "endpoint": endpoint, "leases": previous, "status": "pending"}
    store.write(JOURNAL, pending)
    for record in previous:
        stop_lease(engine, store, record)
    records = []
    if endpoint:
        identifier = str(uuid.uuid4())
        record = {"version": 1, "id": identifier, "sessionID": session["id"],
                  "key": "State:/Network/Service/local.cofl.network-scenes.dns." + identifier + "/DNS",
                  "endpoint": endpoint, "domains": list(DOMAINS), "managerPID": session["managerPID"],
                  "managerStart": session["managerStart"], "appBundle": session["appBundle"]}
        records = [record]
        pending["leases"] = previous + records
        store.write(JOURNAL, pending)
        lease, ready = lease_paths(store, record)
        lease.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        engine.Store(lease.parent).write(lease.name, record)
        engine.admin([[str(HELPER), "--start", str(lease), str(ready)]])
        try:
            result = json.loads(ready.read_text())
            if result.get("id") != identifier or result.get("key") != record["key"] or result.get("status") != "ready":
                raise ValueError("DNS helper did not report ready")
            if not key_present(engine, record):
                raise ValueError("DNS configuration missing")
            wait_for_resolvers(engine, endpoint)
        except (OSError, ValueError, AttributeError) as error:
            raise DNSError("临时 DNS 尚未就绪，恢复记录已保留。" + str(error))
    store.write(JOURNAL, {"version": 1, "endpoint": endpoint, "leases": records, "status": "applied"})


def reconcile(engine, store):
    if not store.read(JOURNAL, {}).get("leases"):
        return {"changed": False, "message": "本次会话没有待维护的临时 DNS。"}
    import app_routing
    try:
        runtime = app_routing.Controller(engine.CLIENT_SETTINGS).request("/configs")
    except (app_routing.RoutingError, OSError, ValueError):
        return {"changed": False, "notice": "临时 DNS 维护暂时无法确认代理客户端的 TUN 状态。"}
    tun = runtime.get("tun") if isinstance(runtime, dict) else None
    if not isinstance(tun, dict) or type(tun.get("enable")) is not bool:
        return {"changed": False, "notice": "代理客户端未返回明确的 TUN 状态，临时 DNS 恢复记录已保留。"}
    if tun["enable"]:
        return {"changed": False, "message": "代理客户端 TUN 保持开启。"}
    sync(engine, store, None)
    return {"changed": True, "message": "检测到代理客户端 TUN 已关闭，已撤销本次会话的临时 DNS。"}
