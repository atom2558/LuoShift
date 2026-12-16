"""Offline coverage for the packaged Rust ABI and the macOS adapter."""
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import network_scenes as scenes


class SharedCoreTests(unittest.TestCase):
    def setUp(self):
        scenes._rule_core.cache_clear()
        self.addCleanup(scenes._rule_core.cache_clear)

    def test_shared_recovery_cases(self):
        cases = Path(__file__).resolve().parents[2] / "shared/fixtures/recovery.json"
        for row in json.loads(cases.read_text(encoding="utf-8")):
            with self.subTest(row=row):
                self.assertEqual(scenes.should_restore_vpn(row["automatic"], row["original"], row["current"]),
                                 row["change"])

    def test_cross_platform_cases(self):
        cases = Path(__file__).resolve().parents[2] / "shared/fixtures/probes.json"
        for case in json.loads(cases.read_text(encoding="utf-8")):
            with self.subTest(case=case):
                check = {"url": case["url"], "dependency": case.get("requested", "auto")}
                if case["expected"] == "invalid":
                    with self.assertRaises(ValueError):
                        scenes.parse_check_url(case["url"])
                else:
                    profile = {"host": case.get("wired", ""), "protectDNS": False}
                    self.assertEqual(scenes.probe_dependency(check, profile), case["expected"])

    def test_switch_plan(self):
        for current in (False, True):
            self.assertEqual(scenes.switch_plan("keep", current), (current, False))
            self.assertEqual(scenes.switch_plan("off", current), (False, True))
            self.assertEqual(scenes.switch_plan("on", current), (True, True))
        with self.assertRaises(scenes.SceneError):
            scenes.switch_plan("invalid", True)

    def test_native_target_validation(self):
        for url in ("http://localhost", "https://service.example:65535", "ssh://git@[::1]:22"):
            with self.subTest(url=url):
                self.assertTrue(scenes.parse_check_url(url).hostname)
        for url in ("ftp://service.example", "ssh://@localhost", "ssh://demo@demo@localhost",
                    "ssh://demo:@localhost", "http://demo@localhost", "http://localhost:",
                    "https://localhost:0", "ssh://localhost:65536"):
            with self.subTest(url=url), self.assertRaises(ValueError):
                scenes.parse_check_url(url)

    def test_native_dependency_priority(self):
        def select(host, profile, dependency="auto", name=""):
            check = {"url": "http://" + host, "dependency": dependency}
            return scenes.probe_dependency(check, profile, name)

        for host in ("localhost.", "LOCALHOST", "127.0.0.2", "[::1]"):
            self.assertEqual(select(host, {}), "always")
        self.assertEqual(select("service.example", {}), "internet")
        self.assertEqual(select("localhost", {"host": "LOCALHOST."}), "wired")
        self.assertEqual(select("localhost", {"host": "localhost"}, "company_vpn"), "company_vpn")
        self.assertEqual(select("localhost", {}, name="安恒测试"), "anheng_vpn")
        self.assertEqual(select("localhost", {"protectDNS": False}, name="安恒测试"), "always")

    def test_packaged_library_is_required_without_developer_fallback(self):
        with tempfile.TemporaryDirectory() as root:
            contents = Path(root).resolve() / "Test.app/Contents"
            framework = contents / "Frameworks/libluoshift_core.dylib"
            framework.parent.mkdir(parents=True)
            with patch.object(scenes, "__file__", str(contents / "Resources/network_scenes.py")):
                self.assertEqual(scenes.check_settings({}), {})
                with self.assertRaises(scenes.SceneError):
                    scenes.parse_check_url("http://localhost")
                other = Path(root) / "other"
                other.touch()
                framework.symlink_to(other)
                with self.assertRaises(scenes.SceneError):
                    scenes._core_path()
                framework.unlink()
                framework.touch()
                self.assertEqual(scenes._core_path(), framework)

    def test_wrong_version_stops_before_validation(self):
        with patch.object(scenes, "_core_path", return_value=Path("/example")), patch("ctypes.CDLL") as load:
            load.return_value.luoshift_abi_version.return_value = 2
            with self.assertRaises(scenes.SceneError):
                scenes.parse_check_url("https://service.example")
            load.return_value.luoshift_validate_target.assert_not_called()

    def test_invalid_native_response_fails_closed(self):
        with patch.object(scenes, "_rule_core") as core:
            core.return_value.luoshift_validate_target.return_value = 99
            with self.assertRaises(scenes.SceneError):
                scenes.parse_check_url("https://service.example")
            core.return_value.luoshift_validate_target.return_value = 0
            core.return_value.luoshift_probe_dependency.return_value = 0
            with self.assertRaises(scenes.SceneError):
                scenes.probe_dependency({"url": "https://service.example", "dependency": "auto"}, {})
