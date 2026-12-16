"""Launch a separate Ghostty instance with session-local proxy variables.

Ghostty configuration flags apply to the new instance's terminal surfaces.
The existing Ghostty configuration selects the shell or command to start.

Official references:
https://ghostty.org/docs/config
https://ghostty.org/docs/config/reference#env
"""

import ipaddress
from pathlib import Path
import plistlib
import subprocess


DEFAULT_APP_PATH = "/Applications/Ghostty.app"
DEFAULT_NO_PROXY = "localhost,127.0.0.1,::1"
BUNDLE_ID = "com.mitchellh.ghostty"


class GhosttyError(ValueError):
    """A terminal session could not be planned or requested."""


def _app_path(value):
    path = Path(value).expanduser().resolve()
    if path.suffix.lower() != ".app" or not path.is_dir():
        raise GhosttyError("请选择已安装的 Ghostty.app。")
    try:
        with (path / "Contents/Info.plist").open("rb") as handle:
            info = plistlib.load(handle)
    except (OSError, plistlib.InvalidFileException, ValueError):
        raise GhosttyError("Ghostty 应用信息无法读取。")
    if info.get("CFBundleIdentifier") != BUNDLE_ID:
        raise GhosttyError("所选应用的标识与 Ghostty 不匹配。")
    return str(path)


def _local_host(value):
    if not isinstance(value, str):
        raise GhosttyError("本机代理地址需要填写文本。")
    host = value.strip()
    if host == "localhost":
        return host
    try:
        address = ipaddress.ip_address(host.strip("[]"))
    except ValueError:
        raise GhosttyError("专用终端需要使用本机回环代理地址。")
    if not address.is_loopback:
        raise GhosttyError("专用终端需要使用本机回环代理地址。")
    return "[{}]".format(address) if address.version == 6 else str(address)


def _port(value):
    if type(value) is not int or not 0 <= value <= 65535:
        raise GhosttyError("代理端口需要为 0 至 65535 的整数，0 表示关闭该类型。")
    return value


def _no_proxy(value):
    if value is None:
        return DEFAULT_NO_PROXY
    if isinstance(value, str):
        values = value.split(",")
    elif isinstance(value, (list, tuple)):
        values = value
    else:
        raise GhosttyError("NO_PROXY 需要填写逗号分隔的主机或主机列表。")
    if any(not isinstance(item, str) or any(c in item for c in "\0\r\n") for item in values):
        raise GhosttyError("NO_PROXY 中包含无效的主机文本。")
    return ",".join(dict.fromkeys(item.strip() for item in values if item.strip()))


def launch_plan(app_path=DEFAULT_APP_PATH, host="127.0.0.1", http_port=0,
                socks_port=0, no_proxy=None):
    """Return an argv-only launch plan without opening a terminal.

    A mixed listener supplies the same port for ``http_port`` and
    ``socks_port``. Separate HTTP and SOCKS listeners are also supported.
    Empty proxy values remove inherited variables in the new surface.
    """
    path = _app_path(app_path)
    address = _local_host(host)
    http_port = _port(http_port)
    socks_port = _port(socks_port)
    if not http_port and not socks_port:
        raise GhosttyError("请至少配置一个本机代理端口。")
    http_url = "http://{}:{}".format(address, http_port) if http_port else ""
    all_url = "socks5h://{}:{}".format(address, socks_port) if socks_port else http_url
    bypass = _no_proxy(no_proxy)
    overrides = {
        "HTTP_PROXY": http_url,
        "HTTPS_PROXY": http_url,
        "ALL_PROXY": all_url,
        "NO_PROXY": bypass,
    }
    overrides.update({key.lower(): value for key, value in list(overrides.items())})
    argv = ["/usr/bin/open", "-n", "-a", path, "--args"]
    argv.extend("--env={}={}".format(key, value) for key, value in overrides.items())
    return {
        "argv": argv,
        "env": overrides,
        "appPath": path,
        "scope": "new-ghostty-instance",
        "launchRequested": False,
        "message": "将启动独立的 Ghostty 代理会话，使用其当前配置的 shell。",
        "limitations": [
            "代理变量作用于新会话及其后续子进程。",
            "命令需要支持 HTTP_PROXY、HTTPS_PROXY 或 ALL_PROXY。",
            "SSH 通常需要自身的代理配置，单独设置这些变量无法保证 SSH 经代理。",
            "Shell 启动配置可能重新设置代理变量，需要在新会话核对。",
        ],
        "sources": ["https://ghostty.org/docs/config", "https://ghostty.org/docs/config/reference#env"],
    }


def launch(app_path=DEFAULT_APP_PATH, host="127.0.0.1", http_port=0,
           socks_port=0, no_proxy=None, dry_run=False):
    """Request a new proxy session. Callers own user authorization and UI QA."""
    plan = launch_plan(app_path, host, http_port, socks_port, no_proxy)
    if dry_run:
        return plan
    try:
        result = subprocess.run(plan["argv"], capture_output=True, text=True, timeout=15)
    except (OSError, subprocess.TimeoutExpired) as error:
        raise GhosttyError("Ghostty 启动请求未完成 " + str(error))
    if result.returncode:
        detail = (result.stderr or result.stdout).strip()
        raise GhosttyError("Ghostty 启动请求失败 " + detail[:500])
    return {
        **plan,
        "launchRequested": True,
        "message": "已提交 Ghostty 新会话启动请求，请在新窗口核对代理环境和实际出口。",
    }
