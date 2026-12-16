#!/usr/bin/python3
"""Local network scene engine. JSON over stdio, macOS commands only."""
import argparse
import base64
import copy
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
import fcntl
from functools import lru_cache
import hashlib
import ipaddress
import http.client
import json
import os
from pathlib import Path
import re
import shlex
import signal
import socket
import ssl
import subprocess
import sys
import tempfile
import time
from urllib.parse import quote, urlencode, urlsplit
import uuid

sys.dont_write_bytecode = True
import network_dns


MAX_CHECKS = 12
CHECK_DEPENDENCIES = ("auto", "always", "company_vpn", "anheng_vpn", "wired", "internet")
VPN_ROLE_NAMES = {"company_vpn": "VPN", "anheng_vpn": "SecGateAccess"}
PROBE_TIMEOUT = 8
DEFAULT_CLIENT_SETTINGS = {"provider": "flclash", "host": "127.0.0.1", "httpPort": 7890,
                           "socksPort": 7890, "controller": "http://127.0.0.1:9090", "secret": "", "configPath": ""}
CLIENT_SETTINGS = copy.deepcopy(DEFAULT_CLIENT_SETTINGS)
ACTIVE_OPERATION = None
ADMIN_BRIDGE = None
BRIDGE_COMMANDS = {"apply", "restore", "default", "session-restore", "session-cleanup", "dns-reconcile",
                   "recovery-restore", "recovery-uninstall-prepare"}
ROUTING_COMMANDS = ("routing-status", "routing-apps", "routing-save", "routing-apply", "routing-reset",
                    "routing-connections", "routing-reconcile", "routing-suspend", "routing-resume",
                    "routing-launch-ghostty")
RECOVERY_COMMANDS = ("recovery-status", "recovery-restore", "recovery-uninstall-prepare", "recovery-resume", "recovery-acknowledge")
MUTATING_COMMANDS = {"client-save", "session-register", "session-restore", "session-cleanup", "dns-reconcile", "apply", "restore", "default",
                     *(command for command in ROUTING_COMMANDS if command not in ("routing-status", "routing-apps", "routing-connections"))}


def validate_client_settings(settings):
    if not isinstance(settings, dict):
        raise SceneError("代理客户端配置格式无效。")
    settings = {**DEFAULT_CLIENT_SETTINGS, **settings}
    if settings.get("provider") not in ("flclash", "clash", "manual"):
        raise SceneError("请选择代理客户端类型。")
    for key in ("host", "controller", "secret", "configPath"):
        if not isinstance(settings[key], str):
            raise SceneError("代理地址和接口令牌需要填写文本。")
    for key in ("httpPort", "socksPort"):
        if type(settings.get(key)) is not int or not 0 <= settings[key] <= 65535:
            raise SceneError("代理端口范围为 0 至 65535，0 表示关闭该类型。")
    if settings["provider"] == "flclash":
        return settings
    if settings.get("host") not in ("127.0.0.1", "localhost", "::1"):
        raise SceneError("本机代理地址需要填写 127.0.0.1、localhost 或 ::1。")
    if not settings["httpPort"] and not settings["socksPort"]:
        raise SceneError("请至少填写一个有效的代理端口。")
    if settings["provider"] == "clash":
        import app_routing
        try:
            app_routing.validate_controller(settings["controller"], settings["secret"])
        except app_routing.RoutingError as error:
            raise SceneError(str(error))
    return settings


def has_global_tun(routes):
    for line in routes.splitlines():
        parts = line.split()
        if len(parts) < 4 or not parts[3].startswith("utun") or "I" in parts[2]:
            continue
        if parts[0] == "default" or re.fullmatch(r"(?:0|128)(?:\.0){0,3}/1", parts[0]):
            return True
    return False


def check_urls(profile):
    return {} if profile.get("checks") is None else profile["checks"]


def check_settings(profile):
    checks = check_urls(profile)
    if not isinstance(checks, dict):
        raise SceneError("检测地址配置格式无效。")
    if len(checks) > MAX_CHECKS:
        raise SceneError("每个场景最多支持 {} 个检测地址。".format(MAX_CHECKS))
    result = {}
    for name, value in checks.items():
        settings = {"url": value} if isinstance(value, str) else value
        if not valid_label(name) or not isinstance(settings, dict):
            raise SceneError("请完整填写检测地址 " + str(name))
        settings = {"enabled": True, "dependency": "auto", **settings}
        try:
            if not isinstance(settings.get("url"), str):
                raise ValueError("检测地址无效")
            parse_check_url(settings["url"])
        except ValueError as error:
            raise SceneError("请检查检测地址「{}」，{}".format(name, error))
        if type(settings["enabled"]) is not bool or settings["dependency"] not in CHECK_DEPENDENCIES:
            raise SceneError("检测启用状态或网络依赖配置无效 " + name)
        result[name] = settings
    return result


def vpn_role_id(role, profile, state):
    bindings = profile.get("vpnBindings") or {}
    if role in bindings:
        return bindings[role]
    # Saved names bind the original service UUID even if macOS later renames it.
    saved = [service_id for service_id, name in (profile.get("vpnNames") or {}).items()
             if name == VPN_ROLE_NAMES[role]]
    if len(saved) == 1:
        return saved[0]
    current = [vpn["id"] for vpn in state.get("vpns", []) if vpn.get("name") == VPN_ROLE_NAMES[role]]
    return current[0] if len(current) == 1 else None


class SceneError(Exception):
    pass


def run(args, timeout=15, check=True):
    try:
        result = subprocess.run(args, capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        raise SceneError("命令超时 " + Path(args[0]).name)
    if check and result.returncode:
        raise SceneError((result.stderr or result.stdout).strip() or "命令执行失败")
    return result.stdout.strip()


def networksetup(*args):
    output = run(["/usr/sbin/networksetup", *args])
    if "Error:" in output or "AuthorizationCreate() failed" in output:
        raise SceneError(output)
    return output


def service_order():
    output = networksetup("-listnetworkserviceorder")
    services = []
    for line in output.splitlines():
        match = re.match(r"^\((?:\d+|\*)\) (.+)$", line)
        if match:
            services.append({"name": match[1], "device": ""})
        device = re.search(r"Device: ([^)]+)\)", line)
        if device and services:
            services[-1]["device"] = device[1]
            hardware = re.search(r"Hardware Port: (.*?), Device:", line)
            if hardware:
                services[-1]["hardwarePort"] = hardware[1]
    if not services:
        raise SceneError("未能读取网络服务，请确认络枢有权读取系统网络设置。")
    return services


def is_wifi(service):
    # The user can rename a service or name a wired adapter "Wi-Fi".
    return service.get("hardwarePort", service["name"]) in ("Wi-Fi", "AirPort")


def vpn_services():
    output = run(["/usr/sbin/scutil", "--nc", "list"])
    services = []
    for line in output.splitlines():
        match = re.search(r'\(([^)]+)\)\s+([A-Fa-f0-9-]{36})\s+.*?"([^"]+)"', line)
        if match:
            services.append({"id": match[2], "name": match[3], "status": match[1]})
    return services


EXTERNAL_MISSING = "未找到唯一匹配的外部隧道。请在客户端连接，并核对本机隧道 IPv4 地址后重新绑定。"
EXTERNAL_MISMATCH = "目标未通过绑定的外部隧道，请先在原客户端核对分流设置。"
EXTERNAL_VERIFIED = "已核对外部隧道的 IPv4 目标出口，不会代替客户端连接或添加隧道路由。"


def parse_external_tunnels(output):
    """Observe IPv4 point-to-point adapters. Interface numbers alone are recycled by macOS."""
    candidates = {}
    interface = ""
    for line in output.splitlines():
        if not line.startswith((" ", "\t")):
            header = re.match(r"^((?:utun|tun|ppp|ipsec)\d+):\s+flags=\w+<([^>]+)>", line)
            interface = header[1] if header and {"UP", "RUNNING"} <= set(header[2].split(",")) else ""
            continue
        if not interface:
            continue
        fields = line.split()
        if len(fields) < 2 or fields[0] != "inet":
            continue
        try:
            address = ipaddress.IPv4Address(fields[1])
        except ValueError:
            continue
        if address.is_loopback or address.is_link_local or address.is_multicast or address.is_reserved or int(address) < 2**24:
            continue
        candidates.setdefault(str(address), set()).add(interface)
    return [{"id": "external:" + address, "name": device + " · " + address,
             "interface": device, "status": "Connected"}
            for address, devices in sorted(candidates.items()) if len(devices) == 1 for device in devices]


def external_tunnels():
    try:
        return parse_external_tunnels(run(["/sbin/ifconfig", "-a"], timeout=3))
    except (SceneError, OSError, UnicodeError):
        return []


def external_interface(service_id, state):
    matches = [v["interface"] for v in state.get("externalTunnels", []) if
               v.get("id") == service_id and v.get("status") == "Connected" and v.get("interface")]
    if len(matches) != 1:
        raise SceneError(EXTERNAL_MISSING)
    return matches[0]


def verify_external_route(binding, state, host):
    device = external_interface(binding["id"], state)
    if device != binding["interface"]:
        raise SceneError(EXTERNAL_MISSING)
    if ":" in host or effective_route(host, timeout=2).get("interface") != device:
        raise SceneError(EXTERNAL_MISMATCH)


def verify_external_target(target, state):
    binding = target.get("externalRoute")
    if binding:
        for host in binding["hosts"]:
            verify_external_route(binding, state, host)


def vpn_status(service_id):
    output = run(["/usr/sbin/scutil", "--nc", "status", service_id])
    return output.splitlines()[0] if output else "Invalid"


def vpn_interface(service_id):
    return vpn_ipv4_state(service_id).get("InterfaceName", "")


def vpn_ipv4_state(service_id):
    result = subprocess.run(["/usr/sbin/scutil"], input="show State:/Network/Service/{}/IPv4\n".format(service_id),
                            text=True, capture_output=True, timeout=5)
    return dict(re.findall(r"^\s*(InterfaceName|ServerAddress)\s*:\s*(\S+)", result.stdout, re.MULTILINE))


def resolve_route_host(host):
    try:
        return [str(ipaddress.IPv4Address(host))]
    except ValueError:
        pass
    try:
        addresses = socket.getaddrinfo(host, None, family=socket.AF_INET, type=socket.SOCK_STREAM)
    except OSError:
        raise SceneError("路由主机域名解析失败，请检查当前 DNS " + host)
    result = sorted({item[4][0] for item in addresses})
    fake_ip_range = ipaddress.IPv4Network("198.18.0.0/15")
    if any(ipaddress.IPv4Address(address) in fake_ip_range for address in result):
        sys.dont_write_bytecode = True
        import app_routing
        try:
            controller = app_routing.Controller(CLIENT_SETTINGS)
            response = controller.request("/dns/query?" + urlencode({"name": host, "type": "A"}))
        except app_routing.RoutingError as error:
            raise SceneError("系统 DNS 返回 fake-IP，代理核心真实 DNS 查询失败 " + host + "，" + str(error))
        try:
            if not isinstance(response, dict) or response.get("Status") != 0:
                raise ValueError("DNS query failed")
            result = sorted({str(ipaddress.IPv4Address(str(record.get("data", "")).strip()))
                             for record in response.get("Answer", [])
                             if isinstance(record, dict) and record.get("type") == 1})
        except (ValueError, TypeError):
            raise SceneError("代理核心未返回有效的真实 IPv4 地址 " + host)
    if not result or any(ipaddress.IPv4Address(address) in fake_ip_range for address in result):
        raise SceneError("路由主机需要真实 IPv4 地址，请检查代理客户端 DNS 设置 " + host)
    return result


def valid_label(value):
    return isinstance(value, str) and bool(value.strip()) and not re.search(r"[\x00-\x1f\x7f]", value)


def valid_host(host, ipv6=False):
    if not isinstance(host, str) or not host or "%" in host:
        return False
    try:
        return ipaddress.ip_address(host).version == 4 or ipv6
    except ValueError:
        pass
    try:
        ascii_host = host.encode("idna").decode("ascii")
        if ascii_host.endswith("."):
            ascii_host = ascii_host[:-1]
    except UnicodeError:
        return False
    if len(ascii_host) > 253 or re.fullmatch(r"[0-9.]+", ascii_host):
        return False
    return all(re.fullmatch(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?", label)
               for label in ascii_host.split("."))


CORE_ERROR = "无法使用网络规则库，请检查安装或重新构建。"


def _core_path():
    directory = Path(__file__).resolve().parent
    if directory.name == "Resources" and directory.parent.name == "Contents":
        root = directory.parent / "Frameworks"
    elif directory.name == "macos" and directory.parent.name == "platforms":
        root = directory.parent.parent / "core/target/release"
    else:
        raise SceneError(CORE_ERROR)
    path = root / "libluoshift_core.dylib"
    if not path.is_file() or path.resolve() != path:
        raise SceneError(CORE_ERROR)
    return path


@lru_cache(maxsize=1)
def _rule_core():
    # Load lazily so a damaged library does not prevent independent recovery.
    try:
        import ctypes
        core = ctypes.CDLL(str(_core_path()))
        core.luoshift_abi_version.argtypes = []
        core.luoshift_abi_version.restype = ctypes.c_int32
        if core.luoshift_abi_version() != 1:
            raise SceneError(CORE_ERROR)
        core.luoshift_validate_target.argtypes = [ctypes.c_int32] * 4
        core.luoshift_validate_target.restype = ctypes.c_int32
        for plan in (core.luoshift_vpn_plan, core.luoshift_tun_plan):
            plan.argtypes = [ctypes.c_int32] * 2
            plan.restype = ctypes.c_int32
        core.luoshift_should_restore_vpn.argtypes = [ctypes.c_int32] * 3
        core.luoshift_should_restore_vpn.restype = ctypes.c_int32
        core.luoshift_probe_dependency.argtypes = [ctypes.c_int32] * 3
        core.luoshift_probe_dependency.restype = ctypes.c_int32
        return core
    except (ImportError, OSError, AttributeError) as error:
        raise SceneError(CORE_ERROR) from error


def parse_check_url(url):
    # Reject controls before urlsplit, which silently strips tabs and newlines.
    if not valid_label(url) or any(char.isspace() for char in url) or "\\" in url:
        raise ValueError("地址不能包含空白、控制字符或反斜杠。")
    try:
        parsed = urlsplit(url)
        port = parsed.port
    except ValueError:
        raise ValueError("请检查主机名和端口。")
    scheme = {"http": 1, "https": 2, "ssh": 3}.get(parsed.scheme, 0)
    # Only send normalized flags. The core never receives a URL or credentials.
    user = 0 if parsed.username is None else (2 if not parsed.username or "@" in parsed.username else 1)
    if port is None:
        port = 0 if parsed.netloc.endswith(":") else -1
    code = _rule_core().luoshift_validate_target(scheme, port, user, int(parsed.password is not None))
    if code == 1 or not valid_host(parsed.hostname, ipv6=True):
        raise ValueError("请填写完整的 HTTP、HTTPS 或 SSH 地址。")
    if code == 3:
        raise ValueError("请移除账号和密码，SSH 仅允许用户名。")
    if code == 2:
        raise ValueError("端口范围为 1 至 65535。")
    if code != 0:
        raise SceneError(CORE_ERROR)
    return parsed


def proxy_settings(service):
    result = {}
    for kind, getter in [("http", "-getwebproxy"), ("https", "-getsecurewebproxy"),
                         ("socks", "-getsocksfirewallproxy")]:
        values = dict(line.split(": ", 1) for line in networksetup(getter, service).splitlines() if ": " in line)
        result[kind] = {"enabled": values.get("Enabled") == "Yes",
                        "server": values.get("Server", ""),
                        "port": int(values.get("Port", "0") or 0),
                        "authenticated": values.get("Authenticated Proxy Enabled") in ("1", "Yes")}
    output = networksetup("-getautoproxyurl", service)
    values = dict(line.split(": ", 1) for line in output.splitlines() if ": " in line)
    result["pac"] = {"enabled": values.get("Enabled") == "Yes", "url": values.get("URL", "")}
    result["discovery"] = networksetup("-getproxyautodiscovery", service).endswith(": On")
    bypass = networksetup("-getproxybypassdomains", service)
    result["bypass"] = [] if bypass.startswith("There aren't any") else bypass.splitlines()
    return result


class Clash:
    def __init__(self, settings=None):
        import app_routing
        settings = validate_client_settings(settings or CLIENT_SETTINGS)
        try:
            self.controller = app_routing.Controller(settings)
        except app_routing.RoutingError as error:
            raise SceneError(str(error))
        except (ValueError, OSError):
            raise SceneError("无法读取代理客户端配置，请检查路径和读取权限。")
        self.url, self.secret = self.controller.url, self.controller.secret

    def request(self, method="GET", body=None):
        import app_routing
        try:
            return self.controller.request("/configs", method=method, body=body, timeout=4)
        except app_routing.RoutingError as error:
            raise SceneError(str(error))

    def state(self):
        config = self.request()
        try:
            mode = config["mode"].lower()
            tun = (config.get("tun") or {}).get("enable", False)
            port = int(config.get("mixed-port") or 0)
            if mode not in ("rule", "global", "direct") or type(tun) is not bool or not 0 <= port <= 65535:
                raise ValueError
            return {"mode": mode, "tun": tun, "port": port}
        except (AttributeError, TypeError, ValueError, KeyError, OverflowError):
            raise SceneError("代理控制接口返回了无效的模式或端口，请检查客户端兼容性。")

    def set_state(self, target):
        current = self.state()
        patch = {}
        if target.get("mode") in ("rule", "global", "direct") and target["mode"] != current["mode"]:
            patch["mode"] = target["mode"]
        if isinstance(target.get("tun"), bool) and target["tun"] != current["tun"]:
            patch["tun"] = {"enable": target["tun"]}
        if patch:
            self.request("PATCH", patch)
        for _ in range(12):
            observed = self.state()
            if all(observed[k] == v for k, v in target.items() if k in ("mode", "tun")):
                return
            time.sleep(0.4)
        raise SceneError("代理客户端未保持目标模式，客户端可能重新加载了设置。")


def exact_route(host, table=None):
    output = table if table is not None else run(["/usr/sbin/netstat", "-rn", "-f", "inet"])
    for line in output.splitlines():
        parts = line.split()
        if len(parts) >= 4 and parts[0] in (host, host + "/32") and "H" in parts[2] and ("G" in parts[2] or "S" in parts[2]):
            gateway = parts[1] if "G" in parts[2] else None
            return {"gateway": gateway, "interface": parts[3]}
    return None


def effective_route(host, timeout=15):
    family = ["-inet6"] if ":" in host else []
    output = run(["/sbin/route", "-n", "get", *family, host], timeout=timeout)
    return dict((k.strip(), v.strip()) for line in output.splitlines() if ":" in line for k, v in [line.split(":", 1)])


def manages_company_route(profile):
    # Older profiles may predate the switch. Never infer an address on their behalf.
    return profile.get("companyRoute", bool(profile.get("companyHost")))


def validate_route_ip(value, label):
    try:
        if isinstance(value, str):
            address = ipaddress.IPv4Address(value)
            if not (address.is_multicast or address.is_loopback or address.is_unspecified
                    or value == "255.255.255.255"):
                return
    except ValueError:
        pass
    raise SceneError(label + "需要填写有效的单播 IPv4 地址。")


def validate_proxy_snapshot(saved):
    """Reject incomplete snapshots before a VPN can be switched or a helper invoked."""
    if not isinstance(saved, dict):
        raise SceneError("已记录的系统代理格式无效，请重新记录当前配置。")
    for service, proxy in saved.items():
        try:
            if (not valid_label(service) or type(proxy["discovery"]) is not bool
                    or not isinstance(proxy["bypass"], list)
                    or any(not valid_label(item) for item in proxy["bypass"])):
                raise ValueError
            for kind in ("http", "https", "socks"):
                endpoint = proxy[kind]
                if (type(endpoint["enabled"]) is not bool or type(endpoint["authenticated"]) is not bool
                        or type(endpoint["port"]) is not int or not 0 <= endpoint["port"] <= 65535
                        or not isinstance(endpoint["server"], str)
                        or (endpoint["enabled"] and (not valid_label(endpoint["server"]) or not endpoint["port"]))):
                    raise ValueError
            pac = proxy["pac"]
            if (type(pac["enabled"]) is not bool or not isinstance(pac["url"], str)
                    or (pac["enabled"] and not valid_label(pac["url"]))):
                raise ValueError
        except (KeyError, TypeError, ValueError):
            raise SceneError("已记录的系统代理信息不完整，请重新记录当前配置。")


def validate_profile(profile):
    if not isinstance(profile, dict) or not valid_label(profile.get("name")):
        raise SceneError("请填写有效的单行场景名称。")
    for key in ("dedicated", "wifiFirst", "companyRoute", "protectDNS", "defaultNetwork"):
        if (key in ("dedicated", "wifiFirst") or key in profile) and type(profile.get(key)) is not bool:
            raise SceneError("请检查专网、无线网络及 DNS 开关设置。")
    for key, label, required in (("host", "专网目标", profile["dedicated"]),
                                 ("gateway", "专网网关", profile["dedicated"]),
                                 ("companyHost", "主 VPN 目标", manages_company_route(profile))):
        if required or profile.get(key, "") != "":
            validate_route_ip(profile.get(key), label)
    if profile.get("host") and profile["host"] == profile.get("gateway"):
        raise SceneError("目标地址与网关应分别填写。")
    if profile.get("proxy") not in ("keep", "off", "flclash", "saved"):
        raise SceneError("代理模式无效。")
    if profile.get("tun") not in ("keep", "on", "off"):
        raise SceneError("TUN 模式无效。")
    if profile.get("clashMode") not in ("keep", "rule", "global", "direct"):
        raise SceneError("代理规则模式无效。")
    for key in ("vpns", "vpnActionsByName"):
        actions = profile.get(key, {})
        if not isinstance(actions, dict) or any(not valid_label(name) or action not in ("keep", "on", "off")
                                                for name, action in actions.items()):
            raise SceneError("VPN 动作配置无效。")
    names = profile.get("vpnNames", {})
    if not isinstance(names, dict) or any(not valid_label(key) or not valid_label(name) for key, name in names.items()):
        raise SceneError("VPN 服务名称配置无效。")
    validate_proxy_snapshot(profile.get("savedProxies", {}))
    check_settings(profile)
    bindings = profile.get("vpnBindings", {})
    if not isinstance(bindings, dict) or any(role not in VPN_ROLE_NAMES or not valid_label(service_id)
                                             for role, service_id in bindings.items()):
        raise SceneError("VPN 检测依赖配置无效。")
    for key in ("companyExtraHosts", "dedicatedExtraHosts"):
        extra_hosts = profile.get(key)
        if extra_hosts is not None and not isinstance(extra_hosts, list):
            raise SceneError("额外主机配置格式无效。")
        for host in extra_hosts or []:
            if not valid_host(host):
                raise SceneError("额外主机应填写 IPv4 地址或域名，不含协议、端口和路径。")
    return profile


def inspect(all_proxies=False, client_settings=None, *, include_vpns=True):
    services = service_order()
    proxies = {}
    for service in services:
        if service["device"].startswith("en"):
            info = networksetup("-getinfo", service["name"])
            service["active"] = interface_active(info, service["device"])
            service["info"] = info
            if service["active"] or all_proxies:
                proxies[service["name"]] = proxy_settings(service["name"])
    try:
        clash = Clash(client_settings).state()
    except SceneError:
        clash = None
    return {"services": services, "proxies": proxies, "vpns": vpn_services() if include_vpns else [], "clash": clash,
            "externalTunnels": external_tunnels(),
            "routes": run(["/usr/sbin/netstat", "-rn", "-f", "inet"])}


def interface_active(info, device):
    ipv4 = re.search(r"^IP address:\s*(\S+)", info, re.MULTILINE)
    if not ipv4:
        return False
    try:
        address = ipaddress.IPv4Address(ipv4[1])
    except ValueError:
        return False
    if address.is_unspecified:
        return False
    output = run(["/sbin/ifconfig", device], check=False)
    return bool(re.search(r"^\s*status: active$", output, re.MULTILINE))


def profile_template(name, state, proxy="keep", vpn_name=None, exclusive=False):
    return {"id": str(uuid.uuid4()), "name": name,
            "host": "", "gateway": "", "dedicated": False,
            "wifiFirst": False, "proxy": proxy, "tun": "keep", "clashMode": "keep",
            "companyHost": "", "companyRoute": False, "protectDNS": False,
            "companyExtraHosts": [], "dedicatedExtraHosts": [],
            "vpns": {vpn["id"]: "on" if vpn["name"] == vpn_name else ("off" if exclusive else "keep") for vpn in state["vpns"]},
            "vpnNames": {vpn["id"]: vpn["name"] for vpn in state["vpns"]},
            "vpnBindings": {}, "savedProxies": {}, "checks": {}}


def capture_profile(name, state):
    profile = profile_template(name, state)
    if any(vpn["status"] not in ("Connected", "Disconnected") for vpn in state["vpns"]):
        raise SceneError("有 VPN 正在连接或断开，请待其稳定后保存场景。")
    profile.update({"proxy": "saved", "savedProxies": copy.deepcopy(state["proxies"]),
                    "vpns": {vpn["id"]: "on" if vpn["status"] == "Connected" else "off" for vpn in state["vpns"]}})
    if state["clash"]:
        profile["tun"] = "on" if state["clash"]["tun"] else "off"
        profile["clashMode"] = state["clash"]["mode"]
    else:
        profile["tun"] = "keep"
        profile["clashMode"] = "keep"
    return profile


def target_proxies(profile, state):
    mode = profile["proxy"]
    if mode == "keep":
        return {}
    if mode == "saved":
        missing = set(profile.get("savedProxies", {})) - set(state["proxies"])
        if missing:
            raise SceneError("保存的网络接口当前未连接 " + "、".join(sorted(missing)))
        return copy.deepcopy(profile.get("savedProxies", {}))
    target = copy.deepcopy(state["proxies"])
    if mode == "flclash":
        if not target:
            raise SceneError("没有可用的网络接口，请先连接网络再启用系统代理。")
        settings = CLIENT_SETTINGS
        if settings["provider"] == "flclash":
            if not state["clash"] or not 0 < state["clash"]["port"] < 65536:
                raise SceneError("FlClash 尚未启动或 mixed-port 不可用，请先启动客户端。")
            host, http_port, socks_port = "127.0.0.1", state["clash"]["port"], state["clash"]["port"]
        else:
            host, http_port, socks_port = settings["host"], settings["httpPort"], settings["socksPort"]
            for port in {http_port, socks_port} - {0}:
                try:
                    with socket.create_connection((host, port), timeout=2):
                        pass
                except OSError:
                    raise SceneError("本机代理端口无法连接，请启动客户端并核对端口 {}:{}".format(host, port))
    for values in target.values():
        if mode == "flclash":
            for kind in ("http", "https", "socks"):
                port = socks_port if kind == "socks" else http_port
                if port:
                    values[kind] = {"enabled": True, "server": host, "port": port, "authenticated": False}
                else:
                    values[kind]["enabled"] = False
            # A reachability check should not grant its target a permanent proxy exception.
            bypass_hosts = []
            if profile["dedicated"]:
                bypass_hosts.extend([profile["host"], *(profile.get("dedicatedExtraHosts") or [])])
            if manages_company_route(profile):
                bypass_hosts.extend([profile["companyHost"], *(profile.get("companyExtraHosts") or [])])
            for name, check in sorted(check_settings(profile).items()):
                if check["enabled"] and probe_dependency(check, profile, name) in ("wired", *VPN_ROLE_NAMES):
                    bypass_hosts.append(parse_check_url(check["url"]).hostname)
            for host in bypass_hosts:
                if host and host not in values["bypass"]:
                    values["bypass"].append(host)
        else:
            for kind in ("http", "https", "socks"):
                values[kind]["enabled"] = False
        values["pac"]["enabled"] = False
        values["discovery"] = False
    return target


def should_restore_vpn(automatic, original, current):
    # Recovery must still work if the app was damaged or the library was removed.
    # Enforce the no-login rule even in that fallback.
    if original == current:
        return False
    try:
        result = _rule_core().luoshift_should_restore_vpn(int(automatic), int(original), int(current))
    except SceneError:
        return not (automatic and original)
    return result == 1 and not (automatic and original)


def switch_plan(action, current, *, tun=False):
    request = {"keep": 0, "off": 1, "on": 2}.get(action, -1)
    plan = _rule_core().luoshift_tun_plan if tun else _rule_core().luoshift_vpn_plan
    result = plan(request, int(current))
    if result not in (0, 1, 2, 3, 6, 7):
        raise SceneError(CORE_ERROR)
    return bool(result & 1), bool(result & 2)


def desired_state(profile, state):
    validate_profile(profile)
    profile = resolve_preset_vpns(profile, state)
    available = {vpn["id"]: vpn for vpn in state["vpns"]}
    for service_id, action in profile.get("vpns", {}).items():
        if action == "on" and service_id not in available:
            name = profile.get("vpnNames", {}).get(service_id, service_id)
            raise SceneError("场景要求连接的 VPN 服务已不存在，请重新选择 " + name)
    intents = {key: switch_plan(profile.get("vpns", {}).get(key, "keep"), vpn["status"] == "Connected")
               for key, vpn in available.items()}
    managed_ids = sorted(key for key, (_, managed) in intents.items() if managed)
    if any(available[key]["status"] not in ("Connected", "Disconnected") for key in managed_ids):
        raise SceneError("VPN 正在连接或断开，请等待完成后重试。")
    order = [s["name"] for s in state["services"]]
    if profile["wifiFirst"]:
        wifi = [s["name"] for s in state["services"] if is_wifi(s)]
        if not wifi:
            raise SceneError("未找到无线网络接口，请检查 Wi-Fi 服务或关闭 Wi-Fi 优先。")
        order = wifi + [name for name in order if name not in wifi]
    clash = {}
    controlled = CLIENT_SETTINGS["provider"] != "manual"
    if controlled and profile["tun"] == "off" and not state["clash"] and has_global_tun(state.get("routes", "")):
        raise SceneError("检测到 TUN 默认路由，但代理控制接口不可用。请检查客户端接口后重试。")
    if controlled and profile["tun"] != "keep":
        if profile["tun"] == "on" and not state["clash"]:
            raise SceneError("请先启动代理客户端并连接控制接口，再启用 TUN 场景。")
        if state["clash"]:
            clash["tun"], _ = switch_plan(profile["tun"], bool(state["clash"].get("tun")), tun=True)
    if controlled and profile["clashMode"] != "keep":
        if not state["clash"]:
            raise SceneError("代理控制接口当前不可用，请先启动客户端，或将代理规则模式设为保持。")
        clash["mode"] = profile["clashMode"]
    gateway_route = effective_route(profile["gateway"]) if profile["dedicated"] else {}
    dedicated_interface = gateway_route.get("interface", "")
    if profile["dedicated"]:
        wired = [s for s in state["services"] if s["device"] == dedicated_interface and s.get("active")]
        if not wired or dedicated_interface.startswith("utun"):
            raise SceneError("专网网关当前未走已连接的有线接口，请先连接有线网络。")
        if is_wifi(wired[0]):
            raise SceneError("专网网关当前指向 Wi-Fi，请先检查两个网络是否使用了重叠网段。")
    vpn_targets = {key: target for key, (target, _) in intents.items()}
    extra_routes = []
    wired_hosts = set()
    if profile["dedicated"]:
        wired_hosts.add(profile["host"])
        for hostname in profile.get("dedicatedExtraHosts") or []:
            for host in resolve_route_host(hostname):
                validate_route_ip(host, "额外专网目标")
                if host == profile["gateway"]:
                    raise SceneError("额外专网目标不能指向网关自身。")
                if host not in wired_hosts:
                    extra_routes.append({"host": host, "scope": "wired", "route": {"gateway": profile["gateway"], "interface": dedicated_interface}})
                    wired_hosts.add(host)
    company_id = vpn_role_id("company_vpn", profile, state)
    company_vpn = next((vpn for vpn in state["vpns"] if vpn["id"] == company_id), None)
    company_route = manages_company_route(profile)
    external = None
    if company_route and company_id and company_id.startswith("external:"):
        external = {"id": company_id, "interface": external_interface(company_id, state), "hosts": []}
    if company_route and company_vpn and company_vpn["status"] not in ("Connected", "Disconnected"):
        raise SceneError("VPN 正在连接或断开，请等待完成后重试。")
    if company_route and not (company_vpn or external):
        raise SceneError("主 VPN 路由未找到对应服务，请重新绑定 VPN，或关闭主 VPN 路由。")
    if company_route and (external or vpn_targets[company_vpn["id"]]):
        hosts = [profile["companyHost"]]
        for hostname in profile.get("companyExtraHosts") or []:
            hosts.extend(resolve_route_host(hostname))
        endpoint = None if external else vpn_ipv4_state(company_vpn["id"]).get("ServerAddress")
        interface = external["interface"] if external else vpn_interface(company_vpn["id"])
        for host in dict.fromkeys(hosts):
            validate_route_ip(host, "主 VPN 目标")
            if host in wired_hosts:
                raise SceneError("该地址同时配置了主 VPN 和有线专网出口，请选择一个出口 " + host)
            if external:
                verify_external_route(external, state, host)
                external["hosts"].append(host)
                continue
            if host == endpoint:
                raise SceneError("主 VPN 业务地址与 VPN 入口重叠，需要按端口单独处理 " + host)
            extra_routes.append({"host": host, "scope": "company", "vpnID": company_vpn["id"],
                                 "route": {"gateway": None, "interface": interface}})
    tun_enabled = clash.get("tun", bool((state.get("clash") or {}).get("tun")))
    dns_required = profile.get("protectDNS", True) and controlled and tun_enabled and any(vpn_targets.values())
    return {"host": profile.get("host", ""), "route": {"gateway": profile["gateway"], "interface": dedicated_interface} if profile["dedicated"] else None,
            "manageRoute": profile["dedicated"], "order": order, "clash": clash,
            "proxies": target_proxies(profile, state),
            "externalRoute": external, "managedVPNs": managed_ids,
            "vpns": vpn_targets, "extraRoutes": extra_routes, "allProxies": profile.get("defaultNetwork", False),
            "clientSettings": copy.deepcopy(CLIENT_SETTINGS),
            "managedScopes": (["wired"] if profile["dedicated"] else []) + (["company"] if (company_route and not external) or profile.get("defaultNetwork") else []),
            "companyConnected": bool(external or (company_vpn and vpn_targets[company_vpn["id"]])), "dnsRequired": dns_required}


def default_profile(state):
    profile = profile_template("默认网络", state, proxy="off", exclusive=True)
    profile.update({"defaultNetwork": True, "tun": "off",
                    "wifiFirst": any(is_wifi(service) for service in state["services"])})
    return profile


def initial_profiles(state):
    direct = profile_template("直连上网", state, proxy="off")
    direct["tun"] = "off"
    return [profile_template("日常网络", state), direct, profile_template("本机代理", state, proxy="flclash")]


def resolve_preset_vpns(profile, state):
    profile = copy.deepcopy(profile)
    for name, action in profile.get("vpnActionsByName", {}).items():
        # An explicit saved service/action takes precedence over a preset intent.
        if any(saved_name == name and service_id in profile.get("vpns", {})
               for service_id, saved_name in profile.get("vpnNames", {}).items()):
            continue
        matches = [vpn for vpn in state["vpns"] if vpn["name"] == name]
        if len(matches) == 1:
            service_id = matches[0]["id"]
            profile.setdefault("vpns", {}).setdefault(service_id, action)
            profile.setdefault("vpnNames", {})[service_id] = name
        elif action == "on":
            raise SceneError("场景要求连接的 VPN 尚未唯一配置，请在网络设置中配置或调整场景 " + name)
    return profile


def managed_routes(target):
    routes = list(target.get("extraRoutes", []))
    if target["manageRoute"]:
        routes.insert(0, {"host": target["host"], "route": target["route"], "scope": "wired"})
    return routes


def reconcile_routes(target, registry):
    next_registry = copy.deepcopy(registry)
    requested = {route["host"]: route for route in managed_routes(target)}
    for host, record in registry.items():
        if host in requested or record["scope"] not in target.get("managedScopes", []):
            continue
        current = exact_route(host)
        if current == record["applied"]:
            original = record["before"]
            if record["scope"] == "company" and not target["companyConnected"] and original and original["interface"].startswith("ppp"):
                original = None
            target["extraRoutes"].append({"host": host, "route": original, "retired": True})
        next_registry.pop(host, None)
    for host, route in requested.items():
        if route["route"] is None:
            next_registry.pop(host, None)
            continue
        current = exact_route(host)
        previous = registry.get(host)
        original = previous["before"] if previous and current == previous["applied"] else current
        next_registry[host] = {"scope": route.get("scope", "company"), "before": original,
                               "applied": copy.deepcopy(route["route"])}
    return next_registry


def update_registry_interfaces(registry, target):
    result = copy.deepcopy(registry)
    for route in managed_routes(target):
        if route["host"] in result and not route.get("retired"):
            result[route["host"]]["applied"] = copy.deepcopy(route["route"])
    return result


def proxy_commands(service, current, target):
    if current == target:
        return []
    for kind in ("http", "https", "socks"):
        before, after = current[kind], target[kind]
        if before == after:
            continue
        endpoint_changed = (before["server"], before["port"], before["authenticated"]) != (after["server"], after["port"], after["authenticated"])
        if endpoint_changed:
            if before["authenticated"] or after["authenticated"]:
                raise SceneError("网络服务使用带认证的代理，无法无损保存密码，请将代理选为保持。")
            if after["enabled"] and not (after["server"] and 0 < after["port"] < 65536):
                raise SceneError("代理服务器地址或端口为空。")
    helper = Path(__file__).resolve().parent.parent / "MacOS/NetworkScenes"
    encoded = base64.b64encode(json.dumps({service: target}).encode()).decode()
    return [[str(helper), "--apply-proxies", encoded]]


def capture_proxy_preferences(helper, service_names):
    encoded = base64.b64encode(json.dumps(service_names).encode()).decode()
    return run([str(helper), "--capture-proxies", encoded])


def system_commands(target, state):
    commands = []
    if target["order"] != [s["name"] for s in state["services"]]:
        commands.append(["/usr/sbin/networksetup", "-ordernetworkservices", *target["order"]])
    for name, proxy in target["proxies"].items():
        if name not in state["proxies"]:
            raise SceneError("网络服务当前未连接 " + name)
        commands.extend(proxy_commands(name, state["proxies"][name], proxy))
    for route in managed_routes(target):
        before, after = exact_route(route["host"]), route["route"]
        if before != after:
            if after:
                command = "change" if before else "add"
                destination = [after["gateway"]] if after["gateway"] else ["-interface", after["interface"] or "<VPN接口>"]
                commands.append(["/sbin/route", "-n", command, "-host", route["host"], *destination])
            elif before:
                commands.append(["/sbin/route", "-n", "delete", "-host", route["host"]])
    return commands


class AdminBridge:
    """Private, one-process request/reply channel. The Swift host validates and submits the batch."""
    ERROR = "网络授权服务执行失败。请刷新网络状态，核对设置后重试。"
    DENIED = "网络授权服务拒绝此操作。请检查网络配置与应用完整性。"
    UNCERTAIN = "无法确认系统修改结果。已停止重复执行，请在恢复工具中核验。"
    CANCELLED = "已取消管理员授权。"

    def __init__(self, token, reader, writer):
        self.token, self.reader, self.writer = token, reader, writer
        self.sequence = 0
        self.blocked = None
        self.fallback = False

    def submit(self, commands):
        if self.blocked:
            raise SceneError(self.blocked)
        if self.fallback:
            return False
        self.sequence += 1
        identifier = self.token + "." + str(self.sequence)
        if (self.sequence > 8 or not 1 <= len(commands) <= 1024 or
                any(not isinstance(row, list) or not 1 <= len(row) <= 258 or
                    not all(isinstance(arg, str) and arg and "\x00" not in arg for arg in row)
                    for row in commands)):
            self.blocked = self.DENIED
            raise SceneError(self.blocked)
        packet = json.dumps({"admin": identifier, "commands": commands},
                            ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        if len(packet) > 1024 * 1024:
            self.blocked = self.DENIED
            raise SceneError(self.blocked)
        # An interrupted pipe is not evidence that the system change was refused.
        # Leave the operation journal pending unless the host gives a definite reply.
        mark_operation(systemWritePending=True)
        self.blocked = self.UNCERTAIN
        try:
            self.writer.write(packet + b"\n")
            self.writer.flush()
            line = self.reader.readline(257)
            if len(line) > 256 or not line.endswith(b"\n"):
                raise ValueError()
            reply = json.loads(line)
            if (not isinstance(reply, dict) or set(reply) != {"admin", "status"} or
                    reply["admin"] != identifier or reply["status"] not in
                    ("applied", "unavailable", "cancelled", "rejected", "failed")):
                raise ValueError()
        except (ValueError, OSError):
            raise SceneError(self.UNCERTAIN) from None
        mark_operation(systemWritePending=False)
        self.blocked = None
        status = reply["status"]
        if status == "applied":
            return True
        # Never mix two privilege mechanisms after an earlier service submission.
        if status == "unavailable" and self.sequence == 1:
            self.fallback = True
            return False
        if status in ("cancelled", "rejected"):
            self.blocked = self.CANCELLED if status == "cancelled" else self.DENIED
            raise SceneError(self.blocked)
        raise SceneError(self.ERROR)


def admin(commands):
    if not commands:
        return
    if ADMIN_BRIDGE and ADMIN_BRIDGE.submit(commands):
        return
    # Every argument is shell-quoted. No arbitrary profile shell snippets are accepted.
    script = "set -e\n" + "\n".join(shlex.join(command) for command in commands)
    literal = script.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")
    mark_operation(systemWritePending=True)
    try:
        result = subprocess.run(["/usr/bin/osascript", "-"],
                                input='do shell script "' + literal + '" with administrator privileges',
                                text=True, capture_output=True, timeout=180)
    except OSError:
        mark_operation(systemWritePending=False)
        raise
    mark_operation(systemWritePending=False)
    if result.returncode:
        if "-128" in result.stderr or "-60006" in result.stderr:
            if ADMIN_BRIDGE:
                ADMIN_BRIDGE.blocked = AdminBridge.CANCELLED
            raise SceneError(AdminBridge.CANCELLED)
        raise SceneError(result.stderr.strip() or "系统网络设置执行失败。")


def switch_vpn(service_id, connected):
    expected = "Connected" if connected else "Disconnected"
    if vpn_status(service_id) == expected:
        return
    if connected:
        service = next((vpn for vpn in vpn_services() if vpn["id"] == service_id), None)
        if service and service["name"] == "SecGateAccess":
            run(["/usr/bin/open", "-b", "com.qianxin.SecAccessMacOS"])
    run(["/usr/sbin/scutil", "--nc", "start" if connected else "stop", service_id])
    deadline = time.monotonic() + (45 if connected else 18)
    while time.monotonic() < deadline:
        status = vpn_status(service_id)
        if status == expected:
            return
        time.sleep(0.8)
    raise SceneError("VPN 未达到目标状态。请打开对应客户端完成登录或验证码，然后重试。")


def managed_vpns(target):
    # Older undo snapshots predate explicit keep semantics and own all entries.
    ids = target.get("managedVPNs", target["vpns"])
    return {key: target["vpns"][key] for key in ids}


def snapshot(target, state):
    # This private snapshot can contain a controller secret. Keep it out of plan/status responses.
    return {"host": target["host"], "manageRoute": target["manageRoute"],
            "route": exact_route(target["host"]) if target["manageRoute"] else None,
            "order": [s["name"] for s in state["services"]],
            "proxies": {name: state["proxies"][name] for name in target["proxies"]},
            "clash": {key: state["clash"][key] for key in target["clash"]} if state["clash"] else {},
            "extraRoutes": [{"host": route["host"], "route": exact_route(route["host"])} for route in target.get("extraRoutes", [])],
            "allProxies": target.get("allProxies", False),
            "clientSettings": copy.deepcopy(target.get("clientSettings", CLIENT_SETTINGS)),
            "managedVPNs": sorted(managed_vpns(target)),
            "vpns": {vpn["id"]: vpn["status"] == "Connected" for vpn in state["vpns"] if vpn["id"] in target["vpns"]}}


def verify(target, *, include_vpns=True):
    current = inspect(all_proxies=target.get("allProxies", False), client_settings=target.get("clientSettings"),
                      include_vpns=include_vpns)
    verify_external_target(target, current)
    if target["order"] != [s["name"] for s in current["services"]]:
        raise SceneError("网络服务顺序被其他程序更改。")
    for key, value in target["clash"].items():
        if not current["clash"] or current["clash"].get(key) != value:
            raise SceneError("代理设置未保持，请检查客户端是否自动重载。")
    for name, value in target["proxies"].items():
        if current["proxies"].get(name) != value:
            raise SceneError("系统代理设置未保持，请检查 VPN 或代理客户端是否重新设置代理。")
    for service_id, connected in managed_vpns(target).items():
        if vpn_status(service_id) != ("Connected" if connected else "Disconnected"):
            raise SceneError("VPN 连接状态发生变化，请检查客户端。")
    for managed in managed_routes(target):
        observed = exact_route(managed["host"])
        if observed != managed["route"]:
            raise SceneError("专网主机路由未保持，请检查 VPN 推送的路由。")
        if managed["route"]:
            route = effective_route(managed["host"])
            expected = managed["route"]
            if route.get("interface") != expected["interface"] or (expected["gateway"] and route.get("gateway") != expected["gateway"]):
                raise SceneError("业务目标实际出口不符合场景设置 " + managed["host"])
    return current


def apply_target(target, before_system=None):
    current = inspect(all_proxies=target.get("allProxies", False), client_settings=target.get("clientSettings"))
    verify_external_target(target, current)
    active_devices = {service["device"] for service in current["services"] if service.get("active")}
    for route in managed_routes(target):
        interface = (route["route"] or {}).get("interface", "")
        if interface and not interface.startswith(("ppp", "utun")) and interface not in active_devices:
            raise SceneError("该路由需要已连接的网络接口，请接入后重试 " + interface)
    for service_id, connected in managed_vpns(target).items():
        if not connected:
            switch_vpn(service_id, False)
    if target["clash"]:
        Clash(target.get("clientSettings")).set_state(target["clash"])
    for service_id, connected in managed_vpns(target).items():
        if connected:
            switch_vpn(service_id, True)
    # Re-read after VPN/TUN changes because both may modify the routing table or proxies.
    state = inspect(all_proxies=target.get("allProxies", False), client_settings=target.get("clientSettings"))
    verify_external_target(target, state)
    for managed in target.get("extraRoutes", []):
        if managed.get("vpnID") and managed["route"]:
            interface = vpn_interface(managed["vpnID"])
            if not interface:
                raise SceneError("主 VPN 已连接但尚未提供 IPv4 接口。")
            endpoint = vpn_ipv4_state(managed["vpnID"]).get("ServerAddress")
            if managed["host"] == endpoint:
                raise SceneError("主 VPN 业务地址与 VPN 入口重叠，已停止修改主机路由。")
            managed["route"]["interface"] = interface
    if before_system:
        before_system(target)
    admin(system_commands(target, state))
    time.sleep(1)
    return verify(target)


def plan(profile, state, registry=None):
    target = desired_state(profile, state)
    if target.get("externalRoute") and set(target["externalRoute"]["hosts"]).intersection(registry or {}):
        raise SceneError("目标仍有关联的受管路由，请先恢复原网络，再核对外部隧道。")
    next_registry = reconcile_routes(target, registry or {})
    commands = system_commands(target, state)
    changes = []
    for vpn in state["vpns"]:
        if vpn["id"] in target["vpns"]:
            want = target["vpns"][vpn["id"]]
            if want != (vpn["status"] == "Connected"):
                changes.append(("连接 " if want else "断开 ") + vpn["name"])
    for key, value in target["clash"].items():
        if not state["clash"] or state["clash"].get(key) != value:
            changes.append("代理客户端 " + ("TUN " + ("开启" if value else "关闭") if key == "tun" else "模式 " + str(value)))
    if target["order"] != [s["name"] for s in state["services"]]:
        changes.append("网络服务优先顺序\n" + " → ".join(target["order"]))
    for name, proxy in target["proxies"].items():
        if proxy != state["proxies"][name]:
            enabled = []
            for kind in ("http", "https", "socks"):
                endpoint = proxy[kind]
                if endpoint["enabled"]:
                    host = endpoint["server"]
                    enabled.append("{} {}:{}".format(kind.upper(), "[" + host + "]" if ":" in host else host, endpoint["port"]))
            details = ["、".join(enabled) if enabled else "关闭手动代理"]
            previous = state["proxies"][name]
            if proxy["pac"] != previous["pac"]:
                details.append("启用 PAC" if proxy["pac"]["enabled"] else "关闭 PAC")
            if proxy["discovery"] != previous["discovery"]:
                details.append("启用自动发现" if proxy["discovery"] else "关闭自动发现")
            if proxy["bypass"] != previous["bypass"]:
                details.append("更新绕过列表至 {} 项".format(len(proxy["bypass"])))
            changes.append(name + " 系统代理\n" + "，".join(details))
    for route in managed_routes(target):
        if exact_route(route["host"]) != route["route"]:
            after = route["route"]
            if after:
                destination = after["gateway"] or (after["interface"] or "主 VPN 接口（连接后识别）")
                changes.append("业务主机路由（所有端口）\n" + route["host"] + " → " + destination)
            else:
                changes.append("移除已管理的主机路由 " + route["host"])
    return {"target": target, "changes": changes, "needsAdmin": bool(commands), "routeRegistry": next_registry}


def prepare_switch(profile, state, store, registry):
    """Build the same consent summary in preview and under the writer lock."""
    result = plan(profile, state, registry)
    target = result["target"]
    endpoint = network_dns.target_endpoint(target, store)
    previous_dns = network_dns.snapshot(store)
    if endpoint and endpoint != previous_dns:
        result["changes"].append("启用 ChatGPT / OpenAI 临时专用 DNS，应用会话结束时自动撤销。")
        result["needsAdmin"] = True
    elif not endpoint and previous_dns:
        result["changes"].append("撤销本次会话的 ChatGPT / OpenAI 临时专用 DNS。")

    flags = routing_flags(store)
    action = None
    if flags["enabled"]:
        suspend = (profile.get("defaultNetwork") or profile["clashMode"] in ("global", "direct")
                   or (profile["proxy"] == "off" and profile["tun"] == "off"))
        mode = target["clash"].get("mode", (state.get("clash") or {}).get("mode"))
        if suspend and not flags["suspended"]:
            action = "suspend"
            result["changes"].append("暂停应用分流，保留已有规则。")
        elif not suspend and flags["suspended"] and profile["proxy"] == "flclash" and mode == "rule":
            action = "resume"
            result["changes"].append("恢复已保存的应用分流规则。")
    result["changed"] = bool(result["changes"])
    notices = []
    if target.get("dnsNote"):
        notices.append(target["dnsNote"])
    if CLIENT_SETTINGS["provider"] == "manual" and (profile["tun"] != "keep" or profile["clashMode"] != "keep"):
        notices.append("通用系统代理无法切换客户端 TUN 或规则模式，请在代理客户端中确认。")
    if target.get("externalRoute"):
        notices.append(EXTERNAL_VERIFIED)
    if manages_company_route(profile) and not target["companyConnected"]:
        notices.append("主 VPN 将保持断开，暂不添加主 VPN 路由。")
    if notices:
        result["notice"] = "".join(notices)

    # Bind consent to intentional settings and their actual effects. Ignore unrelated
    # kernel counters, full route tables, and the order of dictionary iteration.
    summary = copy.deepcopy(target)
    summary["clientSettings"].pop("secret", None)
    summary["extraRoutes"].sort(key=lambda item: item["host"])
    evidence = {"profile": profile, "target": summary, "changes": sorted(result["changes"]),
                "needsAdmin": result["needsAdmin"], "endpoint": endpoint, "previousDNS": previous_dns,
                "proxiesBefore": {name: state["proxies"][name] for name in target["proxies"]},
                "clashBefore": state.get("clash") if target["clash"] else None,
                "orderBefore": [item["name"] for item in state["services"]] if profile["wifiFirst"] else None}
    result["planToken"] = hashlib.sha256(json.dumps(evidence, sort_keys=True).encode()).hexdigest()
    return result, endpoint, previous_dns, flags, action


def probe_one_direct(item):
    name, url = item[:2]
    binding = item[2] if len(item) > 2 else None
    result = {"name": name, "url": url, "reachable": False, "interface": "", "gateway": "", "detail": "",
              "status": "failed", "skipped": False, "reason": ""}
    try:
        parsed = parse_check_url(url)
        host = parsed.hostname
        port = parsed.port or {"http": 80, "https": 443, "ssh": 22}[parsed.scheme]
        if ":" in host:
            address = host
        else:
            try:
                address = socket.gethostbyname(host)
            except socket.gaierror:
                # Support IPv6-only services without changing IPv4 route preferences.
                answers = socket.getaddrinfo(host, port, socket.AF_INET6, socket.SOCK_STREAM)
                if not answers:
                    raise
                address = answers[0][4][0]
        route = effective_route(address, timeout=2)
        result.update({"interface": route.get("interface", ""), "gateway": route.get("gateway", "")})
        source = None
        if binding:
            # Resolve once, then verify the same numeric target before opening the socket.
            try:
                if ":" in address or route.get("interface") != binding["interface"]:
                    raise SceneError(EXTERNAL_MISMATCH)
                device = external_interface(binding["id"], {"externalTunnels": external_tunnels()})
                if device != binding["interface"]:
                    raise SceneError(EXTERNAL_MISSING)
            except SceneError as exc:
                return skipped_probe(name, {"url": url}, str(exc))
            source = (binding["id"].split(":", 1)[1], 0)
        if parsed.scheme == "ssh":
            line = ""
            deadline = time.monotonic() + 4
            with socket.create_connection((address, port), timeout=4, **({"source_address": source} if source else {})) as connection:
                for _ in range(16):
                    banner = bytearray()
                    character = b""
                    while len(banner) < 256:
                        remaining = deadline - time.monotonic()
                        if remaining <= 0:
                            raise TimeoutError("SSH 协议响应超过整体检测时限。")
                        connection.settimeout(remaining)
                        character = connection.recv(1)
                        if not character or character == b"\n":
                            break
                        banner.extend(character)
                    if banner.startswith(b"SSH-"):
                        line = banner.decode("ascii", errors="replace").strip()
                        break
                    if not character:
                        break
            result.update({"reachable": bool(line), "detail": "收到 " + line[:150] if line else "未收到 SSH 协议标识。"})
            result["status"] = "passed" if result["reachable"] else "failed"
            return result
        connection_type = http.client.HTTPSConnection if parsed.scheme == "https" else http.client.HTTPConnection
        connection = connection_type(host, port, timeout=4)
        # Keep the original hostname for Host, TLS SNI and certificate checks.
        # Only TCP establishment uses the resolved numeric address, avoiding a second DNS lookup.
        connection._create_connection = lambda endpoint, timeout=4, source_address=None: socket.create_connection(
            (address, port), timeout=timeout, source_address=source or source_address)
        try:
            path = quote(parsed.path or "/", safe="/%:@!$&'()*+,;=-._~")
            if parsed.query:
                path += "?" + quote(parsed.query, safe="/?%:@!$&'()*+,;=-._~")
            connection.request("HEAD", path, headers={"Connection": "close"})
            response = connection.getresponse()
            result.update({"reachable": True, "detail": "收到 HTTP {} 响应".format(response.status)})
        finally:
            connection.close()
    except ssl.SSLCertVerificationError:
        result.update({"reachable": True, "status": "certificate",
                       "detail": "收到 TLS 响应，但证书验证未通过，请核对域名、证书及系统时间。"})
        return result
    except http.client.HTTPException as error:
        result["detail"] = str(error) or "未收到有效的 HTTP 响应。"
    except (OSError, ValueError, SceneError) as error:
        result["detail"] = str(error)
    result["status"] = "passed" if result["reachable"] else "failed"
    return result


def probe_one(item):
    name, url = item[:2]
    request = {"name": name, "url": url}
    if len(item) > 2:
        request["external"] = item[2]
    try:
        # The process bounds DNS, slow HTTP headers and SSH banner reads together.
        # A separate process group also contains the worker's read-only route command.
        with subprocess.Popen([sys.executable, str(Path(__file__).resolve()), "probe-worker"],
                              stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                              text=True, start_new_session=True) as worker:
            try:
                stdout, _ = worker.communicate(json.dumps(request), timeout=PROBE_TIMEOUT)
            except subprocess.TimeoutExpired:
                try:
                    os.killpg(worker.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                worker.communicate()
                raise
        output = json.loads(stdout)
        if worker.returncode or not isinstance(output, dict) or not output.get("ok") or not isinstance(output.get("probe"), dict):
            raise ValueError("检测进程未返回有效结果。")
        return output["probe"]
    except subprocess.TimeoutExpired:
        detail = "检测超时（{} 秒，包含 DNS 与服务响应）。".format(PROBE_TIMEOUT)
    except (OSError, ValueError) as error:
        detail = "检测进程无法完成。" + str(error)
    return {"name": name, "url": url, "reachable": False, "interface": "", "gateway": "", "detail": detail,
            "status": "failed", "skipped": False, "reason": ""}


def probe_dependency(check, profile, name=""):
    dependency = check["dependency"]
    host = parse_check_url(check["url"]).hostname.lower().rstrip(".")
    wired = [profile.get("host", ""), *(profile.get("dedicatedExtraHosts") or [])]
    company = [profile.get("companyHost", ""), *(profile.get("companyExtraHosts") or [])]
    route = None
    if host in {value.lower().rstrip(".") for value in wired}:
        route = "wired"
    elif host in {value.lower().rstrip(".") for value in company}:
        route = "company_vpn"
    elif "protectDNS" not in profile and name.startswith("安恒"):
        # Older profiles identified the secondary VPN by a preset check label.
        route = "anheng_vpn"
    try:
        loopback = ipaddress.ip_address(host).is_loopback
    except ValueError:
        loopback = host == "localhost"
    choice = _rule_core().luoshift_probe_dependency(
        int(dependency != "auto"), int(route is not None), int(loopback))
    if choice == 1 and dependency != "auto":
        return dependency
    if choice == 2 and route is not None:
        return route
    if choice == 3:
        return "always"
    if choice == 4:
        return "internet"
    raise SceneError(CORE_ERROR)


def probe_state():
    # Read prerequisites without contacting proxy controllers or business targets.
    services = service_order()
    for service in services:
        if service["device"].startswith("en"):
            service["active"] = interface_active(networksetup("-getinfo", service["name"]), service["device"])
    return {"services": services, "vpns": vpn_services(), "externalTunnels": external_tunnels(),
            "routes": run(["/usr/sbin/netstat", "-rn", "-f", "inet"])}


def probe_skip_reason(dependency, profile, state):
    if dependency == "always":
        return ""
    if dependency in VPN_ROLE_NAMES:
        label = "主 VPN" if dependency == "company_vpn" else "副 VPN"
        service_id = vpn_role_id(dependency, profile, state)
        if service_id and service_id.startswith("external:"):
            try:
                external_interface(service_id, state)
                return ""
            except SceneError:
                return EXTERNAL_MISSING
        service = next((vpn for vpn in state.get("vpns", []) if vpn["id"] == service_id), None)
        if not service:
            return "未找到{}配置，已跳过。".format(label)
        if service.get("status") != "Connected":
            return "{} 当前未连接，已跳过。".format(label)
        return ""
    active = [service for service in state.get("services", []) if service.get("active")]
    if dependency == "wired":
        wired = [service for service in active if not is_wifi(service)
                 and service.get("device", "").startswith("en")]
        if not wired:
            return "有线专网当前未连接，已跳过。"
        if not profile.get("gateway"):
            return ""
        try:
            route = effective_route(profile["gateway"], timeout=2)
        except SceneError:
            return "有线专网网关当前无可用路由，已跳过。"
        if route.get("interface") not in {service["device"] for service in wired}:
            return "专网网关当前未走已连接的有线接口，已跳过。"
        return ""
    connected = active or any(vpn.get("status") == "Connected" for vpn in state.get("vpns", []))
    routes = [line.split() for line in state.get("routes", "").splitlines()]
    default_route = any(parts and (parts[0] == "default" or re.fullmatch(r"(?:0|128)(?:\.0){0,3}/1", parts[0]))
                        for parts in routes)
    return "" if connected and default_route else "当前未检测到已连接的互联网出口，已跳过。"


def skipped_probe(name, check, reason):
    return {"name": name, "url": check["url"], "reachable": False, "interface": "", "gateway": "",
            "detail": reason, "status": "skipped", "skipped": True, "reason": reason}


def probe(profile, state=None, observed=None):
    validate_profile(profile)
    checks = check_settings(profile)
    dependencies = {name: probe_dependency(check, profile, name) for name, check in checks.items() if check["enabled"]}
    needs_state = any(value != "always" for value in dependencies.values())
    state_error = ""
    if state is None and needs_state:
        try:
            state = probe_state()
        except (SceneError, OSError) as error:
            state_error = "无法读取当前网络状态，已跳过。" + str(error)
    if observed is not None and needs_state and state is not None:
        observed["observedVPNs"] = copy.deepcopy(state.get("vpns", []))
        if "externalTunnels" in state:
            observed["observedExternalTunnels"] = copy.deepcopy(state["externalTunnels"])
    results = {}
    pending = []
    reasons = {dependency: state_error if state_error and dependency != "always"
               else probe_skip_reason(dependency, profile, state or {}) for dependency in set(dependencies.values())}
    for name, check in checks.items():
        if not check["enabled"]:
            reason = "此目标已停用检测。"
        else:
            reason = reasons[dependencies[name]]
        if reason:
            results[name] = skipped_probe(name, check, reason)
        else:
            dep = dependencies[name]
            bound = vpn_role_id(dep, profile, state) if dep in VPN_ROLE_NAMES else None
            if bound and bound.startswith("external:"):
                pending.append((name, check["url"], {"id": bound, "interface": external_interface(bound, state)}))
            else:
                pending.append((name, check["url"]))
    if pending:
        with ThreadPoolExecutor(max_workers=4) as executor:
            results.update((result["name"], result) for result in executor.map(probe_one, pending))
    return [results[name] for name in checks]


def probe_summary(probes):
    checked = [result for result in probes if not result.get("skipped", False)]
    passed = sum(result["reachable"] for result in checked)
    skipped = len(probes) - len(checked)
    message = "业务服务有响应 {}/{}。".format(passed, len(checked)) if checked else "本次未执行业务服务检测。"
    certificates = sum(result.get("status") == "certificate" for result in checked)
    if certificates:
        message += "其中 {} 项证书待核验。".format(certificates)
    if skipped:
        message += "已跳过 {} 项。".format(skipped)
    return message


class Store:
    def __init__(self, directory):
        self.directory = Path(directory)

    def read(self, name, default=None):
        path = self.directory / name
        return json.loads(path.read_text()) if path.exists() else default

    def write(self, name, value):
        self.directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        path = self.directory / name
        fd, temp = tempfile.mkstemp(prefix=name + ".", dir=self.directory)
        try:
            with os.fdopen(fd, "w") as file:
                json.dump(value, file, ensure_ascii=False, indent=2)
                file.flush()
                os.fsync(file.fileno())
            os.replace(temp, path)
        finally:
            if os.path.exists(temp):
                os.unlink(temp)

    @contextmanager
    def locked(self, operation=None, payload=None):
        global ACTIVE_OPERATION
        self.directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        with (self.directory / "operation.lock").open("w") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise SceneError("另一项网络切换正在执行，请等待完成。")
            previous = self.read("operation.json", {})
            if isinstance(previous, dict) and previous.get("systemWritePending"):
                raise SceneError("原任务的管理员授权或系统设置仍待核验，请结束原授权并在恢复工具中明确确认。")
            if operation in MUTATING_COMMANDS:
                require_mutation_allowed(self)
            identity = operation_process_identity(os.getpid())
            manager_pid = (payload or {}).get("managerPID")
            manager_identity = operation_process_identity(manager_pid) if type(manager_pid) is int and manager_pid > 1 else {}
            token = str(uuid.uuid4())
            metadata = {"token": token, "pid": os.getpid(), "start": identity.get("start", ""),
                        "processCommand": identity.get("command", ""), "pythonPath": str(Path(sys.executable).resolve()),
                        "enginePath": str(Path(__file__).resolve()), "entryPath": str(Path(sys.argv[0]).resolve()),
                        "entryArgument": sys.argv[0],
                        "dataDirectory": str(self.directory.resolve()),
                        "operation": operation or ("watchdog-restore" if Path(sys.argv[0]).name == "recovery_watchdog.py" else "unknown"),
                        "managerPID": manager_pid, "managerStart": manager_identity.get("start", ""), "startedAt": time.time(),
                        "processGroup": os.getpgrp(), "isolatedGroup": os.getpgrp() == os.getpid()}
            self.write("operation.json", metadata)
            previous_operation = ACTIVE_OPERATION
            ACTIVE_OPERATION = (self, token)
            try:
                yield
            finally:
                ACTIVE_OPERATION = previous_operation
                try:
                    current = self.read("operation.json", {})
                    if current.get("token") == token and not current.get("systemWritePending"):
                        (self.directory / "operation.json").unlink(missing_ok=True)
                except (OSError, ValueError, AttributeError):
                    pass


def mark_operation(**values):
    if ACTIVE_OPERATION is None:
        return
    store, token = ACTIVE_OPERATION
    current = store.read("operation.json", {})
    if current.get("token") == token:
        current.update(values)
        store.write("operation.json", current)


def operation_process_identity(pid):
    if type(pid) is not int or pid <= 1:
        return {}
    try:
        result = subprocess.run(["/bin/ps", "-ww", "-p", str(pid), "-o", "lstart=", "-o", "command="],
                                capture_output=True, text=True, timeout=2, env={**os.environ, "LC_ALL": "C"})
    except (OSError, subprocess.TimeoutExpired):
        return {}
    match = re.match(r"^([A-Za-z]{3}\s+[A-Za-z]{3}\s+\d{1,2}\s+\d{2}:\d{2}:\d{2}\s+\d{4})\s+(.+)$", result.stdout.strip())
    if result.returncode or not match:
        return {}
    return {"start": " ".join(match[1].split()), "command": match[2]}


def acknowledge_system_write(store, token, confirmed=False):
    result = {"acknowledged": False, "needsAuthorizationConfirmation": True,
              "pendingOperationToken": token, "message": "请先结束原管理员授权任务，再明确确认重新核验。"}
    if confirmed is not True:
        return result
    store.directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    with (store.directory / "operation.lock").open("w") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            result["message"] = "原网络操作仍在执行，请等待其结束后重新核验。"
            return result
        operation = store.read("operation.json", {})
        if not isinstance(operation, dict) or not token or operation.get("token") != token:
            result["message"] = "待确认操作已变化，请刷新恢复状态后再确认。"
            return result
        pid = operation.get("pid")
        if type(pid) is not int or pid <= 1 or not operation.get("start"):
            result["message"] = "无法核实原操作进程，恢复记录已保留。"
            return result
        identity = operation_process_identity(pid)
        if identity and identity.get("start") == operation["start"]:
            result["message"] = "原操作进程仍然存在，请结束原授权并等待该进程退出。"
            return result
        if not identity:
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                pass
            except PermissionError:
                result["message"] = "原操作进程状态无法确认，恢复记录已保留。"
                return result
            else:
                result["message"] = "原操作进程状态无法确认，恢复记录已保留。"
                return result
        if operation.get("isolatedGroup") and operation.get("processGroup") == pid and not operation_group_gone(pid):
            result["message"] = "原操作进程组仍有任务，请结束原授权并等待相关操作退出。"
            return result
        operation.update({"systemWritePending": False, "authorizationAcknowledgedAt": time.time()})
        store.write("operation.json", operation)
        result.update({"acknowledged": True, "needsAuthorizationConfirmation": False,
                       "message": "已记录用户确认且原操作进程已结束，可重新核验恢复。"})
        return result


def require_mutation_allowed(store):
    if (store.directory / "recovery-request.json").exists():
        raise SceneError("独立恢复已暂停网络接管，请在恢复工具完成核验并选择重新启用后再操作。")


def operation_writer_gone(operation):
    pid = operation.get("pid")
    if type(pid) is not int or pid <= 1:
        return False
    identity = operation_process_identity(pid)
    if identity:
        return identity.get("start") != operation.get("start")
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return True
    except PermissionError:
        return False
    return False


def operation_group_gone(group):
    try:
        os.killpg(group, 0)
    except ProcessLookupError:
        return True
    except PermissionError:
        return False
    return False


def stop_active_operation(store):
    try:
        operation = store.read("operation.json", {})
    except (OSError, ValueError):
        operation = {}
    result = {"stopped": False, "pending": True, "operation": operation,
              "message": "无法核实旧任务身份，请等待其完成，或退出原络枢程序后重试恢复。"}
    if not isinstance(operation, dict):
        return result
    if operation.get("systemWritePending"):
        result.update({"needsAuthorizationConfirmation": True, "pendingOperationToken": operation.get("token")})
        result["message"] = "原任务的管理员授权或系统设置仍待结束，请取消旧授权或等待完成后重试恢复。"
        return result
    pid = operation.get("pid")
    if type(pid) is not int or pid <= 1 or pid == os.getpid() or not operation.get("start"):
        return result
    identity = operation_process_identity(pid)
    if not identity:
        if operation_writer_gone(operation) and operation.get("isolatedGroup") and operation.get("processGroup") == pid and operation_group_gone(pid):
            result.update({"pending": False, "message": "原操作进程已结束，可重试取得恢复锁。"})
        return result
    engine = Path(str(operation.get("enginePath", "")))
    entry = Path(str(operation.get("entryPath", "")))
    operation_name = operation.get("operation")
    stoppable = MUTATING_COMMANDS | (set(RECOVERY_COMMANDS) - {"recovery-status"})
    if entry.name == "network_scenes.py" and (not isinstance(operation_name, str) or operation_name not in stoppable):
        result["message"] = "该操作属于只读或未知任务，无法执行强制停止；请等待其完成。"
        return result
    if entry.name == "recovery_watchdog.py" and operation_name != "watchdog-restore":
        return result
    allowed = {Path(__file__).resolve()}
    try:
        session = store.read("session.json", {})
        if session.get("appBundle"):
            allowed.add((Path(session["appBundle"]) / "Contents/Resources/network_scenes.py").resolve())
        if session.get("id"):
            allowed.add((store.directory / "recovery" / session["id"] / "网络场景恢复.app/Contents/Resources/network_scenes.py").resolve())
    except (OSError, ValueError, AttributeError):
        pass
    if engine.resolve() not in allowed or entry.resolve() not in (engine.resolve(), engine.resolve().with_name("recovery_watchdog.py")):
        return result
    if identity.get("start") != operation["start"] or identity.get("command") != operation.get("processCommand"):
        return result
    command = identity["command"]
    entry_argument = operation.get("entryArgument", str(entry))
    if not isinstance(entry_argument, str) or Path(entry_argument).resolve() != entry.resolve():
        return result
    delimiter = " " + entry_argument + " "
    executable = command.split(delimiter, 1)[0]
    # A staged recovery app owns a separate copy of the same runtime.
    allowed_runtimes = {Path(sys.executable).resolve(), (engine.resolve().parent / "Runtime/bin/python3.13").resolve()}
    if delimiter not in command or Path(executable).resolve() not in allowed_runtimes:
        return result
    if operation.get("dataDirectory") != str(store.directory.resolve()):
        return result
    if not re.search(r"(?:^|\s)--data-dir " + re.escape(str(store.directory)) + r"(?:$|\s)", command):
        return result
    if entry.name == "network_scenes.py" and delimiter + str(operation_name) + " " not in command:
        return result
    if not operation.get("isolatedGroup") or operation.get("processGroup") != pid:
        result["message"] = "旧任务未使用独立进程组，请等待其完成，或退出原络枢程序后重试恢复。"
        return result
    try:
        if os.getpgid(pid) != pid or operation_process_identity(pid) != identity:
            return result
        os.killpg(pid, signal.SIGTERM)
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline:
            if operation_writer_gone(operation) and operation_group_gone(pid):
                result.update({"stopped": True, "pending": False, "message": "已停止经核实的络枢操作进程，恢复记录已保留。"})
                return result
            time.sleep(0.1)
        if operation_process_identity(pid) == identity and os.getpgid(pid) == pid:
            os.killpg(pid, signal.SIGKILL)
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline:
            if operation_writer_gone(operation) and operation_group_gone(pid):
                result.update({"stopped": True, "pending": False, "message": "已停止经核实的络枢操作进程，恢复记录已保留。"})
                return result
            time.sleep(0.1)
    except ProcessLookupError:
        if operation_writer_gone(operation) and operation_group_gone(pid):
            result.update({"pending": False, "message": "原操作进程已结束，可重试取得恢复锁。"})
    except PermissionError:
        result["message"] = "无法结束原络枢操作，请关闭其授权窗口或原程序后重试恢复。"
    return result


def routing_flags(store):
    try:
        value = store.read("app-routing.json", {})
        return {"enabled": bool(value.get("enabled")), "suspended": bool(value.get("suspended"))}
    except (OSError, ValueError, AttributeError):
        return {"enabled": False, "suspended": False}


def app_routing_call(command, payload, store, settings=None):
    sys.dont_write_bytecode = True
    import app_routing
    return app_routing.dispatch(command, payload, str(store.directory), settings or CLIENT_SETTINGS)


def resume_routing(store, settings=None):
    flags = routing_flags(store)
    client = settings or CLIENT_SETTINGS
    if not flags["enabled"] or client["provider"] == "manual":
        return ""
    try:
        app_routing_call("routing-resume", {}, store, client)
        return ""
    except Exception as error:
        return "应用分流尚未恢复 " + str(error)


def begin_session(store, target=None):
    sys.dont_write_bytecode = True
    import session_recovery
    session_recovery.begin(sys.modules[__name__], store, target)


def require_session_owner(payload, store):
    if "managerPID" not in payload:
        return
    manager_pid = payload["managerPID"]
    session = store.read("session.json", {})
    owner_pid = session.get("managerPID") if isinstance(session, dict) else None
    if type(manager_pid) is not int or manager_pid <= 1 or type(owner_pid) is not int or manager_pid != owner_pid:
        raise SceneError("当前应用尚未取得网络会话，请使用已打开的络枢实例，或重新打开络枢。")


def recovery_summary(store):
    if not (store.directory / "transaction.json").exists():
        return None
    transaction = store.read("transaction.json")
    if not isinstance(transaction, dict) or not all(isinstance(transaction.get(key), str) for key in ("status", "scene")):
        raise ValueError("恢复记录需要包含文本格式的 status 和 scene。")
    return {key: transaction[key] for key in ("status", "scene")}


def client_for_operation(store, restoring=False):
    try:
        return validate_client_settings(store.read("proxy-client.json", copy.deepcopy(DEFAULT_CLIENT_SETTINGS)))
    except (ValueError, OSError, SceneError):
        if not restoring:
            raise
        # A corrupt current client file must not strand a valid recovery point.
        transaction = store.read("transaction.json")
        before = transaction.get("before") if isinstance(transaction, dict) else None
        backup = before.get("clientSettings") if isinstance(before, dict) else None
        if not backup:
            raise SceneError("代理配置损坏且缺少原客户端设置，请使用独立恢复工具。")
        return validate_client_settings(backup)


def switch_registry(store):
    registry = store.read("managed-routes.json", {})
    previous = store.read("transaction.json")
    if previous and previous.get("status") in ("failed", "pending"):
        registry.update(previous.get("plannedRegistry", {}))
        return registry, previous
    return registry, None


def profile_revision(profiles):
    if profiles is None:
        return "missing"
    return hashlib.sha256(json.dumps(profiles, sort_keys=True).encode()).hexdigest()


def save_profiles(store, profiles, expected_revision):
    # A second window may edit drafts offline, even if another app owns the network.
    # Keep this small file lock independent of session recovery and admin prompts.
    store.directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    with (store.directory / "profiles.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        current = store.read("profiles.json")
        if expected_revision is not None and profile_revision(current) != expected_revision:
            raise SceneError("另一个窗口已保存场景，未覆盖磁盘上的版本。请保留所需修改，重新打开应用后再编辑。")
        if current is not None and current != profiles:
            store.write("profiles.previous.json", current)
        store.write("profiles.json", profiles)
    return {"profiles": profiles, "profilesRevision": profile_revision(profiles)}


def dispatch(command, payload, store):
    global CLIENT_SETTINGS
    if command in RECOVERY_COMMANDS:
        import recovery_actions
        return recovery_actions.dispatch(sys.modules[__name__], store, command, payload)
    if command in MUTATING_COMMANDS:
        require_mutation_allowed(store)
    if command == "probe-worker":
        # Internal read-only entry point. It does not load user settings or session files.
        return {"probe": probe_one_direct((payload["name"], payload["url"], payload.get("external")))}
    if command == "probe":
        observed = {}
        probes = probe(payload["profile"], observed=observed)
        return {"probes": probes, "message": probe_summary(probes), **observed}
    if command == "profiles":
        profiles = store.read("profiles.json")
        revision = profile_revision(profiles)
        missing = profiles is None
        if missing and (store.directory / "profiles.json").exists():
            raise SceneError("场景文件内容为空，已保留原文件。请核对 profiles.previous.json 备份。")
        if not missing and (not isinstance(profiles, list) or
                any(not isinstance(item, dict) or not valid_label(item.get("id")) for item in profiles)
                or len({item["id"] for item in profiles}) != len(profiles)):
            raise SceneError("场景标识缺失或重复，原文件已保留。请核对 profiles.previous.json 备份。")
        if missing:
            profiles = initial_profiles({"vpns": []})
        notice = ""
        try:
            settings = validate_client_settings(store.read("proxy-client.json", copy.deepcopy(DEFAULT_CLIENT_SETTINGS)))
        except (OSError, ValueError, SceneError) as error:
            settings = copy.deepcopy(DEFAULT_CLIENT_SETTINGS)
            notice = "代理客户端配置需要修复，当前显示默认编辑值。" + str(error)
        settings_error = notice
        recovery = None
        try:
            recovery = recovery_summary(store)
        except (OSError, ValueError) as error:
            recovery = None
            notice += "恢复记录需要核验，原文件已保留。" + str(error)
        return {"profiles": profiles, "profilesMissing": missing, "profilesRevision": revision, "recovery": recovery,
                "clientSettings": settings, "clientSettingsError": settings_error, "notice": notice}
    if command == "save":
        profiles = payload["profiles"]
        if not isinstance(profiles, list):
            raise SceneError("场景列表格式无效。")
        ids = set()
        for profile in profiles:
            validate_profile(profile)
            if any(key not in profile for key in ("host", "gateway", "vpns", "vpnNames", "savedProxies")):
                raise SceneError("场景信息不完整，未覆盖原来的场景。")
            if not valid_label(profile.get("id")) or profile["id"] in ids:
                raise SceneError("场景标识缺失或重复，请重新创建重复的场景。")
            ids.add(profile["id"])
        return save_profiles(store, profiles, payload.get("profilesRevision"))
    if command == "client-save":
        note = ""
        with store.locked(command, payload):
            require_session_owner(payload, store)
            settings = validate_client_settings(payload["clientSettings"])
            try:
                old_settings = validate_client_settings(store.read("proxy-client.json", copy.deepcopy(DEFAULT_CLIENT_SETTINGS)))
            except (OSError, ValueError, SceneError):
                old_settings = None
            if settings != old_settings:
                had_dns = bool(network_dns.snapshot(store))
                network_dns.sync(sys.modules[__name__], store, None)
                if had_dns:
                    note = "临时 DNS 已撤销，请重新应用场景以按新客户端启用保护。"
            if settings != old_settings and routing_flags(store)["enabled"]:
                try:
                    if old_settings is None:
                        raise SceneError("原代理配置需要修复")
                    CLIENT_SETTINGS = old_settings
                    begin_session(store)
                    app_routing_call("routing-suspend", {}, store, old_settings)
                    note += "应用分流已暂停，请在应用分流窗口核对出口后重新启用。"
                except Exception as error:
                    routing_state = store.read("app-routing.json", {})
                    routing_state["suspended"] = True
                    store.write("app-routing.json", routing_state)
                    note += "旧应用分流需要确认 " + str(error)
            store.write("proxy-client.json", settings)
        CLIENT_SETTINGS = settings
        return {"clientSettings": settings, "message": "代理客户端设置已保存，所有场景共用。" + note}
    if command in ("session-register", "session-restore", "session-cleanup"):
        sys.dont_write_bytecode = True
        import session_recovery
        with store.locked(command, payload):
            if command == "session-register":
                return session_recovery.register(sys.modules[__name__], store, payload)
            require_session_owner(payload, store)
            if command == "session-cleanup":
                if "managerPID" not in payload:
                    raise SceneError("当前应用尚未取得网络会话，请使用已打开的络枢实例，或重新打开络枢。")
                return session_recovery.restore(sys.modules[__name__], store, keep_vpns=True)
            return session_recovery.restore(sys.modules[__name__], store)
    if command == "dns-reconcile":
        with store.locked(command, payload):
            require_session_owner(payload, store)
            if not store.read(network_dns.JOURNAL, {}).get("leases"):
                return {"changed": False, "message": "本次会话没有待维护的临时 DNS。"}
            CLIENT_SETTINGS = validate_client_settings(store.read("proxy-client.json", copy.deepcopy(DEFAULT_CLIENT_SETTINGS)))
            return network_dns.reconcile(sys.modules[__name__], store)
    # Mutations re-read the client under the same lock used by client-save.
    if command not in MUTATING_COMMANDS:
        CLIENT_SETTINGS = client_for_operation(store)
    if command in ROUTING_COMMANDS:
        if command in ("routing-status", "routing-apps", "routing-connections"):
            return app_routing_call(command, payload, store)
        with store.locked(command, payload):
            require_session_owner(payload, store)
            CLIENT_SETTINGS = client_for_operation(store)
            if command != "routing-save":
                begin_session(store)
            return app_routing_call(command, payload, store)
    if command == "inspect":
        return {"state": inspect(), "recovery": recovery_summary(store)}
    if command == "initialize":
        state = inspect()
        profiles = store.read("profiles.json")
        if profiles is None:
            profiles = initial_profiles(state)
            store.write("profiles.json", profiles)
        return {"profiles": profiles, "state": state, "recovery": recovery_summary(store), "clientSettings": CLIENT_SETTINGS}
    if command == "capture":
        return {"profile": capture_profile(payload.get("name", "新场景"), inspect())}
    if command == "plan":
        registry, _ = switch_registry(store)
        result, *_ = prepare_switch(payload["profile"], inspect(), store, registry)
        result["target"].pop("clientSettings", None)
        return result
    if command in ("apply", "restore", "default"):
        with store.locked(command, payload):
            require_session_owner(payload, store)
            CLIENT_SETTINGS = client_for_operation(store, restoring=command == "restore")
            if command == "restore":
                transaction = store.read("transaction.json")
                if not transaction or "before" not in transaction:
                    raise SceneError("没有可恢复的切换前状态。")
                before = copy.deepcopy(transaction["before"])
                settings = validate_client_settings(before.get("clientSettings", CLIENT_SETTINGS))
                validate_proxy_snapshot(before.get("proxies"))
                before["clientSettings"] = settings
                begin_session(store, before)
                saved_routing = transaction.get("routingBefore", {})
                current_routing = routing_flags(store)
                if (saved_routing.get("enabled") and saved_routing.get("suspended") and
                        current_routing["enabled"] and not current_routing["suspended"]):
                    app_routing_call("routing-suspend", {}, store)
                if not before.get("dnsEndpoint"):
                    network_dns.sync(sys.modules[__name__], store, None)
                current = apply_target(before)
                if before.get("dnsEndpoint"):
                    network_dns.sync(sys.modules[__name__], store, before["dnsEndpoint"])
                store.write("proxy-client.json", settings)
                if "beforeRegistry" in transaction:
                    store.write("managed-routes.json", transaction["beforeRegistry"])
                note = ""
                if transaction.get("routingBefore", {}).get("enabled") and not transaction["routingBefore"].get("suspended"):
                    note = resume_routing(store, settings)
                transaction["status"] = "restored"
                store.write("transaction.json", transaction)
                return {"state": current, "clientSettings": settings, "message": "已恢复并核对切换前的设置。" + note}
            state = inspect(all_proxies=command == "default")
            if command == "default":
                payload = {"profile": default_profile(state)}
            registry, incomplete = switch_registry(store)
            profile = payload["profile"]
            planned, dns_endpoint, previous_dns, routing_before, action = prepare_switch(profile, state, store, registry)
            if "planToken" in payload and payload["planToken"] != planned["planToken"]:
                raise SceneError("网络状态或场景已变化，尚未修改设置。请重新查看切换计划。")
            if command == "apply" and not planned["changed"]:
                probes = probe(profile, state)
                return {"state": state, "probes": probes, "changed": False,
                        "message": "当前网络已符合场景，未修改设置。" + planned.get("notice", "")
                                   + (probe_summary(probes) if probes else "")}
            if incomplete:
                Store(store.directory / "recovery-history").write(str(uuid.uuid4()) + ".json", incomplete)
            target = planned["target"]
            begin_session(store, target)
            before = snapshot(target, state)
            before["dnsEndpoint"] = previous_dns
            transaction = {"status": "pending", "scene": payload["profile"]["name"], "before": before, "time": time.time(),
                           "beforeRegistry": registry, "plannedRegistry": planned["routeRegistry"], "routingBefore": routing_before}
            store.write("transaction.json", transaction)
            def journal_routes(resolved_target):
                transaction["plannedRegistry"] = update_registry_interfaces(planned["routeRegistry"], resolved_target)
                store.write("transaction.json", transaction)
            try:
                if action == "suspend":
                    app_routing_call("routing-suspend", {}, store)
                if not dns_endpoint:
                    network_dns.sync(sys.modules[__name__], store, None)
                current = apply_target(target, before_system=journal_routes)
                if dns_endpoint:
                    network_dns.sync(sys.modules[__name__], store, dns_endpoint)
                transaction["status"] = "applied"
                store.write("managed-routes.json", update_registry_interfaces(planned["routeRegistry"], target))
                store.write("transaction.json", transaction)
            except Exception as error:
                transaction["status"] = "failed"
                transaction["plannedRegistry"] = update_registry_interfaces(planned["routeRegistry"], target)
                try:
                    store.write("transaction.json", transaction)
                except OSError:
                    # The original pending journal is durable. Even a full disk
                    # must not prevent attempting to restore the network.
                    pass
                if store.read("operation.json", {}).get("systemWritePending"):
                    raise SceneError(str(error) + "\n原系统授权任务仍待核验，已保留切换与恢复记录。请结束原授权后使用独立恢复工具。")
                try:
                    if not before.get("dnsEndpoint"):
                        network_dns.sync(sys.modules[__name__], store, None)
                    apply_target(before)
                    if before.get("dnsEndpoint"):
                        network_dns.sync(sys.modules[__name__], store, before["dnsEndpoint"])
                    if store.read("managed-routes.json", {}) != registry:
                        store.write("managed-routes.json", registry)
                except Exception as rollback_error:
                    raise SceneError(str(error) + "\n恢复尚未完成 " + str(rollback_error) + "\n可使用“恢复上次设置”重试。")
                transaction["status"] = "rolledBack"
                note = resume_routing(store) if routing_before["enabled"] and not routing_before["suspended"] else ""
                try:
                    store.write("transaction.json", transaction)
                except OSError:
                    note += "恢复记录未能更新，请检查磁盘空间与目录权限。"
                raise SceneError(str(error) + "\n已恢复切换前设置。" + note)
            try:
                probes = probe(profile, current)
                message = "场景设置已核对。" + probe_summary(probes) if probes else "场景设置与路由已核对。"
            except Exception:
                probes = []
                message = "场景已切换并核对，连通性检测未完成，请单独重试检测。"
            message += planned.get("notice", "")
            if dns_endpoint:
                message += "ChatGPT / OpenAI 临时 DNS 已启用。"
            if action == "resume":
                message += resume_routing(store)
            if command == "default":
                message = "已核对受管 VPN 和系统代理。请在原客户端确认外部隧道状态。未检测互联网连接。"
                if CLIENT_SETTINGS["provider"] == "manual":
                    message = "已断开受管 VPN 并关闭系统代理。请在原客户端确认 TUN 和外部隧道状态。"
                    if has_global_tun(current["routes"]):
                        message += "检测到 TUN 默认路由，默认网络恢复尚未完成。"
                if routing_before["enabled"]:
                    message += "应用分流已暂停。"
            return {"state": current, "probes": probes, "message": message, "changed": planned["changed"]}
    raise SceneError("未知操作。")


def main():
    global ADMIN_BRIDGE
    # Children (including probe workers and recovery jobs) must not inherit a
    # channel backed by the parent process's private stdin/stdout pair.
    token = os.environ.pop("LUOSHU_ADMIN_BRIDGE", "")
    parser = argparse.ArgumentParser()
    parser.add_argument("command", choices=["profiles", "save", "inspect", "initialize", "capture", "plan", "probe", "probe-worker", "apply", "restore", "default", "client-save", "session-register", "session-restore", "session-cleanup", "dns-reconcile", *ROUTING_COMMANDS, *RECOVERY_COMMANDS])
    parser.add_argument("--data-dir", default=str(Path.home() / "Library/Application Support/NetworkScenes"))
    args = parser.parse_args()
    if args.command in MUTATING_COMMANDS or args.command in RECOVERY_COMMANDS[1:]:
        try:
            os.setsid()
        except PermissionError:
            pass
    try:
        if args.command in BRIDGE_COMMANDS and re.fullmatch(r"[a-f0-9]{32}", token):
            ADMIN_BRIDGE = AdminBridge(token, sys.stdin.buffer, sys.stdout.buffer)
            line = sys.stdin.buffer.readline(16 * 1024 * 1024 + 1)
            if not line.endswith(b"\n"):
                raise SceneError(AdminBridge.DENIED)
            payload = json.loads(line)
        else:
            payload = json.load(sys.stdin) if not sys.stdin.isatty() else {}
        output = {"ok": True, **dispatch(args.command, payload, Store(args.data_dir))}
    except Exception as error:
        output = {"ok": False, "error": str(error)}
        if str(error) == "另一项网络切换正在执行，请等待完成。":
            output["errorCode"] = "busy"
    language = os.environ.get("LUOSHU_LANGUAGE")
    if language and args.command != "probe-worker":
        # Translation is presentation only. Do not invalidate a completed operation on failure.
        try:
            from engine_text import localized_response
            output = localized_response(output, language)
        except (ImportError, IndexError, KeyError, TypeError, ValueError):
            pass
    print(json.dumps(output, ensure_ascii=False))


if __name__ == "__main__":
    main()
