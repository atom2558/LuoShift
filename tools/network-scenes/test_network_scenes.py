import base64
import copy
import io
import json
import os
import socket
import ssl
import subprocess
import sys
from pathlib import Path
import tempfile
import time
import threading
import unittest
from unittest.mock import MagicMock, patch

import network_scenes as scenes
import app_routing


COMPANY = "11111111-1111-4111-8111-111111111111"
ANHENG = "22222222-2222-4222-8222-222222222222"


def state_fixture():
    endpoint = {"enabled": False, "server": "", "port": 0, "authenticated": False}
    proxy = {kind: copy.deepcopy(endpoint) for kind in ("http", "https", "socks")}
    proxy.update({"pac": {"enabled": False, "url": ""}, "discovery": False,
                  "bypass": ["localhost", "*.local"]})
    return {"services": [{"name": "Wi-Fi", "device": "en0", "active": True},
                         {"name": "USB LAN", "device": "en14", "active": True, "info": "IP address: 192.0.2.101"}],
            "proxies": {"Wi-Fi": proxy}, "vpns": [
                {"id": COMPANY, "name": "VPN", "status": "Disconnected"},
                {"id": ANHENG, "name": "SecGateAccess", "status": "Connected"}],
            "clash": {"mode": "rule", "tun": True, "port": 7890}, "routes": ""}


LEGACY_CHECKS = {"有线专网": "http://198.51.100.41/", "公司内网": "http://203.0.113.51:8080/",
                 "安恒内网": "https://198.51.100.43/", "安恒内网 B": "https://198.51.100.44/",
                 "GitLab SSH": "ssh://git@code.example.test:2222/demo"}


def legacy_profile(state):
    # Profiles written by 0.3 carried explicit private targets and no DNS preference.
    result = scenes.profile_template("测试", state, "flclash", "VPN")
    result.pop("protectDNS")
    result.update({"host": "198.51.100.41", "gateway": "192.0.2.241", "dedicated": True,
                   "wifiFirst": True, "tun": "off", "clashMode": "rule",
                   "companyHost": "203.0.113.51", "companyRoute": True, "companyExtraHosts": ["code.example.test"],
                   "vpnBindings": {"company_vpn": COMPANY, "anheng_vpn": ANHENG},
                   "checks": copy.deepcopy(LEGACY_CHECKS)})
    return result


class SceneTests(unittest.TestCase):
    def setUp(self):
        self.settings_patch = patch.object(scenes, "CLIENT_SETTINGS", copy.deepcopy(scenes.DEFAULT_CLIENT_SETTINGS))
        self.settings_patch.start()
        self.addCleanup(self.settings_patch.stop)
        self.state = state_fixture()
        self.profile = legacy_profile(self.state)
        self.route_patch = patch.object(scenes, "effective_route", return_value={"interface": "en14", "gateway": "192.0.2.241"})
        self.exact_patch = patch.object(scenes, "exact_route", return_value=None)
        self.route_patch.start()
        self.exact_patch.start()
        self.addCleanup(self.route_patch.stop)
        self.addCleanup(self.exact_patch.stop)
        self.interface_patch = patch.object(scenes, "vpn_interface", return_value="ppp0")
        self.interface_patch.start()
        self.addCleanup(self.interface_patch.stop)
        self.vpn_state_patch = patch.object(scenes, "vpn_ipv4_state", return_value={"InterfaceName": "ppp0", "ServerAddress": "198.51.100.26"})
        self.vpn_state_patch.start()
        self.addCleanup(self.vpn_state_patch.stop)
        self.resolve_patch = patch.object(scenes, "resolve_route_host", return_value=["203.0.113.33"])
        self.resolve_patch.start()
        self.addCleanup(self.resolve_patch.stop)

    def test_keep_preserves_other_connected_vpn(self):
        target = scenes.desired_state(self.profile, self.state)
        self.assertTrue(target["vpns"][COMPANY])
        self.assertTrue(target["vpns"][ANHENG])

    def test_ipv6_none_does_not_hide_active_ipv4(self):
        info = "IP address: 192.0.2.101\nIPv6 IP address: none\n"
        with patch.object(scenes, "run", return_value="\tstatus: active"):
            self.assertTrue(scenes.interface_active(info, "en14"))

    def test_unplugged_manual_interface_is_inactive(self):
        with patch.object(scenes, "run", return_value="\tstatus: inactive"):
            self.assertFalse(scenes.interface_active("IP address: 192.0.2.101", "en14"))

    def test_ipv6_only_info_is_not_a_valid_ipv4_interface(self):
        with patch.object(scenes, "run") as command:
            self.assertFalse(scenes.interface_active("IPv6 IP address: none", "en14"))
            command.assert_not_called()

    def test_exclusive_scene_only_disconnects_other_vpn(self):
        profile = scenes.profile_template("公司独用", self.state, vpn_name="VPN", exclusive=True)
        target = scenes.desired_state(profile, self.state)
        self.assertTrue(target["vpns"][COMPANY])
        self.assertFalse(target["vpns"][ANHENG])

    def test_neutral_defaults_and_persistence(self):
        with tempfile.TemporaryDirectory() as directory, patch.object(scenes, "inspect", return_value=self.state):
            store = scenes.Store(directory)
            result = scenes.dispatch("initialize", {}, store)
            first = result["profiles"][0]
            self.assertEqual(first["name"], "日常网络")
            self.assertEqual(set(first["vpns"].values()), {"keep"})
            self.assertEqual(first["tun"], "keep")
            self.assertEqual(first["proxy"], "keep")
            self.assertEqual(len(result["profiles"]), 3)
            self.assertEqual(scenes.dispatch("initialize", {}, store)["profiles"], result["profiles"])

    def test_temporary_dns_requires_controlled_tun_and_a_connected_vpn_target(self):
        self.profile["tun"] = "keep"
        self.assertTrue(scenes.desired_state(self.profile, self.state)["dnsRequired"])
        self.profile["tun"] = "off"
        self.assertFalse(scenes.desired_state(self.profile, self.state)["dnsRequired"])
        self.profile.update({"tun": "on", "proxy": "off"})
        self.assertTrue(scenes.desired_state(self.profile, self.state)["dnsRequired"])
        self.profile["proxy"] = "flclash"
        self.profile["vpns"] = {COMPANY: "off", ANHENG: "off"}
        self.assertFalse(scenes.desired_state(self.profile, self.state)["dnsRequired"])

    def test_captured_scene_requires_explicit_dns_opt_in(self):
        endpoint = {"host": "127.0.0.1", "port": 23453}
        with tempfile.TemporaryDirectory() as directory, patch.object(scenes, "inspect", return_value=self.state), \
                patch.object(scenes, "begin_session"), patch.object(scenes, "probe", return_value=[]), \
                patch.object(scenes, "apply_target", return_value=self.state), \
                patch.object(scenes.network_dns, "dns_endpoint", return_value=endpoint), \
                patch.object(scenes.network_dns, "sync") as sync:
            store = scenes.Store(directory)
            store.write("session.json", {"managerPID": 1234})
            captured = scenes.dispatch("capture", {"name": "录制共存"}, store)["profile"]
            self.assertEqual(captured["proxy"], "saved")
            self.assertFalse(captured["protectDNS"])
            self.assertFalse(scenes.desired_state(captured, self.state)["dnsRequired"])
            captured["protectDNS"] = True
            scenes.dispatch("apply", {"profile": captured}, store)
            sync.assert_called_once_with(scenes, store, endpoint)

    def test_keep_system_proxy_mode_still_protects_a_managed_tun(self):
        self.profile.update({"tun": "keep", "proxy": "keep"})
        self.assertTrue(scenes.desired_state(self.profile, self.state)["dnsRequired"])

    def test_apply_records_previous_dns_and_starts_it_after_the_network(self):
        endpoint = {"host": "127.0.0.1", "port": 23453}
        events = []
        with tempfile.TemporaryDirectory() as directory, patch.object(scenes, "inspect", return_value=self.state), \
                patch.object(scenes, "begin_session"), patch.object(scenes, "probe", return_value=[]), \
                patch.object(scenes, "apply_target", side_effect=lambda *args, **kwargs: events.append("network") or self.state), \
                patch.object(scenes.network_dns, "target_endpoint", return_value=endpoint), \
                patch.object(scenes.network_dns, "snapshot", return_value=None), \
                patch.object(scenes.network_dns, "sync", side_effect=lambda engine, store, value: events.append(value)):
            store = scenes.Store(directory)
            result = scenes.dispatch("apply", {"profile": self.profile}, store)
            self.assertEqual(events, ["network", endpoint])
            self.assertIsNone(store.read("transaction.json")["before"]["dnsEndpoint"])
            self.assertIn("临时 DNS 已启用", result["message"])

    def test_default_revokes_temporary_dns_before_turning_off_the_network(self):
        events = []
        with tempfile.TemporaryDirectory() as directory, patch.object(scenes, "inspect", return_value=self.state), \
                patch.object(scenes, "begin_session"), patch.object(scenes, "probe", return_value=[]), \
                patch.object(scenes, "apply_target", side_effect=lambda *args, **kwargs: events.append("network") or self.state), \
                patch.object(scenes.network_dns, "sync", side_effect=lambda *args: events.append("dns-stop")):
            scenes.dispatch("default", {}, scenes.Store(directory))
        self.assertEqual(events, ["dns-stop", "network"])

    def test_dns_start_failure_rolls_back_the_network_and_cleans_the_pending_lease(self):
        endpoint = {"host": "127.0.0.1", "port": 23453}
        events = []
        def sync(engine, store, value):
            events.append(("dns", value))
            if value:
                raise scenes.network_dns.DNSError("test startup failed")
        with tempfile.TemporaryDirectory() as directory, patch.object(scenes, "inspect", return_value=self.state), \
                patch.object(scenes, "begin_session"), patch.object(scenes, "probe", return_value=[]), \
                patch.object(scenes, "apply_target", side_effect=lambda *args, **kwargs: events.append("network") or self.state), \
                patch.object(scenes.network_dns, "target_endpoint", return_value=endpoint), \
                patch.object(scenes.network_dns, "sync", side_effect=sync):
            store = scenes.Store(directory)
            with self.assertRaisesRegex(scenes.SceneError, "已恢复切换前"):
                scenes.dispatch("apply", {"profile": self.profile}, store)
            self.assertEqual(store.read("transaction.json")["status"], "rolledBack")
        self.assertEqual(events, ["network", ("dns", endpoint), ("dns", None), "network"])

    def test_restore_previous_settings_reinstates_previous_dns_endpoint(self):
        endpoint = {"host": "127.0.0.1", "port": 23453}
        events = []
        before = scenes.snapshot(scenes.desired_state(self.profile, self.state), self.state)
        before["dnsEndpoint"] = endpoint
        with tempfile.TemporaryDirectory() as directory, patch.object(scenes, "begin_session"), \
                patch.object(scenes, "apply_target", side_effect=lambda *args, **kwargs: events.append("network") or self.state), \
                patch.object(scenes.network_dns, "sync", side_effect=lambda engine, store, value: events.append(value)):
            store = scenes.Store(directory)
            store.write("transaction.json", {"before": before})
            scenes.dispatch("restore", {}, store)
        self.assertEqual(events, ["network", endpoint])

    def test_legacy_restore_without_dns_state_cleans_only_tool_dns(self):
        events = []
        before = scenes.snapshot(scenes.desired_state(self.profile, self.state), self.state)
        with tempfile.TemporaryDirectory() as directory, patch.object(scenes, "begin_session"), \
                patch.object(scenes, "apply_target", side_effect=lambda *args, **kwargs: events.append("network") or self.state), \
                patch.object(scenes.network_dns, "sync", side_effect=lambda engine, store, value: events.append(value)):
            store = scenes.Store(directory)
            store.write("transaction.json", {"before": before})
            scenes.dispatch("restore", {}, store)
        self.assertEqual(events, [None, "network"])

    def test_legacy_cli_coexistence_keeps_working_without_a_dns_guard(self):
        self.profile["tun"] = "keep"
        with tempfile.TemporaryDirectory() as directory, patch.object(scenes, "inspect", return_value=self.state), \
                patch.object(scenes, "probe", return_value=[]), patch.object(scenes, "apply_target", return_value=self.state) as apply, \
                patch.object(scenes.network_dns, "dns_endpoint") as endpoint:
            result = scenes.dispatch("apply", {"profile": self.profile}, scenes.Store(directory))
            self.assertIn("命令行会话未启用", result["message"])
            apply.assert_called_once()
            endpoint.assert_not_called()

    def test_compatible_client_without_dns_support_still_applies_the_scene(self):
        self.profile["tun"] = "keep"
        settings = {**scenes.DEFAULT_CLIENT_SETTINGS, "provider": "clash"}
        with tempfile.TemporaryDirectory() as directory, patch.object(scenes, "inspect", return_value=self.state), \
                patch.object(scenes, "begin_session"), patch.object(scenes, "probe", return_value=[]), \
                patch.object(scenes.socket, "create_connection"), \
                patch.object(scenes, "apply_target", return_value=self.state) as apply, \
                patch.object(scenes.network_dns, "dns_endpoint", side_effect=scenes.network_dns.DNSError("DNS listen missing")):
            store = scenes.Store(directory)
            store.write("proxy-client.json", settings)
            store.write("session.json", {"managerPID": 1234})
            result = scenes.dispatch("apply", {"profile": self.profile}, store)
            self.assertIn("兼容客户端未启用", result["message"])
            apply.assert_called_once()

    def test_flclash_dns_listener_failure_is_detected_before_network_changes(self):
        self.profile["tun"] = "keep"
        with tempfile.TemporaryDirectory() as directory, patch.object(scenes, "inspect", return_value=self.state), \
                patch.object(scenes, "apply_target") as apply, \
                patch.object(scenes.network_dns, "dns_endpoint", side_effect=scenes.network_dns.DNSError("DNS listen missing")):
            store = scenes.Store(directory)
            store.write("session.json", {"managerPID": 1234})
            with self.assertRaisesRegex(scenes.network_dns.DNSError, "listen missing"):
                scenes.dispatch("apply", {"profile": self.profile}, store)
            apply.assert_not_called()

    def test_changing_proxy_client_reports_that_dns_needs_scene_reapplication(self):
        settings = {**scenes.DEFAULT_CLIENT_SETTINGS, "provider": "manual"}
        with tempfile.TemporaryDirectory() as directory, patch.object(scenes.network_dns, "snapshot", return_value={"host": "127.0.0.1", "port": 23453}), \
                patch.object(scenes.network_dns, "sync") as sync:
            result = scenes.dispatch("client-save", {"clientSettings": settings}, scenes.Store(directory))
            self.assertIn("临时 DNS 已撤销", result["message"])
            self.assertIn("重新应用场景", result["message"])
            sync.assert_called_once()

    def test_dns_maintenance_without_a_lease_ignores_unrelated_corrupt_client_settings(self):
        with tempfile.TemporaryDirectory() as directory, patch.object(scenes.network_dns, "reconcile") as reconcile:
            store = scenes.Store(directory)
            (store.directory / "proxy-client.json").write_text("invalid JSON")
            self.assertFalse(scenes.dispatch("dns-reconcile", {}, store)["changed"])
            reconcile.assert_not_called()

    def test_dns_maintenance_rejects_a_different_gui_session_owner(self):
        with tempfile.TemporaryDirectory() as directory, patch.object(scenes.network_dns, "reconcile") as reconcile:
            store = scenes.Store(directory)
            store.write("session.json", {"managerPID": 1234})
            with self.assertRaisesRegex(scenes.SceneError, "尚未取得网络会话"):
                scenes.dispatch("dns-reconcile", {"managerPID": 5678}, store)
            reconcile.assert_not_called()

    def test_dns_maintenance_obeys_the_network_operation_lock(self):
        with tempfile.TemporaryDirectory() as directory:
            store = scenes.Store(directory)
            with store.locked(), self.assertRaisesRegex(scenes.SceneError, "另一项网络切换"):
                scenes.dispatch("dns-reconcile", {}, store)

    def test_proxy_bypass_is_added_without_losing_existing_entries(self):
        target = scenes.target_proxies(self.profile, self.state)
        self.assertEqual(target["Wi-Fi"]["bypass"], ["localhost", "*.local", "198.51.100.41", "203.0.113.51", "code.example.test", "198.51.100.43", "198.51.100.44"])
        self.assertEqual(self.state["proxies"]["Wi-Fi"]["bypass"], ["localhost", "*.local"])
        self.assertTrue(target["Wi-Fi"]["http"]["enabled"])

    def test_clash_missing_rejects_before_changes(self):
        self.state["clash"] = None
        with self.assertRaises(scenes.SceneError):
            scenes.desired_state(self.profile, self.state)

    def test_gateway_through_tun_is_rejected(self):
        with patch.object(scenes, "effective_route", return_value={"interface": "utun4"}):
            with self.assertRaises(scenes.SceneError):
                scenes.desired_state(self.profile, self.state)

    def test_unknown_vpn_rejected(self):
        self.profile["vpns"]["missing"] = "on"
        with self.assertRaises(scenes.SceneError):
            scenes.desired_state(self.profile, self.state)

    def test_missing_vpn_off_or_keep_does_not_block_scene(self):
        for action in ("off", "keep"):
            with self.subTest(action=action):
                self.profile["vpns"]["missing"] = action
                target = scenes.desired_state(self.profile, self.state)
                self.assertNotIn("missing", target["vpns"])

    def test_apply_probes_the_verified_current_state(self):
        current = copy.deepcopy(self.state)
        current["vpns"][0]["status"] = "Connected"
        with tempfile.TemporaryDirectory() as directory, patch.object(scenes, "inspect", return_value=self.state), \
                patch.object(scenes, "begin_session"), patch.object(scenes, "probe", return_value=[]) as probe, \
                patch.object(scenes.network_dns, "target_endpoint", return_value=None), \
                patch.object(scenes.network_dns, "snapshot", return_value=None), \
                patch.object(scenes.network_dns, "sync"), patch.object(scenes, "apply_target", return_value=current):
            scenes.dispatch("apply", {"profile": self.profile}, scenes.Store(directory))
        probe.assert_called_once_with(self.profile, current)

    def test_uncertain_authorization_preserves_journal_without_starting_concurrent_rollback(self):
        def authorization_timeout(*args, **kwargs):
            scenes.mark_operation(systemWritePending=True)
            raise subprocess.TimeoutExpired("osascript", 180)
        with tempfile.TemporaryDirectory() as directory, patch.object(scenes, "inspect", return_value=self.state), \
                patch.object(scenes, "begin_session"), \
                patch.object(scenes.network_dns, "target_endpoint", return_value=None), \
                patch.object(scenes.network_dns, "snapshot", return_value=None), \
                patch.object(scenes.network_dns, "sync"), \
                patch.object(scenes, "apply_target", side_effect=authorization_timeout) as apply:
            store = scenes.Store(directory)
            with self.assertRaisesRegex(scenes.SceneError, "原系统授权任务仍待核验"):
                scenes.dispatch("apply", {"profile": self.profile}, store)
            self.assertEqual(store.read("transaction.json")["status"], "failed")
            self.assertTrue(store.read("operation.json")["systemWritePending"])
        apply.assert_called_once()

    def test_transitional_vpn_rejected(self):
        self.state["vpns"][0]["status"] = "Connecting"
        with self.assertRaises(scenes.SceneError):
            scenes.desired_state(self.profile, self.state)

    def test_ip_command_injection_rejected(self):
        self.profile["host"] = "198.51.100.41;touch /tmp/bad"
        with self.assertRaises(scenes.SceneError):
            scenes.validate_profile(self.profile)

    def test_proxy_payload_uses_base64_and_keeps_empty_settings(self):
        current = copy.deepcopy(self.state["proxies"]["Wi-Fi"])
        current["http"] = {"enabled": True, "server": "127.0.0.1", "port": 7890, "authenticated": False}
        target = self.state["proxies"]["Wi-Fi"]
        command = scenes.proxy_commands("Wi-Fi $(bad)", current, target)[0]
        self.assertEqual(command[1], "--apply-proxies")
        self.assertEqual(json.loads(base64.b64decode(command[2])), {"Wi-Fi $(bad)": target})

    def test_authenticated_endpoint_is_protected(self):
        current = copy.deepcopy(self.state["proxies"]["Wi-Fi"])
        current["http"].update({"enabled": True, "authenticated": True, "server": "corp", "port": 8080})
        target = scenes.target_proxies(self.profile, self.state)["Wi-Fi"]
        with self.assertRaises(scenes.SceneError):
            scenes.proxy_commands("Wi-Fi", current, target)

    def test_no_changes_produces_no_privileged_commands(self):
        self.profile.update({"dedicated": False, "wifiFirst": False, "proxy": "keep", "tun": "keep", "clashMode": "keep"})
        self.profile["vpns"] = {key: "keep" for key in self.profile["vpns"]}
        self.assertEqual(scenes.plan(self.profile, self.state)["changes"], [])

    def test_specific_route_is_added(self):
        target = scenes.desired_state(self.profile, self.state)
        commands = scenes.system_commands(target, self.state)
        self.assertIn(["/sbin/route", "-n", "add", "-host", "198.51.100.41", "192.0.2.241"], commands)

    def test_existing_matching_route_needs_no_route_command(self):
        route = {"gateway": "192.0.2.241", "interface": "en14"}
        with patch.object(scenes, "exact_route", return_value=route):
            self.profile["companyRoute"] = False
            target = scenes.desired_state(self.profile, self.state)
            self.assertFalse(any(command[0] == "/sbin/route" for command in scenes.system_commands(target, self.state)))

    def test_snapshot_records_route_absence(self):
        target = scenes.desired_state(self.profile, self.state)
        before = scenes.snapshot(target, self.state)
        self.assertIsNone(before["route"])
        self.assertTrue(before["manageRoute"])
        self.assertEqual(before["clash"], {"tun": True, "mode": "rule"})
        self.assertFalse(before["vpns"][COMPANY])
        self.assertTrue(before["vpns"][ANHENG])

    def test_vpn_disconnect_by_second_client_is_detected(self):
        target = scenes.desired_state(self.profile, self.state)
        with patch.object(scenes, "inspect", return_value=self.state), patch.object(scenes, "vpn_status", return_value="Disconnected"):
            with self.assertRaises(scenes.SceneError):
                scenes.verify(target)

    def test_failure_restores_snapshot(self):
        with tempfile.TemporaryDirectory() as directory, patch.object(scenes, "inspect", return_value=self.state):
            store = scenes.Store(directory)
            with patch.object(scenes, "apply_target", side_effect=[scenes.SceneError("测试失败"), self.state]) as apply:
                with self.assertRaisesRegex(scenes.SceneError, "已恢复切换前"):
                    scenes.dispatch("apply", {"profile": self.profile}, store)
            transaction = store.read("transaction.json")
            self.assertEqual(transaction["status"], "rolledBack")
            self.assertEqual(apply.call_args_list[1].args[0], transaction["before"])

    def test_failed_restore_keeps_recovery_record(self):
        with tempfile.TemporaryDirectory() as directory, patch.object(scenes, "inspect", return_value=self.state):
            store = scenes.Store(directory)
            with patch.object(scenes, "apply_target", side_effect=scenes.SceneError("失败")):
                with self.assertRaisesRegex(scenes.SceneError, "恢复尚未完成"):
                    scenes.dispatch("apply", {"profile": self.profile}, store)
            self.assertEqual(store.read("transaction.json")["status"], "failed")

    def test_capture_vpn_status_and_proxy(self):
        result = scenes.capture_profile("工作", self.state)
        self.assertEqual(result["proxy"], "saved")
        self.assertEqual(result["vpns"][ANHENG], "on")
        self.assertEqual(result["vpns"][COMPANY], "off")
        self.assertEqual(result["tun"], "on")

    def test_store_is_private_and_atomic(self):
        with tempfile.TemporaryDirectory() as directory:
            store = scenes.Store(directory)
            store.write("profiles.json", [self.profile])
            self.assertEqual(store.read("profiles.json"), [self.profile])
            self.assertEqual((Path(directory) / "profiles.json").stat().st_mode & 0o777, 0o600)
            self.assertEqual([p.name for p in Path(directory).iterdir()], ["profiles.json"])

    def test_probe_uses_confirmed_company_port(self):
        with patch.object(scenes.socket, "gethostbyname", return_value="203.0.113.51"), \
                patch.object(scenes.http.client, "HTTPConnection") as connect:
            connect.return_value.getresponse.return_value.status = 200
            result = scenes.probe_one_direct(("公司内网", LEGACY_CHECKS["公司内网"]))
        self.assertTrue(result["reachable"])
        connect.assert_called_once_with("203.0.113.51", 8080, timeout=4)
        connect.return_value.request.assert_called_once_with("HEAD", "/", headers={"Connection": "close"})

    def test_tun_accepting_tcp_without_http_response_is_not_success(self):
        with patch.object(scenes.socket, "gethostbyname", return_value="203.0.113.51"), \
                patch.object(scenes.http.client, "HTTPConnection") as connect:
            connect.return_value.getresponse.side_effect = TimeoutError("响应超时")
            result = scenes.probe_one_direct(("公司内网", LEGACY_CHECKS["公司内网"]))
        self.assertFalse(result["reachable"])

    def test_tls_certificate_error_is_reported_without_disabling_verification(self):
        with patch.object(scenes.socket, "gethostbyname", return_value="198.51.100.43"), \
                patch.object(scenes.http.client, "HTTPSConnection") as connect:
            connect.return_value.request.side_effect = ssl.SSLCertVerificationError("证书无效")
            result = scenes.probe_one_direct(("安恒内网", LEGACY_CHECKS["安恒内网"]))
        self.assertTrue(result["reachable"])
        self.assertIn("证书验证未通过", result["detail"])
        self.assertEqual(result["status"], "certificate")
        self.assertEqual(scenes.probe_summary([result, {"reachable": False}, {"skipped": True}]),
                         "业务服务有响应 1/2。其中 1 项证书待核验。已跳过 1 项。")
        self.assertNotIn("context", connect.call_args.kwargs)

    def test_probe_failure_is_a_result(self):
        with patch.object(scenes.socket, "gethostbyname", side_effect=OSError("不可达")):
            result = scenes.probe_one_direct(("公司内网", LEGACY_CHECKS["公司内网"]))
        self.assertFalse(result["reachable"])
        self.assertEqual(result["detail"], "不可达")

    def test_multiple_company_ports_share_one_bypass_host(self):
        self.profile["checks"]["公司其他端口"] = "http://203.0.113.51:8080/"
        target = scenes.target_proxies(self.profile, self.state)
        self.assertEqual(target["Wi-Fi"]["bypass"].count("203.0.113.51"), 1)

    def test_incomplete_check_rejected_before_switch(self):
        self.profile["checks"]["新地址"] = "http://"
        with self.assertRaises(scenes.SceneError):
            scenes.plan(self.profile, self.state)

    def test_company_host_route_covers_all_ports_via_vpn_interface(self):
        target = scenes.desired_state(self.profile, self.state)
        command = ["/sbin/route", "-n", "add", "-host", "203.0.113.51", "-interface", "ppp0"]
        self.assertIn(command, scenes.system_commands(target, self.state))

    def test_company_route_is_not_added_for_disconnected_company_vpn(self):
        self.profile["vpns"][COMPANY] = "off"
        target = scenes.desired_state(self.profile, self.state)
        self.assertEqual(target["extraRoutes"], [])

    def test_interface_host_route_can_be_recognized(self):
        self.exact_patch.stop()
        with patch.object(scenes, "run", return_value="203.0.113.51 link#26 UHS ppp0"):
            self.assertEqual(scenes.exact_route("203.0.113.51"), {"gateway": None, "interface": "ppp0"})

    def test_default_network_turns_off_all_vpns_tun_and_proxy(self):
        profile = scenes.default_profile(self.state)
        target = scenes.desired_state(profile, self.state)
        self.assertEqual(set(target["vpns"].values()), {False})
        self.assertEqual(target["clash"]["tun"], False)
        self.assertFalse(target["manageRoute"])
        self.assertTrue(target["allProxies"])
        for proxy in target["proxies"].values():
            self.assertFalse(any(proxy[kind]["enabled"] for kind in ("http", "https", "socks")))

    def test_default_network_does_not_require_wired_connection(self):
        with patch.object(scenes, "effective_route", return_value={"interface": "utun4"}):
            target = scenes.desired_state(scenes.default_profile(self.state), self.state)
        self.assertFalse(target["manageRoute"])

    def test_company_vpn_route_removed_when_vpn_disabled(self):
        route = {"gateway": None, "interface": "ppp0"}
        with patch.object(scenes, "exact_route", return_value=route):
            target = scenes.desired_state(scenes.default_profile(self.state), self.state)
            self.assertEqual(scenes.managed_routes(target), [])
            registry = {"203.0.113.51": {"scope": "company", "before": None, "applied": route}}
            scenes.reconcile_routes(target, registry)
            commands = scenes.system_commands(target, self.state)
        self.assertIn(["/sbin/route", "-n", "delete", "-host", "203.0.113.51"], commands)

    def test_gitlab_ip_uses_company_vpn(self):
        target = scenes.desired_state(self.profile, self.state)
        command = ["/sbin/route", "-n", "add", "-host", "203.0.113.33", "-interface", "ppp0"]
        self.assertIn(command, scenes.system_commands(target, self.state))

    def test_routing_vpn_server_into_itself_is_rejected(self):
        with patch.object(scenes, "resolve_route_host", return_value=["198.51.100.26"]):
            with self.assertRaisesRegex(scenes.SceneError, "VPN 入口重叠"):
                scenes.desired_state(self.profile, self.state)

    def test_ssh_probe_reads_banner_without_authentication(self):
        with patch.object(scenes.socket, "gethostbyname", return_value="203.0.113.33"), \
                patch.object(scenes.socket, "create_connection") as connect:
            connection = connect.return_value.__enter__.return_value
            connection.recv.side_effect = [bytes([character]) for character in b"server notice\r\nSSH-2.0-OpenSSH_9.0\r\n"]
            result = scenes.probe_one_direct(("GitLab SSH", LEGACY_CHECKS["GitLab SSH"]))
        self.assertTrue(result["reachable"])
        self.assertIn("SSH-2.0-OpenSSH_9.0", result["detail"])
        connect.assert_called_once_with(("203.0.113.33", 2222), timeout=4)
        connection.send.assert_not_called()
        connection.sendall.assert_not_called()

    def test_ssh_probe_requires_banner_after_tcp_connection(self):
        with patch.object(scenes.socket, "gethostbyname", return_value="203.0.113.33"), \
                patch.object(scenes.socket, "create_connection") as connect:
            connection = connect.return_value.__enter__.return_value
            connection.recv.return_value = b""
            result = scenes.probe_one_direct(("GitLab SSH", LEGACY_CHECKS["GitLab SSH"]))
        self.assertFalse(result["reachable"])

    def test_ssh_urls_accept_username_and_reject_password(self):
        scenes.validate_profile(self.profile)
        self.profile["checks"]["GitLab SSH"] = "ssh://git:password@code.example.test:2222/demo"
        with self.assertRaises(scenes.SceneError):
            scenes.validate_profile(self.profile)

    def test_manual_proxy_supports_separate_ports(self):
        scenes.CLIENT_SETTINGS.update({"provider": "manual", "httpPort": 6152, "socksPort": 6153})
        self.state["clash"] = None
        with patch.object(scenes.socket, "create_connection"):
            proxies = scenes.target_proxies(self.profile, self.state)
        self.assertEqual(proxies["Wi-Fi"]["http"]["port"], 6152)
        self.assertEqual(proxies["Wi-Fi"]["socks"]["port"], 6153)

    def test_manual_socks_only_disables_http_proxy(self):
        scenes.CLIENT_SETTINGS.update({"provider": "manual", "httpPort": 0, "socksPort": 1080})
        with patch.object(scenes.socket, "create_connection"):
            proxies = scenes.target_proxies(self.profile, self.state)
        self.assertFalse(proxies["Wi-Fi"]["http"]["enabled"])
        self.assertTrue(proxies["Wi-Fi"]["socks"]["enabled"])

    def test_manual_client_does_not_apply_clash_tun_settings(self):
        scenes.CLIENT_SETTINGS.update({"provider": "manual"})
        self.state["clash"] = None
        self.profile["tun"] = "on"
        with patch.object(scenes.socket, "create_connection"):
            target = scenes.desired_state(self.profile, self.state)
        self.assertEqual(target["clash"], {})

    def test_invalid_local_proxy_port_fails_before_network_changes(self):
        scenes.CLIENT_SETTINGS.update({"provider": "manual"})
        with patch.object(scenes.socket, "create_connection", side_effect=OSError("未启动")):
            with self.assertRaisesRegex(scenes.SceneError, "端口无法连接"):
                scenes.desired_state(self.profile, self.state)

    def test_compatible_controller_uses_configured_url_and_token(self):
        settings = {**scenes.DEFAULT_CLIENT_SETTINGS, "provider": "clash", "controller": "http://127.0.0.1:9097", "secret": "local-test-token"}
        clash = scenes.Clash(settings)
        self.assertEqual(clash.url, "http://127.0.0.1:9097")
        self.assertEqual(clash.secret, "local-test-token")

    def test_controller_secret_is_restricted_to_loopback(self):
        settings = {**scenes.DEFAULT_CLIENT_SETTINGS, "provider": "clash", "controller": "https://example.com:9090", "secret": "local-test-token"}
        with self.assertRaises(scenes.SceneError):
            scenes.Clash(settings)

    def test_manual_proxy_invalid_ports_are_rejected(self):
        settings = {**scenes.DEFAULT_CLIENT_SETTINGS, "provider": "manual", "httpPort": 65536}
        with self.assertRaises(scenes.SceneError):
            scenes.validate_client_settings(settings)

    def test_proxy_client_settings_are_saved_privately(self):
        settings = {**scenes.DEFAULT_CLIENT_SETTINGS, "provider": "manual", "httpPort": 8080}
        with tempfile.TemporaryDirectory() as directory:
            store = scenes.Store(directory)
            scenes.dispatch("client-save", {"clientSettings": settings}, store)
            self.assertEqual(store.read("proxy-client.json"), settings)
            self.assertEqual((Path(directory) / "proxy-client.json").stat().st_mode & 0o777, 0o600)

    def test_plan_does_not_expose_controller_token(self):
        settings = {**scenes.DEFAULT_CLIENT_SETTINGS, "provider": "clash", "secret": "local-test-token"}
        with tempfile.TemporaryDirectory() as directory, patch.object(scenes, "inspect", return_value=self.state), \
                patch.object(scenes.socket, "create_connection"):
            store = scenes.Store(directory)
            store.write("proxy-client.json", settings)
            result = scenes.dispatch("plan", {"profile": self.profile}, store)
            self.assertNotIn("local-test-token", json.dumps(result))

    def test_global_tun_detection_ignores_interface_scoped_vpn_default(self):
        self.assertFalse(scenes.has_global_tun("default link#36 UCSIg utun9"))
        self.assertTrue(scenes.has_global_tun("128.0/1 198.18.0.1 UGSc utun4"))

    def test_manual_default_reports_tun_still_active(self):
        settings = {**scenes.DEFAULT_CLIENT_SETTINGS, "provider": "manual"}
        self.state["routes"] = "128.0/1 198.18.0.1 UGSc utun4"
        with tempfile.TemporaryDirectory() as directory, patch.object(scenes, "inspect", return_value=self.state), \
                patch.object(scenes, "apply_target", return_value=self.state), patch.object(scenes, "probe", return_value=[]):
            store = scenes.Store(directory)
            store.write("proxy-client.json", settings)
            result = scenes.dispatch("default", {}, store)
            self.assertIn("恢复尚未完成", result["message"])

    def test_snapshot_keeps_original_proxy_client_configuration(self):
        target = scenes.desired_state(self.profile, self.state)
        before = scenes.snapshot(target, self.state)
        scenes.CLIENT_SETTINGS["provider"] = "manual"
        self.assertEqual(before["clientSettings"]["provider"], "flclash")

    def test_additional_wired_domain_uses_dedicated_gateway(self):
        self.profile["dedicatedExtraHosts"] = ["wired.example.local"]
        def resolve(host):
            return ["198.51.100.42"] if host == "wired.example.local" else ["203.0.113.33"]
        with patch.object(scenes, "resolve_route_host", side_effect=resolve):
            target = scenes.desired_state(self.profile, self.state)
        command = ["/sbin/route", "-n", "add", "-host", "198.51.100.42", "192.0.2.241"]
        self.assertIn(command, scenes.system_commands(target, self.state))

    def test_conflicting_wired_and_company_targets_are_rejected(self):
        self.profile["dedicatedExtraHosts"] = ["code.example.test"]
        with self.assertRaisesRegex(scenes.SceneError, "选择一个出口"):
            scenes.desired_state(self.profile, self.state)

    def test_disabled_wired_route_does_not_resolve_additional_targets(self):
        self.profile.update({"dedicated": False, "companyRoute": False, "dedicatedExtraHosts": ["wired.example.local"]})
        with patch.object(scenes, "resolve_route_host") as resolver:
            target = scenes.desired_state(self.profile, self.state)
        resolver.assert_not_called()
        self.assertFalse(target["extraRoutes"])

    def test_removed_target_restores_original_route(self):
        owned = {"gateway": "192.0.2.241", "interface": "en14"}
        registry = {"198.51.100.42": {"scope": "wired", "before": None, "applied": owned}}
        with patch.object(scenes, "exact_route", side_effect=lambda host: owned if host == "198.51.100.42" else None):
            planned = scenes.plan(self.profile, self.state, registry)
            commands = scenes.system_commands(planned["target"], self.state)
        self.assertIn(["/sbin/route", "-n", "delete", "-host", "198.51.100.42"], commands)
        self.assertNotIn("198.51.100.42", planned["routeRegistry"])

    def test_external_route_changes_are_preserved_when_target_removed(self):
        owned = {"gateway": "192.0.2.241", "interface": "en14"}
        modified = {"gateway": "192.0.2.242", "interface": "en14"}
        registry = {"198.51.100.42": {"scope": "wired", "before": None, "applied": owned}}
        with patch.object(scenes, "exact_route", side_effect=lambda host: modified if host == "198.51.100.42" else None):
            planned = scenes.plan(self.profile, self.state, registry)
        self.assertFalse(any(route["host"] == "198.51.100.42" for route in scenes.managed_routes(planned["target"])))

    def test_default_network_keeps_wired_route_ownership(self):
        owned = {"gateway": "192.0.2.241", "interface": "en14"}
        registry = {"198.51.100.42": {"scope": "wired", "before": None, "applied": owned}}
        result = scenes.plan(scenes.default_profile(self.state), self.state, registry)
        self.assertIn("198.51.100.42", result["routeRegistry"])

    def test_repeated_application_preserves_first_route_baseline(self):
        owned = {"gateway": "192.0.2.241", "interface": "en14"}
        registry = {"198.51.100.41": {"scope": "wired", "before": None, "applied": owned}}
        with patch.object(scenes, "exact_route", side_effect=lambda host: owned if host == "198.51.100.41" else None):
            result = scenes.plan(self.profile, self.state, registry)
        self.assertIsNone(result["routeRegistry"]["198.51.100.41"]["before"])

    def test_new_vpn_interface_is_saved_in_route_registry(self):
        target = scenes.desired_state(self.profile, self.state)
        registry = scenes.reconcile_routes(target, {})
        next(route for route in target["extraRoutes"] if route["host"] == "203.0.113.51")["route"]["interface"] = "ppp1"
        recorded = scenes.update_registry_interfaces(registry, target)
        self.assertEqual(recorded["203.0.113.51"]["applied"]["interface"], "ppp1")

    def test_default_network_suspends_active_app_routing_first(self):
        calls = []
        with tempfile.TemporaryDirectory() as directory, patch.object(scenes, "inspect", return_value=self.state), \
                patch.object(scenes, "probe", return_value=[]), \
                patch.object(scenes, "app_routing_call", side_effect=lambda command, *args: calls.append(command)), \
                patch.object(scenes, "apply_target", side_effect=lambda *args, **kwargs: calls.append("network") or self.state):
            store = scenes.Store(directory)
            store.write("app-routing.json", {"enabled": True, "suspended": False})
            result = scenes.dispatch("default", {}, store)
            self.assertEqual(calls, ["routing-suspend", "network"])
            self.assertIn("应用分流已暂停", result["message"])
            self.assertEqual(store.read("transaction.json")["routingBefore"], {"enabled": True, "suspended": False})

    def test_failed_default_restores_previously_active_app_routing(self):
        with tempfile.TemporaryDirectory() as directory, patch.object(scenes, "inspect", return_value=self.state), \
                patch.object(scenes, "app_routing_call") as routing, \
                patch.object(scenes, "apply_target", side_effect=[scenes.SceneError("失败"), self.state]):
            store = scenes.Store(directory)
            store.write("app-routing.json", {"enabled": True, "suspended": False})
            with self.assertRaisesRegex(scenes.SceneError, "已恢复切换前"):
                scenes.dispatch("default", {}, store)
            self.assertEqual([call.args[0] for call in routing.call_args_list], ["routing-suspend", "routing-resume"])

    def test_restore_normalizes_older_client_settings(self):
        before = scenes.snapshot(scenes.desired_state(self.profile, self.state), self.state)
        before["clientSettings"].pop("configPath")
        with tempfile.TemporaryDirectory() as directory, patch.object(scenes, "apply_target", return_value=self.state) as apply, \
                patch.object(scenes, "app_routing_call") as routing:
            store = scenes.Store(directory)
            store.write("app-routing.json", {"enabled": True, "suspended": True})
            store.write("transaction.json", {"before": before, "routingBefore": {"enabled": True, "suspended": False}})
            result = scenes.dispatch("restore", {}, store)
            self.assertEqual(result["clientSettings"]["configPath"], "")
            self.assertEqual(apply.call_args.args[0]["clientSettings"]["configPath"], "")
            routing.assert_called_once_with("routing-resume", {}, store, result["clientSettings"])

    def test_changing_proxy_client_suspends_old_routing_configuration(self):
        settings = {**scenes.DEFAULT_CLIENT_SETTINGS, "provider": "manual", "httpPort": 8080}
        with tempfile.TemporaryDirectory() as directory, patch.object(scenes, "app_routing_call") as routing:
            store = scenes.Store(directory)
            store.write("app-routing.json", {"enabled": True, "suspended": False})
            scenes.dispatch("client-save", {"clientSettings": settings}, store)
            routing.assert_called_once_with("routing-suspend", {}, store, scenes.DEFAULT_CLIENT_SETTINGS)

    def test_other_gui_cannot_restore_registered_session(self):
        with tempfile.TemporaryDirectory() as directory, patch("session_recovery.restore") as restore:
            store = scenes.Store(directory)
            session = {"managerPID": 1234, "status": "dirty"}
            store.write("session.json", session)
            with self.assertRaisesRegex(scenes.SceneError, "尚未取得网络会话"):
                scenes.dispatch("session-restore", {"managerPID": 5678}, store)
            restore.assert_not_called()
            self.assertEqual(store.read("session.json"), session)

    def test_other_gui_cannot_mutate_application_routing(self):
        commands = set(scenes.ROUTING_COMMANDS) - {"routing-status", "routing-apps", "routing-connections"}
        with tempfile.TemporaryDirectory() as directory, patch.object(scenes, "app_routing_call") as routing, \
                patch.object(scenes, "begin_session") as begin:
            store = scenes.Store(directory)
            store.write("session.json", {"managerPID": 1234})
            for command in sorted(commands):
                with self.subTest(command=command), self.assertRaisesRegex(scenes.SceneError, "尚未取得网络会话"):
                    scenes.dispatch(command, {"managerPID": 5678}, store)
            routing.assert_not_called()
            begin.assert_not_called()

    def test_other_gui_cannot_change_network_or_proxy_client(self):
        with tempfile.TemporaryDirectory() as directory, patch.object(scenes, "inspect") as inspect:
            store = scenes.Store(directory)
            store.write("session.json", {"managerPID": 1234})
            for command in ("apply", "default", "restore", "client-save"):
                with self.subTest(command=command), self.assertRaisesRegex(scenes.SceneError, "尚未取得网络会话"):
                    scenes.dispatch(command, {"managerPID": 5678}, store)
            inspect.assert_not_called()
            self.assertIsNone(store.read("proxy-client.json"))

    def test_gui_without_registered_owner_is_rejected(self):
        with tempfile.TemporaryDirectory() as directory, patch.object(scenes, "app_routing_call") as routing:
            store = scenes.Store(directory)
            with self.assertRaisesRegex(scenes.SceneError, "尚未取得网络会话"):
                scenes.dispatch("routing-apply", {"managerPID": 1234}, store)
            routing.assert_not_called()

    def test_registered_gui_can_restore_its_session(self):
        result = {"message": "已恢复"}
        with tempfile.TemporaryDirectory() as directory, patch("session_recovery.restore", return_value=result) as restore:
            store = scenes.Store(directory)
            store.write("session.json", {"managerPID": 1234})
            self.assertEqual(scenes.dispatch("session-restore", {"managerPID": 1234}, store), result)
            restore.assert_called_once_with(scenes, store)

    def test_cli_without_manager_pid_keeps_restore_behavior(self):
        with tempfile.TemporaryDirectory() as directory, patch("session_recovery.restore", return_value={}) as restore:
            store = scenes.Store(directory)
            scenes.dispatch("session-restore", {}, store)
            restore.assert_called_once_with(scenes, store)

    def test_readonly_routing_commands_accept_other_gui_pid(self):
        with tempfile.TemporaryDirectory() as directory, patch.object(scenes, "app_routing_call", return_value={}) as routing:
            store = scenes.Store(directory)
            store.write("session.json", {"managerPID": 1234})
            for command in ("routing-status", "routing-apps", "routing-connections"):
                with self.subTest(command=command):
                    scenes.dispatch(command, {"managerPID": 5678}, store)
            self.assertEqual(routing.call_count, 3)

    def test_gui_manager_pid_requires_an_integer(self):
        with tempfile.TemporaryDirectory() as directory, patch("session_recovery.restore") as restore:
            store = scenes.Store(directory)
            store.write("session.json", {"managerPID": 1234})
            for pid in (True, "1234", 1234.0, None):
                with self.subTest(pid=pid), self.assertRaisesRegex(scenes.SceneError, "尚未取得网络会话"):
                    scenes.dispatch("session-restore", {"managerPID": pid}, store)
            restore.assert_not_called()

    def test_session_registration_can_precede_proxy_configuration_repair(self):
        result = {"message": "会话已就绪"}
        payload = {"managerPID": 1234, "appBundle": "/Applications/网络场景.app"}
        with tempfile.TemporaryDirectory() as directory, patch("session_recovery.register", return_value=result) as register:
            store = scenes.Store(directory)
            (Path(directory) / "proxy-client.json").write_text("{broken JSON")
            self.assertEqual(scenes.dispatch("session-register", payload, store), result)
            register.assert_called_once_with(scenes, store, payload)

    def test_owner_can_restore_with_a_corrupted_current_proxy_configuration(self):
        result = {"message": "接管前网络已恢复"}
        with tempfile.TemporaryDirectory() as directory, patch("session_recovery.restore", return_value=result) as restore:
            store = scenes.Store(directory)
            store.write("session.json", {"managerPID": 1234, "status": "dirty"})
            (Path(directory) / "proxy-client.json").write_text("{broken JSON")
            self.assertEqual(scenes.dispatch("session-restore", {"managerPID": 1234}, store), result)
            restore.assert_called_once_with(scenes, store)


class RouteResolutionTests(unittest.TestCase):
    def setUp(self):
        self.settings = copy.deepcopy(scenes.DEFAULT_CLIENT_SETTINGS)
        settings_patch = patch.object(scenes, "CLIENT_SETTINGS", self.settings)
        settings_patch.start()
        self.addCleanup(settings_patch.stop)
        controller_patch = patch.object(app_routing, "Controller")
        self.controller_class = controller_patch.start()
        self.addCleanup(controller_patch.stop)
        self.controller = self.controller_class.return_value
        self.fake_answers = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("198.18.0.1", 0))]

    def test_literal_ipv4_does_not_query_dns_or_core(self):
        with patch.object(scenes.socket, "getaddrinfo") as resolver:
            self.assertEqual(scenes.resolve_route_host("198.51.100.43"), ["198.51.100.43"])
        resolver.assert_not_called()
        self.controller_class.assert_not_called()

    def test_real_system_dns_does_not_query_core(self):
        answers = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("192.0.2.5", 0))]
        with patch.object(scenes.socket, "getaddrinfo", return_value=answers):
            self.assertEqual(scenes.resolve_route_host("git.example.test"), ["192.0.2.5"])
        self.controller_class.assert_not_called()

    def test_system_dns_failure_keeps_existing_error_without_core_fallback(self):
        with patch.object(scenes.socket, "getaddrinfo", side_effect=socket.gaierror("test failure")):
            with self.assertRaisesRegex(scenes.SceneError, "域名解析失败"):
                scenes.resolve_route_host("git.example.test")
        self.controller_class.assert_not_called()

    def test_fake_ip_queries_core_for_real_a_records(self):
        self.controller.request.return_value = {"Status": 0, "Answer": [
            {"type": 5, "data": "alias.example.test."},
            {"type": 1, "data": "192.0.2.6"}, {"type": 1, "data": "192.0.2.5"},
            {"type": 1, "data": "192.0.2.5"}]}
        with patch.object(scenes.socket, "getaddrinfo", return_value=self.fake_answers):
            self.assertEqual(scenes.resolve_route_host("git.example.test"), ["192.0.2.5", "192.0.2.6"])
        self.controller_class.assert_called_once_with(self.settings)
        self.controller.request.assert_called_once_with("/dns/query?name=git.example.test&type=A")

    def test_fake_ip_core_fallback_preserves_private_a_records(self):
        self.controller.request.return_value = {"Status": 0, "Answer": [{"type": 1, "data": "198.51.100.43"}]}
        with patch.object(scenes.socket, "getaddrinfo", return_value=self.fake_answers):
            self.assertEqual(scenes.resolve_route_host("private.example.test"), ["198.51.100.43"])

    def test_core_fake_ip_answers_remain_rejected(self):
        for addresses in (["198.18.1.2"], ["192.0.2.5", "198.19.1.2"]):
            with self.subTest(addresses=addresses):
                self.controller.request.return_value = {"Status": 0, "Answer": [
                    {"type": 1, "data": address} for address in addresses]}
                with patch.object(scenes.socket, "getaddrinfo", return_value=self.fake_answers):
                    with self.assertRaisesRegex(scenes.SceneError, "需要真实 IPv4"):
                        scenes.resolve_route_host("git.example.test")

    def test_invalid_or_failed_core_dns_answers_are_rejected(self):
        responses = [
            {"Status": 3, "Answer": [{"type": 1, "data": "192.0.2.5"}]},
            {"Status": 0}, {"Status": 0, "Answer": []}, {"Status": 0, "Answer": None},
            {"Status": 0, "Answer": [{"type": 1, "data": "invalid"}]},
            {"Status": 0, "Answer": [{"type": 28, "data": "2001:db8::1"}]}, None]
        for response in responses:
            with self.subTest(response=response):
                self.controller.request.return_value = response
                with patch.object(scenes.socket, "getaddrinfo", return_value=self.fake_answers):
                    with self.assertRaises(scenes.SceneError):
                        scenes.resolve_route_host("git.example.test")

    def test_core_request_failure_reports_the_fake_ip_context(self):
        self.controller.request.side_effect = app_routing.RoutingError("无法连接代理控制接口")
        with patch.object(scenes.socket, "getaddrinfo", return_value=self.fake_answers):
            with self.assertRaisesRegex(scenes.SceneError, "fake-IP.*真实 DNS 查询失败.*git.example.test"):
                scenes.resolve_route_host("git.example.test")


class ConditionalProbeTests(unittest.TestCase):
    def setUp(self):
        self.state = state_fixture()
        self.profile = legacy_profile(self.state)

    def response(self, item):
        return {"name": item[0], "url": item[1], "reachable": True, "status": "passed", "skipped": False}

    def test_legacy_checks_keep_urls_and_gain_default_options(self):
        before = copy.deepcopy(self.profile)
        settings = scenes.check_settings(self.profile)
        self.assertEqual(settings["公司内网"], {"url": "http://203.0.113.51:8080/", "enabled": True, "dependency": "auto"})
        self.assertEqual(self.profile, before)
        scenes.validate_profile(self.profile)

    def test_disabled_targets_do_not_read_network_or_send_requests(self):
        self.profile["checks"] = {"停用": {"url": "https://198.51.100.43/", "enabled": False}}
        with patch.object(scenes, "probe_state") as state, patch.object(scenes, "probe_one") as request, \
                patch.object(scenes.socket, "gethostbyname") as dns:
            result = scenes.probe(self.profile)
        state.assert_not_called()
        request.assert_not_called()
        dns.assert_not_called()
        self.assertEqual(result[0]["status"], "skipped")
        self.assertTrue(result[0]["skipped"])
        self.assertIn("停用", result[0]["reason"])

    def test_vpn_prerequisites_use_current_status_and_host_not_check_name(self):
        self.profile["checks"] = {"任意名称": "http://203.0.113.51:8080/", "另一个端口": "http://203.0.113.51:8080/"}
        self.profile["vpns"][COMPANY] = "on"
        with patch.object(scenes, "probe_one") as request, patch.object(scenes.socket, "gethostbyname") as dns:
            results = scenes.probe(self.profile, self.state)
        request.assert_not_called()
        dns.assert_not_called()
        self.assertTrue(all(result["skipped"] for result in results))
        self.assertTrue(all("主 VPN 当前未连接" in result["reason"] for result in results))

    def test_probe_response_returns_the_same_current_vpn_metadata_used_for_skipping(self):
        self.profile["checks"] = {"公司": "http://203.0.113.51:8080/"}
        with tempfile.TemporaryDirectory() as directory, patch.object(scenes, "probe_state", return_value=self.state) as state, \
                patch.object(scenes, "probe_one") as request, patch.object(scenes, "inspect") as inspect:
            result = scenes.dispatch("probe", {"profile": self.profile}, scenes.Store(directory))
        self.assertTrue(result["probes"][0]["skipped"])
        self.assertEqual(result["observedVPNs"], self.state["vpns"])
        self.assertEqual(result["observedVPNs"][0]["status"], "Disconnected")
        state.assert_called_once_with()
        request.assert_not_called()
        inspect.assert_not_called()
        result["observedVPNs"][0]["status"] = "Changed"
        self.assertEqual(self.state["vpns"][0]["status"], "Disconnected")

    def test_disabled_probe_response_omits_vpn_metadata_without_reading_network_state(self):
        self.profile["checks"] = {"公司": {"url": "http://203.0.113.51:8080/", "enabled": False}}
        with tempfile.TemporaryDirectory() as directory, patch.object(scenes, "probe_state") as state:
            result = scenes.dispatch("probe", {"profile": self.profile}, scenes.Store(directory))
        self.assertNotIn("observedVPNs", result)
        state.assert_not_called()

    def test_probe_metadata_read_failure_does_not_publish_an_unobserved_vpn_list(self):
        self.profile["checks"] = {"公司": "http://203.0.113.51:8080/"}
        observed = {}
        with patch.object(scenes, "probe_state", side_effect=scenes.SceneError("读取失败")):
            result = scenes.probe(self.profile, observed=observed)
        self.assertEqual(observed, {})
        self.assertTrue(result[0]["skipped"])
        self.assertIn("读取失败", result[0]["reason"])

    def test_connected_vpn_runs_even_when_profile_would_disconnect_it(self):
        self.profile["checks"] = {"安恒": "https://198.51.100.44/"}
        self.profile["vpns"][ANHENG] = "off"
        with patch.object(scenes, "probe_one", side_effect=self.response) as request:
            results = scenes.probe(self.profile, self.state)
        request.assert_called_once_with(("安恒", "https://198.51.100.44/"))
        self.assertFalse(results[0]["skipped"])

    def test_vpn_rename_keeps_saved_uuid_binding(self):
        self.profile["checks"] = {"企业服务": "http://203.0.113.51:8080/"}
        self.state["vpns"][0].update({"name": "已重命名的公司连接", "status": "Connected"})
        with patch.object(scenes, "probe_one", side_effect=self.response):
            result = scenes.probe(self.profile, self.state)
        self.assertFalse(result[0]["skipped"])

    def test_legacy_saved_vpn_names_bind_uuid_after_service_rename(self):
        self.profile.pop("vpnBindings")
        self.profile["checks"] = {"安恒服务": "https://198.51.100.43/"}
        self.state["vpns"][1]["name"] = "重命名的安恒连接"
        with patch.object(scenes, "probe_one", side_effect=self.response):
            result = scenes.probe(self.profile, self.state)
        self.assertFalse(result[0]["skipped"])

    def test_missing_bound_vpn_does_not_match_an_unrelated_same_name(self):
        self.profile["checks"] = {"公司服务": "http://203.0.113.51:8080/"}
        self.state["vpns"][0] = {"id": "another-service", "name": "VPN", "status": "Connected"}
        with patch.object(scenes, "probe_one") as request:
            result = scenes.probe(self.profile, self.state)
        request.assert_not_called()
        self.assertIn("未找到主 VPN", result[0]["reason"])

    def test_custom_dependency_can_override_known_host(self):
        self.profile["checks"] = {"自定义出口": {"url": "http://203.0.113.51:8080/", "dependency": "anheng_vpn"}}
        with patch.object(scenes, "probe_one", side_effect=self.response):
            result = scenes.probe(self.profile, self.state)
        self.assertFalse(result[0]["skipped"])

    def test_always_runs_without_network_prerequisite_read(self):
        self.profile["checks"] = {"人工确认目标": {"url": "https://198.51.100.43/", "dependency": "always"}}
        with patch.object(scenes, "probe_state") as state, patch.object(scenes, "probe_one", side_effect=self.response):
            result = scenes.probe(self.profile)
        state.assert_not_called()
        self.assertFalse(result[0]["skipped"])

    def test_auto_recognizes_business_host_lists_and_ssh_without_dns(self):
        self.profile["companyExtraHosts"].append("company.example.test")
        self.profile["dedicatedExtraHosts"] = ["wired.example.test"]
        for url, expected in [("ssh://git@CODE.EXAMPLE.TEST:2222/demo", "company_vpn"),
                              ("https://company.example.test:8080/", "company_vpn"),
                              ("http://wired.example.test/", "wired"),
                              ("https://198.51.100.44/", "internet")]:
            with self.subTest(url=url), patch.object(scenes.socket, "gethostbyname") as dns:
                self.assertEqual(scenes.probe_dependency({"url": url, "dependency": "auto"}, self.profile), expected)
            dns.assert_not_called()

    def test_wired_probe_skips_when_adapter_is_unplugged(self):
        self.profile["checks"] = {"专网": "http://198.51.100.41/"}
        self.state["services"][1]["active"] = False
        with patch.object(scenes, "probe_one") as request, patch.object(scenes, "effective_route") as route:
            result = scenes.probe(self.profile, self.state)
        request.assert_not_called()
        route.assert_not_called()
        self.assertIn("有线专网当前未连接", result[0]["reason"])

    def test_wired_probe_requires_gateway_route_on_connected_wired_device(self):
        self.profile["checks"] = {"专网": "http://198.51.100.41/"}
        for interface, skipped in [("en0", True), ("utun4", True), ("en14", False)]:
            with self.subTest(interface=interface), \
                    patch.object(scenes, "effective_route", return_value={"interface": interface}), \
                    patch.object(scenes, "probe_one", side_effect=self.response):
                result = scenes.probe(self.profile, self.state)
            self.assertEqual(result[0]["skipped"], skipped)

    def test_internet_uses_wifi_with_enterprise_vpns_disconnected(self):
        self.profile["checks"] = {"互联网": {"url": "https://example.com/", "dependency": "internet"}}
        for vpn in self.state["vpns"]:
            vpn["status"] = "Disconnected"
        self.state["routes"] = "default 198.51.100.109 UGScg en0\n"
        with patch.object(scenes, "probe_one", side_effect=self.response):
            result = scenes.probe(self.profile, self.state)
        self.assertFalse(result[0]["skipped"])

    def test_offline_internet_probe_is_skipped(self):
        self.profile["checks"] = {"互联网": "https://example.com/"}
        self.state["routes"] = "default 198.51.100.109 UGScg en0\n"
        for service in self.state["services"]:
            service["active"] = False
        for vpn in self.state["vpns"]:
            vpn["status"] = "Disconnected"
        with patch.object(scenes, "probe_one") as request:
            result = scenes.probe(self.profile, self.state)
        request.assert_not_called()
        self.assertIn("互联网出口", result[0]["reason"])

    def test_conditional_state_read_failure_does_not_block_always_target(self):
        self.profile["checks"] = {"公司": "http://203.0.113.51:8080/",
                                  "手动": {"url": "http://198.51.100.43/", "dependency": "always"}}
        with patch.object(scenes, "probe_state", side_effect=scenes.SceneError("读取失败")), \
                patch.object(scenes, "probe_one", side_effect=self.response) as request:
            result = scenes.probe(self.profile)
        request.assert_called_once_with(("手动", "http://198.51.100.43/"))
        self.assertIn("读取失败", result[0]["reason"])
        self.assertFalse(result[1]["skipped"])

    def test_probe_summary_excludes_skipped_from_failure_denominator(self):
        results = [{"reachable": True}, {"reachable": False}, {"reachable": False, "skipped": True}]
        self.assertEqual(scenes.probe_summary(results), "业务服务有响应 1/2。已跳过 1 项。")
        self.assertNotIn("0/", scenes.probe_summary([results[2]]))

    def test_invalid_conditional_settings_are_rejected(self):
        for value in (None, {"url": "http://example.com/", "enabled": "false"},
                      {"url": "http://example.com/", "dependency": "unrecognized"}, {"enabled": False}):
            with self.subTest(value=value):
                self.profile["checks"] = {"地址": value}
                with self.assertRaises(scenes.SceneError):
                    scenes.validate_profile(self.profile)

    def test_structured_checks_preserve_proxy_bypass_host_behavior(self):
        self.profile["proxy"] = "flclash"
        self.profile["checks"] = {"公司": {"url": "http://203.0.113.51:8080/", "enabled": False}}
        target = scenes.target_proxies(self.profile, self.state)
        self.assertIn("203.0.113.51", target["Wi-Fi"]["bypass"])

    def test_local_profiles_can_load_when_client_config_is_corrupt(self):
        for content in ('{"provider":"unknown"}', '{broken'):
            with self.subTest(content=content), tempfile.TemporaryDirectory() as directory, \
                    patch.object(scenes, "inspect") as inspect, patch.object(scenes, "run") as command:
                store = scenes.Store(directory)
                store.write("profiles.json", [self.profile])
                path = Path(directory) / "proxy-client.json"
                path.write_text(content)
                result = scenes.dispatch("profiles", {}, store)
                self.assertEqual(result["profiles"], [self.profile])
                self.assertEqual(path.read_text(), content)
            inspect.assert_not_called()
            command.assert_not_called()
            self.assertFalse(result["profilesMissing"])
            self.assertTrue(result["notice"])
            self.assertEqual(result["clientSettings"], scenes.DEFAULT_CLIENT_SETTINGS)

    def test_missing_profiles_return_unsaved_local_defaults_and_preserve_empty_list(self):
        with tempfile.TemporaryDirectory() as directory, patch.object(scenes, "inspect") as inspect:
            store = scenes.Store(directory)
            result = scenes.dispatch("profiles", {}, store)
            self.assertTrue(result["profilesMissing"])
            self.assertEqual(len(result["profiles"]), 3)
            self.assertFalse((Path(directory) / "profiles.json").exists())
            store.write("profiles.json", [])
            empty = scenes.dispatch("profiles", {}, store)
        inspect.assert_not_called()
        self.assertFalse(empty["profilesMissing"])
        self.assertEqual(empty["profiles"], [])

    def test_local_profiles_keep_editable_settings_when_recovery_record_is_invalid(self):
        settings = {**scenes.DEFAULT_CLIENT_SETTINGS, "httpPort": 8123}
        contents = ['{broken', 'null', '[]', '{}', '{"status":"applied"}', '{"scene":"测试"}',
                    '{"status":1,"scene":"测试"}', '{"status":"applied","scene":null}']
        for content in contents:
            with self.subTest(content=content), tempfile.TemporaryDirectory() as directory, \
                    patch.object(scenes, "inspect") as inspect, patch.object(scenes, "run") as command:
                store = scenes.Store(directory)
                store.write("profiles.json", [self.profile])
                store.write("proxy-client.json", settings)
                path = Path(directory) / "transaction.json"
                path.write_text(content)
                result = scenes.dispatch("profiles", {}, store)
                self.assertEqual(result["profiles"], [self.profile])
                self.assertEqual(result["clientSettings"], settings)
                self.assertEqual(result["clientSettingsError"], "")
                self.assertIsNone(result["recovery"])
                self.assertIn("恢复记录", result["notice"])
                self.assertEqual(path.read_text(), content)
            inspect.assert_not_called()
            command.assert_not_called()

    def test_local_profiles_return_valid_recovery_records_unchanged_and_combine_notices(self):
        with tempfile.TemporaryDirectory() as directory:
            store = scenes.Store(directory)
            store.write("profiles.json", [self.profile])
            record = {"status": "failed", "scene": "原场景", "before": {"preserved": True}}
            store.write("transaction.json", record)
            result = scenes.dispatch("profiles", {}, store)
            self.assertEqual(result["recovery"], {"status": "failed", "scene": "原场景"})
            self.assertEqual(store.read("transaction.json"), record)
            self.assertEqual(result["notice"], "")
            store.write("transaction.json", {"status": "failed"})
            (Path(directory) / "proxy-client.json").write_text("broken")
            result = scenes.dispatch("profiles", {}, store)
            self.assertIn("代理客户端", result["notice"])
            self.assertIn("恢复记录", result["notice"])
            self.assertIn("代理客户端", result["clientSettingsError"])
            self.assertNotIn("恢复记录", result["clientSettingsError"])

    def test_local_default_vpn_actions_resolve_after_discovery_without_mutating_profile(self):
        for company, anheng in [("on", "on"), ("keep", "keep"), ("on", "off"), ("off", "on")]:
            profile = scenes.profile_template("旧预设", {"vpns": []})
            profile["vpnActionsByName"] = {"VPN": company, "SecGateAccess": anheng}
            with self.subTest(profile=profile["name"]):
                resolved = scenes.resolve_preset_vpns(profile, self.state)
                self.assertEqual(resolved["vpns"], {COMPANY: company, ANHENG: anheng})
                self.assertEqual(profile["vpns"], {})

    def test_explicit_saved_vpn_action_overrides_default_intent(self):
        profile = scenes.initial_profiles(self.state)[0]
        profile["vpnActionsByName"] = {"VPN": "on"}
        profile["vpns"][COMPANY] = "off"
        resolved = scenes.resolve_preset_vpns(profile, self.state)
        self.assertEqual(resolved["vpns"][COMPANY], "off")

    def test_unconfigured_default_vpn_on_requires_a_unique_service(self):
        profile = scenes.profile_template("旧预设", {"vpns": []})
        profile["vpnActionsByName"] = {"VPN": "on"}
        with self.assertRaisesRegex(scenes.SceneError, "尚未唯一配置"):
            scenes.resolve_preset_vpns(profile, {"vpns": []})
        off_profile = scenes.initial_profiles({"vpns": []})[1]
        self.assertEqual(scenes.resolve_preset_vpns(off_profile, {"vpns": []})["vpns"], {})

    def test_new_presets_never_assume_a_network_or_business_targets(self):
        profiles = scenes.initial_profiles(self.state)
        self.assertEqual([(p["proxy"], p["tun"]) for p in profiles],
                         [("keep", "keep"), ("off", "off"), ("flclash", "keep")])
        with patch.object(scenes, "probe_state") as observe, patch.object(scenes, "probe_one") as request:
            for profile in profiles + [scenes.capture_profile("录制", self.state)]:
                for key in ("dedicated", "companyRoute", "wifiFirst", "protectDNS", "checks", "host",
                            "gateway", "companyHost", "companyExtraHosts", "dedicatedExtraHosts", "vpnBindings"):
                    self.assertFalse(profile[key])
                self.assertEqual(scenes.probe(profile), [])
            observe.assert_not_called()
            request.assert_not_called()

    def test_https_connects_to_resolved_ip_and_preserves_host_sni_path_and_verification(self):
        context = ssl.create_default_context()
        raw_socket = MagicMock()
        tls_socket = MagicMock()
        tls_socket.makefile.return_value = io.BytesIO(b"HTTP/1.1 204 No Content\r\nConnection: close\r\n\r\n")
        with patch.object(scenes.socket, "gethostbyname", return_value="192.0.2.10") as dns, \
                patch.object(scenes, "effective_route", return_value={"interface": "en0"}), \
                patch.object(scenes.socket, "create_connection", return_value=raw_socket) as connect, \
                patch.object(scenes.ssl, "_create_default_https_context", return_value=context), \
                patch.object(context, "wrap_socket", return_value=tls_socket) as wrap:
            result = scenes.probe_one_direct(("HTTPS", "https://service.example.test:8443/path?q=1"))
        self.assertTrue(result["reachable"])
        dns.assert_called_once_with("service.example.test")
        connect.assert_called_once_with(("192.0.2.10", 8443), timeout=4, source_address=None)
        wrap.assert_called_once_with(raw_socket, server_hostname="service.example.test")
        sent = b"".join(call.args[0] for call in tls_socket.sendall.call_args_list)
        self.assertIn(b"HEAD /path?q=1 HTTP/1.1\r\n", sent)
        self.assertIn(b"Host: service.example.test:8443\r\n", sent)
        self.assertTrue(context.check_hostname)
        self.assertEqual(context.verify_mode, ssl.CERT_REQUIRED)

    def test_ssh_banner_reads_share_one_deadline(self):
        with patch.object(scenes.socket, "gethostbyname", return_value="192.0.2.10"), \
                patch.object(scenes, "effective_route", return_value={"interface": "en0"}), \
                patch.object(scenes.socket, "create_connection") as connect, \
                patch.object(scenes.time, "monotonic", side_effect=[0, 1, 5]):
            connection = connect.return_value.__enter__.return_value
            connection.recv.return_value = b"n"
            result = scenes.probe_one_direct(("SSH", "ssh://git@service.example.test:2222/"))
        connection.recv.assert_called_once_with(1)
        self.assertFalse(result["reachable"])
        self.assertIn("整体检测时限", result["detail"])

    def test_worker_timeout_kills_and_reaps_its_process_group(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "sleeping-worker.py"
            path.write_text("import time\ntime.sleep(10)\n")
            start = time.monotonic()
            with patch.object(scenes, "__file__", str(path)), patch.object(scenes, "PROBE_TIMEOUT", 0.15), \
                    patch.object(scenes.os, "killpg", wraps=scenes.os.killpg) as kill:
                result = scenes.probe_one(("超时测试", "http://example.test/"))
            elapsed = time.monotonic() - start
        kill.assert_called_once()
        self.assertLess(elapsed, 3)
        self.assertFalse(result["reachable"])
        self.assertIn("检测超时", result["detail"])

    def test_read_only_probe_and_worker_ignore_corrupt_proxy_configuration(self):
        with tempfile.TemporaryDirectory() as directory, patch.object(scenes, "probe_one_direct", side_effect=self.response):
            store = scenes.Store(directory)
            path = Path(directory) / "proxy-client.json"
            path.write_text("corrupt")
            result = scenes.dispatch("probe-worker", {"name": "目标", "url": "http://example.test/"}, store)
            self.assertTrue(result["probe"]["reachable"])
            with patch.object(scenes, "probe", return_value=[]):
                scenes.dispatch("probe", {"profile": self.profile}, store)
            self.assertEqual(path.read_text(), "corrupt")
            self.assertEqual([file.name for file in Path(directory).iterdir()], ["proxy-client.json"])


class RecoveryOperationTests(unittest.TestCase):
    def test_lock_records_identity_and_removes_only_its_own_metadata(self):
        with tempfile.TemporaryDirectory() as directory, \
                patch.object(scenes, "operation_process_identity", return_value={"start": "test-start", "command": "test-command"}):
            store = scenes.Store(directory)
            with store.locked("apply", {"managerPID": 1234}):
                operation = store.read("operation.json")
                self.assertEqual(operation["pid"], os.getpid())
                self.assertEqual(operation["start"], "test-start")
                self.assertEqual(operation["operation"], "apply")
                self.assertEqual(operation["managerPID"], 1234)
                self.assertTrue(operation["token"])
            self.assertIsNone(store.read("operation.json"))

    def test_lock_busy_preserves_original_metadata_and_transaction(self):
        with tempfile.TemporaryDirectory() as directory:
            store = scenes.Store(directory)
            store.write("transaction.json", {"status": "pending", "before": {"test": True}})
            with store.locked("apply"):
                operation = store.read("operation.json")
                with self.assertRaisesRegex(scenes.SceneError, "另一项网络切换"):
                    with store.locked("default"):
                        self.fail("second lock must not be acquired")
                self.assertEqual(store.read("operation.json"), operation)
            self.assertEqual(store.read("transaction.json")["status"], "pending")

    def test_pending_authorization_metadata_survives_and_blocks_replacement(self):
        with tempfile.TemporaryDirectory() as directory:
            store = scenes.Store(directory)
            with store.locked("apply"):
                scenes.mark_operation(systemWritePending=True)
                operation = store.read("operation.json")
            self.assertEqual(store.read("operation.json"), operation)
            with self.assertRaisesRegex(scenes.SceneError, "管理员授权"):
                with store.locked("recovery-restore"):
                    self.fail("pending authorization must not be overwritten")
            self.assertEqual(store.read("operation.json"), operation)

    def test_admin_timeout_retains_pending_authorization_and_normal_return_clears_it(self):
        with tempfile.TemporaryDirectory() as directory:
            store = scenes.Store(directory)
            with store.locked("apply"), patch.object(scenes.subprocess, "run", return_value=MagicMock(returncode=0)):
                scenes.admin([["/usr/sbin/networksetup", "-example"]])
                self.assertFalse(store.read("operation.json")["systemWritePending"])
            self.assertIsNone(store.read("operation.json"))
            with store.locked("apply"), patch.object(scenes.subprocess, "run", side_effect=subprocess.TimeoutExpired("osascript", 180)):
                with self.assertRaises(subprocess.TimeoutExpired):
                    scenes.admin([["/usr/sbin/networksetup", "-example"]])
            self.assertTrue(store.read("operation.json")["systemWritePending"])

    def test_recovery_pause_blocks_network_mutations_and_keeps_local_profiles_readable(self):
        state = state_fixture()
        profile = scenes.profile_template("本地", state)
        with tempfile.TemporaryDirectory() as directory, patch.object(scenes, "inspect") as inspect:
            store = scenes.Store(directory)
            store.write("recovery-request.json", {"id": "request", "status": "complete"})
            for command in ("apply", "default", "session-register", "session-restore", "client-save", "dns-reconcile", "routing-save"):
                with self.subTest(command=command), self.assertRaisesRegex(scenes.SceneError, "独立恢复已暂停"):
                    scenes.dispatch(command, {}, store)
            scenes.dispatch("save", {"profiles": [profile]}, store)
            self.assertEqual(scenes.dispatch("profiles", {}, store)["profiles"], [profile])
        inspect.assert_not_called()

    def test_every_existing_recovery_marker_blocks_writes_and_keeps_local_work_available(self):
        profile = scenes.profile_template("离线编辑", state_fixture())
        profile["checks"] = {"停用目标": {"url": "http://203.0.113.51:8080/", "enabled": False}}
        contents = ["", "{}", "[]", "null", '{"status":"unknown"}', '{"id":"request","status":"future"}', "{broken"]
        for content in contents:
            with self.subTest(content=content), tempfile.TemporaryDirectory() as directory, \
                    patch.object(scenes, "inspect") as inspect, patch.object(scenes, "probe_state") as state:
                store = scenes.Store(directory)
                marker = Path(directory) / "recovery-request.json"
                marker.write_text(content)
                for command in ("apply", "session-register"):
                    with self.assertRaisesRegex(scenes.SceneError, "独立恢复已暂停.*核验"):
                        scenes.dispatch(command, {}, store)
                with self.assertRaisesRegex(scenes.SceneError, "独立恢复已暂停"):
                    with store.locked("apply"):
                        self.fail("existing recovery marker must block the locked write entry")
                scenes.dispatch("save", {"profiles": [profile]}, store)
                self.assertEqual(scenes.dispatch("profiles", {}, store)["profiles"], [profile])
                self.assertTrue(scenes.dispatch("probe", {"profile": profile}, store)["probes"][0]["skipped"])
                self.assertEqual(marker.read_text(), content)
                marker.unlink()
                scenes.require_mutation_allowed(store)
            inspect.assert_not_called()
            state.assert_not_called()

    def test_busy_legacy_operation_never_signals_an_unknown_process(self):
        with tempfile.TemporaryDirectory() as directory, patch.object(scenes.os, "killpg") as kill:
            result = scenes.stop_active_operation(scenes.Store(directory))
        kill.assert_not_called()
        self.assertTrue(result["pending"])
        self.assertIn("无法核实", result["message"])

    def test_emergency_stop_rejects_pid_reuse_or_unrelated_python(self):
        with tempfile.TemporaryDirectory() as directory, patch.object(scenes.os, "killpg") as kill:
            store = scenes.Store(directory)
            base = {"pid": 4567, "start": "original", "token": "operation", "enginePath": scenes.__file__,
                    "entryPath": scenes.__file__, "dataDirectory": directory, "isolatedGroup": True, "processGroup": 4567,
                    "operation": "apply", "processCommand": "python some-other-script.py"}
            for identity in ({"start": "reused", "command": base["processCommand"]},
                             {"start": "original", "command": base["processCommand"]}):
                store.write("operation.json", base)
                with patch.object(scenes, "operation_process_identity", return_value=identity):
                    result = scenes.stop_active_operation(store)
                self.assertTrue(result["pending"])
        kill.assert_not_called()

    def test_pending_authorization_is_never_force_signalled(self):
        with tempfile.TemporaryDirectory() as directory, patch.object(scenes.os, "killpg") as kill:
            store = scenes.Store(directory)
            store.write("operation.json", {"token": "pending", "systemWritePending": True})
            result = scenes.stop_active_operation(store)
        kill.assert_not_called()
        self.assertTrue(result["needsAuthorizationConfirmation"])
        self.assertEqual(result["pendingOperationToken"], "pending")

    def test_acknowledgement_requires_confirmation_matching_token_and_dead_original_writer(self):
        with tempfile.TemporaryDirectory() as directory:
            store = scenes.Store(directory)
            operation = {"pid": 4567, "start": "original", "token": "pending", "systemWritePending": True}
            store.write("operation.json", operation)
            self.assertFalse(scenes.acknowledge_system_write(store, "pending")["acknowledged"])
            self.assertFalse(scenes.acknowledge_system_write(store, "stale", True)["acknowledged"])
            with patch.object(scenes, "operation_process_identity", return_value={"start": "original", "command": "writer"}):
                self.assertFalse(scenes.acknowledge_system_write(store, "pending", True)["acknowledged"])
            self.assertEqual(store.read("operation.json"), operation)
            with patch.object(scenes, "operation_process_identity", return_value={}), \
                    patch.object(scenes.os, "kill", side_effect=PermissionError):
                self.assertFalse(scenes.acknowledge_system_write(store, "pending", True)["acknowledged"])
            with patch.object(scenes, "operation_process_identity", return_value={}), \
                    patch.object(scenes.os, "kill", side_effect=ProcessLookupError):
                result = scenes.acknowledge_system_write(store, "pending", True)
            self.assertTrue(result["acknowledged"])
            self.assertFalse(store.read("operation.json")["systemWritePending"])

    def test_temporary_recovery_writer_can_be_stopped_and_lock_reacquired_without_changing_transaction(self):
        engine_directory = str(Path(scenes.__file__).resolve().parent)
        with tempfile.TemporaryDirectory(prefix="luoshu-operation-") as directory:
            store = scenes.Store(Path(directory) / "data")
            store.write("transaction.json", {"status": "pending", "before": {"preserved": True}})
            script = Path(directory) / "network_scenes.py"
            script.write_text("import sys,time\nfrom pathlib import Path\nsys.path.insert(0," + repr(engine_directory) + ")\n"
                              "import network_scenes as engine\nengine.__file__=__file__\n"
                              "engine.operation_process_identity=lambda pid: {'start':'temporary-test','command':sys.executable+' '+' '.join(sys.argv)}\n"
                              "store=engine.Store(sys.argv[sys.argv.index('--data-dir')+1])\n"
                              "with store.locked('recovery-restore'):\n (store.directory/'ready').write_text('ready')\n time.sleep(20)\n")
            process = subprocess.Popen([sys.executable, str(script), "recovery-restore", "--data-dir", str(store.directory)], start_new_session=True)
            reaper = threading.Thread(target=process.wait, daemon=True)
            reaper.start()
            try:
                deadline = time.monotonic() + 3
                while not (store.directory / "ready").exists() and time.monotonic() < deadline:
                    time.sleep(0.02)
                self.assertTrue((store.directory / "ready").exists())
                operation = store.read("operation.json")
                identity = {"start": operation["start"], "command": operation["processCommand"]}
                with patch.object(scenes, "__file__", str(script)), \
                        patch.object(scenes, "operation_process_identity", side_effect=lambda pid: identity if process.poll() is None else {}):
                    result = scenes.stop_active_operation(store)
                self.assertTrue(result["stopped"], result)
                with store.locked("recovery-restore"):
                    self.assertEqual(store.read("transaction.json"), {"status": "pending", "before": {"preserved": True}})
            finally:
                if process.poll() is None:
                    os.killpg(process.pid, scenes.signal.SIGKILL)
                reaper.join(timeout=3)

    def test_only_explicit_write_commands_are_eligible_for_verified_force_stop(self):
        entry = str(Path(scenes.__file__).resolve())
        with tempfile.TemporaryDirectory() as directory:
            store = scenes.Store(directory)
            for command in ("apply", "recovery-restore", "recovery-uninstall-prepare", "recovery-resume", "recovery-acknowledge",
                            "recovery-status", "probe", "unknown"):
                with self.subTest(command=command):
                    process_command = sys.executable + " " + entry + " " + command + " --data-dir " + directory
                    identity = {"start": "original", "command": process_command}
                    store.write("operation.json", {"pid": 4567, "start": "original", "token": "pending", "enginePath": entry,
                                                  "entryPath": entry, "entryArgument": entry, "dataDirectory": str(Path(directory).resolve()),
                                                  "isolatedGroup": True, "processGroup": 4567,
                                                  "operation": command, "processCommand": process_command})
                    with patch.object(scenes, "operation_process_identity", return_value=identity), \
                            patch.object(scenes.os, "getpgid", return_value=4567), patch.object(scenes.os, "killpg") as kill, \
                            patch.object(scenes, "operation_writer_gone", return_value=True), \
                            patch.object(scenes, "operation_group_gone", return_value=True):
                        result = scenes.stop_active_operation(store)
                    if command in ("recovery-status", "probe", "unknown"):
                        kill.assert_not_called()
                        self.assertTrue(result["pending"])
                    else:
                        kill.assert_called_once_with(4567, scenes.signal.SIGTERM)
                        self.assertTrue(result["stopped"])

    def test_process_identity_parses_full_macos_start_and_command_without_changing_paths(self):
        command = "/usr/bin/python3 /Applications/络枢.app/Contents/Resources/network_scenes.py apply --data-dir /tmp/data path"
        response = MagicMock(returncode=0, stdout="Tue Nov 17 20:15:00 2026 " + command)
        with patch.object(scenes.subprocess, "run", return_value=response):
            identity = scenes.operation_process_identity(1234)
        self.assertEqual(identity, {"start": "Tue Nov 17 20:15:00 2026", "command": command})


if __name__ == "__main__":
    unittest.main()
