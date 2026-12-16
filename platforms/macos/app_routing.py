"""Application routing through a local Mihomo-compatible controller.

The source client configuration stays untouched. An in-memory overlay is sent to
the running core, and local state is private to the current macOS user.
"""
import copy
from contextlib import contextmanager
import fcntl
import hashlib
import http.client
import ipaddress
import json
import os
from pathlib import Path
import plistlib
import re
import shutil
import signal
import socket
import struct
import subprocess
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request


SOURCE_PATH = Path.home() / "Library/Application Support/com.follow.clash/config.yaml"
STATE_FILE = "app-routing.json"
RUNTIME_FILE = "app-routing-runtime.json"
OVERLAY_FILE = "app-routing-overlay.yaml"
RELAY_STATE_FILE = "app-routing-relays.json"
RELAY_BINARY = Path(__file__).resolve().parent.parent / "MacOS/NetworkProxyRelay"
RULE_PREFIX = "NS-App-"
SUPPORTED_APPS = {"com.openai.codex": "ChatGPT", "com.openai.chat": "ChatGPT", "com.google.GeminiMacOS": "Gemini",
                  "com.anysphere.sand": "Grok Bot", "com.mitchellh.ghostty": "Ghostty"}
GHOSTTY_ID = "com.mitchellh.ghostty"
GROUP_TYPES = {"selector", "urltest", "fallback", "loadbalance", "relay", "smart"}
RUNTIME_SCALARS = ("port", "socks-port", "mixed-port", "redir-port", "tproxy-port",
                   "allow-lan", "bind-address", "ipv6", "log-level", "interface-name", "mode")
NOTES = [
    "点击启用应用分流时会将代理核心切换为规则模式，后台维护会尊重后来选择的全局或直连模式。",
    "应用规则作用于进入代理核心的连接。系统主机路由和代理绕过列表会影响哪些连接进入核心。",
    "已建立连接会保持原出站，新连接命中应用规则后可在连接记录中确认。",
    "应用主程序、包内辅助程序和包路径规则一起匹配，包外独立守护进程需要单独适配。",
    "已连接企业 VPN 可试用接口绑定，实际业务出口和企业策略兼容性仍需实机验证。",
    "Ghostty 的专用代理终端只影响新终端内遵从 HTTP(S)_PROXY / ALL_PROXY 的命令，SSH 等命令仍使用自身网络配置。",
]


class RoutingError(Exception):
    pass


def command(args, input_text=None):
    try:
        result = subprocess.run(args, input=input_text, text=True, capture_output=True, timeout=10)
    except (OSError, subprocess.TimeoutExpired):
        return ""
    return result.stdout if result.returncode == 0 else ""


class Storage:
    def __init__(self, directory):
        self.directory = Path(directory)

    def read(self, name, default=None):
        path = self.directory / name
        if not path.exists():
            return copy.deepcopy(default)
        try:
            return json.loads(path.read_text())
        except (OSError, ValueError):
            raise RoutingError("应用分流状态文件无法读取，请检查本机配置目录。")

    def text(self, name):
        path = self.directory / name
        return path.read_text() if path.exists() else ""

    def write(self, name, value, raw=False):
        self.directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        fd, temporary = tempfile.mkstemp(prefix=name + ".", dir=self.directory)
        try:
            with os.fdopen(fd, "w") as file:
                file.write(value if raw else json.dumps(value, ensure_ascii=False, indent=2))
                file.flush()
                os.fsync(file.fileno())
            os.replace(temporary, self.directory / name)
        finally:
            if os.path.exists(temporary):
                os.unlink(temporary)

    @contextmanager
    def locked(self):
        self.directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        with (self.directory / "app-routing.lock").open("w") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise RoutingError("应用分流操作正在执行，请等待完成。")
            yield


def yaml_scalar(value):
    value = value.strip()
    if value.startswith('"'):
        parsed, end = json.JSONDecoder().raw_decode(value)
        remainder = value[end:].strip()
        if remainder and not remainder.startswith("#"):
            raise ValueError("Invalid quoted scalar")
        return parsed
    if value.startswith("'"):
        match = re.match(r"^'((?:[^']|'')*)'\s*(?:#.*)?$", value)
        if not match:
            raise ValueError("Invalid quoted scalar")
        return match[1].replace("''", "'")
    return value.split(" #", 1)[0].strip()


def source_values(text):
    result = {}
    for line in text.splitlines():
        match = re.match(r"^([A-Za-z0-9_-]+):\s*(.*)$", line)
        if match and match[1] in ("external-controller", "secret"):
            try:
                result[match[1]] = yaml_scalar(match[2])
            except ValueError:
                raise RoutingError("代理配置中的控制接口字段无法解析。")
    return result


class NoControllerRedirect(urllib.request.HTTPRedirectHandler):
    # Local controller requests may include an API token or complete YAML payload.
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def validate_controller(url, secret):
    try:
        parsed = urllib.parse.urlsplit(url)
        if (not isinstance(url, str) or re.search(r"[\s\x00-\x1f\x7f]", url)
                or parsed.scheme not in ("http", "https")
                or not re.fullmatch(r"(?:127\.0\.0\.1|localhost|\[::1\])(?::[0-9]+)?", parsed.netloc, re.IGNORECASE)
                or parsed.port == 0 or parsed.query or parsed.fragment):
            raise ValueError
    except (ValueError, TypeError, AttributeError):
        raise RoutingError("控制接口需要填写本机 HTTP/HTTPS 地址，令牌单独填写。")
    if not isinstance(secret, str) or re.search(r"[\x00-\x1f\x7f]", secret):
        raise RoutingError("控制接口令牌格式无效，请检查换行和控制字符。")


class Controller:
    def __init__(self, settings):
        provider = settings.get("provider", "flclash")
        if provider == "manual":
            raise RoutingError("当前使用通用系统代理。按应用分流需要本机 Clash / Mihomo 兼容控制接口。")
        source_path = settings.get("configPath") or (str(SOURCE_PATH) if provider == "flclash" else "")
        self.source_path = Path(os.path.expanduser(source_path)) if source_path else None
        self.url = settings.get("controller", "").rstrip("/")
        self.secret = settings.get("secret", "")
        if provider == "flclash":
            if not self.source_path or not self.source_path.is_file():
                raise RoutingError("请先启动 FlClash 并加载完整配置。")
            values = source_values(self.source_path.read_text())
            address = str(values.get("external-controller", ""))
            if not re.fullmatch(r"(?:127\.0\.0\.1|localhost|0\.0\.0\.0|\[::1?\]):[0-9]{1,5}", address):
                raise RoutingError("FlClash 本机控制接口尚未启用。")
            host = "[::1]" if address.startswith("[") else "127.0.0.1"
            self.url = "http://" + host + ":" + address.rsplit(":", 1)[1]
            self.secret = str(values.get("secret", ""))
        validate_controller(self.url, self.secret)
        self.fingerprint = hashlib.sha256(self.url.encode()).hexdigest()

    def request(self, path, method="GET", body=None, timeout=8):
        headers = {"Content-Type": "application/json"}
        if self.secret:
            headers["Authorization"] = "Bearer " + self.secret
        request = urllib.request.Request(self.url + path, method=method, headers=headers,
                                         data=json.dumps(body).encode() if body is not None else None)
        try:
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoControllerRedirect())
            with opener.open(request, timeout=timeout) as response:
                data = response.read()
                return json.loads(data) if data else {}
        except urllib.error.HTTPError as error:
            raise RoutingError("代理控制接口拒绝请求（HTTP {}）。".format(error.code))
        except (OSError, ValueError, urllib.error.URLError, http.client.HTTPException):
            raise RoutingError("无法连接代理控制接口，请核对客户端、地址和令牌。")

    def source(self):
        if not self.source_path or not self.source_path.is_file():
            raise RoutingError("请在代理设置中填写当前客户端的完整运行配置 YAML 路径。")
        text = self.source_path.read_text()
        if text.lstrip().startswith("{"):
            try:
                data = json.loads(text)
            except ValueError:
                raise RoutingError("完整运行配置文件无法解析。")
            values = data
        else:
            values = source_values(text)
        address = str(values.get("external-controller", ""))
        parsed = urllib.parse.urlsplit(self.url)
        try:
            source_port = int(address.rsplit(":", 1)[1])
        except (ValueError, IndexError):
            raise RoutingError("完整运行配置需要包含当前 HTTP 控制接口。")
        if source_port != (parsed.port or (443 if parsed.scheme == "https" else 80)) or str(values.get("secret", "")) != self.secret:
            raise RoutingError("完整运行配置与当前控制接口不匹配，请选择客户端正在使用的配置文件。")
        return text


def is_macho_executable(path):
    try:
        with path.open("rb") as file:
            magic = file.read(4)
            offset = 0
            if magic in (b"\xca\xfe\xba\xbe", b"\xca\xfe\xba\xbf"):
                file.seek(16)
                offset = struct.unpack(">Q" if magic.endswith(b"\xbf") else ">I", file.read(8 if magic.endswith(b"\xbf") else 4))[0]
                file.seek(offset)
                magic = file.read(4)
            if magic not in (b"\xcf\xfa\xed\xfe", b"\xce\xfa\xed\xfe", b"\xfe\xed\xfa\xcf", b"\xfe\xed\xfa\xce"):
                return False
            file.seek(offset + 12)
            return struct.unpack("<I" if magic[:1] in (b"\xcf", b"\xce") else ">I", file.read(4))[0] == 2
    except (OSError, ValueError, struct.error):
        return False


def running_paths():
    return [line.strip() for line in command(["/bin/ps", "-axo", "comm="]).splitlines() if line.strip().startswith("/")]


def app_identity(app_path):
    path = Path(os.path.expanduser(app_path)).resolve()
    if path.suffix.lower() != ".app" or not path.is_dir():
        raise RoutingError("请选择已安装的 .app 应用。")
    try:
        with (path / "Contents/Info.plist").open("rb") as file:
            info = plistlib.load(file)
    except (OSError, ValueError, plistlib.InvalidFileException):
        raise RoutingError("无法读取所选应用的信息。")
    bundle_id = info.get("CFBundleIdentifier", "")
    if bundle_id not in SUPPORTED_APPS:
        raise RoutingError("当前已适配 ChatGPT、Gemini、Grok Bot 和 Ghostty，请选择对应应用。")
    return path, info


def inspect_app(app_path, observed=None):
    path, info = app_identity(app_path)
    executable = info.get("CFBundleExecutable", "")
    paths = set()
    if executable:
        main = path / "Contents/MacOS" / executable
        if main.is_file():
            paths.add(str(main))
    for root, directories, files in os.walk(path, followlinks=False):
        directories[:] = [name for name in directories if name not in ("node_modules", ".git", "_CodeSignature", "Resources.car")]
        for name in files:
            candidate = Path(root) / name
            if os.access(candidate, os.X_OK) and is_macho_executable(candidate):
                paths.add(str(candidate))
    observed = observed if observed is not None else running_paths()
    observed = [str(Path(item).resolve()) for item in observed]
    live = sorted({item for item in observed if item.startswith(str(path) + "/")})
    paths.update(live)
    return {"id": info.get("CFBundleIdentifier", str(path)),
            "name": info.get("CFBundleDisplayName") or info.get("CFBundleName") or path.stem,
            "path": str(path), "processPaths": sorted(paths), "observedProcesses": live}


def list_apps(app_path=None):
    observed = running_paths()
    if app_path:
        return [inspect_app(app_path, observed)]
    paths = set()
    for base in (Path("/Applications"), Path.home() / "Applications", Path("/System/Applications")):
        if base.is_dir():
            paths.update(path for path in base.iterdir() if path.suffix.lower() == ".app")
    result = []
    # Enumerate full helper paths only for selected apps. The picker remains fast.
    for path in sorted(paths, key=lambda item: item.name.casefold()):
        try:
            path, info = app_identity(path)
            executable = path / "Contents/MacOS" / info.get("CFBundleExecutable", "")
            processes = [str(executable)] if executable.is_file() else []
            processes.extend(item for item in observed if item.startswith(str(path) + "/"))
            result.append({"id": info.get("CFBundleIdentifier", str(path)),
                           "name": info.get("CFBundleDisplayName") or info.get("CFBundleName") or path.stem,
                           "path": str(path), "processPaths": sorted(set(processes))})
        except (RoutingError, OSError, ValueError, plistlib.InvalidFileException):
            continue
    return result


def validate_rules(rules, check_apps=True):
    if not isinstance(rules, list):
        raise RoutingError("应用规则格式无效。")
    result = []
    seen = set()
    for rule in rules:
        if not isinstance(rule, dict) or not isinstance(rule.get("id"), str) or not rule["id"] or rule["id"] in seen:
            raise RoutingError("应用规则需要唯一标识。")
        seen.add(rule["id"])
        supplied_path = Path(os.path.expanduser(str(rule.get("appPath", ""))))
        if not supplied_path.is_absolute():
            raise RoutingError("应用规则需要使用 .app 的完整路径。")
        app = supplied_path.resolve()
        if not app.is_absolute() or app.suffix.lower() != ".app" or any(char in str(app) for char in ("\n", "\r")):
            raise RoutingError("应用规则需要使用 .app 的完整路径。")
        if check_apps:
            _, info = app_identity(app)
            bundle_id = info["CFBundleIdentifier"]
        else:
            bundle_id = str(rule.get("bundleID", ""))
        kind = rule.get("outboundType", "proxy")
        if kind not in ("proxy", "wifi", "wired", "company", "anheng"):
            raise RoutingError("应用规则出口类型无效。")
        name = str(rule.get("outboundName", ""))
        if kind == "proxy" and ((rule.get("enabled", True) and not name) or any(char in name for char in (",", "\n", "\r"))):
            raise RoutingError("请选择可用于规则的代理组，组名需要避免逗号和换行。")
        paths = rule.get("processPaths", [])
        if not isinstance(paths, list) or any(not isinstance(item, str) or not Path(item).is_absolute() or "\n" in item for item in paths):
            raise RoutingError("辅助进程路径需要位于所选应用包内。")
        paths = [str(Path(item).resolve()) for item in paths]
        if any(not item.startswith(str(app) + "/") for item in paths):
            raise RoutingError("辅助进程路径需要位于所选应用包内。")
        validated = {"id": rule["id"], "appPath": str(app), "appName": str(rule.get("appName") or app.stem),
                       "processPaths": sorted(set(paths)), "outboundType": kind,
                       "outboundName": name, "enabled": bool(rule.get("enabled", True)), "bundleID": bundle_id}
        if not check_apps and type(rule.get("listenerPort")) is int and 1024 <= rule["listenerPort"] <= 65535:
            validated["listenerPort"] = rule["listenerPort"]
            for key in ("listenerName", "relayProcessPath"):
                if rule.get(key):
                    validated[key] = str(rule[key])
        result.append(validated)
    enabled_paths = [rule["appPath"] for rule in result if rule["enabled"]]
    if len(enabled_paths) != len(set(enabled_paths)):
        raise RoutingError("同一应用当前需要选择一个出口。")
    return result


def scutil_top_value(text, key):
    entries = [match for line in text.splitlines()
               for match in [re.match(r"^([ \t]+)([A-Za-z][A-Za-z0-9_-]*)\s*:\s*(.*)$", line)] if match]
    child_indent = min((len(match[1]) for match in entries), default=0)
    return next((match[3].strip() for match in entries if len(match[1]) == child_indent and match[2] == key), "")


def network_interfaces():
    output = command(["/usr/sbin/networksetup", "-listnetworkserviceorder"])
    result = []
    name = ""
    for line in output.splitlines():
        service = re.match(r"^\((?:\d+|\*)\) (.+)$", line)
        if service:
            name = service[1]
        device = re.search(r"Device: ([^)]+)\)", line)
        if not device or not device[1].startswith("en"):
            continue
        interface = device[1]
        active = bool(re.search(r"^\s*status: active$", command(["/sbin/ifconfig", interface]), re.MULTILINE))
        hardware = re.search(r"Hardware Port: (.*?), Device:", line)
        kind = "wifi" if hardware and hardware[1] in ("Wi-Fi", "AirPort") else "wired"
        result.append({"id": interface, "name": name, "kind": kind, "supported": active,
                       "detail": "接口绑定可用，实际业务出口需查看连接并验证。" if active else "接口当前未连接。"})
    vpn_output = command(["/usr/sbin/scutil", "--nc", "list"])
    found_kinds = set()
    for line in vpn_output.splitlines():
        match = re.search(r'\(([^)]+)\)\s+([A-Fa-f0-9-]{36})\s+.*?"([^"]+)"', line)
        if not match:
            continue
        state, service_id, service_name = match.groups()
        kind = "anheng" if service_name == "SecGateAccess" else "company"
        found_kinds.add(kind)
        state_text = command(["/usr/sbin/scutil"], "show State:/Network/Service/{}/IPv4\n".format(service_id)) if state == "Connected" else ""
        interface = scutil_top_value(state_text, "InterfaceName")
        if not re.fullmatch(r"[A-Za-z][A-Za-z0-9]*", interface):
            interface = ""
        supported = state == "Connected" and bool(interface)
        result.append({"id": service_id, "name": service_name, "kind": kind, "interface": interface,
                       "supported": supported, "verified": False,
                       "detail": "可试用接口绑定，实际出站和企业策略兼容性待实机验证。" if supported else "VPN 当前未连接或未提供 IPv4 接口。"})
    for kind, name in (("company", "主 VPN"), ("anheng", "副 VPN")):
        if kind not in found_kinds:
            result.append({"id": kind, "name": name, "kind": kind, "supported": False,
                           "verified": False, "detail": "尚未发现对应 VPN 服务，请先在本机配置。"})
    return result


def section_span(lines, key):
    matches = [index for index, line in enumerate(lines) if re.match(r"^" + re.escape(key) + r":", line)]
    if len(matches) > 1:
        raise RoutingError("完整配置存在重复字段 " + key)
    if not matches:
        return None
    start = matches[0]
    end = next((index for index in range(start + 1, len(lines)) if re.match(r"^[A-Za-z0-9_-]+:", lines[index])), len(lines))
    return start, end


def set_scalar(text, key, value):
    lines = text.splitlines(keepends=True)
    span = section_span(lines, key)
    replacement = key + ": " + json.dumps(value, ensure_ascii=False) + "\n"
    if span:
        lines[span[0]:span[1]] = [replacement]
    else:
        lines.extend(["\n", replacement])
    return "".join(lines)


def prepend_list(text, key, entries):
    if not entries:
        return text
    lines = text.splitlines(keepends=True)
    span = section_span(lines, key)
    if not span:
        return text.rstrip() + "\n" + key + ":\n" + "".join("  - " + json.dumps(item, ensure_ascii=False) + "\n" for item in entries)
    start, end = span
    tail = lines[start].split(":", 1)[1].split("#", 1)[0].strip()
    if tail.lower() not in ("", "[]", "null", "~"):
        raise RoutingError("完整配置的 {} 需要使用块列表格式。".format(key))
    indent = next((re.match(r"^(\s*)-", line)[1] for line in lines[start + 1:end] if re.match(r"^\s*-", line)), "  ")
    generated = [indent + "- " + json.dumps(item, ensure_ascii=False) + "\n" for item in entries]
    lines[start] = key + ":\n"
    lines[start + 1:start + 1] = generated
    return "".join(lines)


def preserve_tun(text, enabled):
    lines = text.splitlines(keepends=True)
    span = section_span(lines, "tun")
    if not span:
        return text.rstrip() + "\ntun:\n  enable: " + str(enabled).lower() + "\n"
    start, end = span
    tail = lines[start].split(":", 1)[1].strip()
    if tail and not tail.startswith("#"):
        try:
            config = json.loads(tail)
            config["enable"] = enabled
            return set_scalar(text, "tun", config)
        except (ValueError, TypeError):
            raise RoutingError("完整配置中的 tun 需要使用块映射或 JSON 格式。")
    indents = [len(match[1]) for line in lines[start + 1:end]
               for match in [re.match(r"^(\s+)[A-Za-z0-9_-]+:", line)] if match]
    child_indent = min(indents) if indents else 2
    for index in range(start + 1, end):
        match = re.match(r"^(\s+)enable:", lines[index])
        if match and len(match[1]) == child_indent:
            lines[index] = match[1] + "enable: " + str(enabled).lower() + "\n"
            return "".join(lines)
    lines.insert(start + 1, " " * child_indent + "enable: " + str(enabled).lower() + "\n")
    return "".join(lines)


def escaped_regex_path(path):
    escaped = re.sub(r"([\\.^$|?*+()\[\]{}])", r"\\\1", path.rstrip("/"))
    return escaped.replace(",", r"\x2c")


def regex_path_prefix(path):
    return "^" + escaped_regex_path(path) + "/.*$"


def rule_outbound(rule):
    if rule["outboundType"] == "proxy":
        return rule["outboundName"]
    return RULE_PREFIX + hashlib.sha256(rule["id"].encode()).hexdigest()[:12] + "-" + rule["outboundType"]


def compiled_rules(rules, proxy_names, interfaces, terminal_adapters=None):
    generated = []
    proxies = []
    expanded = []
    interface_map = {item["id"]: item for item in interfaces}
    for rule in rules:
        if not rule["enabled"]:
            expanded.append(copy.deepcopy(rule))
            continue
        app = inspect_app(rule["appPath"])
        paths = sorted(set(app["processPaths"]) | set(rule["processPaths"]))
        kind = rule["outboundType"]
        if kind == "proxy":
            outbound = rule["outboundName"]
            if outbound not in proxy_names:
                raise RoutingError("代理组已不存在，请刷新后重新选择 " + outbound)
        else:
            interface = interface_map.get(rule["outboundName"])
            if not interface or interface["kind"] != kind or not interface["supported"]:
                raise RoutingError("所选网络或 VPN 接口当前未连接，请刷新出口后重试。")
            outbound = rule_outbound(rule)
            proxies.append({"name": outbound, "type": "direct", "udp": True, "interface-name": interface.get("interface") or interface["id"]})
        expanded_rule = {**rule, "bundleID": app["id"], "processPaths": paths}
        for key in ("listenerName", "listenerPort", "relayProcessPath"):
            expanded_rule.pop(key, None)
        if app["id"] == GHOSTTY_ID:
            adapter = (terminal_adapters or {}).get(rule["id"])
            if not adapter:
                raise RoutingError("Ghostty 专用代理入口尚未准备，请重新启用应用规则。")
            expanded_rule.update({"relayProcessPath": adapter["path"], "listenerPort": adapter["port"]})
            if "," in adapter["path"]:
                generated.append("PROCESS-PATH-REGEX,^" + escaped_regex_path(adapter["path"]) + "$," + outbound)
            else:
                generated.append("PROCESS-PATH," + adapter["path"] + "," + outbound)
        for path in paths:
            if "," not in path and "\r" not in path:
                generated.append("PROCESS-PATH," + path + "," + outbound)
        generated.append("PROCESS-PATH-REGEX," + regex_path_prefix(app["path"]) + "," + outbound)
        expanded.append(expanded_rule)
    return generated, proxies, expanded


def build_overlay(source, rules, direct_proxies, runtime, listeners=None):
    try:
        structured = json.loads(source)
    except ValueError:
        structured = None
    if structured is not None:
        if isinstance(structured, dict):
            for key in ("rules", "proxies", "listeners"):
                if key in structured and structured[key] is None:
                    structured[key] = []
        if not isinstance(structured, dict) or any(not isinstance(structured.get(key, []), list) for key in ("rules", "proxies", "listeners")):
            raise RoutingError("完整 JSON 配置中的 rules、proxies 和 listeners 需要使用数组。")
        structured["rules"] = rules + structured.get("rules", [])
        structured["proxies"] = direct_proxies + structured.get("proxies", [])
        if listeners:
            structured["listeners"] = listeners + structured.get("listeners", [])
        for key in RUNTIME_SCALARS:
            if key in runtime and isinstance(runtime[key], (str, bool, int, float)):
                structured[key] = runtime[key]
        structured["find-process-mode"] = "always"
        if isinstance(runtime.get("tun"), dict) and "enable" in runtime["tun"]:
            structured.setdefault("tun", {})["enable"] = bool(runtime["tun"]["enable"])
        return json.dumps(structured, ensure_ascii=False)
    text = prepend_list(source, "rules", rules)
    text = prepend_list(text, "proxies", direct_proxies)
    text = prepend_list(text, "listeners", listeners or [])
    for key in RUNTIME_SCALARS:
        if key in runtime and isinstance(runtime[key], (str, bool, int, float)):
            text = set_scalar(text, key, runtime[key])
    text = set_scalar(text, "find-process-mode", "always")
    if isinstance(runtime.get("tun"), dict) and "enable" in runtime["tun"]:
        text = preserve_tun(text, bool(runtime["tun"]["enable"]))
    return text


def routing_digest(rules, direct_proxies):
    content = json.dumps({"rules": rules, "directProxies": direct_proxies},
                         ensure_ascii=False, sort_keys=True)
    return hashlib.sha256(content.encode()).hexdigest()


def saved_routing_digest(store, saved):
    if saved.get("routingDigest"):
        return saved["routingDigest"]
    # Older versions saved the complete overlay. Tool-created YAML proxy entries
    # are single-line JSON mappings, so migration does not require a YAML parser.
    overlay = store.text(OVERLAY_FILE)
    if not overlay or not saved.get("expectedRules"):
        return None
    try:
        structured = json.loads(overlay)
    except ValueError:
        lines = overlay.splitlines()
        span = section_span(lines, "proxies")
        proxies = []
        if span:
            for line in lines[span[0] + 1:span[1]]:
                match = re.match(r"^\s*-\s*(\{.*\})\s*$", line)
                if match:
                    try:
                        proxies.append(json.loads(match[1]))
                    except ValueError:
                        continue
    else:
        if not isinstance(structured, dict) or not isinstance(structured.get("proxies", []) or [], list):
            return None
        proxies = structured.get("proxies", []) or []
    direct_proxies = [proxy for proxy in proxies if isinstance(proxy, dict) and
                      str(proxy.get("name", "")).startswith(RULE_PREFIX) and proxy.get("type") == "direct"]
    return routing_digest(saved["expectedRules"], direct_proxies)


def baseline_payload(source, runtime):
    # Use the same scalar preservation while leaving source process rules intact.
    text = build_overlay(source, [], [], runtime)
    try:
        original = json.loads(source)
    except ValueError:
        match = re.search(r"^find-process-mode:\s*(.*)$", source, re.MULTILINE)
        return set_scalar(text, "find-process-mode", yaml_scalar(match[1]) if match else "strict")
    data = json.loads(text)
    data["find-process-mode"] = original.get("find-process-mode", "strict")
    return json.dumps(data, ensure_ascii=False)


def source_scalar(source, key, default):
    if source.lstrip().startswith("{"):
        return json.loads(source).get(key, default)
    match = re.search(r"^" + re.escape(key) + r":\s*(.*)$", source, re.MULTILINE)
    return yaml_scalar(match[1]) if match else default


def runtime_snapshot(runtime, source):
    captured = {key: runtime[key] for key in RUNTIME_SCALARS
                if key in runtime and isinstance(runtime[key], (str, bool, int, float))}
    captured["find-process-mode"] = runtime.get("find-process-mode", source_scalar(source, "find-process-mode", "strict"))
    if isinstance(runtime.get("tun"), dict) and "enable" in runtime["tun"]:
        captured["tun"] = {"enable": bool(runtime["tun"]["enable"])}
    return captured


def session_snapshot(settings, store_dir):
    """Capture core settings before the outer application changes this session."""
    controller = Controller(settings)
    source = controller.source()
    runtime = controller.request("/configs")
    captured = runtime_snapshot(runtime, source)
    store = Storage(store_dir)
    saved = store.read(RUNTIME_FILE, {})
    own_live = (saved.get("controller") == controller.fingerprint and bool(saved.get("expectedRules")) and
                saved.get("status") != "reset" and
                bool(expected_rule_keys(saved["expectedRules"]).intersection(live_rule_keys(controller.request("/rules")))))
    notes = []
    if own_live:
        original = saved.get("originalRuntime") or {}
        captured["find-process-mode"] = original.get("find-process-mode", source_scalar(source, "find-process-mode", "strict"))
        if runtime.get("mode") == "rule":
            captured["mode"] = original.get("mode", source_scalar(source, "mode", "rule"))
        if not original or saved.get("originalRuntimeInferred"):
            notes.append("检测到此前应用分流，历史原始运行值未保存，规则模式和进程识别使用当前源配置的值。")
    return {"version": 1, "provider": settings.get("provider", "flclash"), "controller": controller.fingerprint, "runtime": captured,
            "selectors": selections(controller.request("/proxies")), "hadToolOverlay": own_live,
            "configPath": str(controller.source_path), "notes": notes}


def restore_session(snapshot, settings, store_dir):
    """Remove tool additions using the latest source and restore captured switches."""
    if not isinstance(snapshot, dict) or snapshot.get("version") != 1 or not isinstance(snapshot.get("runtime"), dict):
        raise RoutingError("代理核心会话快照无效。")
    store = Storage(store_dir)
    with store.locked():
        document = state_document(store)
        document.update({"enabled": False, "suspended": True})
        store.write(STATE_FILE, document)
        stop_relays(store)
        controller = Controller(settings)
        same_flclash_source = (settings.get("provider", "flclash") == "flclash" and
                               snapshot.get("provider", "flclash") == "flclash" and
                               bool(snapshot.get("configPath")) and controller.source_path is not None and
                               Path(snapshot["configPath"]).expanduser().resolve() == controller.source_path.resolve())
        if snapshot.get("controller") != controller.fingerprint and not same_flclash_source:
            raise RoutingError("代理控制接口已更换，请使用会话开始时的客户端设置恢复。")
        managed_connections = managed_connection_candidates(controller, store, document["activeRules"])
        source = controller.source()
        captured = snapshot["runtime"]
        payload = build_overlay(source, [], [], captured)
        process_mode = captured.get("find-process-mode", source_scalar(source, "find-process-mode", "strict"))
        if source.lstrip().startswith("{"):
            data = json.loads(payload)
            data["find-process-mode"] = process_mode
            payload = json.dumps(data, ensure_ascii=False)
        else:
            payload = set_scalar(payload, "find-process-mode", process_mode)
        load_overlay(controller, payload, snapshot.get("selectors", {}))
        # FlClash's executor deliberately leaves listener and TUN changes to PATCH.
        controller.request("/configs", "PATCH", captured)
        actual = runtime_snapshot(controller.request("/configs"), source)
        if any(actual.get(key) != value for key, value in captured.items()):
            raise RoutingError("代理核心会话恢复尚未确认，请保持客户端运行并重试。")
        closed = close_managed_connections(controller, managed_connections)
        document.update({"suspended": False})
        store.write(STATE_FILE, document)
        saved = store.read(RUNTIME_FILE, {})
        saved.update({"status": "reset", "restoredAt": time.time(), "managedRules": [], "ownedExpectedRules": [],
                      "expectedRules": [], "previousExpectedRules": []})
        store.write(RUNTIME_FILE, saved)
    return {"enabled": False, "suspended": False, "applied": False, "closedConnections": closed,
            "message": "已移除应用分流并恢复会话开始前的代理核心运行设置。"}


def live_rule_keys(response):
    result = set()
    for rule in response.get("rules", []):
        kind = str(rule.get("type", "")).replace("-", "").lower()
        if kind in ("processpath", "processpathregex", "inname"):
            result.add((kind, str(rule.get("payload", "")), str(rule.get("proxy", ""))))
    return result


def expected_rule_keys(rules):
    result = set()
    for rule in rules:
        kind, payload, outbound = rule.split(",", 2)
        result.add((kind.replace("-", "").lower(), payload, outbound))
    return result


def socks_listener_ready(port):
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=0.5) as connection:
            connection.sendall(b"\x05\x01\x00")
            response = b""
            while len(response) < 2:
                part = connection.recv(2 - len(response))
                if not part:
                    return False
                response += part
            return response == b"\x05\x00"
    except OSError:
        return False


def available_listener_port(port=0):
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
            listener.bind(("127.0.0.1", port))
            return listener.getsockname()[1]
    except OSError:
        raise RoutingError("Ghostty 专用代理端口已被其他进程占用，请停用旧入口后重试。")


def relay_process_identity(pid):
    return {"start": command(["/bin/ps", "-p", str(pid), "-o", "lstart="]).strip(),
            "path": command(["/bin/ps", "-p", str(pid), "-o", "comm="]).strip()}


def relay_matches(record):
    if type(record.get("pid")) is not int or record["pid"] <= 1 or not record.get("start") or not record.get("path"):
        return False
    identity = relay_process_identity(record["pid"])
    return identity["start"] == record["start"] and bool(identity["path"]) and Path(identity["path"]).resolve() == Path(record["path"]).resolve()


def stop_relay(record):
    pid = record.get("pid")
    if type(pid) is not int or pid <= 1:
        raise RoutingError("Ghostty 代理进程记录无效，已停止自动清理。")
    identity = relay_process_identity(pid)
    if not identity["start"]:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return
        raise RoutingError("无法核对 Ghostty 代理进程身份，请重试恢复。")
    if identity["start"] != record.get("start") or not identity["path"] or Path(identity["path"]).resolve() != Path(record["path"]).resolve():
        return
    try:
        os.kill(pid, signal.SIGTERM)
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline:
            if not relay_matches(record):
                return
            time.sleep(0.05)
        if relay_matches(record):
            os.kill(pid, signal.SIGKILL)
            deadline = time.monotonic() + 1
            while time.monotonic() < deadline:
                if not relay_matches(record):
                    return
                time.sleep(0.05)
            if relay_matches(record):
                raise RoutingError("Ghostty 代理进程尚未停止，请重试恢复。")
    except ProcessLookupError:
        return


def stop_relays(store):
    remaining = []
    errors = []
    for record in store.read(RELAY_STATE_FILE, []):
        try:
            stop_relay(record)
        except (OSError, RoutingError) as error:
            remaining.append(record)
            errors.append(str(error))
    store.write(RELAY_STATE_FILE, remaining)
    if errors:
        raise RoutingError("Ghostty 代理进程清理尚未完成，" + " ".join(errors))


def prepare_relays(store, rules, active_rules, runtime, settings):
    previous = {rule["id"]: rule for rule in active_rules if rule.get("listenerPort")}
    running = {record["ruleID"]: record for record in store.read(RELAY_STATE_FILE, [])}
    plans = []
    for rule in rules:
        if not rule["enabled"]:
            continue
        _, info = app_identity(rule["appPath"])
        if info["CFBundleIdentifier"] != GHOSTTY_ID:
            continue
        mixed_port = runtime.get("mixed-port", 0)
        if not mixed_port and settings.get("httpPort") == settings.get("socksPort"):
            mixed_port = settings.get("httpPort", 0)
        if type(mixed_port) is not int or not 1 <= mixed_port <= 65535:
            raise RoutingError("Ghostty 代理终端需要客户端已启用本机 mixed HTTP/SOCKS 端口。")
        component = Path(RELAY_BINARY)
        if not component.is_file():
            raise RoutingError("Ghostty 原生代理组件尚未安装，请重新安装完整应用。")
        directory = store.directory.resolve() / "app-routing-relays" / hashlib.sha256(rule["id"].encode()).hexdigest()[:16]
        directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        path = directory / "NetworkProxyRelay"
        record = running.get(rule["id"], {})
        owned_running = relay_matches(record)
        if not owned_running:
            fd, temporary = tempfile.mkstemp(prefix="relay.", dir=directory)
            os.close(fd)
            try:
                shutil.copyfile(component, temporary)
                Path(temporary).chmod(0o700)
                os.replace(temporary, path)
            finally:
                if os.path.exists(temporary):
                    os.unlink(temporary)
        prior = previous.get(rule["id"], {})
        port = record.get("port") if owned_running else (prior.get("listenerPort") if prior.get("appPath") == rule["appPath"] else None)
        if not owned_running:
            port = available_listener_port(port or 0)
        if port in [plan["port"] for plan in plans]:
            raise RoutingError("Ghostty 专用代理端口分配冲突，请重试。")
        host = settings.get("host", "127.0.0.1") if settings.get("provider") == "clash" else "127.0.0.1"
        if host not in ("127.0.0.1", "localhost", "::1"):
            raise RoutingError("Ghostty 代理终端需要本机回环代理地址。")
        plans.append({"ruleID": rule["id"], "path": str(path), "port": port,
                      "upstreamHost": host, "upstreamPort": mixed_port})
    return plans


def activate_relays(store, plans):
    records = store.read(RELAY_STATE_FILE, [])
    required = {plan["ruleID"]: plan for plan in plans}
    kept = []
    for record in records:
        plan = required.get(record["ruleID"])
        if plan and all(record.get(key) == plan.get(key) for key in ("path", "port", "upstreamHost", "upstreamPort")) and relay_matches(record):
            kept.append(record)
        else:
            stop_relay(record)
    store.write(RELAY_STATE_FILE, kept)
    for plan in plans:
        if any(record["ruleID"] == plan["ruleID"] for record in kept):
            continue
        argv = [plan["path"], "--listen-port", str(plan["port"]), "--upstream-host", plan["upstreamHost"],
                "--upstream-port", str(plan["upstreamPort"])]
        log_path = Path(plan["path"]).parent / "relay-error.log"
        fd = os.open(log_path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        with os.fdopen(fd, "ab") as log:
            process = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                       stderr=log, start_new_session=True, close_fds=True)
        try:
            deadline = time.monotonic() + 2
            identity = {"start": "", "path": ""}
            while time.monotonic() < deadline:
                identity = relay_process_identity(process.pid)
                if identity["start"] and identity["path"] and Path(identity["path"]).resolve() == Path(plan["path"]).resolve():
                    break
                if process.poll() is not None:
                    raise RoutingError("Ghostty 原生代理组件启动失败，请检查本机组件运行权限。")
                time.sleep(0.05)
            if not identity["start"] or not identity["path"] or Path(identity["path"]).resolve() != Path(plan["path"]).resolve():
                raise RoutingError("无法确认 Ghostty 原生代理进程身份。")
            kept.append({**plan, "pid": process.pid, "start": identity["start"]})
            store.write(RELAY_STATE_FILE, kept)
        except Exception:
            if process.poll() is None:
                process.terminate()
                try:
                    process.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait(timeout=2)
            raise
    deadline = time.monotonic() + 3
    while True:
        if all(relay_matches(record) and socks_listener_ready(record["port"]) for record in kept):
            return
        if time.monotonic() >= deadline:
            raise RoutingError("Ghostty 原生代理入口尚未就绪，请检查客户端本机 mixed 端口。")
        time.sleep(0.1)


def verify_terminal_listeners(rules, store=None):
    records = {record["ruleID"]: record for record in store.read(RELAY_STATE_FILE, [])} if store else {}
    for rule in rules:
        if rule["enabled"] and rule.get("relayProcessPath") and not relay_matches(records.get(rule["id"], {})):
            raise RoutingError("Ghostty 原生代理进程已停止，请重新启用应用规则。")
        if rule["enabled"] and rule.get("listenerPort") and not socks_listener_ready(rule["listenerPort"]):
            raise RoutingError("代理核心未能启动 Ghostty 专用代理入口，请检查端口和核心版本。")


def proxy_groups(response):
    return sorted(name for name, proxy in response.get("proxies", {}).items()
                  if proxy.get("all") is not None or str(proxy.get("type", "")).lower() in GROUP_TYPES)


def selections(response):
    return {name: proxy["now"] for name, proxy in response.get("proxies", {}).items()
            if proxy.get("now") and str(proxy.get("type", "")).lower() == "selector"}


def restore_selections(controller, selected):
    available = controller.request("/proxies").get("proxies", {})
    for name, value in selected.items():
        if value in available.get(name, {}).get("all", []):
            controller.request("/proxies/" + urllib.parse.quote(name, safe=""), "PUT", {"name": value})


def load_overlay(controller, payload, selected):
    controller.request("/configs?force=true", "PUT", {"payload": payload})
    restore_selections(controller, selected)


def state_document(store):
    document = store.read(STATE_FILE, {"rules": [], "enabled": False, "suspended": False})
    document["rules"] = validate_rules(document.get("rules", []), check_apps=False)
    document.setdefault("enabled", False)
    document.setdefault("suspended", False)
    document["activeRules"] = validate_rules(document.get("activeRules", document["rules"] if document["enabled"] else []), check_apps=False)
    return document


def status(store, settings, discover=False):
    document = state_document(store)
    if not discover and not document["rules"] and not document["enabled"]:
        return {"rules": [], "activeRules": [], "enabled": False, "suspended": document["suspended"],
                "applied": False, "proxyGroups": [], "interfaces": [],
                "capabilities": {"canApply": False, "reason": "点击刷新读取代理组和出口后添加应用规则。",
                                 "notes": NOTES}, "message": "应用分流当前未启用。"}
    interfaces = network_interfaces()
    capabilities = {"canApply": False, "reason": "", "processMode": "unknown", "tunEnabled": False,
                    "configPath": "", "notes": NOTES}
    groups = []
    observed = False
    try:
        controller = Controller(settings)
        source = controller.source()
        capabilities["configPath"] = str(controller.source_path)
        runtime = controller.request("/configs")
        groups = proxy_groups(controller.request("/proxies"))
        capabilities.update({"processMode": str(runtime.get("find-process-mode", "unknown")),
                             "tunEnabled": bool(runtime.get("tun", {}).get("enable", False))})
        # Validate the source shape without changing any live settings.
        build_overlay(source, ["PROCESS-PATH,/NetworkScenes/validation,DIRECT"], [], runtime)
        capabilities["canApply"] = True
        saved = store.read(RUNTIME_FILE, {})
        if saved.get("controller") == controller.fingerprint and saved.get("expectedRules") and saved.get("status") != "reset":
            observed = expected_rule_keys(saved["expectedRules"]).issubset(live_rule_keys(controller.request("/rules")))
            if observed:
                observed = all(socks_listener_ready(rule["listenerPort"]) for rule in document["activeRules"]
                               if rule["enabled"] and rule.get("listenerPort"))
            if observed:
                records = {record["ruleID"]: record for record in store.read(RELAY_STATE_FILE, [])}
                observed = all(relay_matches(records.get(rule["id"], {})) for rule in document["activeRules"]
                               if rule["enabled"] and rule.get("relayProcessPath"))
    except (RoutingError, OSError, ValueError) as error:
        capabilities["reason"] = str(error)
    return {"rules": document["rules"], "activeRules": document["activeRules"], "enabled": bool(document["enabled"]),
            "suspended": bool(document["suspended"]), "applied": observed,
            "proxyGroups": groups, "interfaces": interfaces, "capabilities": capabilities,
            "message": "应用分流已暂停。" if document["suspended"] else ("应用规则已载入，实际命中请查看连接记录。" if observed else "应用分流设置已读取。")}


def apply_rules(store, settings, reconcile=False, use_active=False):
    document = state_document(store)
    original_document = copy.deepcopy(document)
    requested = document["activeRules"] if reconcile or use_active else document["rules"]
    if not any(rule["enabled"] for rule in requested):
        document.update({"enabled": False, "suspended": False, "activeRules": []})
        store.write(STATE_FILE, document)
        remove_overlay(store, settings)
        return {"rules": document["rules"], "activeRules": [], "enabled": False,
                "suspended": False, "applied": False, "message": "应用规则已停用。"}
    controller = Controller(settings)
    source = controller.source()
    runtime = controller.request("/configs")
    if (reconcile or use_active) and runtime.get("mode") != "rule":
        raise RoutingError("应用分流需要规则模式，请先在网络场景中设置规则模式。")
    target_runtime = copy.deepcopy(runtime)
    target_runtime["mode"] = "rule"
    proxies = controller.request("/proxies")
    saved = store.read(RUNTIME_FILE, {})
    live = live_rule_keys(controller.request("/rules"))
    own_overlay_live = saved.get("controller") == controller.fingerprint and bool(saved.get("expectedRules")) and expected_rule_keys(saved["expectedRules"]).issubset(live)
    previous_relays = store.read(RELAY_STATE_FILE, [])
    relay_plans = prepare_relays(store, requested, document["activeRules"], runtime, settings)
    adapters = {plan["ruleID"]: plan for plan in relay_plans}
    rules, direct_proxies, expanded = compiled_rules(requested, set(proxies.get("proxies", {})), network_interfaces(), adapters)
    payload = build_overlay(source, rules, direct_proxies, target_runtime)
    digest = hashlib.sha256(payload.encode()).hexdigest()
    desired_routing_digest = routing_digest(rules, direct_proxies)
    expected = expected_rule_keys(rules)
    if (reconcile and saved.get("controller") == controller.fingerprint and
            saved_routing_digest(store, saved) == desired_routing_digest and expected.issubset(live)):
        activate_relays(store, relay_plans)
        if saved.get("routingDigest") != desired_routing_digest:
            saved["routingDigest"] = desired_routing_digest
            store.write(RUNTIME_FILE, saved)
        return {"message": "应用规则保持有效。", "rules": document["rules"], "activeRules": expanded, "enabled": True,
                "suspended": False, "applied": True}
    rollback = baseline_payload(source, runtime)
    rollback_has_overlay = False
    if saved.get("controller") == controller.fingerprint and saved.get("expectedRules") and expected_rule_keys(saved["expectedRules"]).issubset(live):
        previous = store.text(OVERLAY_FILE)
        if previous:
            rollback = build_overlay(previous, [], [], runtime)
            rollback_has_overlay = True
    selected = selections(proxies)
    original_runtime = runtime_snapshot(runtime, source)
    inferred_original = False
    if own_overlay_live:
        if saved.get("originalRuntime"):
            original_runtime = saved["originalRuntime"]
            inferred_original = bool(saved.get("originalRuntimeInferred"))
        else:
            original_runtime["find-process-mode"] = source_scalar(source, "find-process-mode", "strict")
            if runtime.get("mode") == "rule":
                original_runtime["mode"] = source_scalar(source, "mode", "rule")
            inferred_original = True
    pending = {"controller": controller.fingerprint, "digest": digest, "routingDigest": desired_routing_digest,
               "expectedRules": rules,
               "previousExpectedRules": saved.get("expectedRules", []) if rollback_has_overlay else [],
               "originalRuntime": original_runtime, "originalRuntimeInferred": inferred_original,
               "sourcePath": str(controller.source_path), "time": time.time(), "status": "pending"}
    previous_owned = saved.get("ownedExpectedRules", saved.get("expectedRules", []) + saved.get("previousExpectedRules", [])) if saved.get("controller") == controller.fingerprint else []
    previous_managed = saved.get("managedRules", document["activeRules"]) if saved.get("controller") == controller.fingerprint else []
    pending["ownedExpectedRules"] = sorted(set(previous_owned + rules))
    pending["managedRules"] = merge_managed_rules(previous_managed, expanded)
    if controller.source() != source:
        raise RoutingError("代理源配置刚刚发生变更，请刷新后重试。")
    store.write(RUNTIME_FILE, pending)
    try:
        load_overlay(controller, payload, selected)
        if not expected.issubset(live_rule_keys(controller.request("/rules"))):
            raise RoutingError("代理核心尚未返回预期的应用规则。")
        if controller.request("/configs").get("mode") != "rule":
            raise RoutingError("代理客户端未保持规则模式，请检查是否自动重载。")
        activate_relays(store, relay_plans)
        verify_terminal_listeners(expanded, store)
        store.write(OVERLAY_FILE, payload, raw=True)
        pending["status"] = "applied"
        store.write(RUNTIME_FILE, pending)
        document.update({"activeRules": expanded, "enabled": True, "suspended": False})
        if not reconcile and not use_active:
            document["rules"] = expanded
        store.write(STATE_FILE, document)
    except Exception as error:
        pending["status"] = "failed"
        try:
            store.write(RUNTIME_FILE, pending)
        except OSError:
            pass
        try:
            latest_source = controller.source()
            if latest_source != source:
                rollback = baseline_payload(latest_source, controller.request("/configs"))
                rollback_has_overlay = False
            load_overlay(controller, rollback, selected)
            activate_relays(store, previous_relays)
            restored = saved if rollback_has_overlay else {"controller": controller.fingerprint, "status": "reset"}
            if rollback_has_overlay:
                store.write(OVERLAY_FILE, rollback, raw=True)
            store.write(RUNTIME_FILE, restored)
            store.write(STATE_FILE, original_document)
        except Exception:
            raise RoutingError(str(error) + " 恢复尚未完成，请检查代理客户端并使用停用功能重试。")
        raise RoutingError(str(error) + " 已恢复切换前的代理配置。")
    return {"rules": document["rules"], "activeRules": expanded, "enabled": True, "suspended": False, "applied": True,
            "message": "应用规则已载入，已建立连接会保持原出站。请通过新连接记录验证实际命中。"}


def remove_overlay(store, settings):
    stop_relays(store)
    saved = store.read(RUNTIME_FILE, {})
    if not saved.get("expectedRules") or saved.get("status") == "reset":
        return
    controller = Controller(settings)
    if saved.get("controller") != controller.fingerprint:
        raise RoutingError("代理控制接口已更换，请使用原接口停用原有应用分流。")
    live = live_rule_keys(controller.request("/rules"))
    previous_expected = saved.get("previousExpectedRules", [])
    owned_keys = expected_rule_keys(saved["expectedRules"]) | expected_rule_keys(previous_expected)
    if owned_keys.intersection(live):
        runtime = controller.request("/configs")
        source = controller.source()
        selected = selections(controller.request("/proxies"))
        load_overlay(controller, baseline_payload(source, runtime), selected)
    saved["status"] = "reset"
    store.write(RUNTIME_FILE, saved)


def terminal_connection(rule, path, metadata):
    if not rule["enabled"]:
        return False
    if rule.get("relayProcessPath") and path == rule["relayProcessPath"]:
        return True
    if not rule.get("listenerName"):
        return False
    inbound_name = str(metadata.get("inboundName") or "")
    if inbound_name:
        return inbound_name == rule["listenerName"]
    return (str(metadata.get("inboundPort") or "") == str(rule.get("listenerPort")) and
            str(metadata.get("inboundIP")) in ("127.0.0.1", "::1"))


def merge_managed_rules(previous, current):
    merged = {}
    for rule in previous + current:
        if not rule["enabled"]:
            continue
        key = (rule["id"], rule["appPath"], rule["outboundType"], rule["outboundName"],
               rule.get("relayProcessPath", ""), rule.get("listenerName", ""))
        paths = set(merged.get(key, {}).get("processPaths", [])) | set(rule["processPaths"])
        merged[key] = {**rule, "processPaths": sorted(paths)}
    return list(merged.values())


def actual_rule_match(rule, item):
    expected_payloads = set(rule["processPaths"]) | {regex_path_prefix(rule["appPath"])}
    if rule.get("relayProcessPath"):
        expected_payloads.update({rule["relayProcessPath"], "^" + escaped_regex_path(rule["relayProcessPath"]) + "$"})
    kind = str(item.get("rule", "")).replace("-", "").lower()
    process_match = kind in ("processpath", "processpathregex") and item.get("rulePayload") in expected_payloads
    terminal_match = kind == "inname" and rule.get("listenerName") and item.get("rulePayload") == rule["listenerName"]
    return (process_match or terminal_match) and rule_outbound(rule) in item.get("chains", [])


def connection_records(controller, rules, app_path=None, response=None):
    result = []
    selected_path = str(Path(app_path).resolve()) if app_path else None
    response = controller.request("/connections") if response is None else response
    for item in response.get("connections", []):
        metadata = item.get("metadata") or {}
        path = str(metadata.get("processPath") or "")
        inbound_name = str(metadata.get("inboundName") or "")
        inbound_port = str(metadata.get("inboundPort") or "")
        candidates = [rule for rule in rules if rule["enabled"] and
                      (terminal_connection(rule, path, metadata) or path.startswith(rule["appPath"].rstrip("/") + "/"))]
        matched = next((rule for rule in candidates if actual_rule_match(rule, item)), None)
        configured = matched or next(iter(candidates), None)
        owning_path = configured["appPath"] if configured else ""
        if selected_path and owning_path != selected_path and not path.startswith(selected_path + "/"):
            continue
        result.append({"id": str(item.get("id", "")), "process": str(metadata.get("process") or ""),
                       "processPath": path, "host": str(metadata.get("host") or ""),
                       "destinationIP": str(metadata.get("destinationIP") or ""),
                       "destinationPort": str(metadata.get("destinationPort") or ""),
                       "rule": str(item.get("rule") or ""), "rulePayload": str(item.get("rulePayload") or ""),
                       "chains": [str(value) for value in item.get("chains", [])], "routingRuleID": matched["id"] if matched else "",
                       "configuredRuleID": configured["id"] if configured else "", "appPath": owning_path,
                       "ruleID": configured["id"] if configured else "", "inboundName": inbound_name,
                       "inboundPort": inbound_port})
    return result


def managed_connection_candidates(controller, store, active_rules):
    saved = store.read(RUNTIME_FILE, {})
    owned = saved.get("ownedExpectedRules", saved.get("expectedRules", []) + saved.get("previousExpectedRules", []))
    if not owned:
        return []
    expected = expected_rule_keys(owned)
    history = merge_managed_rules(saved.get("managedRules", []), active_rules)
    records = connection_records(controller, history)
    return [record for record in records if record["id"] and record["routingRuleID"] and
            any((str(record["rule"]).replace("-", "").lower(), record["rulePayload"], outbound) in expected
                for outbound in record["chains"])]


def close_managed_connections(controller, candidates):
    if not candidates:
        return 0
    baseline = live_rule_keys(controller.request("/rules"))
    closed = 0
    for record in candidates:
        kind = str(record["rule"]).replace("-", "").lower()
        if any((kind, record["rulePayload"], outbound) in baseline for outbound in record["chains"]):
            continue
        try:
            controller.request("/connections/" + urllib.parse.quote(record["id"], safe=""), "DELETE")
            closed += 1
        except RoutingError as error:
            if "HTTP 404" not in str(error):
                raise
    return closed


def ghostty_no_proxy(store):
    hosts = {"localhost", "127.0.0.1", "::1"}
    registry = store.read("managed-routes.json", {})
    hosts.update(host for host in registry if isinstance(host, str))
    for profile in store.read("profiles.json", []):
        hosts.update(str(profile[key]) for key in ("host", "companyHost") if profile.get(key))
        for key in ("dedicatedExtraHosts", "companyExtraHosts"):
            hosts.update(str(host) for host in profile.get(key, []))
        for check in (profile.get("checks") or {}).values():
            if isinstance(check, dict) and not check.get("enabled", True):
                continue
            url = check.get("url") if isinstance(check, dict) else check
            if not isinstance(url, str):
                continue
            try:
                host = urllib.parse.urlsplit(url).hostname
            except ValueError:
                continue
            try:
                if host and ipaddress.ip_address(host).is_private:
                    hosts.add(host)
            except ValueError:
                pass
    return ",".join(sorted(host for host in hosts if host and not any(char in host for char in (",", "\n", "\r", " "))))


def launch_ghostty(store, settings, payload):
    document = state_document(store)
    active = next((rule for rule in document["activeRules"] if rule["id"] == payload.get("ruleID") and rule["enabled"]), None)
    if not document["enabled"] or document["suspended"] or not active or active.get("bundleID") != GHOSTTY_ID or not active.get("listenerPort"):
        raise RoutingError("请先保存并启用 Ghostty 的应用规则，再启动代理终端。")
    draft = next((rule for rule in document["rules"] if rule["id"] == active["id"]), None)
    if not draft or any(draft[key] != active[key] for key in ("appPath", "enabled", "outboundType", "outboundName")):
        raise RoutingError("Ghostty 出口设置已修改，请先保存并启用后启动代理终端。")
    _, info = app_identity(active["appPath"])
    if info["CFBundleIdentifier"] != GHOSTTY_ID:
        raise RoutingError("所选应用已变更，请重新选择 Ghostty。")
    controller = Controller(settings)
    saved = store.read(RUNTIME_FILE, {})
    if saved.get("controller") != controller.fingerprint or not saved.get("expectedRules") or not expected_rule_keys(saved["expectedRules"]).issubset(live_rule_keys(controller.request("/rules"))):
        raise RoutingError("Ghostty 专用代理规则已被客户端重载，请重新启用应用规则。")
    if controller.request("/configs").get("mode") != "rule":
        raise RoutingError("Ghostty 代理终端需要已启用的规则模式。")
    verify_terminal_listeners([active], store)
    try:
        import ghostty_adapter
        arguments = {"app_path": active["appPath"], "host": "127.0.0.1", "http_port": active["listenerPort"],
                     "socks_port": active["listenerPort"], "no_proxy": ghostty_no_proxy(store)}
        launch = ghostty_adapter.launch_plan(**arguments) if payload.get("dryRun") else ghostty_adapter.launch(**arguments)
    except (OSError, ValueError, RuntimeError) as error:
        raise RoutingError("Ghostty 代理终端启动失败，" + str(error))
    return {"launchRequested": bool(launch.get("launchRequested")), "launchPlan": launch if payload.get("dryRun") else None,
            "activeRules": document["activeRules"], "enabled": True, "suspended": False, "applied": True,
            "message": "已生成 Ghostty 代理终端启动计划。" if payload.get("dryRun") else "已提交 Ghostty 新代理终端启动请求，请在新窗口核对代理环境和实际出口。"}


def dispatch(name, payload, store_dir, client_settings):
    store = Storage(store_dir)
    if name == "routing-apps":
        return {"apps": list_apps(payload.get("appPath"))}
    if name == "routing-status":
        return status(store, client_settings, discover=bool(payload.get("discover")))
    if name == "routing-connections":
        controller = Controller(client_settings)
        return {"connections": connection_records(controller, state_document(store)["activeRules"], payload.get("appPath")),
                "message": "已读取代理核心连接记录。"}
    with store.locked():
        document = state_document(store)
        if name == "routing-save":
            document["rules"] = validate_rules(payload.get("rules", []))
            store.write(STATE_FILE, document)
            return {"rules": document["rules"], "enabled": document["enabled"], "message": "应用规则已保存。"}
        if name == "routing-apply":
            return apply_rules(store, client_settings)
        if name == "routing-launch-ghostty":
            return launch_ghostty(store, client_settings, payload)
        if name in ("routing-reset", "routing-suspend"):
            document["suspended"] = name == "routing-suspend"
            if name == "routing-reset":
                document["enabled"] = False
            store.write(STATE_FILE, document)
            remove_overlay(store, client_settings)
            return {"rules": document["rules"], "enabled": document["enabled"], "suspended": document["suspended"],
                    "applied": False, "message": "应用分流已暂停。" if document["suspended"] else "应用分流已停用。"}
        if name == "routing-resume":
            if not document["enabled"]:
                return {"enabled": False, "message": "应用分流当前未启用。"}
            return apply_rules(store, client_settings, reconcile=True, use_active=True)
        if name == "routing-reconcile":
            if not document["enabled"] or document["suspended"]:
                return {"enabled": document["enabled"], "suspended": document["suspended"], "message": "应用分流当前保持暂停。"}
            return apply_rules(store, client_settings, reconcile=True)
    raise RoutingError("未知应用分流操作。")
