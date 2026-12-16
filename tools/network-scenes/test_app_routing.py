import copy
import json
from pathlib import Path
import plistlib
import re
import struct
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import app_routing as routing


SOURCE = """mixed-port: 7890
external-controller: 127.0.0.1:9090
secret: example
mode: rule
find-process-mode: strict
proxies: []
proxy-groups:
  - name: OpenAI
    type: select
    proxies: [Node A, Node B]
tun:
  enable: false
  stack: mixed
rules:
  - DOMAIN-SUFFIX,example.com,OpenAI
  - MATCH,DIRECT
"""


def sample_rule(**changes):
    rule = {"id": "chatgpt-rule", "appPath": "/Applications/ChatGPT.app", "appName": "ChatGPT",
            "processPaths": ["/Applications/ChatGPT.app/Contents/MacOS/ChatGPT"],
            "outboundType": "proxy", "outboundName": "OpenAI", "enabled": True}
    rule.update(changes)
    return rule


class FakeController:
    def __init__(self):
        self.source_path = Path("/fake/config.yaml")
        self.fingerprint = "controller"
        self.source_text = SOURCE
        self.runtime = {"mixed-port": 7890, "mode": "rule", "find-process-mode": "strict", "tun": {"enable": True}}
        self.proxies = {"OpenAI": {"type": "Selector", "all": ["Node A", "Node B"], "now": "Node B"},
                        "Node A": {"type": "ss"}, "Node B": {"type": "ss"}}
        self.rules = []
        self.calls = []
        self.loads = []
        self.reject_loads = 0
        self.connections = []
        self.ignore_listener_reload = False
        self.reject_deletes = 0

    def source(self):
        return self.source_text

    def request(self, path, method="GET", body=None):
        self.calls.append((path, method, copy.deepcopy(body)))
        if path == "/configs" and method == "PATCH":
            self.runtime.update(copy.deepcopy(body))
            return {}
        if path == "/configs":
            return copy.deepcopy(self.runtime)
        if path == "/proxies":
            return {"proxies": copy.deepcopy(self.proxies)}
        if path == "/rules":
            return {"rules": copy.deepcopy(self.rules)}
        if path == "/connections":
            return {"connections": copy.deepcopy(self.connections)}
        if path.startswith("/connections/") and method == "DELETE":
            if self.reject_deletes:
                self.reject_deletes -= 1
                raise routing.RoutingError("测试连接关闭暂时失败")
            connection_id = routing.urllib.parse.unquote(path[len("/connections/"):])
            if not any(item["id"] == connection_id for item in self.connections):
                raise routing.RoutingError("代理控制接口拒绝请求（HTTP 404）。")
            self.connections = [item for item in self.connections if item["id"] != connection_id]
            return {}
        if path == "/configs?force=true" and method == "PUT":
            if self.reject_loads:
                self.reject_loads -= 1
                raise routing.RoutingError("测试拒绝")
            payload = body["payload"]
            self.loads.append(payload)
            self.rules = []
            for line in payload.splitlines():
                match = re.match(r'^\s*- ("(?:PROCESS|IN-NAME).*)$', line)
                if match:
                    text = json.loads(match[1])
                    kind, value, proxy = text.split(",", 2)
                    rule_type = {"PROCESS-PATH-REGEX": "ProcessPathRegex", "PROCESS-PATH": "ProcessPath", "IN-NAME": "InName"}[kind]
                    self.rules.append({"type": rule_type,
                                       "payload": value, "proxy": proxy})
            for key in routing.RUNTIME_SCALARS + ("find-process-mode",):
                if self.ignore_listener_reload and key in ("port", "socks-port", "mixed-port", "redir-port", "tproxy-port", "allow-lan", "bind-address"):
                    continue
                value = re.search(r"^" + re.escape(key) + r": (.*)$", payload, re.MULTILINE)
                if value:
                    try:
                        self.runtime[key] = json.loads(value[1])
                    except ValueError:
                        self.runtime[key] = value[1]
            tun = re.search(r"^  enable: (true|false)$", payload, re.MULTILINE)
            if tun and not self.ignore_listener_reload:
                self.runtime.setdefault("tun", {})["enable"] = tun[1] == "true"
            return {}
        if path.startswith("/proxies/") and method == "PUT":
            name = routing.urllib.parse.unquote(path[len("/proxies/"):])
            self.proxies[name]["now"] = body["name"]
            return {}
        raise AssertionError((path, method))


class RoutingTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.store = routing.Storage(self.temporary.name)
        self.controller = FakeController()
        self.controller_patch = patch.object(routing, "Controller", return_value=self.controller)
        self.controller_patch.start()
        self.addCleanup(self.controller_patch.stop)
        self.identity_patch = patch.object(routing, "app_identity", side_effect=lambda path: (Path(path), {
            "CFBundleIdentifier": routing.GHOSTTY_ID if "Ghostty" in str(path) else "com.openai.codex", "CFBundleExecutable": Path(path).stem}))
        self.identity_patch.start()
        self.addCleanup(self.identity_patch.stop)
        self.apps_patch = patch.object(routing, "inspect_app", side_effect=lambda path: {
            "id": routing.app_identity(path)[1]["CFBundleIdentifier"],
            "path": path, "processPaths": [path + "/Contents/MacOS/ChatGPT",
                                            path + "/Contents/Frameworks/Versioned Helper.app/Contents/MacOS/Helper"]})
        self.apps_patch.start()
        self.addCleanup(self.apps_patch.stop)
        self.interfaces = [{"id": "en0", "name": "Wi-Fi", "kind": "wifi", "supported": True, "detail": ""}]
        self.interfaces_patch = patch.object(routing, "network_interfaces", return_value=self.interfaces)
        self.interfaces_patch.start()
        self.addCleanup(self.interfaces_patch.stop)
        self.relay_binary = Path(self.temporary.name) / "relay-component"
        self.relay_binary.write_bytes(b"test-only component")
        self.relay_binary_patch = patch.object(routing, "RELAY_BINARY", self.relay_binary)
        self.relay_binary_patch.start()
        self.addCleanup(self.relay_binary_patch.stop)
        def fake_activate(store, plans):
            store.write(routing.RELAY_STATE_FILE, [{**plan, "pid": 900000 + index, "start": "test relay"}
                                                 for index, plan in enumerate(plans)])
        self.activate_patch = patch.object(routing, "activate_relays", side_effect=fake_activate)
        self.activate_patch.start()
        self.addCleanup(self.activate_patch.stop)
        def fake_identity(pid):
            record = next((item for item in self.store.read(routing.RELAY_STATE_FILE, []) if item["pid"] == pid), None)
            return {"start": record["start"], "path": record["path"]} if record else {"start": "", "path": ""}
        self.relay_identity_patch = patch.object(routing, "relay_process_identity", side_effect=fake_identity)
        self.relay_identity_patch.start()
        self.addCleanup(self.relay_identity_patch.stop)
        self.stop_relay_patch = patch.object(routing, "stop_relay")
        self.stop_relay_mock = self.stop_relay_patch.start()
        self.addCleanup(self.stop_relay_patch.stop)
        self.settings = {"provider": "flclash"}

    def save(self, rules):
        return routing.dispatch("routing-save", {"rules": rules}, self.store.directory, self.settings)

    def apply(self):
        return routing.dispatch("routing-apply", {}, self.store.directory, self.settings)

    def test_overlay_keeps_original_subscription_rules_and_source_text(self):
        overlay = routing.build_overlay(SOURCE, ["PROCESS-PATH,/Applications/Foo.app/Contents/MacOS/Foo,OpenAI"], [], self.controller.runtime)
        self.assertIn("DOMAIN-SUFFIX,example.com,OpenAI", overlay)
        self.assertIn("MATCH,DIRECT", overlay)
        self.assertLess(overlay.index("PROCESS-PATH"), overlay.index("DOMAIN-SUFFIX"))
        self.assertEqual(SOURCE, self.controller.source_text)
        self.assertIn('find-process-mode: "always"', overlay)
        self.assertIn("enable: true", overlay)

    def test_control_fields_allow_quoted_values_followed_by_comments(self):
        values = routing.source_values('external-controller: "127.0.0.1:9090" # local\nsecret: \'abc\'\'def\' # token\n')
        self.assertEqual(values["external-controller"], "127.0.0.1:9090")
        self.assertEqual(values["secret"], "abc'def")

    def test_exact_helpers_and_bundle_regex_are_generated(self):
        generated, proxies, expanded = routing.compiled_rules([sample_rule()], {"OpenAI"}, self.interfaces)
        self.assertEqual(proxies, [])
        self.assertTrue(any("Versioned Helper.app" in rule for rule in generated))
        self.assertTrue(any(rule.startswith("PROCESS-PATH-REGEX,") for rule in generated))
        self.assertEqual(len(expanded[0]["processPaths"]), 2)

    def test_comma_in_bundle_path_is_encoded_in_regex(self):
        rule = sample_rule(appPath="/Applications/Example, Inc.app", processPaths=[])
        generated, _, _ = routing.compiled_rules([rule], {"OpenAI"}, self.interfaces)
        self.assertTrue(all(len(value.split(",")) == 3 for value in generated))
        self.assertTrue(any(r"\x2c" in value for value in generated))

    def test_bundle_regex_does_not_match_similarly_named_app(self):
        pattern = routing.regex_path_prefix("/Applications/ChatGPT.app")
        self.assertIsNotNone(re.match(pattern, "/Applications/ChatGPT.app/Contents/Resources/node"))
        self.assertIsNone(re.match(pattern, "/Applications/ChatGPT.app2/Contents/MacOS/ChatGPT"))

    def test_process_paths_outside_selected_app_are_rejected(self):
        with self.assertRaises(routing.RoutingError):
            routing.validate_rules([sample_rule(processPaths=["/usr/bin/codex"])])

    def test_duplicate_enabled_app_is_rejected(self):
        with self.assertRaises(routing.RoutingError):
            routing.validate_rules([sample_rule(), sample_rule(id="other")])

    def test_direct_outbound_is_bound_to_selected_wifi_interface(self):
        rule = sample_rule(outboundType="wifi", outboundName="en0")
        generated, proxies, _ = routing.compiled_rules([rule], {"OpenAI"}, self.interfaces)
        self.assertEqual(proxies[0]["interface-name"], "en0")
        self.assertEqual(proxies[0]["type"], "direct")
        self.assertTrue(generated[0].endswith("," + proxies[0]["name"]))

    def test_disconnected_enterprise_vpn_cannot_be_enabled(self):
        with self.assertRaisesRegex(routing.RoutingError, "未连接"):
            routing.compiled_rules([sample_rule(outboundType="company", outboundName="company")], {"OpenAI"}, self.interfaces)

    def test_connected_company_vpn_can_be_trial_bound_to_actual_interface(self):
        self.interfaces.append({"id": "company-uuid", "name": "Company", "kind": "company", "interface": "ppp2", "supported": True})
        _, proxies, _ = routing.compiled_rules([sample_rule(outboundType="company", outboundName="company-uuid")], {"OpenAI"}, self.interfaces)
        self.assertEqual(proxies[0]["interface-name"], "ppp2")

    def test_connected_anheng_vpn_can_be_trial_bound_to_actual_interface(self):
        self.interfaces.append({"id": "anheng-uuid", "name": "SecGateAccess", "kind": "anheng", "interface": "utun12", "supported": True})
        _, proxies, _ = routing.compiled_rules([sample_rule(outboundType="anheng", outboundName="anheng-uuid")], {"OpenAI"}, self.interfaces)
        self.assertEqual(proxies[0]["interface-name"], "utun12")

    def test_vpn_interface_uses_top_level_state_field_after_nested_excluded_route(self):
        self.interfaces_patch.stop()
        vpn_id = "12345678-1234-1234-1234-123456789012"
        state = """<dictionary> {
  ExcludedRoutes : <array> {
    0 : <dictionary> {
      InterfaceName : en0
      DestinationAddress : 192.168.0.0
    }
  }
  InterfaceName : utun9
}
"""
        def fake_command(arguments, input_text=None):
            if arguments == ["/usr/sbin/scutil", "--nc", "list"]:
                return '* (Connected) ' + vpn_id + ' (VPN) "SecGateAccess" [VPN]'
            if arguments == ["/usr/sbin/scutil"]:
                return state
            return ""
        with patch.object(routing, "command", side_effect=fake_command):
            interfaces = routing.network_interfaces()
        anheng = next(item for item in interfaces if item["kind"] == "anheng")
        self.assertEqual(anheng["interface"], "utun9")
        self.assertTrue(anheng["supported"])
        _, proxies, _ = routing.compiled_rules([sample_rule(outboundType="anheng", outboundName=vpn_id)], {"OpenAI"}, interfaces)
        self.assertEqual(proxies[0]["interface-name"], "utun9")

    def test_nested_interface_without_top_level_interface_is_unavailable(self):
        state = "<dictionary> {\n  ExcludedRoutes : <array> {\n    0 : <dictionary> {\n      InterfaceName : en0\n    }\n  }\n}\n"
        self.assertEqual(routing.scutil_top_value(state, "InterfaceName"), "")

    def test_offline_interface_is_rejected(self):
        self.interfaces[0]["supported"] = False
        with self.assertRaises(routing.RoutingError):
            routing.compiled_rules([sample_rule(outboundType="wifi", outboundName="en0")], {"OpenAI"}, self.interfaces)

    def test_unsupported_flow_yaml_fails_before_core_write(self):
        with self.assertRaises(routing.RoutingError):
            routing.build_overlay("rules: [MATCH,DIRECT]\n", ["PROCESS-PATH,/foo,OpenAI"], [], {})
        self.assertEqual(self.controller.loads, [])

    def test_json_config_overlay_preserves_other_objects(self):
        source = json.dumps({"rules": ["MATCH,DIRECT"], "proxies": [], "dns": {"enable": True}})
        result = json.loads(routing.build_overlay(source, ["PROCESS-PATH,/foo,OpenAI"], [], self.controller.runtime))
        self.assertEqual(result["dns"], {"enable": True})
        self.assertTrue(result["tun"]["enable"])
        self.assertEqual(result["rules"][-1], "MATCH,DIRECT")

    def test_flclash_null_or_empty_listeners_accept_ghostty_overlay(self):
        listener = {"name": "terminal-in", "type": "mixed", "listen": "127.0.0.1", "port": 35671, "users": []}
        for value in ("null", "Null", "NULL", "~", "", "[]"):
            with self.subTest(value=value):
                source = SOURCE.replace("proxies: []", "listeners: " + value + "\nproxies: []")
                payload = routing.build_overlay(source, ["IN-NAME,terminal-in,OpenAI"], [], self.controller.runtime, [listener])
                self.assertIn("listeners:\n  - " + json.dumps(listener), payload)
                self.assertEqual(payload.count("listeners:"), 1)
                self.assertIn("DOMAIN-SUFFIX,example.com,OpenAI", payload)
                self.assertIn("listeners: " + value, source)

    def test_json_null_lists_are_normalized_for_overlay(self):
        source = json.dumps({"rules": None, "proxies": None, "listeners": None})
        listener = {"name": "terminal-in", "type": "mixed", "port": 35671}
        result = json.loads(routing.build_overlay(source, ["IN-NAME,terminal-in,OpenAI"], [], {}, [listener]))
        self.assertEqual(result["listeners"], [listener])
        self.assertEqual(result["rules"], ["IN-NAME,terminal-in,OpenAI"])
        self.assertEqual(result["proxies"], [])

    def test_nested_tun_enable_is_not_overwritten(self):
        source = "tun:\n  nested:\n    enable: true\n  enable: true\nrules: []\n"
        result = routing.preserve_tun(source, False)
        self.assertIn("    enable: true", result)
        self.assertIn("  enable: false", result)

    def test_save_draft_does_not_modify_live_core(self):
        self.save([sample_rule()])
        self.assertEqual(self.controller.calls, [])
        self.assertFalse(routing.state_document(self.store)["enabled"])

    def test_disabled_rules_survive_applying_other_enabled_rules(self):
        disabled = sample_rule(id="disabled", appPath="/Applications/Other.app", processPaths=[], enabled=False)
        self.save([sample_rule(), disabled])
        self.apply()
        self.assertTrue(any(rule["id"] == "disabled" and not rule["enabled"] for rule in routing.state_document(self.store)["rules"]))

    def test_apply_verifies_rules_and_saves_active_rules_privately(self):
        self.save([sample_rule()])
        result = self.apply()
        self.assertTrue(result["applied"])
        self.assertTrue(self.controller.loads)
        self.assertTrue(routing.state_document(self.store)["activeRules"])
        for name in (routing.STATE_FILE, routing.RUNTIME_FILE, routing.OVERLAY_FILE):
            self.assertEqual((self.store.directory / name).stat().st_mode & 0o777, 0o600)
        self.assertEqual(self.controller.proxies["OpenAI"]["now"], "Node B")

    def test_reconcile_uses_active_rules_instead_of_saved_drafts(self):
        self.save([sample_rule()])
        self.apply()
        self.save([sample_rule(outboundName="Node A")])
        self.controller.rules = []
        result = routing.dispatch("routing-reconcile", {}, self.store.directory, self.settings)
        self.assertEqual(result["activeRules"][0]["outboundName"], "OpenAI")
        self.assertEqual(result["rules"][0]["outboundName"], "Node A")

    def test_unchanged_reconcile_does_not_reload_core(self):
        self.save([sample_rule()])
        self.apply()
        count = len(self.controller.loads)
        routing.dispatch("routing-reconcile", {}, self.store.directory, self.settings)
        self.assertEqual(len(self.controller.loads), count)

    def test_reconcile_preserves_comment_log_level_and_tun_changes_without_reloading(self):
        self.save([sample_rule()])
        self.apply()
        count = len(self.controller.loads)
        self.controller.source_text += "# refreshed client configuration\n"
        self.controller.runtime["log-level"] = "debug"
        self.controller.runtime["tun"]["enable"] = False
        result = routing.dispatch("routing-reconcile", {}, self.store.directory, self.settings)
        self.assertTrue(result["applied"])
        self.assertEqual(len(self.controller.loads), count)
        self.assertEqual(self.controller.runtime["log-level"], "debug")
        self.assertFalse(self.controller.runtime["tun"]["enable"])

    def test_legacy_overlay_migrates_without_reloading_for_unrelated_changes(self):
        self.save([sample_rule()])
        self.apply()
        saved = self.store.read(routing.RUNTIME_FILE)
        saved.pop("routingDigest")
        self.store.write(routing.RUNTIME_FILE, saved)
        count = len(self.controller.loads)
        self.controller.source_text += "# client comment changed\n"
        self.controller.runtime["log-level"] = "debug"
        self.controller.runtime["tun"]["enable"] = False
        routing.dispatch("routing-reconcile", {}, self.store.directory, self.settings)
        self.assertEqual(len(self.controller.loads), count)
        self.assertTrue(self.store.read(routing.RUNTIME_FILE)["routingDigest"])

    def test_reconcile_still_validates_the_selected_proxy_group(self):
        self.save([sample_rule()])
        self.apply()
        count = len(self.controller.loads)
        self.controller.proxies.pop("OpenAI")
        with self.assertRaisesRegex(routing.RoutingError, "代理组已不存在"):
            routing.dispatch("routing-reconcile", {}, self.store.directory, self.settings)
        self.assertEqual(len(self.controller.loads), count)

    def test_reconcile_reloads_when_a_direct_proxy_changes_its_vpn_interface(self):
        self.interfaces.append({"id": "company-vpn", "kind": "company", "supported": True, "interface": "ppp0"})
        self.save([sample_rule(outboundType="company", outboundName="company-vpn")])
        self.apply()
        count = len(self.controller.loads)
        self.interfaces[-1]["interface"] = "ppp1"
        routing.dispatch("routing-reconcile", {}, self.store.directory, self.settings)
        self.assertEqual(len(self.controller.loads), count + 1)
        self.assertIn('"interface-name": "ppp1"', self.controller.loads[-1])

    def test_legacy_direct_proxy_migration_reads_the_saved_interface(self):
        self.interfaces.append({"id": "company-vpn", "kind": "company", "supported": True, "interface": "ppp0"})
        self.save([sample_rule(outboundType="company", outboundName="company-vpn")])
        self.apply()
        saved = self.store.read(routing.RUNTIME_FILE)
        saved.pop("routingDigest")
        self.store.write(routing.RUNTIME_FILE, saved)
        count = len(self.controller.loads)
        self.controller.runtime["log-level"] = "debug"
        routing.dispatch("routing-reconcile", {}, self.store.directory, self.settings)
        self.assertEqual(len(self.controller.loads), count)
        self.store.write(routing.RUNTIME_FILE, saved)
        self.interfaces[-1]["interface"] = "ppp1"
        routing.dispatch("routing-reconcile", {}, self.store.directory, self.settings)
        self.assertEqual(len(self.controller.loads), count + 1)

    def test_legacy_json_overlay_uses_only_tool_direct_proxies_for_migration(self):
        rules = ["PROCESS-PATH,/Applications/ChatGPT.app/Contents/MacOS/ChatGPT,NS-App-test-company"]
        owned = {"name": "NS-App-test-company", "type": "direct", "udp": True, "interface-name": "ppp0"}
        overlay = {"proxies": [owned, {"name": "Other Direct", "type": "direct", "interface-name": "en0"},
                               {"name": "NS-App-other-selector", "type": "select", "proxies": ["DIRECT"]}]}
        self.store.write(routing.OVERLAY_FILE, json.dumps(overlay), raw=True)
        saved = {"expectedRules": rules}
        self.assertEqual(routing.saved_routing_digest(self.store, saved), routing.routing_digest(rules, [owned]))

    def test_subscription_reload_is_reconciled(self):
        self.save([sample_rule()])
        self.apply()
        self.controller.rules = []
        self.controller.source_text += "# new subscription\n"
        result = routing.dispatch("routing-reconcile", {}, self.store.directory, self.settings)
        self.assertTrue(result["applied"])
        self.assertIn("new subscription", self.controller.loads[-1])

    def test_global_mode_is_preserved_and_blocks_background_apply(self):
        self.save([sample_rule()])
        self.apply()
        count = len(self.controller.loads)
        self.controller.runtime["mode"] = "global"
        with self.assertRaisesRegex(routing.RoutingError, "规则模式"):
            routing.dispatch("routing-reconcile", {}, self.store.directory, self.settings)
        self.assertEqual(len(self.controller.loads), count)
        self.assertEqual(self.controller.runtime["mode"], "global")

    def test_explicit_apply_switches_global_to_rule(self):
        self.save([sample_rule()])
        self.controller.runtime["mode"] = "global"
        self.assertTrue(self.apply()["applied"])
        self.assertEqual(self.controller.runtime["mode"], "rule")

    def test_failed_explicit_apply_restores_original_direct_mode(self):
        self.save([sample_rule()])
        self.controller.runtime["mode"] = "direct"
        self.controller.reject_loads = 1
        with self.assertRaises(routing.RoutingError):
            self.apply()
        self.assertEqual(self.controller.runtime["mode"], "direct")

    def test_suspend_prevents_reconcile_and_resume_keeps_active_rules(self):
        self.save([sample_rule()])
        self.apply()
        self.save([sample_rule(outboundName="Node A")])
        routing.dispatch("routing-suspend", {}, self.store.directory, self.settings)
        count = len(self.controller.loads)
        routing.dispatch("routing-reconcile", {}, self.store.directory, self.settings)
        self.assertEqual(len(self.controller.loads), count)
        resumed = routing.dispatch("routing-resume", {}, self.store.directory, self.settings)
        self.assertEqual(resumed["activeRules"][0]["outboundName"], "OpenAI")
        self.assertFalse(resumed["suspended"])

    def test_reset_removes_overlay_and_disables_reconcile(self):
        self.save([sample_rule()])
        self.apply()
        result = routing.dispatch("routing-reset", {}, self.store.directory, self.settings)
        self.assertFalse(result["enabled"])
        self.assertEqual(self.controller.rules, [])
        count = len(self.controller.loads)
        routing.dispatch("routing-reconcile", {}, self.store.directory, self.settings)
        self.assertEqual(len(self.controller.loads), count)

    def test_reset_removes_a_partially_remaining_overlay(self):
        self.save([sample_rule()])
        self.apply()
        self.controller.rules = self.controller.rules[:1]
        routing.dispatch("routing-reset", {}, self.store.directory, self.settings)
        self.assertEqual(self.controller.rules, [])

    def test_disable_all_rules_removes_overlay(self):
        self.save([sample_rule()])
        self.apply()
        self.save([sample_rule(enabled=False)])
        self.assertFalse(self.apply()["enabled"])
        self.assertEqual(self.controller.rules, [])

    def test_failure_rolls_back_and_preserves_previous_active_rules(self):
        self.save([sample_rule()])
        self.apply()
        self.save([sample_rule(outboundName="Node A")])
        self.controller.reject_loads = 1
        with self.assertRaisesRegex(routing.RoutingError, "已恢复"):
            self.apply()
        self.assertEqual(routing.state_document(self.store)["activeRules"][0]["outboundName"], "OpenAI")
        routing.dispatch("routing-reset", {}, self.store.directory, self.settings)
        self.assertEqual(self.controller.rules, [])

    def test_empty_status_and_reconcile_are_fast_noops(self):
        self.assertFalse(routing.dispatch("routing-status", {}, self.store.directory, self.settings)["enabled"])
        self.assertFalse(routing.dispatch("routing-reconcile", {}, self.store.directory, self.settings)["enabled"])
        self.assertEqual(self.controller.calls, [])

    def test_connections_return_actual_rule_and_raw_chains(self):
        self.controller.connections = [{"id": "a", "metadata": {"process": "codex", "processPath": "/Applications/ChatGPT.app/Contents/Resources/codex",
                                        "host": "chatgpt.com", "destinationIP": "1.2.3.4", "destinationPort": 443},
                                        "rule": "ProcessPathRegex", "rulePayload": routing.regex_path_prefix("/Applications/ChatGPT.app"), "chains": ["US Node", "OpenAI"]}]
        result = routing.connection_records(self.controller, [sample_rule()])
        self.assertEqual(result[0]["chains"], ["US Node", "OpenAI"])
        self.assertEqual(result[0]["destinationPort"], "443")
        self.assertEqual(result[0]["routingRuleID"], "chatgpt-rule")

    def test_existing_domain_connection_is_not_misreported_as_app_rule_match(self):
        self.controller.connections = [{"id": "a", "metadata": {"processPath": "/Applications/ChatGPT.app/Contents/MacOS/ChatGPT"},
                                        "rule": "DomainSuffix", "rulePayload": "chatgpt.com", "chains": ["US Node", "OpenAI"]}]
        result = routing.connection_records(self.controller, [sample_rule()])
        self.assertEqual(result[0]["routingRuleID"], "")
        self.assertEqual(result[0]["configuredRuleID"], "chatgpt-rule")

    def test_auto_proxy_groups_are_not_manually_reselected(self):
        self.controller.proxies["Auto"] = {"type": "URLTest", "now": "Node A", "all": ["Node A", "Node B"]}
        self.save([sample_rule()])
        self.apply()
        self.assertFalse(any(path == "/proxies/Auto" and method == "PUT" for path, method, _ in self.controller.calls))

    def test_state_write_failure_rolls_back_core(self):
        self.save([sample_rule()])
        original_write = routing.Storage.write
        failures = []
        def fail_once(store, name, value, raw=False):
            if name == routing.STATE_FILE and value.get("enabled") and not failures:
                failures.append(True)
                raise OSError("磁盘写入失败")
            return original_write(store, name, value, raw=raw)
        with patch.object(routing.Storage, "write", fail_once):
            with self.assertRaisesRegex(routing.RoutingError, "已恢复"):
                self.apply()
        self.assertEqual(self.controller.rules, [])
        self.assertFalse(routing.state_document(self.store)["enabled"])

    def test_controller_rejects_remote_endpoint_before_reading_secret(self):
        self.controller_patch.stop()
        with self.assertRaises(routing.RoutingError):
            routing.Controller({"provider": "clash", "controller": "https://example.com", "secret": "private"})

    def test_bundle_inspection_recognizes_native_executables_and_live_helpers(self):
        self.apps_patch.stop()
        self.identity_patch.stop()
        app = Path(self.temporary.name) / "Sample.app"
        executable = app / "Contents/MacOS/Sample"
        executable.parent.mkdir(parents=True)
        (app / "Contents/Info.plist").write_bytes(plistlib.dumps({"CFBundleExecutable": "Sample", "CFBundleIdentifier": "com.openai.codex"}))
        executable.write_bytes(b"\xcf\xfa\xed\xfe" + b"\x00" * 8 + struct.pack("<I", 2))
        executable.chmod(0o755)
        helper = str((app / "Contents/Resources/live-helper").resolve())
        result = routing.inspect_app(str(app), observed=[helper, "/usr/bin/other"])
        self.assertIn(str(executable.resolve()), result["processPaths"])
        self.assertIn(helper, result["processPaths"])
        self.assertNotIn("/usr/bin/other", result["processPaths"])

    def test_unadapted_app_is_rejected_on_save_but_remains_readable_for_reset(self):
        self.identity_patch.stop()
        app = Path(self.temporary.name) / "Other.app"
        (app / "Contents").mkdir(parents=True)
        (app / "Contents/Info.plist").write_bytes(plistlib.dumps({"CFBundleIdentifier": "unsupported.app"}))
        rule = sample_rule(appPath=str(app), processPaths=[])
        with self.assertRaisesRegex(routing.RoutingError, "已适配"):
            self.save([rule])
        self.store.write(routing.STATE_FILE, {"rules": [rule], "enabled": False})
        self.assertEqual(routing.state_document(self.store)["rules"][0]["appPath"], str(app.resolve()))

    def ghostty_rule(self, **changes):
        return sample_rule(id="terminal", appPath="/Applications/Ghostty.app", appName="Ghostty", processPaths=[], **changes)

    def test_ghostty_gets_private_native_relay_process_rule(self):
        self.save([self.ghostty_rule()])
        with patch.object(routing, "available_listener_port", return_value=35671), patch.object(routing, "socks_listener_ready", return_value=True):
            result = self.apply()
        active = result["activeRules"][0]
        self.assertEqual(active["listenerPort"], 35671)
        self.assertTrue(any(rule["type"] == "ProcessPath" and rule["payload"] == active["relayProcessPath"] for rule in self.controller.rules))
        self.assertNotIn("listeners:", self.controller.loads[-1])
        record = self.store.read(routing.RELAY_STATE_FILE)[0]
        self.assertEqual(record["upstreamHost"], "127.0.0.1")
        self.assertEqual(record["upstreamPort"], 7890)
        self.assertEqual(Path(active["relayProcessPath"]).stat().st_mode & 0o777, 0o700)
        self.assertFalse(any("PROCESS-NAME" in item for item in self.store.read(routing.RUNTIME_FILE)["expectedRules"]))

    def test_ghostty_reconcile_keeps_listener_port_and_does_not_reload_unchanged(self):
        self.save([self.ghostty_rule()])
        with patch.object(routing, "available_listener_port", return_value=35671), patch.object(routing, "socks_listener_ready", return_value=True):
            self.apply()
            count = len(self.controller.loads)
            result = routing.dispatch("routing-reconcile", {}, self.store.directory, self.settings)
        self.assertEqual(result["activeRules"][0]["listenerPort"], 35671)
        self.assertEqual(len(self.controller.loads), count)

    def test_ghostty_listener_failure_rolls_back_configuration(self):
        self.save([self.ghostty_rule()])
        with patch.object(routing, "available_listener_port", return_value=35671), patch.object(routing, "socks_listener_ready", return_value=False):
            with self.assertRaisesRegex(routing.RoutingError, "已恢复"):
                self.apply()
        self.assertEqual(self.controller.rules, [])
        self.assertFalse(routing.state_document(self.store)["enabled"])

    def test_ghostty_external_command_is_associated_using_actual_inbound_name(self):
        ghostty = self.ghostty_rule()
        ghostty.update({"listenerName": "terminal-in", "listenerPort": 35671})
        self.controller.connections = [{"id": "curl", "metadata": {"processPath": "/usr/bin/curl", "inboundName": "terminal-in", "inboundPort": "35671"},
                                        "rule": "InName", "rulePayload": "terminal-in", "chains": ["Node B", "OpenAI"]}]
        result = routing.connection_records(self.controller, [ghostty], ghostty["appPath"])
        self.assertEqual(len(result), 1)
        self.assertEqual(result[0]["appPath"], ghostty["appPath"])
        self.assertEqual(result[0]["ruleID"], "terminal")
        self.assertEqual(result[0]["routingRuleID"], "terminal")

    def test_ghostty_relay_connection_is_associated_using_exact_helper_path(self):
        ghostty = self.ghostty_rule()
        relay_path = "/private/data/app-routing-relays/terminal/NetworkProxyRelay"
        ghostty.update({"relayProcessPath": relay_path, "listenerPort": 35671})
        self.controller.connections = [{"id": "relay", "metadata": {"processPath": relay_path, "process": "NetworkProxyRelay"},
                                        "rule": "ProcessPath", "rulePayload": relay_path, "chains": ["Node B", "OpenAI"]}]
        result = routing.connection_records(self.controller, [ghostty], ghostty["appPath"])
        self.assertEqual(result[0]["appPath"], ghostty["appPath"])
        self.assertEqual(result[0]["routingRuleID"], "terminal")

    def test_ghostty_suspend_stops_owned_relay_and_resume_keeps_port(self):
        self.save([self.ghostty_rule()])
        with patch.object(routing, "available_listener_port", return_value=35671), patch.object(routing, "socks_listener_ready", return_value=True):
            self.apply()
            routing.dispatch("routing-suspend", {}, self.store.directory, self.settings)
            self.assertEqual(self.store.read(routing.RELAY_STATE_FILE), [])
            self.stop_relay_mock.assert_called_once()
            resumed = routing.dispatch("routing-resume", {}, self.store.directory, self.settings)
        self.assertEqual(resumed["activeRules"][0]["listenerPort"], 35671)

    def test_custom_client_ghostty_relay_honors_loopback_upstream_host(self):
        self.settings = {"provider": "clash", "host": "::1"}
        self.save([self.ghostty_rule()])
        with patch.object(routing, "available_listener_port", return_value=35671), patch.object(routing, "socks_listener_ready", return_value=True):
            self.apply()
        self.assertEqual(self.store.read(routing.RELAY_STATE_FILE)[0]["upstreamHost"], "::1")

    def test_failed_ghostty_apply_preserves_previous_active_rule(self):
        self.save([sample_rule()])
        self.apply()
        self.save([sample_rule(), self.ghostty_rule()])
        with patch.object(routing, "available_listener_port", return_value=35671), patch.object(routing, "socks_listener_ready", return_value=False):
            with self.assertRaises(routing.RoutingError):
                self.apply()
        self.assertEqual([rule["id"] for rule in routing.state_document(self.store)["activeRules"]], ["chatgpt-rule"])
        self.assertEqual(self.store.read(routing.RELAY_STATE_FILE), [])

    def test_real_relay_manager_waits_for_native_start_and_forwards_cli_parameters(self):
        self.activate_patch.stop()
        path = Path(self.temporary.name) / "NetworkProxyRelay"
        plan = {"ruleID": "terminal", "path": str(path), "port": 35671, "upstreamHost": "127.0.0.1", "upstreamPort": 7890}
        process = Mock(pid=987654)
        process.poll.return_value = None
        with patch.object(routing.subprocess, "Popen", return_value=process) as spawn, \
                patch.object(routing, "relay_process_identity", return_value={"start": "native start", "path": str(path)}), \
                patch.object(routing, "socks_listener_ready", side_effect=[False, True]), patch.object(routing.time, "sleep"):
            routing.activate_relays(self.store, [plan])
        self.assertEqual(spawn.call_args.args[0], [str(path), "--listen-port", "35671", "--upstream-host", "127.0.0.1", "--upstream-port", "7890"])
        self.assertTrue(spawn.call_args.kwargs["start_new_session"])
        self.assertEqual(self.store.read(routing.RELAY_STATE_FILE)[0]["pid"], 987654)

    def test_session_restore_stops_ghostty_relay(self):
        snapshot = routing.session_snapshot(self.settings, self.store.directory)
        self.save([self.ghostty_rule()])
        with patch.object(routing, "available_listener_port", return_value=35671), patch.object(routing, "socks_listener_ready", return_value=True):
            self.apply()
        routing.restore_session(snapshot, self.settings, self.store.directory)
        self.assertEqual(self.store.read(routing.RELAY_STATE_FILE), [])
        self.stop_relay_mock.assert_called_once()

    def test_ghostty_launch_requires_applied_rule_and_uses_private_target_bypass(self):
        self.save([self.ghostty_rule()])
        launcher = SimpleNamespace(launch_plan=lambda **kwargs: {"arguments": kwargs}, launch=lambda **kwargs: {"launchRequested": True})
        with self.assertRaises(routing.RoutingError):
            routing.dispatch("routing-launch-ghostty", {"ruleID": "terminal"}, self.store.directory, self.settings)
        with patch.object(routing, "available_listener_port", return_value=35671), patch.object(routing, "socks_listener_ready", return_value=True), patch.dict(sys.modules, {"ghostty_adapter": launcher}):
            self.apply()
            self.store.write("profiles.json", [{"host": "198.51.100.41", "companyHost": "203.0.113.51", "companyExtraHosts": ["code.example.test"],
                                                "checks": {"内网": "https://198.51.100.44/", "互联网": "https://example.com/"}}])
            result = routing.dispatch("routing-launch-ghostty", {"ruleID": "terminal", "dryRun": True}, self.store.directory, self.settings)
            arguments = result["launchPlan"]["arguments"]
            self.assertEqual(arguments["http_port"], 35671)
            self.assertIn("code.example.test", arguments["no_proxy"])
            self.assertIn("198.51.100.44", arguments["no_proxy"])
            self.assertNotIn("example.com", arguments["no_proxy"])
            self.assertFalse(result["launchRequested"])
            self.save([self.ghostty_rule(outboundName="Node A")])
            with self.assertRaisesRegex(routing.RoutingError, "设置已修改"):
                routing.dispatch("routing-launch-ghostty", {"ruleID": "terminal"}, self.store.directory, self.settings)

    def test_session_roundtrip_restores_runtime_selectors_and_keeps_updated_source(self):
        self.controller.runtime["mode"] = "global"
        snapshot = routing.session_snapshot(self.settings, self.store.directory)
        self.assertEqual(snapshot["runtime"]["find-process-mode"], "strict")
        self.assertFalse(snapshot["hadToolOverlay"])
        self.save([sample_rule()])
        self.apply()
        self.controller.runtime.update({"mixed-port": 9999, "mode": "direct", "tun": {"enable": False}})
        self.controller.proxies["OpenAI"]["now"] = "Node A"
        self.controller.source_text += "# subscription changed after snapshot\n"
        result = routing.restore_session(snapshot, self.settings, self.store.directory)
        self.assertFalse(result["enabled"])
        self.assertEqual(self.controller.runtime["mode"], "global")
        self.assertEqual(self.controller.runtime["mixed-port"], 7890)
        self.assertEqual(self.controller.runtime["find-process-mode"], "strict")
        self.assertTrue(self.controller.runtime["tun"]["enable"])
        self.assertEqual(self.controller.proxies["OpenAI"]["now"], "Node B")
        self.assertEqual(self.controller.rules, [])
        self.assertIn("subscription changed after snapshot", self.controller.loads[-1])

    def test_flclash_session_restore_patches_tun_and_ports_ignored_by_put(self):
        snapshot = routing.session_snapshot(self.settings, self.store.directory)
        self.controller.runtime.update({"mixed-port": 9999, "tun": {"enable": False}})
        self.controller.ignore_listener_reload = True
        routing.restore_session(snapshot, self.settings, self.store.directory)
        self.assertTrue(self.controller.runtime["tun"]["enable"])
        self.assertEqual(self.controller.runtime["mixed-port"], 7890)
        self.assertTrue(any(path == "/configs" and method == "PATCH" and body["tun"]["enable"] for path, method, body in self.controller.calls))

    def test_session_snapshot_does_not_capture_previous_tool_overlay_as_original(self):
        self.controller.runtime["mode"] = "global"
        self.save([sample_rule()])
        self.apply()
        snapshot = routing.session_snapshot(self.settings, self.store.directory)
        self.assertTrue(snapshot["hadToolOverlay"])
        self.assertEqual(snapshot["runtime"]["mode"], "global")
        self.assertEqual(snapshot["runtime"]["find-process-mode"], "strict")
        self.assertEqual(snapshot["notes"], [])

    def test_old_overlay_without_original_runtime_uses_source_and_discloses_fallback(self):
        self.save([sample_rule()])
        self.apply()
        saved = self.store.read(routing.RUNTIME_FILE)
        saved.pop("originalRuntime")
        self.store.write(routing.RUNTIME_FILE, saved)
        snapshot = routing.session_snapshot(self.settings, self.store.directory)
        self.assertEqual(snapshot["runtime"]["find-process-mode"], "strict")
        self.assertTrue(snapshot["notes"])

    def test_failed_session_restore_disables_background_reapply_and_can_retry(self):
        snapshot = routing.session_snapshot(self.settings, self.store.directory)
        self.save([sample_rule()])
        self.apply()
        self.controller.reject_loads = 1
        with self.assertRaises(routing.RoutingError):
            routing.restore_session(snapshot, self.settings, self.store.directory)
        document = routing.state_document(self.store)
        self.assertFalse(document["enabled"])
        self.assertTrue(document["suspended"])
        self.assertFalse(routing.restore_session(snapshot, self.settings, self.store.directory)["enabled"])

    def test_flclash_session_restore_allows_restarted_api_at_same_config_path(self):
        snapshot = routing.session_snapshot(self.settings, self.store.directory)
        self.save([sample_rule()])
        self.apply()
        self.controller.fingerprint = "restarted-at-another-port"
        result = routing.restore_session(snapshot, self.settings, self.store.directory)
        self.assertFalse(result["enabled"])
        self.assertEqual(self.controller.runtime["find-process-mode"], "strict")

    def test_flclash_restart_cannot_restore_through_a_different_config_path(self):
        snapshot = routing.session_snapshot(self.settings, self.store.directory)
        self.controller.fingerprint = "different-core"
        self.controller.source_path = Path("/other/config.yaml")
        with self.assertRaisesRegex(routing.RoutingError, "控制接口已更换"):
            routing.restore_session(snapshot, self.settings, self.store.directory)
        self.assertEqual(self.controller.loads, [])

    def test_custom_controller_change_requires_original_endpoint_even_with_same_source(self):
        settings = {"provider": "clash"}
        snapshot = routing.session_snapshot(settings, self.store.directory)
        self.controller.fingerprint = "different-core"
        with self.assertRaisesRegex(routing.RoutingError, "控制接口已更换"):
            routing.restore_session(snapshot, settings, self.store.directory)
        self.assertEqual(self.controller.loads, [])

    def managed_connection(self, connection_id="owned", outbound="OpenAI"):
        path = sample_rule()["processPaths"][0]
        return {"id": connection_id, "metadata": {"processPath": path}, "rule": "ProcessPath",
                "rulePayload": path, "chains": ["Node B", outbound]}

    def test_session_restore_closes_only_owned_connections_after_config_verification(self):
        snapshot = routing.session_snapshot(self.settings, self.store.directory)
        self.save([sample_rule()])
        self.apply()
        unrelated = self.managed_connection("original-domain")
        unrelated.update({"rule": "DomainSuffix", "rulePayload": "chatgpt.com"})
        self.controller.connections = [self.managed_connection("owned/id"), unrelated]
        result = routing.restore_session(snapshot, self.settings, self.store.directory)
        self.assertEqual(result["closedConnections"], 1)
        self.assertEqual([item["id"] for item in self.controller.connections], ["original-domain"])
        delete_index = next(index for index, (path, method, _) in enumerate(self.controller.calls) if method == "DELETE")
        patch_index = max(index for index, (path, method, _) in enumerate(self.controller.calls) if path == "/configs" and method == "PATCH")
        self.assertLess(patch_index, delete_index)
        self.assertEqual(self.controller.calls[delete_index][0], "/connections/owned%2Fid")

    def test_ordinary_apply_keeps_connections_and_session_restore_closes_historical_outbound(self):
        snapshot = routing.session_snapshot(self.settings, self.store.directory)
        self.save([sample_rule()])
        self.apply()
        self.controller.connections = [self.managed_connection("old-openai")]
        self.save([sample_rule(outboundName="Node A")])
        self.apply()
        self.controller.connections.append(self.managed_connection("new-node", outbound="Node A"))
        self.assertFalse(any(method == "DELETE" for _, method, _ in self.controller.calls))
        result = routing.restore_session(snapshot, self.settings, self.store.directory)
        self.assertEqual(result["closedConnections"], 2)
        self.assertEqual(self.controller.connections, [])

    def test_original_equivalent_process_rule_connection_is_preserved(self):
        path = sample_rule()["processPaths"][0]
        self.controller.source_text = SOURCE.replace("  - MATCH,DIRECT", "  - " + json.dumps("PROCESS-PATH," + path + ",OpenAI") + "\n  - MATCH,DIRECT")
        snapshot = routing.session_snapshot(self.settings, self.store.directory)
        self.save([sample_rule()])
        self.apply()
        self.controller.connections = [self.managed_connection("original-process")]
        result = routing.restore_session(snapshot, self.settings, self.store.directory)
        self.assertEqual(result["closedConnections"], 0)
        self.assertEqual([item["id"] for item in self.controller.connections], ["original-process"])

    def test_connection_without_runtime_rule_evidence_is_preserved(self):
        snapshot = routing.session_snapshot(self.settings, self.store.directory)
        self.save([sample_rule()])
        self.apply()
        self.controller.connections = [self.managed_connection()]
        saved = self.store.read(routing.RUNTIME_FILE)
        saved["ownedExpectedRules"] = []
        self.store.write(routing.RUNTIME_FILE, saved)
        routing.restore_session(snapshot, self.settings, self.store.directory)
        self.assertEqual(len(self.controller.connections), 1)

    def test_managed_connection_close_failure_keeps_recovery_retryable(self):
        snapshot = routing.session_snapshot(self.settings, self.store.directory)
        self.save([sample_rule()])
        self.apply()
        self.controller.connections = [self.managed_connection()]
        self.controller.reject_deletes = 1
        with self.assertRaises(routing.RoutingError):
            routing.restore_session(snapshot, self.settings, self.store.directory)
        self.assertTrue(self.store.read(routing.STATE_FILE)["suspended"])
        self.assertTrue(self.store.read(routing.RUNTIME_FILE)["ownedExpectedRules"])
        self.assertEqual(routing.restore_session(snapshot, self.settings, self.store.directory)["closedConnections"], 1)

    def test_session_restore_closes_managed_connection_after_ordinary_reset(self):
        snapshot = routing.session_snapshot(self.settings, self.store.directory)
        self.save([sample_rule()])
        self.apply()
        self.controller.connections = [self.managed_connection()]
        routing.dispatch("routing-reset", {}, self.store.directory, self.settings)
        self.assertEqual(len(self.controller.connections), 1)
        self.assertEqual(routing.restore_session(snapshot, self.settings, self.store.directory)["closedConnections"], 1)


class RelayOwnershipTests(unittest.TestCase):
    def setUp(self):
        self.record = {"pid": 987654, "start": "original start", "path": "/private/data/NetworkProxyRelay"}

    def test_reused_pid_is_never_signalled(self):
        with patch.object(routing, "relay_process_identity", return_value={"start": "different start", "path": self.record["path"]}), \
                patch.object(routing.os, "kill") as signal_process:
            routing.stop_relay(self.record)
        signal_process.assert_not_called()

    def test_same_start_with_different_executable_is_never_signalled(self):
        with patch.object(routing, "relay_process_identity", return_value={"start": self.record["start"], "path": "/usr/bin/other"}), \
                patch.object(routing.os, "kill") as signal_process:
            routing.stop_relay(self.record)
        signal_process.assert_not_called()

    def test_only_identified_owned_process_gets_sigterm(self):
        with patch.object(routing, "relay_process_identity", return_value={"start": self.record["start"], "path": self.record["path"]}), \
                patch.object(routing, "relay_matches", return_value=False), patch.object(routing.os, "kill") as signal_process:
            routing.stop_relay(self.record)
        signal_process.assert_called_once_with(self.record["pid"], routing.signal.SIGTERM)

    def test_missing_identity_for_live_pid_keeps_recovery_record(self):
        with tempfile.TemporaryDirectory() as directory:
            store = routing.Storage(directory)
            store.write(routing.RELAY_STATE_FILE, [self.record])
            with patch.object(routing, "relay_process_identity", return_value={"start": "", "path": ""}), \
                    patch.object(routing.os, "kill", return_value=None) as signal_process:
                with self.assertRaisesRegex(routing.RoutingError, "清理尚未完成"):
                    routing.stop_relays(store)
            self.assertEqual(store.read(routing.RELAY_STATE_FILE), [self.record])
            signal_process.assert_called_once_with(self.record["pid"], 0)


if __name__ == "__main__":
    unittest.main()
