#!/usr/bin/env python3
"""环境变量锁定专项验证：管理界面不能静默接受不会生效的配置修改。

复现场景：部署时在 compose / .env 里给了 SJS_PASSWORD，之后在管理界面
「用户与访问」改客户端密码，页面提示「已保存；重启后生效」，但运行时仍读
环境变量里的旧值 —— 重启也一样。本脚本锁住修复后的行为。
"""
from __future__ import annotations

import os
from pathlib import Path
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from fastapi import FastAPI  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from stashtool.admin.api import build_admin_router  # noqa: E402
from stashtool.settings import Settings  # noqa: E402


class EnvLockedSettingsTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="stashtool-env-locked-")
        self.settings = Settings(self.tmp.name)
        app = FastAPI()
        app.include_router(build_admin_router())
        app.state.settings = self.settings
        app.state.stash = None
        app.state.started_at = time.time()
        self.client = TestClient(app)

    def tearDown(self):
        self.client.close()
        self.tmp.cleanup()

    def _env(self, **extra):
        # clear=True 时默认 ADMIN_AUTH_ENABLED=False 即放行，无需再设环境变量
        return patch.dict(os.environ, dict(extra), clear=True)

    def test_env_locked_keys_only_reports_non_empty_env(self):
        with self._env(SJS_PASSWORD="from-env", SJS_USER=""):
            locked = self.settings.env_locked_keys()
            self.assertIn("SJS_PASSWORD", locked)
            self.assertNotIn("SJS_USER", locked)  # 空字符串不覆盖，与 get() 一致
            self.assertNotIn("PORT", locked)
            self.assertEqual(self.settings.get("SJS_PASSWORD"), "from-env")

    def test_get_settings_exposes_locked_by_env(self):
        with self._env(SJS_PASSWORD="from-env"):
            data = self.client.get("/admin/api/settings").json()
            self.assertIn("SJS_PASSWORD", data["locked_by_env"])
            self.assertEqual(data["SJS_PASSWORD"], "******")  # 密码默认仍打码

    def test_patch_rejects_locked_key_without_writing(self):
        with self._env(SJS_PASSWORD="from-env"):
            response = self.client.patch(
                "/admin/api/settings", json={"SJS_PASSWORD": "typed-in-ui"})
            self.assertEqual(response.status_code, 409, response.text)
            detail = response.json()["detail"]
            self.assertIn("SJS_PASSWORD", detail)
            self.assertIn("环境变量", detail)
            self.assertEqual(self.settings.get("SJS_PASSWORD"), "from-env")
            # 不落盘：config.json 里不应留下永远读不到的值
            raw = (Path(self.tmp.name) / "config.json").read_text(encoding="utf-8")
            self.assertNotIn("typed-in-ui", raw)

    def test_patch_is_atomic_for_mixed_payload(self):
        with self._env(SJS_PASSWORD="from-env"):
            response = self.client.patch("/admin/api/settings", json={
                "SJS_PASSWORD": "typed-in-ui", "SERVER_NAME": "新名字"})
            self.assertEqual(response.status_code, 409, response.text)
            self.assertEqual(self.settings.get("SERVER_NAME"), "Stash 媒体服务器")

    def test_patch_works_when_env_is_removed(self):
        with self._env():
            response = self.client.patch(
                "/admin/api/settings", json={"SJS_PASSWORD": "typed-in-ui"})
            self.assertEqual(response.status_code, 200, response.text)
            self.assertEqual(self.settings.get("SJS_PASSWORD"), "typed-in-ui")
            self.assertEqual(
                self.client.get("/admin/api/settings").json()["locked_by_env"], [])

    def test_restore_skips_locked_keys_and_reports_them(self):
        with self._env(SJS_PASSWORD="from-env"):
            response = self.client.post("/admin/api/restore", json={
                "SJS_PASSWORD": "from-backup", "SERVER_NAME": "备份里的名字"})
            self.assertEqual(response.status_code, 200, response.text)
            body = response.json()
            self.assertEqual(body["skipped_env_locked"], ["SJS_PASSWORD"])
            self.assertEqual(self.settings.get("SJS_PASSWORD"), "from-env")
            self.assertEqual(self.settings.get("SERVER_NAME"), "备份里的名字")


if __name__ == "__main__":
    unittest.main(verbosity=2)
