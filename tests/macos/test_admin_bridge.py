"""Private admin IPC with simulated results only. No network queries or real authorization."""
from contextlib import contextmanager
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

import engine_text
import network_scenes as engine


TOKEN = "a" * 32
COMMANDS = [["/usr/sbin/networksetup", "-ordernetworkservices", "Wi-Fi", "工位网卡"]]


def acknowledgement(status, number=1):
    return (json.dumps({"admin": TOKEN + "." + str(number), "status": status}) + "\n").encode()


class AdminBridgeTests(unittest.TestCase):
    @contextmanager
    def bridge(self, replies, writer=None):
        pipe = writer or io.BytesIO()
        bridge = engine.AdminBridge(TOKEN, io.BytesIO(replies), pipe)
        with tempfile.TemporaryDirectory() as folder, patch.object(engine, "ADMIN_BRIDGE", bridge), \
                patch.object(engine, "operation_process_identity", return_value={}), \
                patch.object(engine.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, "", "")) as legacy:
            yield engine.Store(folder), pipe, legacy

    def test_no_commands_never_ask_for_permission(self):
        with self.bridge(b"") as (store, pipe, legacy), store.locked("apply"):
            engine.admin([])
            self.assertFalse(pipe.getvalue())
            self.assertNotIn("systemWritePending", store.read("operation.json"))
            legacy.assert_not_called()

    def test_multiple_batches_use_same_pipe_with_unique_acknowledgements(self):
        with self.bridge(acknowledgement("applied") + acknowledgement("applied", 2)) as (store, pipe, legacy):
            with store.locked("apply"):
                engine.admin(COMMANDS)
                engine.admin(COMMANDS)
                self.assertFalse(store.read("operation.json")["systemWritePending"])
            self.assertIsNone(store.read("operation.json"))
            packets = [json.loads(line) for line in pipe.getvalue().splitlines()]
            self.assertEqual(packets, [{"admin": TOKEN + "." + str(n), "commands": COMMANDS} for n in (1, 2)])
            legacy.assert_not_called()

    def test_unavailable_before_dispatch_retains_manual_approval(self):
        with self.bridge(acknowledgement("unavailable")) as (store, pipe, legacy), store.locked("apply"):
            engine.admin(COMMANDS)
            self.assertFalse(store.read("operation.json")["systemWritePending"])
            legacy.assert_called_once()
            self.assertEqual(legacy.call_args.args[0], ["/usr/bin/osascript", "-"])
            self.assertIn("with administrator privileges", legacy.call_args.kwargs["input"])

    def test_cancelling_manual_fallback_prevents_repeated_prompt(self):
        for code in ("-128", "-60006"):
            with self.bridge(acknowledgement("unavailable")) as (store, pipe, legacy), store.locked("apply"):
                legacy.return_value = subprocess.CompletedProcess([], 1, "", code)
                for _ in range(2):
                    with self.assertRaisesRegex(engine.SceneError, "取消"):
                        engine.admin(COMMANDS)
                self.assertFalse(store.read("operation.json")["systemWritePending"])
                self.assertEqual(len(pipe.getvalue().splitlines()), 1)
                legacy.assert_called_once()

    def test_cancellation_and_rejection_never_ask_again_during_rollback(self):
        for status in ["cancelled", "rejected"]:
            with self.subTest(status=status), self.bridge(acknowledgement(status)) as (store, pipe, legacy):
                with store.locked("apply"):
                    for _ in range(2):
                        with self.assertRaisesRegex(engine.SceneError, "取消|拒绝"):
                            engine.admin(COMMANDS)
                    self.assertFalse(store.read("operation.json")["systemWritePending"])
                    self.assertEqual(len(pipe.getvalue().splitlines()), 1)
                self.assertIsNone(store.read("operation.json"))
                legacy.assert_not_called()

    def test_failed_batch_may_rollback_but_never_downgrades_to_a_prompt(self):
        for status in ("applied", "failed"):
            with self.bridge(acknowledgement(status) + acknowledgement("unavailable", 2)) as (store, pipe, legacy):
                with store.locked("restore"):
                    if status == "failed":
                        with self.assertRaisesRegex(engine.SceneError, "失败"):
                            engine.admin(COMMANDS)
                    else:
                        engine.admin(COMMANDS)
                    with self.assertRaisesRegex(engine.SceneError, "失败"):
                        engine.admin(COMMANDS)
                legacy.assert_not_called()

    def test_uncertain_result_keeps_journal_and_prevents_another_write(self):
        for answer in (b"", b"oops\n", b"{}\n", acknowledgement("uncertain"), acknowledgement("unknown"),
                       acknowledgement("applied", 2), acknowledgement("unavailable")[:-1], b"x"*257 + b"\n",
                       json.dumps({"admin": TOKEN + ".1", "status": "applied", "extra": 1}).encode() + b"\n"):
            with self.subTest(reply=answer[:80]), self.bridge(answer) as (store, pipe, legacy):
                with store.locked("apply"):
                    for _ in range(2):
                        with self.assertRaisesRegex(engine.SceneError, "无法确认"):
                            engine.admin(COMMANDS)
                self.assertEqual(len(pipe.getvalue().splitlines()), 1)
                self.assertTrue(store.read("operation.json")["systemWritePending"])
                with self.assertRaisesRegex(engine.SceneError, "待核验"), store.locked("restore"):
                    self.fail("recovery must not overwrite a pending operation")
                legacy.assert_not_called()

    def test_broken_pipe_does_not_retry_or_discard_pending_write(self):
        class BrokenPipe(io.BytesIO):
            def flush(self):
                raise BrokenPipeError()
        with self.bridge(b"", BrokenPipe()) as (store, pipe, legacy):
            with store.locked("apply"), self.assertRaisesRegex(engine.SceneError, "无法确认"):
                engine.admin(COMMANDS)
            self.assertTrue(store.read("operation.json")["systemWritePending"])
            legacy.assert_not_called()

    def test_rejects_oversized_and_invalid_rows_before_first_submission(self):
        for cmds in ([[]], [[""]], [["x", "a\x00b"]], COMMANDS * 1025, [["a" * (1024 * 1024)]]):
            with self.bridge(b"") as (store, pipe, legacy), store.locked("apply"):
                with self.assertRaisesRegex(engine.SceneError, "拒绝"):
                    engine.admin(cmds)
                self.assertNotIn("systemWritePending", store.read("operation.json"))
                self.assertFalse(pipe.getvalue())
                legacy.assert_not_called()

    def test_bridge_errors_available_in_all_locales(self):
        for message in (engine.AdminBridge.ERROR, engine.AdminBridge.CANCELLED,
                        engine.AdminBridge.DENIED, engine.AdminBridge.UNCERTAIN):
            for lang in ("en", "ja", "zh-Hant"):
                self.assertNotEqual(engine_text.localized_response({"error":message}, lang)["error"], message)

    def test_real_process_command_input_does_not_leak_marker_to_subprocesses(self):
        script = '''import json, os, network_scenes as engine
def dispatch(command, payload, store):
    assert "LUOSHU_ADMIN_BRIDGE" not in os.environ
    assert payload == {"message": "example"}
    if command == "apply":
        engine.admin([["/usr/sbin/networksetup", "-ordernetworkservices", "Wi-Fi", "工位网卡"]])
    else:
        assert engine.ADMIN_BRIDGE is None
    return {"verified": True}
def deny_real_command(*args, **kwargs):
    raise AssertionError("unexpected external command")
engine.dispatch = dispatch
engine.subprocess.run = deny_real_command
engine.main()
'''
        for command in ("apply", "inspect", "save", "plan", "probe-worker", "recovery-status"):
            with self.subTest(command=command):
                request = json.dumps({"message":"example"}).encode() + b"\n"
                if command == "apply":
                    request += acknowledgement("applied")
                process = subprocess.run([sys.executable, "-B", "-c", script, command],
                    input=request, cwd=Path(engine.__file__).parent, check=True, capture_output=True, timeout=10,
                    env={**os.environ, "LUOSHU_ADMIN_BRIDGE": TOKEN})
                response = [json.loads(s) for s in process.stdout.splitlines()]
                self.assertEqual(response[-1], {"ok": True, "verified": True})
                expected = [{"admin":TOKEN + ".1", "commands":COMMANDS}] if command == "apply" else []
                self.assertEqual(response[:-1], expected)


if __name__ == "__main__":
    unittest.main()
