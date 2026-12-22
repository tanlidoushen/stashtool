"""认证：Emby 客户端用 X-Emby-Token / api_key；管理界面用独立的 admin token。"""
from __future__ import annotations

import hmac
import logging
import re
from typing import Optional

from fastapi import HTTPException, Request

log = logging.getLogger("stashtool.auth")

PUBLIC_PATHS = (
    "/System/Info/Public",
    "/Users/Public",
    "/Users/AuthenticateByName",
    "/Images/",
    "/web/",
    "/web",
    # 直链加速：Alist 不支持 302 时由本服务代取，<video> 不带 token
    "/alist-d/",
    "/favicon.ico",
    # 登录页在拿到 token 之前就会请求这些（上游 sjp 实测均无 token 可访问）
    "/Branding/",
)


_TOKEN_RE = re.compile(r'Token="([^"]+)"|Token=([^,\s]+)')

# 视频流：网页端/播放器的 <video> 请求**不带** token（也不能带 header），
# 上游 sjp 对 `Videos/{id}/stream`（含 `stream.mp4`）是无 token 可访问的；
# 漏了这条 → 每次播放 401 → 网页端「没有兼容的流」、播放器「拉起就失败」。
_STREAM_PATH_RE = re.compile(r"^/videos/[^/]+/stream(\.\w+)?$", re.IGNORECASE)

# 拖动预览（Trickplay）图集：网页端「预览」标签用 background-image 引用
# `/Videos/{id}/Trickplay/{w}/{n}.jpg`，CSS 背景图带不了 token；上游 sjp 对
# 这条路径也是免 token 的。漏了它 → 预览带上一格图都没有（401）。
_TRICKPLAY_PATH_RE = re.compile(r"^/videos/[^/]+/trickplay/", re.IGNORECASE)


def header_token(request: Request) -> Optional[str]:
    """只从请求头取 token（不认查询串）：管理 API 用它，避免 token 进日志/历史/Referer。"""
    for key in ("X-Emby-Token", "X-MediaBrowser-Token"):
        value = request.headers.get(key)
        if value:
            return value
    for key in ("X-Emby-Authorization", "Authorization"):
        raw = request.headers.get(key) or ""
        if raw.startswith("Bearer "):
            return raw[7:].strip()
        match = _TOKEN_RE.search(raw)
        if match:
            return match.group(1) or match.group(2)
    return None


def client_token(request: Request) -> Optional[str]:
    """客户端 token 的三个来源，照 sjp 的取法（顺序也一致）。

    1. `X-Emby-Token` / `X-MediaBrowser-Token` 头；
    2. `X-Emby-Authorization` / `Authorization` 里的 `Token="…"` 或 `Bearer …`
       —— **Emby 网页端只用这个头**，不认前两个，漏了它网页端登录后所有请求都 401；
    3. 查询串：`api_key` / `X-Emby-Token` / `AccessToken`（网页端偶尔把 token 放 query）。
    """
    from_header = header_token(request)
    if from_header:
        return from_header
    params = request.query_params
    for key in ("api_key", "ApiKey", "apikey", "X-Emby-Token", "x-emby-token",
                "X-MediaBrowser-Token", "AccessToken"):
        value = params.get(key)
        if value:
            return value
    return None


def require_client_auth(request: Request, settings) -> None:
    path = request.url.path
    if path == "/" or any(path.startswith(p) or path == p for p in PUBLIC_PATHS):
        return
    # 图片（含 /Users/{uid}/Images/Primary 这类）一律公开：客户端 <img> 不带 token
    if "/images/" in path.lower():
        return
    # 视频流公开（上游 sjp 同款）：<video>/ffmpeg 拿不到自定义 header
    if _STREAM_PATH_RE.match(path):
        return
    # 拖动预览图集公开（上游 sjp 同款）：网页端用 CSS 背景图取，带不了 token
    if _TRICKPLAY_PATH_RE.match(path):
        return
    expected = str(settings.get("ACCESS_TOKEN") or "")
    given = client_token(request) or ""
    if not expected or not hmac.compare_digest(expected, given):
        raise HTTPException(status_code=401, detail="Invalid Token")


def admin_token(settings) -> str:
    return str(settings.get("ACCESS_TOKEN") or "")


def admin_auth_enabled(settings) -> bool:
    """测试阶段可以由 ADMIN_AUTH_ENABLED 关掉整个管理面的登录保护。"""
    return bool(settings.get("ADMIN_AUTH_ENABLED"))


_PROXY_HEADERS = ("x-forwarded-for", "x-real-ip", "forwarded", "via",
                  "x-forwarded-host", "x-original-forwarded-for")


def _direct_loopback(request: Request) -> bool:
    """直连本机才免鉴权；经反向代理（带转发头）打进来的请求一律按普通请求校验。"""
    if not request.client or request.client.host not in {"127.0.0.1", "::1"}:
        return False
    return not any(request.headers.get(key) for key in _PROXY_HEADERS)


def check_admin(request: Request, settings, *, allow_query: bool = False) -> None:
    """admin API 复用 ACCESS_TOKEN；ADMIN_AUTH_ENABLED 关闭时直接放行。

    - 只有**直连** 127.0.0.1 / ::1 才免检（反代会把公网请求变成 loopback）；
    - 默认只认请求头里的 token；只有图片这类 `<img>` 请求（带不了自定义头）由调用方
      显式传 `allow_query=True` 才接受 `?api_key=`。
    """
    if not admin_auth_enabled(settings):
        return
    if _direct_loopback(request):
        return
    given = header_token(request) or request.headers.get("X-Admin-Token") or ""
    if not given and allow_query:
        given = request.query_params.get("api_key") or ""
    if not hmac.compare_digest(admin_token(settings), given):
        raise HTTPException(status_code=401, detail="admin token required")
