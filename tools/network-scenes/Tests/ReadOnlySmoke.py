"""Read-only integration with macOS. No controller, external probes, registration or apply."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile

resources = Path(sys.argv[1]).resolve() / "Contents/Resources"
with tempfile.TemporaryDirectory() as directory:
    path = Path(directory) / "隔离 test"
    path.mkdir()
    (path / "proxy-client.json").write_text('{"provider": "manual"}')

    def call(command, **payload):
        assert command in ("inspect", "profiles", "plan", "capture", "recovery-status")
        commandline = [str(resources / "Runtime/bin/python3.13"), str(resources / "network_scenes.py"),
                       command, "--data-dir", str(path)]
        result = subprocess.run(commandline, input=json.dumps(payload), capture_output=True, timeout=45,
                                check=True, text=True, env={"HOME": directory, "PATH": "/usr/bin:/bin:/usr/sbin:/sbin",
                                                          "PYTHONDONTWRITEBYTECODE": "1", "PYTHONNOUSERSITE": "1"})
        response = json.loads(result.stdout)
        if not response["ok"]:
            raise RuntimeError(command + ": " + response.get("error", "failed")[:150])
        return response

    observed = call("inspect")["state"]
    assert observed["services"], "No network services visible"
    tunnels = observed["externalTunnels"]
    assert len(tunnels) == len({v["id"] for v in tunnels})
    assert all(v["id"].startswith("external:") and v["interface"] for v in tunnels)
    assert not set(v["id"] for v in tunnels).intersection(v["id"] for v in observed["vpns"])
    print("Inventory only, no switching. System services =", len(observed["vpns"]),
          "IPv4 tunnel candidates =", len(tunnels))
    defaults = call("profiles")
    assert defaults["profilesMissing"]
    profile = defaults["profiles"][0]
    assert profile["checks"] == {} and profile["proxy"] == "keep"
    plan = call("plan", profile=profile)
    assert not plan["changes"] and not plan["needsAdmin"] and plan["planToken"]
    captured = call("capture")["profile"]
    assert captured["proxy"] == "saved" and captured["checks"] == {}
    assert not any(key.startswith("external:") for key in captured["vpns"])
    assert not call("recovery-status")["baseline"]["available"]
    for file in ("session.json", "transaction.json", "profiles.json", "recovery-request.json"):
        assert not (path / file).exists(), file
    print("PASS macOS read-only inspection, profile capture, empty plan and recovery status")
