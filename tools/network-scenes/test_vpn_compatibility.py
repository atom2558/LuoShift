"""Offline VPN compatibility fixtures. No installed clients or network connections needed."""
import copy
import io
import tempfile
import unittest
from unittest.mock import MagicMock, patch

import engine_text
import network_scenes as engine
from test_network_scenes import state_fixture, COMPANY

ADDRESS = "192.0.2.55"
EXTERNAL = "external:" + ADDRESS
TARGET = "198.51.100.77"
BINDING = {"id": EXTERNAL, "interface": "utun7"}


def adapter(name="utun7", address=ADDRESS, flags="UP,POINTOPOINT,RUNNING,MULTICAST"):
    return f"{name}: flags=8051<{flags}> mtu 1400\n\tinet {address} --> 192.0.2.1 netmask 0xffffffff\n"


class VPNCompatibility(unittest.TestCase):
    def setUp(self):
        self.state = state_fixture()
        self.state["externalTunnels"] = engine.parse_external_tunnels(adapter())
        self.profile = engine.profile_template("Office", self.state)
        self.profile.update(vpnBindings={"company_vpn": EXTERNAL}, companyRoute=True, companyHost=TARGET)
        self.route = patch.object(engine, "effective_route", return_value={"interface": "utun7"}).start()
        self.addCleanup(patch.stopall)

    def test_active_point_to_point_adapters_only(self):
        for device in ("utun12", "ppp0", "tun1", "ipsec4"):
            self.assertEqual(engine.parse_external_tunnels(adapter(device))[0]["interface"], device)
        for output in (adapter("en0"), adapter("bridge0"), adapter("utun0", flags="RUNNING"),
                       adapter(address="127.0.0.1"), adapter(address="169.254.1.1"),
                       adapter(address="::1"), adapter(address="0.0.0.0")):
            self.assertEqual(engine.parse_external_tunnels(output), [])

    def test_duplicate_ip_cannot_choose_between_graphically_identical_tunnels(self):
        self.assertEqual(engine.parse_external_tunnels(adapter()+adapter("utun15")), [])
        self.state["externalTunnels"] *= 2
        with self.assertRaisesRegex(engine.SceneError, "唯一"):
            engine.plan(self.profile, self.state)
        self.route.assert_not_called()

    def test_tunnel_enumeration_failure_does_not_block_other_profiles(self):
        with patch.object(engine, "run", side_effect=engine.SceneError("offline")):
            self.assertEqual(engine.external_tunnels(), [])

    def test_read_only_tunnel_never_owns_route_or_starts_client(self):
        self.profile["companyExtraHosts"] = ["portal.example.test"]
        with patch.object(engine, "resolve_route_host", return_value=["198.51.100.8", TARGET]), \
                patch.object(engine, "vpn_ipv4_state") as read, patch.object(engine, "switch_vpn") as change:
            result = engine.plan(self.profile, self.state)
            target = result["target"]
            self.assertEqual(target["externalRoute"]["hosts"], [TARGET, "198.51.100.8"])
            self.assertEqual(target["managedScopes"], [])
            self.assertFalse(target["extraRoutes"])
            self.assertFalse(result["changes"])
            self.assertEqual(engine.managed_vpns(target), {})
            read.assert_not_called()
            change.assert_not_called()

    def test_previous_owned_route_is_not_treated_as_client_route(self):
        with self.assertRaisesRegex(engine.SceneError, "受管路由"):
            engine.plan(self.profile, self.state, {TARGET: {"scope": "company"}})

    def test_disconnected_or_mismatched_is_rejected(self):
        self.route.return_value = {"interface": "en0"}
        with self.assertRaisesRegex(engine.SceneError, "目标未通过"):
            engine.plan(self.profile, self.state)
        self.state["externalTunnels"] = []
        with self.assertRaisesRegex(engine.SceneError, "唯一"):
            engine.plan(self.profile, self.state)

    def test_transition_after_preview_prevents_writes(self):
        target = engine.desired_state(self.profile, self.state)
        self.state["externalTunnels"] = engine.parse_external_tunnels(adapter("utun9"))
        with patch.object(engine, "inspect", return_value=self.state), patch.object(engine, "switch_vpn") as change, \
                patch.object(engine, "admin") as admin, self.assertRaisesRegex(engine.SceneError, "唯一"):
            engine.apply_target(target)
        change.assert_not_called()
        admin.assert_not_called()

    def test_route_changed_by_another_client_after_apply_is_detected(self):
        target = engine.desired_state(self.profile, self.state)
        self.route.return_value = {"interface": "utun8"}
        with patch.object(engine, "inspect", return_value=self.state), self.assertRaisesRegex(engine.SceneError, "目标未通过"):
            engine.verify(target)

    def test_keep_vpn_may_be_in_transition_and_never_gets_switched(self):
        self.state["vpns"][0]["status"] = "Connecting"
        target = engine.desired_state(self.profile, self.state)
        before = engine.snapshot(target, self.state)
        self.assertEqual(engine.managed_vpns(before), {})
        with patch.object(engine, "inspect", return_value=self.state), patch.object(engine, "switch_vpn") as change, \
                patch.object(engine, "admin"), patch.object(engine.time, "sleep"), patch.object(engine, "vpn_status") as query:
            engine.apply_target(target)
            engine.apply_target(before)
            change.assert_not_called()
            query.assert_not_called()

    def test_binding_is_not_a_permission_to_switch_a_system_service(self):
        self.profile["vpns"][COMPANY] = "on"
        target = engine.desired_state(self.profile, self.state)
        self.assertEqual(engine.managed_vpns(target), {COMPANY: True})
        self.assertEqual(engine.managed_vpns(engine.snapshot(target, self.state)), {COMPANY: False})
        self.assertNotIn(EXTERNAL, target["vpns"])

    def test_missing_dependency_skips_dns_and_probe(self):
        self.profile.update(checks={"office": {"url": "https://portal.example.test", "dependency": "company_vpn"}})
        self.state["externalTunnels"] = []
        with patch.object(engine, "probe_one") as probe, patch.object(engine.socket, "gethostbyname") as dns:
            self.assertTrue(engine.probe(self.profile, self.state)[0]["skipped"])
            probe.assert_not_called()
            dns.assert_not_called()

    def test_wrong_route_or_recycled_interface_never_opens_a_socket(self):
        for route, device in [("en0", "utun7"), ("utun7", "utun10")]:
            self.route.return_value = {"interface": route}
            with patch.object(engine, "external_tunnels", return_value=engine.parse_external_tunnels(adapter(device))), \
                    patch.object(engine.socket, "create_connection") as connect:
                result = engine.probe_one_direct(("service", "https://" + TARGET, BINDING))
                self.assertTrue(result["skipped"])
                connect.assert_not_called()

    def test_external_check_pins_local_address_after_route_check(self):
        sock = MagicMock()
        sock.makefile.return_value = io.BytesIO(b"HTTP/1.1 200 OK\r\nConnection: close\r\n\r\n")
        with patch.object(engine, "external_tunnels", return_value=self.state["externalTunnels"]), \
                patch.object(engine.socket, "create_connection", return_value=sock) as connect:
            result = engine.probe_one_direct(("service", "http://" + TARGET, BINDING))
            self.assertTrue(result["reachable"])
            connect.assert_called_once_with((TARGET, 80), timeout=4, source_address=(ADDRESS, 0))

    def test_secondary_tunnel_dependency_survives_worker_boundary(self):
        self.profile["vpnBindings"] = {"anheng_vpn": EXTERNAL}
        self.profile.update(checks={"vpn": {"url": "https://" + TARGET, "dependency": "anheng_vpn"}})
        observed = {}
        with patch.object(engine, "probe_one", return_value={"name": "vpn"}) as probe:
            engine.probe(self.profile, self.state, observed)
            self.assertEqual(probe.call_args.args[0][2], BINDING)
            self.assertEqual(observed["observedExternalTunnels"], self.state["externalTunnels"])
        with tempfile.TemporaryDirectory() as folder, patch.object(engine, "probe_one_direct") as direct:
            engine.dispatch("probe-worker", {"name":"vpn", "url":"https://" + TARGET, "external":BINDING}, engine.Store(folder))
            self.assertEqual(direct.call_args.args[0][2], BINDING)

    def test_localized_notices_and_original_keys(self):
        saved = copy.deepcopy(self.profile)
        for msg in (engine.EXTERNAL_VERIFIED, engine.EXTERNAL_MISMATCH, engine.EXTERNAL_MISSING):
            for lang in ("en", "ja", "zh-Hant"):
                result = engine_text.localized_response({"notice": msg, "profiles": [self.profile]}, lang)
                self.assertNotEqual(result["notice"], msg)
                self.assertEqual(result["profiles"][0], saved)
