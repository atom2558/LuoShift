"""The engine language boundary must not change commands, identifiers, files or plan tokens."""
import json
from pathlib import Path
import os
import subprocess
import sys
import tempfile
import unittest

import engine_text as text


class EngineLanguageTests(unittest.TestCase):
    def test_catalog(self):
        for key, row in text.CATALOG.items():
            self.assertEqual(len(row), 3)
            for translation in row:
                self.assertTrue(translation.strip())
                self.assertEqual(translation.count("{}"), key.count("{}"), key)

    def test_plan_keeps_identifiers(self):
        response = {"message": "场景设置已核对。业务服务有响应 2/3。其中 1 项证书待核验。",
                    "changes": ["连接 关闭", "个人网络 系统代理\n关闭手动代理，关闭 PAC", "业务主机路由（所有端口）\n192.0.2.1"],
                    "profiles": [{"name": "关闭", "id": "连接"}], "planToken": "关闭",
                    "probes": [{"name": "主 VPN", "url": "https://example.org/关闭", "detail": "收到 HTTP 200 响应"}]}
        for language in ("en", "ja", "zh-Hant"):
            actual = text.localized_response(response, language)
            for key in ("profiles", "planToken"):
                self.assertEqual(response[key], actual[key])
            self.assertTrue(actual["changes"][0].endswith("关闭"))
            self.assertIn("个人网络", actual["changes"][1])
            self.assertIn("192.0.2.1", actual["changes"][2])
            self.assertEqual(actual["probes"][0]["name"], "主 VPN")
            self.assertEqual(actual["probes"][0]["url"], response["probes"][0]["url"])
            self.assertIn("2/3", actual["message"])
            self.assertNotIn("响应", actual["probes"][0]["detail"])
        self.assertIs(text.localized_response(response, "xx"), response)
        self.assertIs(text.localized_response(response, "zh-Hans"), response)

    def test_recovery(self):
        actual = text.localized_response({"checks": [{"name": "临时 DNS", "status": "passed", "detail": "已清理并核对。"}],
                                          "baseline": {"description": "已保存的已知状态。"}}, "en")
        self.assertEqual(actual["checks"][0], {"name": "Temporary DNS", "status": "passed", "detail": "Cleared and verified."})
        self.assertEqual(actual["baseline"]["description"], "Saved network state.")

    def test_live_protocol(self):
        with tempfile.TemporaryDirectory() as tmp:
            for lang, expected in [("en", "Invalid profile list."), ("ja", "プロファイル一覧が無効です。"),
                                   ("zh-Hant", "場景清單格式無效。"), ("zh-Hans", "场景列表格式无效。")]:
                process = subprocess.run([sys.executable, "-B", str(Path(text.__file__).with_name("network_scenes.py")),
                    "save", "--data-dir", tmp], env={**os.environ, "LUOSHU_LANGUAGE": lang},
                    input='{"profiles":false}', capture_output=True, check=True, text=True)
                self.assertEqual(json.loads(process.stdout), {"ok": False, "error": expected})
            self.assertFalse(list(Path(tmp).iterdir()))
