#!/usr/bin/env python3
"""公共模式专项：测试视频全入口替换、遮罩配置、图片字节不变。"""
from __future__ import annotations

import io
import os
from pathlib import Path
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from fastapi.testclient import TestClient  # noqa: E402
from PIL import Image  # noqa: E402

from stashtool.app import create_app  # noqa: E402
from stashtool.settings import DEFAULT_PUBLIC_TEST_VIDEO_URL, Settings  # noqa: E402


class FakeStash:
    def __init__(self, image_body: bytes):
        self.image_body = image_body

    async def query(self, _query, _variables=None):
        return {"findScene": {
            "id": "123", "title": "隔离测试场景", "files": [{
                "path": "/private/real-video.mkv", "duration": 60, "size": 1024,
                "video_codec": "h264", "audio_codec": "aac", "width": 1920,
                "height": 1080, "frame_rate": 24, "bit_rate": 1000000,
            }], "captions": [],
        }}

    async def fetch_image(self, _path):
        return {"body": self.image_body, "content_type": "image/jpeg"}

    async def open(self, *_args, **_kwargs):
        raise AssertionError("公共测试视频模式下不应打开真实 Stash 视频流")


class PublicModeTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="stashtool-public-mode-")
        self.settings = Settings(self.tmp.name)
        self.settings.update({
            "PUBLIC_MODE": True,
            "PUBLIC_IMAGE_MASK": True,
            "PUBLIC_TEST_VIDEO": True,
            "PUBLIC_TEST_VIDEO_URL": DEFAULT_PUBLIC_TEST_VIDEO_URL,
        })
        image = Image.new("RGB", (256, 256))
        for y in range(256):
            for x in range(256):
                image.putpixel((x, y), (x, y, (x + y) % 256))
        buf = io.BytesIO()
        image.save(buf, format="JPEG", quality=95)
        self.image_body = buf.getvalue()
        self.stash = FakeStash(self.image_body)
        self.app = create_app("emby", settings=self.settings, stash=self.stash)
        self.client = TestClient(self.app, follow_redirects=False)
        self.token = str(self.settings.get("ACCESS_TOKEN"))
        self.auth = {"X-Emby-Token": self.token}

    def tearDown(self):
        self.client.close()
        self.tmp.cleanup()

    def test_video_links_and_real_stream_entrypoints(self):
        response = self.client.get("/emby/Items/scene-123/PlaybackInfo", headers=self.auth)
        self.assertEqual(response.status_code, 200, response.text)
        source = response.json()["MediaSources"][0]
        self.assertEqual(source["DirectStreamUrl"], DEFAULT_PUBLIC_TEST_VIDEO_URL)
        self.assertEqual(source["Path"], DEFAULT_PUBLIC_TEST_VIDEO_URL)
        self.assertEqual(source["Protocol"], "Http")
        self.assertTrue(source["IsRemote"])

        for path, auth in [
            ("/emby/Videos/scene-123/stream", {}),
            ("/emby/Videos/preview-scene-123/stream.mp4", {}),
            ("/emby/Items/scene-123/Download", self.auth),
        ]:
            response = self.client.get(path, headers=auth)
            self.assertEqual(response.status_code, 302, path)
            self.assertEqual(response.headers["location"], DEFAULT_PUBLIC_TEST_VIDEO_URL)

        self.settings.update({"PUBLIC_TEST_VIDEO": False})
        response = self.client.get("/emby/Items/scene-123/PlaybackInfo", headers=self.auth)
        source = response.json()["MediaSources"][0]
        self.assertEqual(source["DirectStreamUrl"],
                         "/Videos/scene-123/stream?static=true&MediaSourceId=scene-123")
        self.assertEqual(source["Path"], "/private/real-video.mkv")

    def test_mask_configuration_and_images_are_byte_identical(self):
        response = self.client.get("/emby/PublicMode/Configuration", headers=self.auth)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json(), {
            "Enabled": True, "ImageMask": True, "TestVideo": True,
            # 卡片预览源、「公共模式强制 WebP」与「是否出声」随同一个端点下发（注入脚本 4s 轮询）
            "CardPreviewMode": "mp4", "CardPreviewPublicWebp": True,
            "CardPreviewSound": True,
        })

        public_on = self.client.get("/emby/Items/performer-123/Images/Primary")
        self.assertEqual(public_on.status_code, 200, public_on.text)
        self.assertEqual(public_on.content, self.image_body)
        self.assertNotIn("x-stashtool-public-blur", public_on.headers)

        self.settings.update({"PUBLIC_MODE": False})
        public_off = self.client.get("/emby/Items/performer-123/Images/Primary")
        self.assertEqual(public_off.content, public_on.content)
        config = self.client.get("/emby/PublicMode/Configuration", headers=self.auth).json()
        self.assertEqual(config, {
            "Enabled": False, "ImageMask": False, "TestVideo": False,
            "CardPreviewMode": "mp4", "CardPreviewPublicWebp": False,
            "CardPreviewSound": True,
        })
        # 预览源一键开关：切到 webp 立即体现在同一个端点上（公共模式关着时用它）
        self.settings.update({"CARD_PREVIEW_MODE": "webp"})
        config = self.client.get("/emby/PublicMode/Configuration", headers=self.auth).json()
        self.assertEqual(config["CardPreviewMode"], "webp")
        # 出声开关同上：悬停/点按预览共用一个开关
        self.settings.update({"CARD_PREVIEW_SOUND": False})
        config = self.client.get("/emby/PublicMode/Configuration", headers=self.auth).json()
        self.assertFalse(config["CardPreviewSound"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
