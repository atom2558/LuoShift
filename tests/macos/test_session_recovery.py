import copy
import base64
import plistlib
import json
import subprocess
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import network_scenes as engine
import session_recovery as recovery
from test_network_scenes import state_fixture, COMPANY


class SessionRecoveryTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.store = engine.Store(self.temporary.name)
        self.state = state_fixture()
        self.vpns = patch.object(engine, "vpn_services", side_effect=lambda: self.state["vpns"])
        self.vpns.start()
        self.addCleanup(self.vpns.stop)
        self.inactive = patch("recovery_actions.client_inactive", return_value=False)
        self.inactive.start()
        self.addCleanup(self.inactive.stop)
        self.settings = copy.deepcopy(engine.DEFAULT_CLIENT_SETTINGS)
        self.bundle = Path(self.temporary.name) / "Network.app"
        (self.bundle / "Contents/Resources").mkdir(parents=True)
        (self.bundle / "Contents/Resources/network_scenes.py").touch()

    def session(self, **changes):
        session = {"id": "test-session", "status": "dirty", "networkBefore": self.state,
                   "settingsBefore": self.settings, "routes": {}, "clients": [], "registryBefore": {},
                   "appBundle": str(self.bundle)}
        session.update(changes)
        self.store.write(recovery.SESSION_FILE, session)
        return session

    def test_clean_session_does_not_change_network(self):
        self.session(status="ready")
        with patch.object(engine, "admin") as admin:
            self.assertIn("没有待恢复", recovery.restore(engine, self.store)["message"])
            admin.assert_not_called()

    def test_dirty_session_restore_does_not_require_probe_library(self):
        self.session()
        with patch.object(engine, "_rule_core", side_effect=AssertionError("not needed")) as rules, \
                patch("network_dns.sync"), patch.object(engine, "inspect", return_value=self.state), \
                patch.object(engine, "switch_vpn"), patch.object(engine, "system_commands", return_value=[]), \
                patch.object(engine, "admin"), patch.object(engine, "verify", return_value=self.state):
            recovery.restore(engine, self.store)
            rules.assert_not_called()
            self.assertEqual(self.store.read(recovery.SESSION_FILE)["status"], "restored")

    def test_damaged_core_does_not_prompt_or_disable_manual_recovery(self):
        with patch.object(engine, "_rule_core", side_effect=engine.SceneError(engine.CORE_ERROR)):
            self.assertFalse(engine.should_restore_vpn(True, True, False))
            self.assertTrue(engine.should_restore_vpn(False, True, False))
            self.assertTrue(engine.should_restore_vpn(True, False, True))

    def test_dns_is_revoked_before_proxy_or_vpn_restore(self):
        self.session()
        self.state["vpns"][0]["status"] = "Connected"
        events = []
        with patch("network_dns.sync", side_effect=lambda *args: events.append("dns")), \
                patch.object(engine, "inspect", return_value=self.state), \
                patch.object(engine, "switch_vpn", side_effect=lambda *args: events.append("vpn")), \
                patch.object(engine, "system_commands", return_value=[]), patch.object(engine, "admin"), \
                patch.object(engine, "verify", return_value=self.state):
            recovery.restore(engine, self.store)
        self.assertEqual(events[0], "dns")
        self.assertIn("vpn", events)

    def test_dns_conflict_keeps_session_failed_without_stopping_the_client(self):
        self.session()
        with patch("network_dns.sync", side_effect=RuntimeError("DNS conflict")), \
                patch.object(engine, "switch_vpn") as vpn, patch.object(engine, "inspect") as inspect:
            with self.assertRaisesRegex(engine.SceneError, "临时 DNS 恢复未完成"):
                recovery.restore(engine, self.store)
            self.assertEqual(self.store.read(recovery.SESSION_FILE)["status"], "failed")
            vpn.assert_not_called()
            inspect.assert_not_called()

    def test_armed_session_still_cleans_pending_dns_before_marking_restored(self):
        self.session(status="armed")
        with patch("network_dns.sync") as sync:
            recovery.restore(engine, self.store)
            sync.assert_called_once_with(engine, self.store, None)
        self.assertEqual(self.store.read(recovery.SESSION_FILE)["status"], "restored")

    def test_quit_preserves_vpns_for_failed_legacy_and_managed_sessions(self):
        for extra in ({}, {"managedVPNs": [item["id"] for item in self.state["vpns"]]}):
            with self.subTest(extra=extra):
                before = copy.deepcopy(self.state)
                before["vpns"][0]["status"] = "Connected"
                before["vpns"][1]["status"] = "Disconnected"
                self.session(status="failed", managerPID=1234, networkBefore=before,
                             routes={"192.0.2.1": None}, error="VPN", **extra)
                with patch("network_dns.sync") as dns, patch.object(engine, "switch_vpn") as switch, \
                        patch.object(engine, "vpn_services", side_effect=RuntimeError("unavailable")) as services, \
                        patch.object(engine, "vpn_status") as status, patch.object(engine, "admin") as admin, \
                        patch.object(engine, "inspect", return_value=self.state) as inspect, \
                        patch.object(engine, "exact_route", side_effect=[{"interface": "en0"}, None]):
                    result = engine.dispatch("session-cleanup", {"managerPID": 1234}, self.store)
                    self.assertNotIn("state", result)
                    self.assertEqual(inspect.call_count, 2)
                    self.assertTrue(all(not c.kwargs["include_vpns"] for c in inspect.call_args_list))
                    dns.assert_called_once_with(engine, self.store, None)
                    admin.assert_called_once_with([["/sbin/route", "-n", "delete", "-host", "192.0.2.1"]])
                    switch.assert_not_called()
                    services.assert_not_called()
                    status.assert_not_called()
                saved = self.store.read(recovery.SESSION_FILE)
                self.assertEqual(saved["status"], "restored")
                self.assertNotIn("error", saved)
                self.assertEqual(saved["networkBefore"], before)

    def test_quit_requires_session_owner(self):
        self.session(managerPID=1234)
        with patch("network_dns.sync") as dns:
            for payload in ({}, {"managerPID": 5555}):
                with self.assertRaises(engine.SceneError):
                    engine.dispatch("session-cleanup", payload, self.store)
            dns.assert_not_called()

    def test_quit_failure_retains_journal_without_retrying_after_exit(self):
        original = self.session(managerPID=1234, automaticRecoveryMayRetry=True)
        with patch("network_dns.sync", side_effect=RuntimeError("denied")), patch.object(engine, "switch_vpn") as vpn:
            with self.assertRaisesRegex(engine.SceneError, "denied"):
                engine.dispatch("session-cleanup", {"managerPID": 1234}, self.store)
            journal = self.store.read(recovery.SESSION_FILE)
            self.assertEqual(journal["status"], "failed")
            self.assertEqual(original["networkBefore"], journal["networkBefore"])
            self.assertTrue(journal["automaticRecoveryAttemptedAt"])
            self.assertFalse(journal.get("automaticRecoveryMayRetry"))
            with patch.object(recovery, "abandoned", return_value=True), patch.object(recovery, "restore") as retry:
                self.assertFalse(recovery.restore_abandoned(engine, self.store, journal["id"]))
                retry.assert_not_called()
            vpn.assert_not_called()

    def test_manual_restore_only_switches_explicitly_managed_vpns(self):
        self.session(managedVPNs=[COMPANY])
        with patch.object(engine, "inspect", return_value=self.state), patch.object(engine, "switch_vpn") as vpn, \
                patch.object(engine, "system_commands", return_value=[]) as commands, patch.object(engine, "admin"), \
                patch.object(engine, "verify", return_value=self.state):
            recovery.restore(engine, self.store)
            vpn.assert_not_called()
            self.assertEqual(commands.call_args.args[0]["vpns"], {COMPANY: False})

    def test_success_restores_proxy_order_routes_and_vpns(self):
        original_route = {"gateway": "192.0.2.241", "interface": "en14"}
        self.session(routes={"198.51.100.41": original_route, "198.51.100.42": None})
        # Both managed connections changed after the snapshot.
        self.state["vpns"][0]["status"] = "Connected"
        self.state["vpns"][1]["status"] = "Disconnected"
        with patch.object(engine, "inspect", return_value=self.state), patch.object(engine, "switch_vpn") as vpn, \
                patch.object(engine, "system_commands", return_value=[]) as commands, patch.object(engine, "admin"), \
                patch.object(engine, "verify", return_value=self.state):
            recovery.restore(engine, self.store)
            target = commands.call_args.args[0]
            self.assertEqual(target["proxies"], self.state["proxies"])
            self.assertEqual(target["order"], ["Wi-Fi", "USB LAN"])
            self.assertEqual(target["extraRoutes"], [{"host": "198.51.100.41", "route": original_route}, {"host": "198.51.100.42", "route": None}])
            self.assertEqual(vpn.call_count, 2)
            self.assertEqual(self.store.read(recovery.SESSION_FILE)["status"], "restored")

    def test_proxy_failure_still_attempts_system_cleanup_and_keeps_journal(self):
        self.session(clients=[{"settings": self.settings, "routing": {"version": 1}}])
        with patch("app_routing.restore_session", side_effect=RuntimeError("接口暂时不可用")), \
                patch.object(engine, "inspect", return_value=self.state), patch.object(engine, "switch_vpn"), \
                patch.object(engine, "system_commands", return_value=[]), patch.object(engine, "admin") as admin, \
                patch.object(engine, "verify", return_value=self.state):
            with self.assertRaisesRegex(engine.SceneError, "恢复记录已保留"):
                recovery.restore(engine, self.store)
            admin.assert_called_once()
            self.assertEqual(self.store.read(recovery.SESSION_FILE)["status"], "failed")

    def test_restored_vpn_route_uses_current_interface(self):
        self.session(routes={"203.0.113.51": {"gateway": None, "interface": "ppp0"}}, vpnInterfacesBefore={COMPANY: "ppp0"})
        with patch.object(engine, "inspect", return_value=self.state), patch.object(engine, "switch_vpn"), \
                patch.object(engine, "vpn_interface", return_value="ppp1"), \
                patch.object(engine, "system_commands", return_value=[]) as commands, patch.object(engine, "admin"), \
                patch.object(engine, "verify", return_value=self.state):
            recovery.restore(engine, self.store)
            self.assertEqual(commands.call_args.args[0]["extraRoutes"][0]["route"]["interface"], "ppp1")

    def test_begin_cannot_modify_without_live_recovery_guard(self):
        self.session(status="armed", managerPID=1234, managerStart="started")
        with patch.object(recovery, "manager_alive", return_value=True), patch.object(recovery, "ensure_guard"):
            with self.assertRaisesRegex(engine.SceneError, "恢复进程已停止"):
                recovery.begin(engine, self.store)

    def test_begin_keeps_first_route_baseline(self):
        self.session(managerPID=1234, managerStart="started")
        directory = Path(self.temporary.name) / "recovery/test-session"
        directory.mkdir(parents=True)
        (directory / "ready").write_text("222")
        target = {"host": "198.51.100.41", "route": None, "manageRoute": True, "extraRoutes": []}
        with patch.object(recovery, "manager_alive", return_value=True), patch.object(recovery, "process_start", return_value="guard"), \
                patch.object(engine.Clash, "state", return_value=self.state["clash"]), \
                patch("app_routing.session_snapshot", return_value={"version": 1}), \
                patch.object(engine, "exact_route", side_effect=[None, {"gateway": "192.0.2.241", "interface": "en14"}]) as route:
            recovery.begin(engine, self.store, target)
            recovery.begin(engine, self.store, target)
            self.assertIsNone(self.store.read(recovery.SESSION_FILE)["routes"]["198.51.100.41"])
            route.assert_called_once()

    def test_register_adopts_abandoned_baseline_without_restoring_network(self):
        previous = self.session(managerPID=1, managerStart="old")
        bundle = Path(self.temporary.name) / "Network.app"
        (bundle / "Contents/MacOS").mkdir(parents=True)
        (bundle / "Contents/MacOS/NetworkScenes").touch()
        with patch.object(recovery, "manager_alive", return_value=False), patch.object(recovery, "process_start", return_value="now"), \
                patch.object(recovery, "restore", return_value={}) as restore, patch.object(recovery, "ensure_guard"):
            result = recovery.register(engine, self.store, {"managerPID": 1234, "appBundle": str(bundle)})
            restore.assert_not_called()
            current = self.store.read(recovery.SESSION_FILE)
            self.assertEqual(current["status"], "failed")
            self.assertEqual(current["networkBefore"], previous["networkBefore"])
            self.assertEqual(current["id"], previous["id"])
            self.assertEqual(current["managerPID"], 1234)
            self.assertTrue(result["recoveryPending"])

    def test_ready_owner_is_protected_from_second_instance(self):
        self.session(status="ready", managerPID=1234, managerStart="now")
        with patch.object(recovery, "manager_alive", return_value=True):
            with self.assertRaisesRegex(engine.SceneError, "另一个络枢实例"):
                recovery.register(engine, self.store, {"managerPID": 9999, "appBundle": str(self.bundle)})

    def test_old_guard_does_not_restore_a_new_session(self):
        self.session(id="new-session")
        with patch.object(recovery, "restore") as restore:
            self.assertFalse(recovery.restore_abandoned(engine, self.store, "old-session"))
            restore.assert_not_called()

    def test_removed_app_triggers_independent_recovery(self):
        self.session(managerPID=1234, managerStart="now")
        (self.bundle / "Contents/Resources/network_scenes.py").unlink()
        with patch.object(recovery, "manager_alive", return_value=True), patch.object(recovery, "restore") as restore:
            self.assertTrue(recovery.restore_abandoned(engine, self.store, "test-session"))
            restore.assert_called_once()

    def test_original_proxy_dictionary_is_restored_when_semantics_look_equal(self):
        original = base64.b64encode(plistlib.dumps({"service": {"HTTPEnable": 0}})).decode()
        changed = base64.b64encode(plistlib.dumps({"service": {"HTTPEnable": 0, "ProxyAutoConfigURLString": "(null)"}})).decode()
        self.session(rawProxyPreferences=original)
        with patch.object(engine, "inspect", return_value=self.state), patch.object(engine, "switch_vpn"), \
                patch.object(engine, "capture_proxy_preferences", side_effect=[changed, original]), \
                patch.object(engine, "system_commands", return_value=[]) as commands, patch.object(engine, "admin") as admin, \
                patch.object(engine, "verify", return_value=self.state):
            recovery.restore(engine, self.store)
            self.assertEqual(commands.call_args.args[0]["proxies"], {})
            self.assertEqual(admin.call_args.args[0][0][1:], ["--restore-proxy-preferences", original])

    def test_raw_proxy_verification_failure_preserves_recovery_record(self):
        original = base64.b64encode(plistlib.dumps({"service": {"HTTPEnable": 0}})).decode()
        changed = base64.b64encode(plistlib.dumps({"service": {"HTTPEnable": 1}})).decode()
        self.session(rawProxyPreferences=original)
        with patch.object(engine, "inspect", return_value=self.state), patch.object(engine, "switch_vpn"), \
                patch.object(engine, "capture_proxy_preferences", return_value=changed), \
                patch.object(engine, "system_commands", return_value=[]), patch.object(engine, "admin"), \
                patch.object(engine, "verify", return_value=self.state):
            with self.assertRaisesRegex(engine.SceneError, "系统代理原始配置尚未恢复"):
                recovery.restore(engine, self.store)
            self.assertEqual(self.store.read(recovery.SESSION_FILE)["status"], "failed")

    def test_guard_installation_failure_preserves_clean_session(self):
        previous = self.session(status="ready", managerPID=1234, managerStart="now")
        with patch.object(recovery, "manager_alive", return_value=True), \
                patch.object(engine, "inspect", return_value=self.state), \
                patch.object(engine, "capture_proxy_preferences", return_value="raw"), \
                patch.object(engine, "vpn_interface", return_value="ppp0"), \
                patch.object(recovery, "install_guard", side_effect=engine.SceneError("启动失败")), \
                patch.object(recovery, "cleanup") as cleanup:
            with self.assertRaisesRegex(engine.SceneError, "启动失败"):
                recovery.begin(engine, self.store)
            self.assertEqual(self.store.read(recovery.SESSION_FILE), previous)
            cleanup.assert_called_once()

    def test_interrupted_preparation_recovers_without_helper(self):
        self.session(status="armed", rawProxyPreferences="raw")
        with patch.object(engine, "capture_proxy_preferences") as capture, patch.object(engine, "admin") as admin:
            recovery.restore(engine, self.store)
            capture.assert_not_called()
            admin.assert_not_called()
            self.assertEqual(self.store.read(recovery.SESSION_FILE)["status"], "restored")

    def test_wake_process_query_timeout_does_not_abandon_a_live_manager(self):
        session = self.session(managerPID=1234, managerStart="now")
        with patch.object(recovery, "process_start", side_effect=subprocess.TimeoutExpired("ps", 5)), \
                patch.object(recovery.os, "kill"):
            self.assertTrue(recovery.manager_alive(session))
            self.assertFalse(recovery.abandoned(session))

    def test_reused_pid_does_not_match_manager_or_new_guard_marker(self):
        session = self.session(managerPID=1234, managerStart="original")
        marker = Path(self.temporary.name) / "ready"
        marker.write_text(json.dumps({"pid": 1234, "start": "original"}))
        with patch.object(recovery, "process_start", return_value="replacement"):
            self.assertFalse(recovery.manager_alive(session))
            self.assertFalse(recovery.guard_alive(marker))

    def test_missing_process_is_abandoned(self):
        session = self.session(managerPID=1234, managerStart="original")
        with patch.object(recovery, "process_start", return_value=""), \
                patch.object(recovery.os, "kill", side_effect=ProcessLookupError):
            self.assertFalse(recovery.manager_alive(session))

    def test_same_owner_can_repair_guard_without_changing_baseline(self):
        previous = self.session(managerPID=1234, managerStart="now")
        with patch.object(recovery, "manager_alive", return_value=True), \
                patch.object(recovery, "guard_alive", return_value=False), \
                patch.object(recovery, "cleanup") as cleanup, patch.object(recovery, "install_guard") as install, \
                patch.object(recovery, "restore") as restore:
            result = recovery.register(engine, self.store, {"managerPID": 1234})
            cleanup.assert_called_once()
            install.assert_called_once()
            restore.assert_not_called()
            self.assertEqual(self.store.read(recovery.SESSION_FILE), previous)
            self.assertFalse(result["recoveryPending"])

    def test_guard_repair_failure_returns_pending_and_keeps_baseline(self):
        previous = self.session(managerPID=1234, managerStart="now")
        with patch.object(recovery, "manager_alive", return_value=True), \
                patch.object(recovery, "guard_alive", return_value=False), patch.object(recovery, "cleanup"), \
                patch.object(recovery, "install_guard", side_effect=RuntimeError("not ready")):
            result = recovery.register(engine, self.store, {"managerPID": 1234})
            self.assertTrue(result["recoveryPending"])
            self.assertIn("not ready", result["recoveryError"])
            self.assertEqual(self.store.read(recovery.SESSION_FILE)["networkBefore"], previous["networkBefore"])

    def test_automatic_restore_never_reconnects_a_disconnected_vpn_but_cleans_system(self):
        self.session()
        disconnected = copy.deepcopy(self.state["vpns"])
        disconnected[1]["status"] = "Disconnected"
        with patch.object(engine, "vpn_services", return_value=disconnected), \
                patch.object(engine, "inspect", return_value=self.state), patch.object(engine, "switch_vpn") as vpn, \
                patch.object(engine, "system_commands", return_value=[]) as commands, patch.object(engine, "admin") as admin, \
                patch.object(engine, "verify", return_value=self.state):
            with self.assertRaisesRegex(engine.SceneError, "自动恢复未重新连接"):
                recovery.restore(engine, self.store, automatic=True)
            vpn.assert_not_called()
            self.assertEqual(commands.call_args.args[0]["vpns"], {COMPANY: False})
            admin.assert_called_once()
            self.assertEqual(self.store.read(recovery.SESSION_FILE)["status"], "failed")

    def test_explicit_restore_can_reconnect_the_original_vpn(self):
        self.session()
        disconnected = copy.deepcopy(self.state["vpns"])
        disconnected[1]["status"] = "Disconnected"
        with patch.object(engine, "vpn_services", return_value=disconnected), \
                patch.object(engine, "inspect", return_value=self.state), patch.object(engine, "switch_vpn") as vpn, \
                patch.object(engine, "system_commands", return_value=[]), patch.object(engine, "admin"), \
                patch.object(engine, "verify", return_value=self.state):
            recovery.restore(engine, self.store)
            self.assertIn(unittest.mock.call(disconnected[1]["id"], True), vpn.call_args_list)

    def test_removed_vpn_and_missing_interface_do_not_block_system_cleanup(self):
        self.session(routes={"203.0.113.51": {"gateway": None, "interface": "ppp0"}}, vpnInterfacesBefore={COMPANY: "ppp0"})
        with patch.object(engine, "vpn_services", return_value=[]), \
                patch.object(engine, "inspect", return_value=self.state), patch.object(engine, "switch_vpn") as vpn, \
                patch.object(engine, "vpn_interface", return_value=None), \
                patch.object(engine, "system_commands", return_value=[]) as commands, patch.object(engine, "admin") as admin, \
                patch.object(engine, "verify", return_value=self.state):
            result = recovery.restore(engine, self.store)
            vpn.assert_not_called()
            admin.assert_called_once()
            self.assertEqual(commands.call_args.args[0]["vpns"], {})
            self.assertIsNone(commands.call_args.args[0]["extraRoutes"][0]["route"])
            self.assertIn("已移除", result["message"])
            self.assertEqual(self.store.read(recovery.SESSION_FILE)["status"], "restored")

    def test_raw_proxy_restore_filters_removed_services_by_stable_id(self):
        encode = lambda value: base64.b64encode(plistlib.dumps(value)).decode()
        original = {"version": 1, "services": {"wifi-id": {"enabled": False}, "removed-id": {"enabled": True}}}
        changed = {"version": 1, "services": {"wifi-id": {"enabled": True}}}
        expected = {"version": 1, "services": {"wifi-id": {"enabled": False}}}
        self.session(rawProxyPreferences=encode(original))
        with patch.object(engine, "inspect", return_value=self.state), patch.object(engine, "switch_vpn"), \
                patch.object(engine, "capture_proxy_preferences", side_effect=[encode(changed), encode(expected)]) as capture, \
                patch.object(engine, "system_commands", return_value=[]), patch.object(engine, "admin") as admin, \
                patch.object(engine, "verify", return_value=self.state) as verify:
            recovery.restore(engine, self.store)
            self.assertEqual(set(capture.call_args_list[0].args[1]), {"wifi-id", "removed-id"})
            self.assertEqual(plistlib.loads(base64.b64decode(admin.call_args.args[0][0][2])), expected)
            self.assertEqual(verify.call_args.args[0]["proxies"], {})
            self.assertEqual(self.store.read(recovery.SESSION_FILE)["rawProxyPreferences"], encode(original))

    def test_automatic_failure_is_not_retried_until_user_action(self):
        self.session(managerPID=1234, managerStart="now")
        with patch.object(recovery, "abandoned", return_value=True), \
                patch.object(recovery, "restore", side_effect=engine.SceneError("已取消管理员授权")) as restore:
            with self.assertRaisesRegex(engine.SceneError, "已取消管理员授权"):
                recovery.restore_abandoned(engine, self.store, "test-session")
            self.assertFalse(recovery.restore_abandoned(engine, self.store, "test-session"))
            restore.assert_called_once_with(engine, self.store, automatic=True)

    def test_noninteractive_network_failure_allows_watchdog_retry(self):
        self.session(managerPID=1234, managerStart="now")
        with patch.object(recovery, "abandoned", return_value=True), patch.object(engine, "switch_vpn"), \
                patch.object(engine, "inspect", side_effect=engine.SceneError("网络正在恢复")), \
                patch.object(engine, "admin") as admin:
            with self.assertRaisesRegex(engine.SceneError, "网络正在恢复"):
                recovery.restore_abandoned(engine, self.store, "test-session")
            admin.assert_not_called()
            self.assertNotIn("automaticRecoveryAttemptedAt", self.store.read(recovery.SESSION_FILE))

    def test_automatic_admin_cancel_is_attempted_once(self):
        self.session(managerPID=1234, managerStart="now")
        with patch.object(recovery, "abandoned", return_value=True), patch.object(engine, "switch_vpn"), \
                patch.object(engine, "inspect", return_value=self.state), \
                patch.object(engine, "system_commands", return_value=[["placeholder"]]), \
                patch.object(engine, "admin", side_effect=engine.SceneError("已取消管理员授权")) as admin:
            with self.assertRaisesRegex(engine.SceneError, "已取消管理员授权"):
                recovery.restore_abandoned(engine, self.store, "test-session")
            self.assertFalse(recovery.restore_abandoned(engine, self.store, "test-session"))
            admin.assert_called_once()

    def test_adopted_preparation_still_needs_no_network_restore(self):
        self.session(status="failed", interruptedPreparation=True)
        with patch.object(engine, "inspect") as inspect, patch.object(engine, "switch_vpn") as vpn:
            recovery.restore(engine, self.store)
            inspect.assert_not_called()
            vpn.assert_not_called()
            self.assertEqual(self.store.read(recovery.SESSION_FILE)["status"], "restored")

    def test_explicit_recovery_marker_skips_watchdog_before_operation_lock(self):
        previous = self.session(managerPID=1234, managerStart="now")
        (self.store.directory / "recovery-request.json").write_text("corrupt-marker")
        with patch.object(self.store, "locked") as locked, patch.object(recovery, "restore") as restore:
            self.assertFalse(recovery.restore_abandoned(engine, self.store, "test-session"))
        locked.assert_not_called()
        restore.assert_not_called()
        self.assertEqual(self.store.read(recovery.SESSION_FILE), previous)

    def test_watchdog_preserves_guard_until_explicit_recovery_is_complete(self):
        import recovery_watchdog
        for status in ("requested", "running", "failed"):
            self.store.write("recovery-request.json", {"status": status})
            self.assertTrue(recovery_watchdog.explicit_recovery_pending(self.store))
        self.store.write("recovery-request.json", {"status": "complete"})
        self.assertFalse(recovery_watchdog.explicit_recovery_pending(self.store))


if __name__ == "__main__":
    unittest.main()
