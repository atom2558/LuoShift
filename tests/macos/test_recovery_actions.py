import base64
import copy
import json
from pathlib import Path
import plistlib
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import network_scenes as engine
import recovery_actions as actions
import session_recovery
from test_network_scenes import state_fixture


class RecoveryActionsTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.store = engine.Store(temporary.name)
        self.state = state_fixture()
        self.settings = copy.deepcopy(engine.DEFAULT_CLIENT_SETTINGS)
        self.original = {"id": "old", "status": "dirty", "networkBefore": self.state,
                         "settingsBefore": self.settings, "clients": [], "routes": {},
                         "registryBefore": {}, "vpnInterfacesBefore": {},
                         "rawProxyPreferences": base64.b64encode(plistlib.dumps({"version": 1, "services": {}})).decode()}
        self.store.write("session.json", self.original)
        identity = patch.object(engine, "operation_process_identity", return_value={"start": "now", "command": "fixture"})
        identity.start()
        self.addCleanup(identity.stop)

    def test_baseline_is_immutable_across_sessions_and_upgrades(self):
        first = actions.ensure_baseline(engine, self.store, self.original, "legacy-session")
        changed = copy.deepcopy(self.original)
        changed["networkBefore"]["services"].reverse()
        second = actions.ensure_baseline(engine, self.store, changed, "first-managed-change")
        self.assertEqual(first, second)
        self.assertEqual(second["provenance"], "legacy-session")
        self.assertIn("不能证明首次安装", actions.baseline_summary(second)["description"])

    def test_tampered_baseline_is_not_silently_replaced(self):
        record = actions.ensure_baseline(engine, self.store, self.original)
        record["snapshot"]["routes"] = {"192.0.2.1": None}
        self.store.write(actions.BASELINE, record)
        with self.assertRaisesRegex(engine.SceneError, "校验失败"):
            actions.ensure_baseline(engine, self.store, self.original)
        self.assertEqual(self.store.read(actions.BASELINE), record)

    def test_status_migrates_restored_legacy_journal_without_network_access(self):
        self.original["status"] = "restored"
        self.store.write("session.json", self.original)
        with patch.object(engine, "inspect") as inspect:
            result = actions.status(engine, self.store)
        inspect.assert_not_called()
        self.assertTrue(result["baseline"]["available"])
        self.assertEqual(result["baseline"]["provenance"], "legacy-session")

    def test_unknown_history_is_not_invented(self):
        self.store.write("session.json", {"status": "ready"})
        result = actions.status(engine, self.store)
        self.assertFalse(result["baseline"]["available"])
        self.assertEqual(result["baseline"]["provenance"], "legacy-unknown")

    def test_register_migrates_legacy_snapshot_before_replacing_session(self):
        self.original["status"] = "restored"
        self.store.write("session.json", self.original)
        bundle = self.store.directory / "App.app"
        (bundle / "Contents/MacOS").mkdir(parents=True)
        (bundle / "Contents/MacOS/NetworkScenes").touch()
        with patch.object(session_recovery, "process_start", return_value="now"):
            session_recovery.register(engine, self.store, {"managerPID": 2345, "appBundle": str(bundle)})
        self.assertEqual(self.store.read("session.json")["status"], "ready")
        self.assertEqual(actions.read_baseline(engine, self.store)["snapshot"]["networkBefore"], self.state)

    def test_client_and_host_history_preserves_first_snapshot(self):
        original = copy.deepcopy(self.original)
        original["clients"] = [{"key": "client", "settings": self.settings, "clash": {"tun": False}}]
        original["routes"] = {"192.0.2.1": None}
        actions.track_changes(engine, self.store, original)
        original["clients"][0]["clash"]["tun"] = True
        original["routes"] = {"192.0.2.2": None}
        actions.track_changes(engine, self.store, original)
        history = self.store.read(actions.HISTORY)
        self.assertFalse(history["clients"][0]["clash"]["tun"])
        self.assertEqual(history["hosts"], ["192.0.2.1", "192.0.2.2"])

    def test_baseline_restore_keeps_active_session_separate_until_verified(self):
        actions.ensure_baseline(engine, self.store, self.original)
        self.store.write(actions.HISTORY, {"hosts": ["192.0.2.1"], "clients": []})
        with patch.object(session_recovery, "restore", side_effect=engine.SceneError("授权取消")):
            result = actions.dispatch(engine, self.store, "recovery-restore", {"emergency": True})
        self.assertFalse(result["restored"])
        self.assertEqual(self.store.read("session.json"), self.original)
        self.assertEqual(self.store.read(actions.REQUEST)["status"], "failed")
        self.assertIn("192.0.2.1", self.store.read(actions.RECOVERY_SESSION)["routes"])
        with self.assertRaisesRegex(engine.SceneError, "恢复尚未完成"):
            actions.dispatch(engine, self.store, "recovery-resume", {})

    def test_verified_uninstall_preparation_returns_plan_without_deleting_anything(self):
        actions.ensure_baseline(engine, self.store, self.original)
        self.original["appBundle"] = "/Applications/络枢.app"
        self.store.write("session.json", self.original)
        with patch.object(actions, "restore_baseline", return_value={"message": "已核对"}), \
                patch.object(actions, "verify_uninstall_cleanup"), patch.object(actions, "guard_jobs", return_value=[]):
            result = actions.dispatch(engine, self.store, "recovery-uninstall-prepare", {"emergency": True, "appBundle": "/Applications/络枢.app"})
        self.assertTrue(result["uninstallAllowed"])
        self.assertEqual(result["paths"]["mainApp"], "/Applications/络枢.app")
        self.assertTrue((self.store.directory / actions.BASELINE).is_file())
        self.assertTrue((self.store.directory / actions.RESULT).is_file())
        self.assertEqual(self.store.read("session.json")["status"], "restored")
        actions.dispatch(engine, self.store, "recovery-resume", {})
        self.assertFalse((self.store.directory / actions.REQUEST).exists())

    def test_recovery_request_prevents_watchdog_from_competing(self):
        self.store.write(actions.REQUEST, {"status": "requested"})
        with patch.object(session_recovery, "restore") as restore:
            self.assertFalse(session_recovery.restore_abandoned(engine, self.store, "old"))
        restore.assert_not_called()

    def default_patches(self, **overrides):
        # These tests simulate the controller's write result. Its constructor
        # must not discover a real FlClash profile in the developer's home.
        values = {"app_routing.Controller": SimpleNamespace(url="http://127.0.0.1:1", secret=""),
                  "network_dns.sync": None, "app_routing.stop_relays": None,
                  "app_routing.remove_overlay": None, "network_scenes.Clash.set_state": None,
                  "app_routing.session_snapshot": {"version": 1, "runtime": {}},
                  "network_scenes.capture_proxy_preferences": self.original["rawProxyPreferences"],
                  "network_scenes.run": "{}",
                  "network_scenes.vpn_services": [], "network_scenes.inspect": self.state,
                  "network_scenes.system_commands": [], "network_scenes.admin": None,
                  "network_scenes.verify": self.state, "recovery_actions.client_inactive": False,
                  "network_scenes.exact_route": None}
        values.update(overrides)
        mocks = {}
        for name, value in values.items():
            mocked = patch(name, side_effect=value) if isinstance(value, Exception) else patch(name, return_value=value)
            mocks[name] = mocked.start()
            self.addCleanup(mocked.stop)
        return mocks

    def test_default_cleans_proxies_routes_and_tun_even_without_enterprise_vpns(self):
        self.store.write("managed-routes.json", {"192.0.2.1": {"applied": None}})
        self.state["proxies"]["Wi-Fi"]["http"]["enabled"] = True
        mocks = self.default_patches()
        result = actions.restore_default(engine, self.store)
        self.assertTrue(result["restored"])
        target = mocks["network_scenes.system_commands"].call_args.args[0]
        self.assertFalse(target["proxies"]["Wi-Fi"]["http"]["enabled"])
        self.assertEqual(target["extraRoutes"], [{"host": "192.0.2.1", "route": None}])
        mocks["network_scenes.Clash.set_state"].assert_called_once_with({"tun": False})
        self.assertEqual(self.store.read("managed-routes.json"), {})

    def test_closed_client_does_not_block_system_cleanup_and_reports_partial(self):
        mocks = self.default_patches(**{"network_scenes.Clash.set_state": engine.SceneError("客户端未运行")})
        result = actions.restore_default(engine, self.store)
        self.assertFalse(result["restored"])
        self.assertIn("客户端未运行", result["message"])
        mocks["network_scenes.admin"].assert_called_once()
        self.assertTrue(any(item["name"] == "系统代理与已管理主机路由" and item["status"] == "passed" for item in result["checks"]))

    def test_physical_disconnect_is_not_confused_with_setting_cleanup_failure(self):
        for service in self.state["services"]:
            service["active"] = False
        self.default_patches()
        result = actions.restore_default(engine, self.store)
        self.assertTrue(result["restored"])
        self.assertTrue(any(item["name"] == "物理网络" and item["status"] == "unavailable" for item in result["checks"]))

    def test_dns_failure_does_not_turn_off_still_required_dns_provider(self):
        mocks = self.default_patches(**{"network_dns.sync": engine.SceneError("DNS 尚未撤销")})
        result = actions.restore_default(engine, self.store)
        self.assertFalse(result["restored"])
        mocks["network_scenes.Clash.set_state"].assert_not_called()
        mocks["network_scenes.admin"].assert_called_once()

    def test_corrupt_baseline_does_not_block_default_or_get_overwritten(self):
        self.store.write(actions.BASELINE, {"schema": 1, "checksum": "invalid"})
        with patch.object(actions, "capture_current", return_value=self.original), \
                patch.object(actions, "restore_default", return_value={"restored": True, "checks": [], "message": "done"}):
            result = actions.dispatch(engine, self.store, "recovery-restore", {"emergency": True, "mode": "default"})
        self.assertTrue(result["restored"])
        self.assertEqual(self.store.read(actions.BASELINE), {"schema": 1, "checksum": "invalid"})
        self.assertTrue(any("校验失败" in item["detail"] for item in result["checks"]))

    def test_bad_proxy_client_json_does_not_block_known_setting_cleanup(self):
        (self.store.directory / "proxy-client.json").write_text("invalid-json")
        mocks = self.default_patches()
        result = actions.restore_default(engine, self.store)
        self.assertTrue(result["restored"])
        mocks["network_scenes.admin"].assert_called_once()
        self.assertTrue(any("不可读" in item["detail"] for item in result["checks"]))

    def test_proven_inactive_client_is_not_a_permanent_recovery_blocker(self):
        mocks = self.default_patches(**{"network_scenes.Clash.set_state": engine.SceneError("客户端未运行"),
                                        "recovery_actions.client_inactive": True})
        result = actions.restore_default(engine, self.store)
        self.assertTrue(result["restored"])
        mocks["recovery_actions.client_inactive"].assert_called_once()

    def test_default_restores_owned_original_routes_and_preserves_foreign_changes(self):
        original = {"gateway": "192.0.2.201", "interface": "en14"}
        applied = {"gateway": "192.0.2.241", "interface": "en14"}
        foreign = {"gateway": "192.0.2.103", "interface": "en14"}
        self.store.write("managed-routes.json", {"192.0.2.1": {"before": original, "applied": applied},
                                                  "192.0.2.2": {"before": None, "applied": applied}})
        mocks = self.default_patches()
        mocks["network_scenes.exact_route"].side_effect = lambda host: applied if host == "192.0.2.1" else foreign
        result = actions.restore_default(engine, self.store)
        self.assertTrue(result["restored"])
        target = mocks["network_scenes.system_commands"].call_args.args[0]
        self.assertEqual(target["extraRoutes"], [{"host": "192.0.2.1", "route": original}])
        self.assertTrue(any("保留其现值" in item["detail"] for item in result["checks"]))

    def test_default_prioritizes_wifi_and_disconnects_renamed_vpn(self):
        self.state["services"].reverse()
        mocks = self.default_patches(**{"network_scenes.vpn_services": [{"id": "corp", "name": "改名后的企业网", "status": "Connected"}],
                                        "network_scenes.switch_vpn": None})
        result = actions.restore_default(engine, self.store)
        self.assertTrue(result["restored"])
        self.assertEqual(mocks["network_scenes.system_commands"].call_args.args[0]["order"][0], "Wi-Fi")
        mocks["network_scenes.switch_vpn"].assert_called_once_with("corp", False)

    def test_legacy_capture_time_is_not_migration_time(self):
        self.original["time"] = 1000
        record = actions.ensure_baseline(engine, self.store, self.original)
        self.assertEqual(record["capturedAt"], 1000)
        self.assertEqual(record["sourceCapturedAt"], 1000)
        self.assertGreater(record["createdAt"], 1000)

    def test_uninstall_cleanup_failure_keeps_plan_disabled_and_all_data(self):
        actions.ensure_baseline(engine, self.store, self.original)
        with patch.object(actions, "restore_baseline", return_value={"message": "设置已恢复"}), \
                patch.object(actions, "uninstall_paths", return_value={}), \
                patch.object(actions, "verify_uninstall_cleanup", side_effect=engine.SceneError("守护尚未停止")):
            result = actions.dispatch(engine, self.store, "recovery-uninstall-prepare", {"emergency": True})
        self.assertFalse(result["uninstallAllowed"])
        self.assertFalse(result["restored"])
        self.assertTrue((self.store.directory / actions.BASELINE).exists())
        self.assertEqual(self.store.read(actions.REQUEST)["status"], "failed")

    def test_acknowledgement_is_explicit_and_token_bound(self):
        with patch.object(engine, "acknowledge_system_write", return_value={"acknowledged": True}) as acknowledge:
            actions.dispatch(engine, self.store, "recovery-acknowledge", {"confirmed": True, "pendingOperationToken": "operation-token"})
        acknowledge.assert_called_once_with(self.store, "operation-token", True)

    def test_corrupt_baseline_status_still_exposes_authorization_token(self):
        self.store.write(actions.BASELINE, {"schema": 1, "checksum": "bad"})
        self.store.write("operation.json", {"systemWritePending": True, "token": "pending-admin"})
        result = actions.status(engine, self.store)
        self.assertFalse(result["baseline"]["available"])
        self.assertIn("校验失败", result["baseline"]["description"])
        self.assertTrue(result["needsAuthorizationConfirmation"])
        self.assertEqual(result["pendingOperationToken"], "pending-admin")

    def test_missing_baseline_status_does_not_acquire_pending_writer_lock(self):
        self.store.write("operation.json", {"systemWritePending": True, "token": "pending-admin"})
        result = actions.status(engine, self.store)
        self.assertEqual(result["pendingOperationToken"], "pending-admin")
        self.assertFalse((self.store.directory / actions.BASELINE).exists())
        self.assertEqual(self.store.read("operation.json")["token"], "pending-admin")

    def test_missing_app_is_allowed_but_existing_wrong_bundle_is_rejected(self):
        missing = self.store.directory.parent / (self.store.directory.name + "-missing.app")
        with patch.object(actions, "guard_jobs", return_value=[]):
            paths = actions.uninstall_paths(engine, self.store, {"appBundle": str(missing)})
            self.assertEqual(paths["mainApp"], str(missing.resolve()))
            with tempfile.TemporaryDirectory(suffix=".app") as wrong_path:
                wrong = Path(wrong_path)
                (wrong / "Contents").mkdir()
                (wrong / "Contents/Info.plist").write_bytes(plistlib.dumps({"CFBundleIdentifier": "unrelated.app"}))
                with self.assertRaisesRegex(engine.SceneError, "无法确认"):
                    actions.uninstall_paths(engine, self.store, {"appBundle": str(wrong)})

    def test_independent_native_helper_wins_over_missing_main_application(self):
        resources = self.store.directory / "Standalone.app/Contents/Resources"
        binary = resources.parent / "MacOS/NetworkScenes"
        binary.parent.mkdir(parents=True)
        resources.mkdir()
        binary.touch()
        with patch.object(session_recovery, "__file__", str(resources / "session_recovery.py")):
            self.assertEqual(session_recovery.native_helper(self.store, {"appBundle": "/missing/App.app"}), binary.resolve())

    def test_second_recovery_tool_cannot_overwrite_first_request(self):
        first = {"id": "first", "status": "running"}
        self.store.write(actions.REQUEST, first)
        with actions.request_locked(engine, self.store):
            with self.assertRaisesRegex(engine.SceneError, "另一个恢复工具"):
                actions.dispatch(engine, self.store, "recovery-restore", {"emergency": True})
            self.assertEqual(self.store.read(actions.REQUEST), first)

    def test_preparation_without_client_capture_does_not_freeze_first_baseline(self):
        preparation = copy.deepcopy(self.original)
        preparation["status"] = "armed"
        self.assertIsNone(actions.ensure_baseline(engine, self.store, preparation))
        preparation.update({"status": "failed", "interruptedPreparation": True})
        self.assertIsNone(actions.ensure_baseline(engine, self.store, preparation))
        preparation.update({"status": "restored", "unmodifiedPreparation": True})
        preparation.pop("interruptedPreparation")
        self.assertIsNone(actions.ensure_baseline(engine, self.store, preparation))
        preparation.update({"status": "armed", "clients": [{"key": "initial", "settings": self.settings,
                                                              "clash": copy.deepcopy(self.state["clash"])}]})
        preparation.pop("unmodifiedPreparation")
        record = actions.ensure_baseline(engine, self.store, preparation, "first-managed-change")
        self.assertEqual(record["provenance"], "first-managed-change")
        self.assertEqual(record["snapshot"]["clients"][0]["clash"], record["snapshot"]["networkBefore"]["clash"])

    def test_explicit_force_can_release_only_verified_recovery_request_owner(self):
        original = {"id": "original", "status": "running"}
        self.store.write(actions.REQUEST, original)
        self.store.write("operation.json", {"operation": "recovery-restore"})
        with patch.object(actions.fcntl, "flock", side_effect=[BlockingIOError, None]), \
                patch.object(engine, "stop_active_operation", return_value={"stopped": True, "pending": False}) as stop:
            with actions.request_locked(engine, self.store, {"emergency": True, "forceTakeover": True}):
                self.assertEqual(self.store.read(actions.REQUEST), original)
        stop.assert_called_once_with(self.store)

    def test_force_never_overrides_pending_authorization_request_owner(self):
        original = {"id": "original", "status": "running"}
        self.store.write(actions.REQUEST, original)
        self.store.write("operation.json", {"operation": "recovery-restore", "systemWritePending": True})
        with patch.object(actions.fcntl, "flock", side_effect=BlockingIOError), \
                patch.object(engine, "stop_active_operation", return_value={"pending": True, "message": "原授权尚未结束"}):
            with self.assertRaisesRegex(engine.SceneError, "原授权尚未结束"):
                with actions.request_locked(engine, self.store, {"emergency": True, "forceTakeover": True}):
                    self.fail("must remain locked")
        self.assertEqual(self.store.read(actions.REQUEST), original)

    def assert_broken_journal_still_cleans_available_defaults(self, name):
        path = self.store.directory / name
        path.write_text('{"broken":')
        mocks = self.default_patches(**{"network_scenes.vpn_services": [{"id": "corp", "name": "VPN", "status": "Connected"}],
                                        "network_scenes.switch_vpn": None})
        result = actions.dispatch(engine, self.store, "recovery-restore", {"emergency": True, "mode": "default"})
        self.assertFalse(result["restored"])
        self.assertFalse(result["uninstallAllowed"])
        self.assertEqual(path.read_text(), '{"broken":')
        mocks["network_scenes.admin"].assert_called_once()
        mocks["network_scenes.switch_vpn"].assert_called_once_with("corp", False)
        self.assertTrue(any(item["name"] == "系统代理与已管理主机路由" and item["status"] == "passed" for item in result["checks"]))
        self.assertTrue(any(name in item["detail"] for item in result["checks"]))
        return mocks, result

    def test_broken_session_json_does_not_block_available_default_cleanup(self):
        mocks, _ = self.assert_broken_journal_still_cleans_available_defaults("session.json")
        mocks["network_scenes.Clash.set_state"].assert_called_once_with({"tun": False})

    def test_broken_history_json_does_not_block_available_default_cleanup(self):
        mocks, _ = self.assert_broken_journal_still_cleans_available_defaults("managed-history.json")
        mocks["network_scenes.Clash.set_state"].assert_called_once_with({"tun": False})

    def test_broken_route_registry_preserves_unknown_ownership_but_cleans_proxies(self):
        mocks, _ = self.assert_broken_journal_still_cleans_available_defaults("managed-routes.json")
        self.assertEqual(mocks["network_scenes.system_commands"].call_args.args[0]["extraRoutes"], [])

    def test_broken_dns_journal_keeps_unknown_leases_and_cleans_other_settings(self):
        mocks, result = self.assert_broken_journal_still_cleans_available_defaults("dns-session.json")
        mocks["network_dns.sync"].assert_not_called()
        mocks["network_scenes.Clash.set_state"].assert_not_called()
        self.assertIn("租约归属", result["message"])

    def test_closed_client_is_rechecked_after_enterprise_vpn_removes_ambiguous_tunnel(self):
        mocks = self.default_patches(**{"app_routing.remove_overlay": engine.SceneError("客户端已关闭"),
                                        "network_scenes.Clash.set_state": engine.SceneError("客户端已关闭"),
                                        "network_scenes.vpn_services": [{"id": "secgate", "name": "SecGateAccess", "status": "Connected"}],
                                        "network_scenes.switch_vpn": None})
        mocks["recovery_actions.client_inactive"].side_effect = [False, True, True]
        result = actions.restore_default(engine, self.store)
        self.assertTrue(result["restored"])
        overlay = next(item for item in result["checks"] if item["name"] == "应用分流")
        self.assertEqual(overlay["status"], "passed")
        self.assertIn("最终复核", overlay["detail"])
        mocks["app_routing.remove_overlay"].assert_called_once()
        mocks["network_scenes.Clash.set_state"].assert_called_once_with({"tun": False})
        self.assertEqual(self.store.read("app-routing-runtime.json")["status"], "reset")

    def test_another_live_tunnel_keeps_inactive_client_recheck_pending(self):
        mocks = self.default_patches(**{"app_routing.remove_overlay": engine.SceneError("客户端已关闭"),
                                        "network_scenes.Clash.set_state": engine.SceneError("客户端已关闭"),
                                        "recovery_actions.client_inactive": False})
        result = actions.restore_default(engine, self.store)
        self.assertFalse(result["restored"])
        self.assertEqual(next(item for item in result["checks"] if item["name"] == "应用分流")["status"], "pending")
        self.assertEqual(mocks["recovery_actions.client_inactive"].call_count, 4)

    def test_bad_dns_journal_is_rebuilt_only_after_explicit_empty_kernel_proof(self):
        path = self.store.directory / "dns-session.json"
        path.write_bytes(b'{"broken":')
        mocks = self.default_patches(**{"network_scenes.run": '{"keys":[],"present":false}'})
        result = actions.restore_default(engine, self.store)
        self.assertTrue(result["restored"])
        repaired = self.store.read("dns-session.json")
        self.assertEqual(repaired["leases"], [])
        backup = Path(repaired["recoveredFrom"])
        self.assertEqual(backup.read_bytes(), b'{"broken":')
        self.assertEqual(backup.stat().st_mode & 0o777, 0o600)
        mocks["network_scenes.run"].assert_called_once()
        self.assertEqual(mocks["network_scenes.run"].call_args.args[0][-1], "--owned-status")
        mocks["network_scenes.Clash.set_state"].assert_called_once_with({"tun": False})

    def test_bad_dns_with_live_owned_keys_requires_owner_exit_without_deletion(self):
        path = self.store.directory / "dns-session.json"
        path.write_text('{"broken":')
        self.default_patches(**{"network_scenes.run": '{"keys":["State:/Network/Service/local.cofl.network-scenes.dns.00000000-0000-0000-0000-000000000001/DNS"],"present":true}'})
        result = actions.restore_default(engine, self.store)
        self.assertFalse(result["restored"])
        self.assertIn("请先退出络枢", result["message"])
        self.assertEqual(path.read_text(), '{"broken":')
        self.assertFalse((self.store.directory / "recovery-damaged").exists())

    def test_unknown_dns_kernel_query_is_never_treated_as_empty(self):
        path = self.store.directory / "dns-session.json"
        path.write_text('{"broken":')
        for response in ('{}', '{"present":false}', '{"keys":[],"present":true}', 'not-json'):
            with self.subTest(response=response), patch.object(engine, "run", return_value=response):
                with self.assertRaises(engine.SceneError):
                    actions.repair_empty_dns_journal(engine, self.store)
            self.assertEqual(path.read_text(), '{"broken":')


if __name__ == "__main__":
    unittest.main()
