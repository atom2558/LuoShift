"""End-to-end dispatch tests with an isolated store and no system or network writes."""
from contextlib import ExitStack
import copy
import json
from pathlib import Path
import socket
import tempfile
import unittest
from unittest.mock import patch

import app_routing
import network_scenes as engine
from test_network_scenes import COMPANY, ANHENG, state_fixture


class SceneWorkflowTests(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.store = engine.Store(stack.enter_context(tempfile.TemporaryDirectory()))
        self.state = state_fixture()
        self.profile = engine.profile_template("办公场景", self.state)
        stack.enter_context(patch.object(engine, "CLIENT_SETTINGS", copy.deepcopy(engine.DEFAULT_CLIENT_SETTINGS)))
        stack.enter_context(patch.object(engine, "inspect", return_value=self.state))
        self.begin = stack.enter_context(patch.object(engine, "begin_session"))
        self.apply = stack.enter_context(patch.object(engine, "apply_target", return_value=self.state))
        self.sync = stack.enter_context(patch.object(engine.network_dns, "sync"))
        self.routing = stack.enter_context(patch.object(engine, "app_routing_call"))
        stack.enter_context(patch.object(engine, "operation_process_identity", return_value={}))
        stack.enter_context(patch.object(engine, "run", side_effect=AssertionError("unexpected system command")))
        stack.enter_context(patch.object(engine, "admin", side_effect=AssertionError("unexpected system write")))
        stack.enter_context(patch.object(engine.socket, "create_connection", side_effect=AssertionError("unexpected connection")))

    def preview(self):
        return engine.dispatch("plan", {"profile": self.profile}, self.store)

    def apply_preview(self, preview):
        return engine.dispatch("apply", {"profile": self.profile, "planToken": preview["planToken"]}, self.store)

    def test_profiles_protect_concurrent_edits_and_keep_one_private_backup(self):
        revision = engine.dispatch("profiles", {}, self.store)["profilesRevision"]
        payload = {"profiles": [self.profile], "profilesRevision": revision}
        version = engine.dispatch("save", payload, self.store)["profilesRevision"]
        payload["profiles"] = []
        with self.assertRaisesRegex(engine.SceneError, "另一个窗口"):
            engine.dispatch("save", payload, self.store)
        self.assertEqual(self.store.read("profiles.json"), [self.profile])
        self.assertIsNone(self.store.read("profiles.previous.json"))
        payload["profilesRevision"] = version
        engine.dispatch("save", payload, self.store)
        self.assertEqual(self.store.read("profiles.previous.json"), [self.profile])
        self.assertEqual((self.store.directory / "profiles.previous.json").stat().st_mode & 0o777, 0o600)
        self.assertEqual(self.store.read("profiles.json"), [])

    def test_invalid_scene_list_is_not_replaced_with_templates(self):
        for value in (None, [self.profile, self.profile], [{"id": 17}], "invalid"):
            self.store.write("profiles.json", value)
            with self.assertRaises(engine.SceneError):
                engine.dispatch("profiles", {}, self.store)
            self.assertEqual(self.store.read("profiles.json"), value)

    def test_noop_preserves_previous_undo_and_does_not_install_guard(self):
        previous = {"status": "applied", "scene": "之前的场景", "before": {"host": ""}}
        self.store.write("transaction.json", previous)
        preview = self.preview()
        self.assertEqual(preview["changes"], [])
        self.assertFalse(preview["needsAdmin"])
        self.assertEqual(len(preview["planToken"]), 64)
        result = self.apply_preview(preview)
        self.assertFalse(result["changed"])
        self.assertEqual(self.store.read("transaction.json"), previous)
        self.apply.assert_not_called()
        self.sync.assert_not_called()
        self.begin.assert_not_called()

    def test_changed_plan_stops_before_modifying_session_dns_or_network(self):
        self.profile["vpns"][COMPANY] = "on"
        preview = self.preview()
        self.assertIn("连接 VPN", preview["changes"])
        self.state["vpns"][0]["status"] = "Connected"
        with self.assertRaisesRegex(engine.SceneError, "重新查看切换计划"):
            self.apply_preview(preview)
        self.assertIsNone(self.store.read("transaction.json"))
        self.begin.assert_not_called()
        self.sync.assert_not_called()
        self.apply.assert_not_called()

    def test_switch_rechecks_client_after_acquiring_the_writer_lock(self):
        preview = self.preview()
        original_lock = self.store.locked

        def lock_after_client_save(*args):
            self.store.write("proxy-client.json", {"provider": "manual"})
            return original_lock(*args)

        with patch.object(self.store, "locked", side_effect=lock_after_client_save):
            with self.assertRaisesRegex(engine.SceneError, "重新查看切换计划"):
                self.apply_preview(preview)
        self.begin.assert_not_called()
        self.apply.assert_not_called()

    def test_changed_proxy_snapshot_invalidates_an_identical_human_summary(self):
        self.profile["proxy"] = "off"
        endpoint = self.state["proxies"]["Wi-Fi"]["http"]
        endpoint.update({"enabled": True, "server": "127.0.0.1", "port": 8120})
        preview = self.preview()
        endpoint["port"] = 8123
        self.assertEqual(self.preview()["changes"], preview["changes"])
        with self.assertRaisesRegex(engine.SceneError, "重新查看切换计划"):
            self.apply_preview(preview)
        self.apply.assert_not_called()

    def test_plan_is_stable_across_unrelated_route_and_vpn_order_changes(self):
        self.profile["vpns"] = {COMPANY: "on", ANHENG: "off"}
        self.profile["checks"] = {
            "DNS": {"url": "https://example.test/", "enabled": False},
            "另一个": {"url": "https://example.test:443/", "enabled": False}}
        preview = self.preview()
        self.profile["checks"] = dict(reversed(list(self.profile["checks"].items())))
        self.state["vpns"].reverse()
        self.state["routes"] = "default 192.0.2.1 UGScg en0"
        result = self.apply_preview(preview)
        self.assertTrue(result["changed"])
        self.assertEqual(self.store.read("transaction.json")["status"], "applied")
        self.apply.assert_called_once()

    def test_changed_session_dns_is_included_in_preview_and_token(self):
        self.store.write(engine.network_dns.JOURNAL, {"leases": [{}], "endpoint": {"host": "127.0.0.1", "port": 9853}})
        preview = self.preview()
        self.assertIn("撤销", preview["changes"][0])
        self.store.write(engine.network_dns.JOURNAL, {"leases": []})
        with self.assertRaisesRegex(engine.SceneError, "重新查看切换计划"):
            self.apply_preview(preview)
        self.sync.assert_not_called()

    def test_manual_tun_note_does_not_create_a_fake_change(self):
        self.store.write("proxy-client.json", {"provider": "manual"})
        self.profile["tun"] = "off"
        preview = self.preview()
        self.assertEqual(preview["changes"], [])
        self.assertIn("TUN", preview["notice"])
        self.assertFalse(self.apply_preview(preview)["changed"])

    def test_system_proxy_discovery_changes_and_route_suspension_are_visible(self):
        self.store.write("app-routing.json", {"enabled": True, "suspended": False})
        self.state["proxies"]["Wi-Fi"]["discovery"] = True
        self.profile.update({"proxy": "off", "tun": "off"})
        preview = self.preview()
        self.assertTrue(preview["needsAdmin"])
        self.assertIn("暂停应用分流", str(preview["changes"]))
        self.assertIn("关闭自动发现", str(preview["changes"]))
        self.apply_preview(preview)
        self.routing.assert_called_once_with("routing-suspend", {}, self.store)

    def test_commit_failure_restores_network_and_registry(self):
        self.profile["vpns"][COMPANY] = "on"
        original_write = self.store.write

        def write(name, value):
            if name == "transaction.json" and value["status"] == "applied":
                raise OSError("磁盘空间不足")
            original_write(name, value)

        with patch.object(self.store, "write", side_effect=write):
            with self.assertRaisesRegex(engine.SceneError, "已恢复切换前设置"):
                self.apply_preview(self.preview())
        self.assertEqual(self.apply.call_count, 2)
        self.assertEqual(self.store.read("transaction.json")["status"], "rolledBack")
        self.assertEqual(self.store.read("managed-routes.json"), {})

    def test_probe_issue_after_commit_does_not_claim_network_failure(self):
        self.profile["vpns"][COMPANY] = "on"
        with patch.object(engine, "probe", side_effect=OSError("资源不足")):
            result = self.apply_preview(self.preview())
        self.assertTrue(result["changed"])
        self.assertIn("连通性检测未完成", result["message"])
        self.assertEqual(self.store.read("transaction.json")["status"], "applied")
        self.apply.assert_called_once()

    def test_current_corrupt_client_does_not_prevent_saving_or_undo(self):
        self.profile["vpns"][COMPANY] = "on"
        self.apply_preview(self.preview())
        client = self.store.directory / "proxy-client.json"
        client.write_text("{invalid")
        engine.dispatch("save", {"profiles": [self.profile]}, self.store)
        self.assertEqual(client.read_text(), "{invalid")
        engine.dispatch("restore", {}, self.store)
        self.assertEqual(self.store.read("proxy-client.json"), engine.DEFAULT_CLIENT_SETTINGS)
        self.assertEqual(self.store.read("transaction.json")["status"], "restored")

    def test_undo_reinstates_previously_suspended_rules(self):
        self.profile["vpns"][COMPANY] = "on"
        self.store.write("app-routing.json", {"enabled": True, "suspended": True})
        self.apply_preview(self.preview())
        self.store.write("app-routing.json", {"enabled": True, "suspended": False})
        engine.dispatch("restore", {}, self.store)
        self.routing.assert_called_once_with("routing-suspend", {}, self.store)

    def test_status_never_exports_old_proxy_credentials(self):
        transaction = {"scene": "原场景", "status": "applied",
                       "before": {"clientSettings": {"secret": "retired-token"}}}
        self.store.write("transaction.json", transaction)
        for command in ("profiles", "initialize", "inspect"):
            self.assertNotIn("retired-token", json.dumps(engine.dispatch(command, {}, self.store)))
        self.assertEqual(self.store.read("transaction.json"), transaction)

    def test_defaults_do_not_probe_vendor_sites_or_activate_dns_protection(self):
        for profile in engine.initial_profiles(self.state) + [engine.default_profile(self.state)]:
            self.assertEqual(engine.check_settings(profile), {})
            self.assertFalse(engine.desired_state(profile, self.state)["dnsRequired"])
            self.assertFalse(profile["companyRoute"] or profile["dedicated"])
        self.profile.pop("checks")
        self.assertEqual(engine.check_settings(self.profile), {})

    def test_renamed_wireless_and_misnamed_wired_services(self):
        order = ("(1) Wi-Fi\n(Hardware Port: USB Ethernet, Device: en8)\n"
                 "(2) 我的无线\n(Hardware Port: Wi-Fi, Device: en0)")
        with patch.object(engine, "networksetup", return_value=order):
            self.state["services"] = engine.service_order()
        self.profile["wifiFirst"] = True
        self.assertEqual(engine.desired_state(self.profile, self.state)["order"], ["我的无线", "Wi-Fi"])
        self.state["services"][1]["active"] = True
        self.profile.update({"host": "192.0.2.99", "gateway": "192.0.2.1", "dedicated": True})
        with patch.object(engine, "effective_route", return_value={"interface": "en0"}):
            with self.assertRaisesRegex(engine.SceneError, "指向 Wi-Fi"):
                engine.desired_state(self.profile, self.state)

    def test_default_does_not_require_wifi_hardware(self):
        self.state["services"] = [self.state["services"][1]]
        self.assertFalse(engine.default_profile(self.state)["wifiFirst"])

    def test_empty_address_fields_are_allowed_only_when_feature_disabled(self):
        engine.validate_profile(self.profile)
        for key in ("dedicated", "companyRoute"):
            with self.subTest(key=key), self.assertRaisesRegex(engine.SceneError, "IPv4"):
                engine.validate_profile({**self.profile, key: True})

    def test_invalid_edits_do_not_overwrite_saved_profiles(self):
        self.store.write("profiles.json", [self.profile])
        original = (self.store.directory / "profiles.json").read_bytes()
        for invalid in ({"proxy": None}, {"name": "场景\nA"}, {"protectDNS": "false"},
                        {"dedicated": 1}, {"host": 1}, {"gateway": "224.0.0.1"}, {"vpns": []},
                        {"vpnNames": {"id": False}}, {"dedicatedExtraHosts": ["wrong..test"]},
                        {"companyExtraHosts": ["256.10.10.1"]}, {"savedProxies": {"Wi-Fi": {}}},
                        {"checks": {str(n): "http://example.test" for n in range(13)}}):
            with self.subTest(invalid=invalid), self.assertRaises(engine.SceneError):
                engine.dispatch("save", {"profiles": [{**self.profile, **invalid}]}, self.store)
        with self.assertRaisesRegex(engine.SceneError, "重复"):
            engine.dispatch("save", {"profiles": [self.profile, self.profile]}, self.store)
        self.assertEqual((self.store.directory / "profiles.json").read_bytes(), original)

    def test_no_proxy_exceptions_for_unrelated_or_disabled_checks(self):
        self.profile.update({"proxy": "flclash", "checks": {
            "普通网站": "https://example.test/",
            "停用": {"url": "https://private.test/", "enabled": False, "dependency": "company_vpn"},
            "企业服务": {"url": "https://corp.example.test/", "dependency": "company_vpn"}}})
        target = engine.target_proxies(self.profile, self.state)
        self.assertEqual(target["Wi-Fi"]["bypass"], ["localhost", "*.local", "corp.example.test"])

    def test_requested_vpn_route_requires_available_binding(self):
        self.profile.update({"companyRoute": True, "companyHost": "192.0.2.2", "vpnBindings": {"company_vpn": "removed"}})
        with self.assertRaisesRegex(engine.SceneError, "重新绑定"):
            self.preview()

    def test_proxy_enable_fails_without_active_service(self):
        self.profile["proxy"] = "flclash"
        self.state["proxies"] = {}
        with self.assertRaisesRegex(engine.SceneError, "没有可用"):
            self.preview()


class AddressAndClientTests(unittest.TestCase):
    def test_check_url_rejects_malformed_host_and_secrets(self):
        for url in ("https://example.test:\n", "http://example.test:", "https://user:@example.test",
                    "ssh://:pass@example.test/", "ftp://example.test", "https://a b.test/",
                    "http://.test", "http://[::1]:65536", "http://127.0.0.999", "http://example.test/a\tpath"):
            with self.subTest(url=url), self.assertRaises(ValueError):
                engine.parse_check_url(url)
        engine.parse_check_url("https://例子.测试/路径")
        engine.parse_check_url("ssh://git@[2001:db8::42]:22")

    def test_ipv6_literal_and_unicode_path(self):
        with patch.object(engine, "run", return_value="interface: en0") as run, \
                patch.object(engine.http.client, "HTTPConnection") as http:
            http.return_value.getresponse.return_value.status = 204
            result = engine.probe_one_direct(("局域网", "http://[2001:db8::42]/中?q=文"))
            http.return_value.request.assert_called_once_with("HEAD", "/%E4%B8%AD?q=%E6%96%87", headers={"Connection": "close"})
        self.assertTrue(result["reachable"])
        self.assertIn("-inet6", run.call_args.args[0])

    def test_ipv6_only_hostname(self):
        with patch.object(engine.socket, "gethostbyname", side_effect=socket.gaierror), \
                patch.object(engine.socket, "getaddrinfo", return_value=[(None, None, None, "", ("2001:db8::42", 80))]), \
                patch.object(engine, "effective_route", return_value={"interface": "en0"}) as route, \
                patch.object(engine.http.client, "HTTPConnection"):
            result = engine.probe_one_direct(("局域网", "http://service.example.test/"))
        self.assertTrue(result["reachable"])
        route.assert_called_once_with("2001:db8::42", timeout=2)

    def test_reject_controller_tokens_in_invalid_urls_and_header_lines(self):
        for controller, token in (("http://localhost:0", ""), ("http://localhost:80000", ""),
                                  ("http://@localhost:9090", ""), ("http://localhost:9090", "a\r\nb")):
            with self.subTest(url=controller), self.assertRaises(engine.SceneError):
                engine.validate_client_settings({"provider": "clash", "controller": controller, "secret": token})

    def test_controller_requests_never_follow_redirects(self):
        controller = app_routing.Controller({"provider": "clash", "controller": "http://[::1]:9090"})
        with patch.object(app_routing.urllib.request, "build_opener") as opener:
            opener.return_value.open.return_value.__enter__.return_value.read.return_value = b"{}"
            controller.request("/configs")
        handler = next(arg for arg in opener.call_args.args if isinstance(arg, app_routing.NoControllerRedirect))
        self.assertIsNone(handler.redirect_request(None, None, 302, "", {}, "https://example.test/"))

    def test_clash_tolerates_quoted_flclash_token_with_trailing_comment(self):
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "config.yaml"
            source.write_text('external-controller: "[::]:9090"\nsecret: "test" # comment\n')
            client = engine.Clash({"provider": "flclash", "configPath": str(source)})
            self.assertEqual(client.url, "http://[::1]:9090")
            self.assertEqual(client.secret, "test")

    def test_malformed_controller_status_is_not_interpreted_as_tun_on(self):
        client = engine.Clash({"provider": "clash"})
        with patch.object(client, "request", return_value={"mode": "Rule", "tun": {"enable": "false"}}):
            with self.assertRaises(engine.SceneError):
                client.state()

    def test_ghostty_understands_old_and_new_check_records(self):
        with tempfile.TemporaryDirectory() as directory:
            store = app_routing.Storage(directory)
            store.write("profiles.json", [{"checks": {"旧": "http://192.0.2.72/", "新": {"url": "https://192.0.2.73/"},
                                                     "停用": {"url": "https://192.0.2.74/", "enabled": False}}}])
            hosts = app_routing.ghostty_no_proxy(store).split(",")
            self.assertIn("192.0.2.72", hosts)
            self.assertIn("192.0.2.73", hosts)
            self.assertNotIn("192.0.2.74", hosts)


if __name__ == "__main__":
    unittest.main()
