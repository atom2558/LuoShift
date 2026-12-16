import os
from pathlib import Path
import plistlib
import tempfile
import unittest
from unittest.mock import patch

import ghostty_adapter as adapter


class GhosttyAdapterTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.app = Path(self.temp.name) / "Ghostty.app"
        contents = self.app / "Contents"
        contents.mkdir(parents=True)
        (contents / "Info.plist").write_bytes(plistlib.dumps({
            "CFBundleIdentifier": adapter.BUNDLE_ID,
            "CFBundleExecutable": "ghostty",
        }))

    def plan(self, **kwargs):
        return adapter.launch_plan(self.app, **kwargs)

    def test_mixed_listener_sets_upper_and_lower_case_variables(self):
        plan = self.plan(http_port=18990, socks_port=18990)
        self.assertEqual(plan["env"]["HTTP_PROXY"], "http://127.0.0.1:18990")
        self.assertEqual(plan["env"]["HTTPS_PROXY"], plan["env"]["HTTP_PROXY"])
        self.assertEqual(plan["env"]["ALL_PROXY"], "socks5h://127.0.0.1:18990")
        for key in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY"):
            self.assertEqual(plan["env"][key], plan["env"][key.lower()])

    def test_separate_proxy_ports_are_supported(self):
        plan = self.plan(http_port=6152, socks_port=6153)
        self.assertEqual(plan["env"]["HTTP_PROXY"], "http://127.0.0.1:6152")
        self.assertEqual(plan["env"]["ALL_PROXY"], "socks5h://127.0.0.1:6153")

    def test_http_only_uses_http_for_all_proxy(self):
        plan = self.plan(http_port=8080)
        self.assertEqual(plan["env"]["ALL_PROXY"], "http://127.0.0.1:8080")

    def test_socks_only_removes_inherited_http_variables(self):
        plan = self.plan(socks_port=1080)
        self.assertEqual(plan["env"]["HTTP_PROXY"], "")
        self.assertIn("--env=HTTPS_PROXY=", plan["argv"])
        self.assertEqual(plan["env"]["ALL_PROXY"], "socks5h://127.0.0.1:1080")

    def test_ipv6_loopback_has_url_brackets(self):
        plan = self.plan(host="::1", http_port=8080)
        self.assertEqual(plan["env"]["HTTP_PROXY"], "http://[::1]:8080")

    def test_no_proxy_list_is_normalized_and_deduplicated(self):
        plan = self.plan(http_port=8080, no_proxy=["localhost", " 198.51.100.41 ", "localhost"])
        self.assertEqual(plan["env"]["NO_PROXY"], "localhost,198.51.100.41")

    def test_empty_no_proxy_clears_the_inherited_value(self):
        plan = self.plan(http_port=8080, no_proxy="")
        self.assertEqual(plan["env"]["NO_PROXY"], "")

    def test_argv_opens_separate_instance_and_keeps_shell_configuration(self):
        plan = self.plan(http_port=8080)
        self.assertEqual(plan["argv"][:5], ["/usr/bin/open", "-n", "-a", str(self.app.resolve()), "--args"])
        self.assertNotIn("-e", plan["argv"])
        self.assertFalse(any(arg.startswith("--command=") for arg in plan["argv"]))

    def test_plan_does_not_change_process_environment_or_launch_anything(self):
        original = dict(os.environ)
        with patch.object(adapter.subprocess, "run") as run:
            self.plan(http_port=8080)
        self.assertEqual(dict(os.environ), original)
        run.assert_not_called()

    def test_dry_run_does_not_launch(self):
        with patch.object(adapter.subprocess, "run") as run:
            result = adapter.launch(self.app, http_port=8080, dry_run=True)
        self.assertFalse(result["launchRequested"])
        run.assert_not_called()

    def test_launch_submits_argv_without_shell_or_global_environment(self):
        with patch.object(adapter.subprocess, "run") as run:
            run.return_value.returncode = 0
            result = adapter.launch(self.app, http_port=8080)
        self.assertTrue(result["launchRequested"])
        self.assertNotIn("shell", run.call_args.kwargs)
        self.assertNotIn("env", run.call_args.kwargs)
        self.assertEqual(run.call_args.args[0], result["argv"])

    def test_launch_error_is_reported(self):
        with patch.object(adapter.subprocess, "run") as run:
            run.return_value.returncode = 1
            run.return_value.stderr = "launch failed"
            with self.assertRaisesRegex(adapter.GhosttyError, "launch failed"):
                adapter.launch(self.app, http_port=8080)

    def test_zero_ports_are_rejected(self):
        with self.assertRaises(adapter.GhosttyError):
            self.plan()

    def test_bad_port_and_remote_host_are_rejected(self):
        with self.assertRaises(adapter.GhosttyError):
            self.plan(http_port=65536)
        with self.assertRaises(adapter.GhosttyError):
            self.plan(host="example.com", http_port=8080)

    def test_wrong_bundle_is_rejected(self):
        (self.app / "Contents/Info.plist").write_bytes(plistlib.dumps({"CFBundleIdentifier": "example.other"}))
        with self.assertRaises(adapter.GhosttyError):
            self.plan(http_port=8080)

    def test_metacharacters_in_no_proxy_remain_literal_arguments(self):
        value = "localhost,$(touch /tmp/should-not-run)"
        plan = self.plan(http_port=8080, no_proxy=value)
        self.assertIn("--env=NO_PROXY=" + value, plan["argv"])


if __name__ == "__main__":
    unittest.main()
