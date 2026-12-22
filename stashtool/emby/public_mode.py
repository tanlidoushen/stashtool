"""公共模式：测试视频地址与网页遮罩开关（图片字节不做任何处理）。"""
from __future__ import annotations

from typing import Any, Dict
from urllib.parse import urlparse

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from ..settings import DEFAULT_PUBLIC_TEST_VIDEO_URL
from .media_source import apply_public_test_video  # noqa: F401  (兼容旧导入路径)

router = APIRouter()


def public_test_video_url(settings) -> str:
    """公共模式且开关打开时返回 http(s) 测试片地址，否则为空。"""
    if not settings.get("PUBLIC_MODE") or not settings.get("PUBLIC_TEST_VIDEO"):
        return ""
    raw = str(settings.get("PUBLIC_TEST_VIDEO_URL") or DEFAULT_PUBLIC_TEST_VIDEO_URL).strip()
    parsed = urlparse(raw)
    return raw if parsed.scheme in {"http", "https"} and parsed.netloc else ""


def card_preview_mode(settings) -> str:
    """网页端卡片预览源：mp4（默认）/ webp / auto。"""
    raw = str(settings.get("CARD_PREVIEW_MODE") or "mp4").strip().lower()
    return raw if raw in {"mp4", "webp", "auto"} else "mp4"


@router.get("/PublicMode/Configuration")
async def public_mode_configuration(request: Request):
    """已注入网页的 JS 读取此开关；不暴露任何媒体连接或密钥。"""
    settings = request.app.state.settings
    enabled = bool(settings.get("PUBLIC_MODE"))
    return JSONResponse({
        "Enabled": enabled,
        "ImageMask": enabled and bool(settings.get("PUBLIC_IMAGE_MASK")),
        "TestVideo": bool(public_test_video_url(settings)),
        # 卡片预览：公共模式下强制动画 WebP（mp4 预览会被换成测试片）
        "CardPreviewMode": card_preview_mode(settings),
        "CardPreviewPublicWebp": enabled and bool(settings.get("CARD_PREVIEW_PUBLIC_WEBP")),
        # 悬停/点按预览是否出声（mp4 才有音轨）；注入脚本每 4s 读一次
        "CardPreviewSound": bool(settings.get("CARD_PREVIEW_SOUND")),
    }, headers={"Cache-Control": "no-store"})
