import copy
import itertools
import json
from pathlib import Path
import socket
import struct
import tempfile
import unittest
from unittest.mock import patch
import uuid

import app_routing
import network_dns as dns
import network_scenes as scenes


class FakeEngine:
    Store = scenes.Store
    CLIENT_SETTINGS = scenes.DEFAULT_CLIENT_SETTINGS

    def __init__(self, store):
        self.store = store
        self.keys = {}
        self.calls = []
        self.fail_start = False
        self.fail_status = False

    def admin(self, commands):
        self.calls.append(commands)
        for command in commands:
            if command[1] != "--start":
                raise AssertionError(command)
            lease, ready = Path(command[2]), Path(command[3])
            record = json.loads(lease.read_text())
            assert record in self.store.read(dns.JOURNAL)["leases"]
            assert lease.stat().st_mode & 0o777 == 0o600
            self.keys[record["key"]] = (lease, record)
            ready.write_text(json.dumps({"id": record["id"], "key": record["key"], "pid": 999999, "status": "ready"}))
            if self.fail_start:
                raise scenes.SceneError("test DNS startup failed")

    def run(self, command, check=True):
        if command[1] == "--status":
            if self.fail_status:
                return "invalid status"
            key = command[2]
            if key in self.keys and not self.keys[key][0].exists():
                self.keys.pop(key)
            return json.dumps({"present": key in self.keys})
        if command[:2] == ["/usr/sbin/scutil", "--dns"]:
            blocks = []
            for _, record in self.keys.values():
                for domain in record["domains"]:
                    blocks.append("resolver #1\n  domain : {}\n  nameserver[0] : {}\n  port : {}\n".format(
                        domain, record["endpoint"]["host"], record["endpoint"]["port"]))
            return "\n".join(blocks)
        if command[0] == "/bin/ps":
            return ""
        raise AssertionError(command)


class DNSLeaseTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.store = scenes.Store(temporary.name)
        self.engine = FakeEngine(self.store)
        self.endpoint = {"host": "127.0.0.1", "port": 23453}
        identifier = str(uuid.uuid4())
        self.session = {"id": identifier, "status": "dirty", "managerPID": 1234,
                        "managerStart": "test start", "appBundle": "/Applications/络枢.app"}
        self.store.write("session.json", self.session)
        marker = self.store.directory / "recovery" / identifier / "ready"
        marker.parent.mkdir(parents=True)
        marker.write_text("5678")
        helper = self.store.directory / "LuoshuDNS"
        helper.touch()
        for target, value in (("HELPER", helper),):
            patcher = patch.object(dns, target, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        listener = patch.object(dns, "listener_ready")
        listener.start()
        self.addCleanup(listener.stop)
        clock = patch.object(dns.time, "monotonic", side_effect=itertools.count(1, 0.2))
        clock.start()
        self.addCleanup(clock.stop)
        sleeping = patch.object(dns.time, "sleep")
        sleeping.start()
        self.addCleanup(sleeping.stop)

    def test_start_journals_before_authorization_and_records_ready_lease(self):
        dns.sync(self.engine, self.store, self.endpoint)
        journal = self.store.read(dns.JOURNAL)
        self.assertEqual(journal["status"], "applied")
        self.assertEqual(dns.snapshot(self.store), self.endpoint)
        self.assertEqual(len(journal["leases"]), 1)
        self.assertEqual(len(self.engine.keys), 1)
        self.assertEqual(journal["leases"][0]["domains"], ["chatgpt.com", "openai.com"])
        self.assertEqual((self.store.directory / dns.JOURNAL).stat().st_mode & 0o777, 0o600)

    def test_unchanged_lease_does_not_request_authorization_again(self):
        dns.sync(self.engine, self.store, self.endpoint)
        original = self.store.read(dns.JOURNAL)
        dns.sync(self.engine, self.store, self.endpoint)
        self.assertEqual(len(self.engine.calls), 1)
        self.assertEqual(self.store.read(dns.JOURNAL), original)

    def test_stop_removes_only_lease_and_requires_no_authorization(self):
        dns.sync(self.engine, self.store, self.endpoint)
        record = self.store.read(dns.JOURNAL)["leases"][0]
        lease, ready = dns.lease_paths(self.store, record)
        dns.sync(self.engine, self.store, None)
        self.assertFalse(lease.exists())
        self.assertFalse(ready.exists())
        self.assertFalse(self.engine.keys)
        self.assertEqual(len(self.engine.calls), 1)
        self.assertIsNone(dns.snapshot(self.store))

    def test_endpoint_change_stops_previous_key_and_uses_new_unique_key(self):
        dns.sync(self.engine, self.store, self.endpoint)
        previous = self.store.read(dns.JOURNAL)["leases"][0]
        updated = {**self.endpoint, "port": 23554}
        dns.sync(self.engine, self.store, updated)
        current = self.store.read(dns.JOURNAL)["leases"][0]
        self.assertNotEqual(previous["key"], current["key"])
        self.assertNotIn(previous["key"], self.engine.keys)
        self.assertEqual(current["endpoint"], updated)

    def test_partial_startup_keeps_recoverable_lease_and_can_be_cleaned(self):
        self.engine.fail_start = True
        with self.assertRaisesRegex(scenes.SceneError, "startup failed"):
            dns.sync(self.engine, self.store, self.endpoint)
        self.assertEqual(self.store.read(dns.JOURNAL)["status"], "pending")
        self.assertTrue(self.engine.keys)
        dns.sync(self.engine, self.store, None)
        self.assertFalse(self.engine.keys)

    def test_modified_lease_is_preserved_and_recovery_remains_pending(self):
        dns.sync(self.engine, self.store, self.endpoint)
        record = self.store.read(dns.JOURNAL)["leases"][0]
        lease, _ = dns.lease_paths(self.store, record)
        lease.write_text('{"manual": true}')
        with self.assertRaisesRegex(dns.DNSError, "人工"):
            dns.sync(self.engine, self.store, None)
        self.assertTrue(lease.exists())
        self.assertEqual(self.store.read(dns.JOURNAL)["status"], "pending")

    def test_invalid_status_preserves_recovery_journal(self):
        dns.sync(self.engine, self.store, self.endpoint)
        self.engine.fail_status = True
        with self.assertRaises(dns.DNSError):
            dns.sync(self.engine, self.store, None)
        self.assertTrue(self.store.read(dns.JOURNAL)["leases"])

    def test_start_requires_registered_dirty_session_and_guard(self):
        self.session["status"] = "ready"
        self.store.write("session.json", self.session)
        with self.assertRaisesRegex(dns.DNSError, "恢复守护"):
            dns.sync(self.engine, self.store, self.endpoint)
        self.assertFalse(self.engine.calls)

    def test_old_state_without_dns_journal_is_noop(self):
        with patch.object(dns, "HELPER", Path("/missing/helper")):
            dns.sync(self.engine, self.store, None)
        self.assertFalse(self.engine.calls)
        self.assertFalse((self.store.directory / dns.JOURNAL).exists())

    def test_invalid_record_cannot_redirect_cleanup_outside_the_session(self):
        record = {"id": "../../outside", "sessionID": self.session["id"], "key": "unowned"}
        with self.assertRaises(dns.DNSError):
            dns.lease_paths(self.store, record)

    def test_scutil_default_dns_port_is_accepted_when_port_field_is_absent(self):
        output = "resolver #1\n  domain : chatgpt.com\n  nameserver[0] : 127.0.0.1\n" + \
                 "resolver #2\n  domain : openai.com\n  nameserver[0] : 127.0.0.1\n"
        with patch.object(self.engine, "run", return_value=output):
            dns.wait_for_resolvers(self.engine, {"host": "127.0.0.1", "port": 53})

    def test_reconcile_without_a_lease_does_not_contact_the_controller(self):
        with patch.object(app_routing, "Controller") as controller:
            self.assertFalse(dns.reconcile(self.engine, self.store)["changed"])
            controller.assert_not_called()

    def test_external_tun_disable_cleans_the_live_lease_without_authorization(self):
        dns.sync(self.engine, self.store, self.endpoint)
        with patch.object(app_routing, "Controller") as controller:
            controller.return_value.request.return_value = {"tun": {"enable": False}}
            result = dns.reconcile(self.engine, self.store)
        self.assertTrue(result["changed"])
        self.assertFalse(self.engine.keys)
        self.assertIsNone(dns.snapshot(self.store))
        self.assertEqual(len(self.engine.calls), 1)

    def test_external_tun_remains_enabled_without_changing_the_lease(self):
        dns.sync(self.engine, self.store, self.endpoint)
        original = self.store.read(dns.JOURNAL)
        with patch.object(app_routing, "Controller") as controller:
            controller.return_value.request.return_value = {"tun": {"enable": True}}
            self.assertFalse(dns.reconcile(self.engine, self.store)["changed"])
        self.assertEqual(self.store.read(dns.JOURNAL), original)
        self.assertEqual(len(self.engine.calls), 1)

    def test_unreadable_controller_keeps_the_lease_and_returns_a_notice(self):
        dns.sync(self.engine, self.store, self.endpoint)
        original = self.store.read(dns.JOURNAL)
        with patch.object(app_routing, "Controller", side_effect=app_routing.RoutingError("unavailable")):
            result = dns.reconcile(self.engine, self.store)
        self.assertFalse(result["changed"])
        self.assertTrue(result["notice"])
        self.assertEqual(self.store.read(dns.JOURNAL), original)

    def test_missing_or_untyped_tun_state_does_not_trigger_cleanup(self):
        dns.sync(self.engine, self.store, self.endpoint)
        original = self.store.read(dns.JOURNAL)
        for runtime in ({}, None, {"tun": {}}, {"tun": {"enable": "false"}}):
            with self.subTest(runtime=runtime), patch.object(app_routing, "Controller") as controller:
                controller.return_value.request.return_value = runtime
                result = dns.reconcile(self.engine, self.store)
                self.assertFalse(result["changed"])
                self.assertTrue(result["notice"])
        self.assertEqual(self.store.read(dns.JOURNAL), original)


class DNSEndpointTests(unittest.TestCase):
    def test_endpoint_uses_dynamic_yaml_listen_port(self):
        source = 'dns:\n  enable: true\n  listen: "127.0.0.1:34567"\n'
        with patch.object(app_routing, "Controller") as controller, patch.object(dns, "listener_ready") as ready:
            controller.return_value.source.return_value = source
            self.assertEqual(dns.dns_endpoint({"provider": "flclash"}), {"host": "127.0.0.1", "port": 34567})
            ready.assert_called_once_with({"host": "127.0.0.1", "port": 34567})

    def test_endpoint_uses_json_loopback_equivalent_of_wildcard_listen(self):
        source = json.dumps({"dns": {"enable": True, "listen": "0.0.0.0:34567"}})
        with patch.object(app_routing, "Controller") as controller, patch.object(dns, "listener_ready"):
            controller.return_value.source.return_value = source
            self.assertEqual(dns.dns_endpoint({}), {"host": "127.0.0.1", "port": 34567})

    def test_disabled_or_remote_dns_is_rejected(self):
        for config in ({"enable": False, "listen": "127.0.0.1:23453"},
                       {"enable": True, "listen": "192.0.2.5:23453"}):
            with self.subTest(config=config), patch.object(app_routing, "Controller") as controller:
                controller.return_value.source.return_value = json.dumps({"dns": config})
                with self.assertRaises(dns.DNSError):
                    dns.dns_endpoint({})

    def test_listener_failure_is_reported(self):
        with patch.object(dns.socket, "socket") as sock:
            sock.return_value.__enter__.return_value.recv.side_effect = socket.timeout("test timeout")
            with self.assertRaisesRegex(dns.DNSError, "本机 DNS 未响应"):
                dns.listener_ready({"host": "127.0.0.1", "port": 23453})

    def test_listener_validates_matching_response(self):
        with patch.object(dns.os, "urandom", return_value=b"\x12\x34"), patch.object(dns.socket, "socket") as sock:
            sock.return_value.__enter__.return_value.recv.return_value = b"\x12\x34" + struct.pack("!HHHHH", 0x8180, 1, 1, 0, 0)
            dns.listener_ready({"host": "127.0.0.1", "port": 23453})


if __name__ == "__main__":
    unittest.main()
