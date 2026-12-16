"""Offline acceptance of an extracted macOS distribution, including its recovery copy."""
import json
import os
from pathlib import Path
import plistlib
import subprocess
import sys
import tempfile
from unittest.mock import patch
import uuid

root = Path(sys.argv[1]).resolve()
main = root / "络枢.app"
helper = root / "络枢恢复工具.app"
nested = main / "Contents/Helpers" / helper.name
run = subprocess.run


def execute(args, **kwargs):
    try:
        return run([str(x) for x in args], check=True, capture_output=True, text=True, timeout=45, **kwargs)
    except subprocess.CalledProcessError as error:
        print(error.stderr[:800], file=sys.stderr)
        raise


def call(resources, action, directory, payload=None):
    binary = resources / "Runtime/bin/python3.13"
    command = [binary, resources / "network_scenes.py", action, "--data-dir", directory]
    response = json.loads(execute(command, input=json.dumps(payload or {}), env={
        "HOME": str(directory), "PATH": "/usr/bin:/bin:/usr/sbin:/sbin",
        "PYTHONNOUSERSITE": "1", "PYTHONDONTWRITEBYTECODE": "1", "SSL_CERT_FILE": "/etc/ssl/cert.pem"
    }).stdout)
    assert response["ok"], response.get("error")
    return response


def verify_core(resources):
    library = resources.parent / "Frameworks/libluoshift_core.dylib"
    assert library.read_bytes() == (main / "Contents/Frameworks" / library.name).read_bytes()
    execute([resources / "Runtime/bin/python3.13", "-IB", "-c", """
import sys
sys.path.insert(0, sys.argv[1])
import network_scenes as engine
assert engine.switch_plan("keep", True) == (True, False)
assert engine.switch_plan("off", True) == (False, True)
assert engine._rule_core().luoshift_abi_version() == 1
assert engine.probe_dependency({"url":"http://localhost", "dependency":"auto"}, {}) == "always"
""", resources])
    return library


def verify(bundle):
    content = bundle / "Contents"
    app_info = plistlib.loads((content / "Info.plist").read_bytes())
    assert app_info["LSMinimumSystemVersion"] == "13.0"
    assert app_info["CFBundleShortVersionString"] == "0.5.0"
    assert app_info["CFBundleVersion"] == "5002"
    label = "local.cofl.network-scenes.network-helper"
    job = content / "Library/LaunchDaemons" / (label + ".plist")
    daemon = content / "MacOS/LuoshuNetworkHelper"
    if bundle == main:
        assert daemon.is_file() and job.is_file()
        job_info = plistlib.loads(job.read_bytes())
        assert job_info == {
            "Label": label, "MachServices": {label: True},
            "AssociatedBundleIdentifiers": [app_info["CFBundleIdentifier"]],
            "BundleProgram": str(daemon.relative_to(bundle)), "ProcessType": "Adaptive",
        }
        signature = execute(["/usr/bin/codesign", "-dv", "--verbose=4", daemon]).stderr.splitlines()
        assert "Identifier=" + label in signature
        if "Signature=adhoc" in signature:
            assert run([str(daemon)], timeout=5).returncode == 77  # no local daemon
    else:
        assert not job.exists() and not daemon.exists()
    languages = {"en", "ja", "zh-Hans", "zh-Hant"}
    assert set(app_info["CFBundleLocalizations"]) == languages
    resources = content / "Resources"
    artwork = Path(__file__).resolve().parents[2] / "apps/macos/assets"
    assert (resources / "AppIcon.icns").read_bytes() == (artwork / "AppIcon.icns").read_bytes()
    if bundle == main:
        assert (resources / "MenuBar.svg").read_bytes() == (artwork / "MenuBar.svg").read_bytes()
    assert (resources / "engine_text.py").is_file()
    for lang in languages:
        language_dir = resources / (lang + ".lproj")
        for name in ["Localizable.strings", "InfoPlist.strings"]:
            assert (language_dir / name).stat().st_size > 0
            execute(["/usr/bin/plutil", "-lint", language_dir / name])
        expected = {
            "en": ("LuoShift", "LuoShift Recovery"),
            "ja": ("LuoShift", "LuoShift 復元ツール"),
            "zh-Hans": ("络枢", "络枢恢复工具"),
            "zh-Hant": ("絡樞", "絡樞恢復工具"),
        }[lang]
        info = json.loads(execute(["/usr/bin/plutil", "-convert", "json", "-o", "-", language_dir / "InfoPlist.strings"]).stdout)
        assert info["CFBundleName"] == info["CFBundleDisplayName"] == expected[0 if bundle == main else 1]
        assert all("Luoshu" not in file.read_text() for file in language_dir.glob("*.strings"))
    runtime = resources / "Runtime"
    binary = runtime / "bin/python3.13"
    assert (runtime / "licenses/LICENSE.cpython.txt").is_file()
    assert (runtime / "licenses/LICENSE.openssl-3.txt").is_file()
    assert not list(resources.rglob("__pycache__"))
    assert not list(resources.glob("test_*.py"))
    assert not list(resources.glob("*.json"))
    for code in resources.glob("*.py"):
        assert code.read_bytes() == (Path(__file__).resolve().parents[2] / "platforms/macos" / code.name).read_bytes()
    libs = [verify_core(resources), binary, *runtime.rglob("*.so"), *(content / "MacOS").iterdir()]
    for file in libs:
        execute(["/usr/bin/lipo", file, "-verify_arch", "arm64", "x86_64"])
        execute(["/usr/bin/codesign", "--verify", "--strict", "--all-architectures", file])
    with tempfile.TemporaryDirectory() as temp:
        store = Path(temp) / "离线 验收"
        for lang, expected in [("en", "Invalid profile list."), ("ja", "プロファイル一覧が無効です。"),
                               ("zh-Hant", "場景清單格式無效。"), ("zh-Hans", "场景列表格式无效。")]:
            invalid = execute([binary, "-B", resources / "network_scenes.py", "save", "--data-dir", store],
                              input='{"profiles":false}', env={"HOME": temp, "LUOSHU_LANGUAGE": lang,
                              "PYTHONNOUSERSITE": "1", "PATH": "/usr/bin:/bin:/usr/sbin:/sbin"})
            assert json.loads(invalid.stdout) == {"ok": False, "error": expected}
        defaults = call(resources, "profiles", store)
        profiles = defaults["profiles"]
        assert len(profiles) == 3 and defaults["profilesMissing"]
        assert all(not x["host"] and not x["checks"] and not x["protectDNS"] for x in profiles)
        call(resources, "save", store, {"profiles": profiles, "profilesRevision": defaults["profilesRevision"]})
        assert call(resources, "profiles", store)["profiles"] == profiles
        assert not call(resources, "recovery-status", store)["baseline"]["available"]
    execute(["/usr/bin/codesign", "--verify", "--strict", "--deep", "--all-architectures", bundle])
    print("PASS", bundle.relative_to(root), len(libs), "universal binaries, 4 locales, isolated save/reload, recovery status, signatures")


def verify_recovery_copy():
    """Redirect LaunchAgents to a temporary home. Never register or start a system job."""
    sys.path.insert(0, str(main / "Contents/Resources"))
    import network_scenes as engine
    import session_recovery
    with tempfile.TemporaryDirectory() as temp:
        home = Path(temp)
        store = engine.Store(home / "验收 数据")
        identifier = str(uuid.uuid4())
        session = {"id": identifier, "appBundle": str(main)}
        invoked = []

        def isolated_run(argv, **kwargs):
            if argv[0] == "/bin/launchctl":
                assert argv[1] == "bootstrap"
                invoked.append(Path(argv[-1]))
                return subprocess.CompletedProcess(argv, 0)
            assert argv[0] == "/usr/bin/codesign", argv[0]
            return run(argv, **kwargs)

        with patch.object(Path, "home", return_value=home), patch.object(subprocess, "run", isolated_run), \
                patch.object(session_recovery, "guard_alive", return_value=True):
            session_recovery.install_guard(engine, store, session)
        assert len(invoked) == 1 and invoked[0].parent == home / "Library/LaunchAgents"
        job = plistlib.loads(invoked[0].read_bytes())
        host, interpreter, script, *params = job["ProgramArguments"]
        resources = Path(script).parent
        verify_core(resources)
        assert Path(interpreter) == resources / "Runtime/bin/python3.13"
        assert Path(host).is_file() and params == ["--data-dir", str(store.directory), "--session-id", identifier]
        assert store.directory in resources.parents and main not in resources.parents
        assert call(resources, "profiles", store.directory)["profilesMissing"]
        env = {"HOME": temp, "PATH": "/usr/bin:/bin:/usr/sbin:/sbin", **job["EnvironmentVariables"]}
        # --help stops argparse before it can open a session or run the recovery loop.
        assert "--session-id" in execute([host, interpreter, script, "--help"], env=env).stdout
        execute(["/usr/bin/codesign", "--verify", "--strict", "--deep", resources.parent.parent])
        print("PASS standalone recovery copy, interpreter path and service host startup (launchctl mocked)")


for application in (main, helper, nested):
    verify(application)
verify_recovery_copy()
