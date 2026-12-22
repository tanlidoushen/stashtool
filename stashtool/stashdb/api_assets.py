"""管理面资产端点：图片 / 国旗 / 站点图标。

契约见 docs/90 §6：

- ``GET /admin/api/stashdb/img/{image_id}?maxheight=`` → 图片字节；
  ``X-Cache-Status: HIT|MISS``、``Cache-Control: public, max-age=86400``
- ``GET /admin/api/stashdb/flag/{cc}.svg`` → SVG 字节（flagcdn 回源，缓存）
- ``GET /admin/api/stashdb/favicon/{host}`` → 图标字节（DDG/站点 favicon 回源，缓存）

一律经 ``AssetCache`` 落盘缓存；拿不到时回 404 纯文本，前端 ``onerror`` 已处理。
``maxheight`` 默认 400，限制 16..2000，非法值回落 400。
"""
from __future__ import annotations

import asyncio
import logging
import re
from typing import Any, Optional, Tuple

from urllib.parse import urlsplit

from fastapi import APIRouter, Request
from fastapi.responses import PlainTextResponse, Response

from .guards import guard
from .runtime import of as runtime_of

log = logging.getLogger("stashtool.stashdb.api_assets")

router = APIRouter()

_DEFAULT_MAXHEIGHT = 400
_MIN_MAXHEIGHT = 16
_MAX_MAXHEIGHT = 2000

# stashdb 图片 id 形如 uuid；只放行安全字符，避免拼进上游 URL 时被注入。
_IMAGE_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,128}$")
# 国旗码：ISO 3166-1 alpha-2
_CC_RE = re.compile(r"^[A-Za-z]{2}$")
# favicon 主机：可以带点、连字符与端口
_HOST_RE = re.compile(r"^[A-Za-z0-9.\-:]{1,253}$")
# ThePornDB 的图床白名单（演员页「TPDB 场景」卡片的封面只可能来自这几个域名）
_TPDB_IMAGE_HOSTS = ("theporndb.net",)

_CACHE_CONTROL = "public, max-age=86400"


def _maxheight(raw: Optional[str]) -> int:
    """解析 ``maxheight``：默认 400，越界夹到 16..2000，非整数回落 400。"""
    if raw is None or str(raw).strip() == "":
        return _DEFAULT_MAXHEIGHT
    try:
        value = int(str(raw).strip())
    except (TypeError, ValueError):
        return _DEFAULT_MAXHEIGHT
    return max(_MIN_MAXHEIGHT, min(_MAX_MAXHEIGHT, value))


def tpdb_image_url(raw: Any) -> str:
    """校验 ThePornDB 图床链接：只放行 https + `*.theporndb.net`，其它一律空串（→ 404）。

    这是个「代取任意 URL」的口子，所以主机必须白名单 + 协议必须 https，
    不做重定向跟随以外的事（`AssetCache` 走 `fetch_bytes`，非 200 直接丢）。
    """
    value = str(raw or "").strip()
    if not value:
        return ""
    try:
        parts = urlsplit(value)
    except ValueError:
        return ""
    if parts.scheme != "https" or not parts.hostname:
        return ""
    host = parts.hostname.casefold()
    if not any(host == suffix or host.endswith("." + suffix) for suffix in _TPDB_IMAGE_HOSTS):
        return ""
    return value


def _not_found() -> PlainTextResponse:
    return PlainTextResponse("not found", status_code=404)


def _spawn_enforce(runtime) -> None:
    """写盘后后台跑一次容量清理；异常吞掉只记日志。"""
    async def runner() -> None:
        try:
            await runtime.assets().enforce()
        except Exception as exc:  # noqa: BLE001
            log.warning("[stashdb] 资产缓存清理失败：%s", exc)

    try:
        asyncio.create_task(runner())
    except RuntimeError:
        # 没有运行中的事件循环（极少数同步调用场景）——直接跳过
        pass


def _respond(runtime, entry: Optional[Tuple[bytes, str, str]]) -> Response:
    if entry is None:
        return _not_found()
    body, content_type, status = entry
    base = (content_type or "").split(";", 1)[0].strip().lower()
    if base != "image/svg+xml" and not base.startswith("image/"):
        return _not_found()
    if status == "MISS":
        # 刚落盘，后台触发一次容量清理（enforce 自身有 5 分钟节流）
        _spawn_enforce(runtime)
    headers = {
        "X-Cache-Status": status,
        "Cache-Control": _CACHE_CONTROL,
        "X-Content-Type-Options": "nosniff",
    }
    if base == "image/svg+xml":
        # 直接导航打开 SVG 时不许执行脚本；<img> 内本就隔离
        headers["Content-Security-Policy"] = "default-src 'none'; style-src 'unsafe-inline'"
    return Response(content=body, media_type=content_type, headers=headers)


@router.get("/img/{image_id}")
async def get_image(image_id: str, request: Request) -> Response:
    guard(request, allow_query=True)
    runtime = runtime_of(request)
    if not _IMAGE_ID_RE.match(image_id):
        return _not_found()
    maxheight = _maxheight(request.query_params.get("maxheight"))
    entry = await runtime.assets().get_entry(
        "img", image_id, f"maxheight={maxheight}")
    return _respond(runtime, entry)


@router.get("/tpdb-img")
async def get_tpdb_image(request: Request) -> Response:
    """ThePornDB 封面代取（docs/90 §34）：`?url=` 必须是 `*.theporndb.net` 的 https 链接。"""
    guard(request, allow_query=True)
    runtime = runtime_of(request)
    url = tpdb_image_url(request.query_params.get("url"))
    if not url:
        return _not_found()
    entry = await runtime.assets().get_entry("tpdb", url)
    return _respond(runtime, entry)


@router.get("/flag/{cc}.svg")
async def get_flag(cc: str, request: Request) -> Response:
    guard(request, allow_query=True)
    runtime = runtime_of(request)
    code = cc.strip().lower()
    if not _CC_RE.match(code):
        return _not_found()
    entry = await runtime.assets().get_entry("flag", code)
    return _respond(runtime, entry)


@router.get("/favicon/{host}")
async def get_favicon(host: str, request: Request) -> Response:
    guard(request, allow_query=True)
    runtime = runtime_of(request)
    name = host.strip().lower()
    if not _HOST_RE.match(name):
        return _not_found()
    try:
        from ..netguard import ensure_public_url
        await ensure_public_url(f"https://{name}/favicon.ico")
    except Exception:  # noqa: BLE001 —— 内网/回环/解析失败一律当没有图标
        return _not_found()
    entry = await runtime.assets().get_entry("favicon", name)
    return _respond(runtime, entry)
