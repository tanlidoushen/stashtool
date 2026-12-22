"""Emby 拖动预览：真 BIF 容器（`/Videos/{id}/index.bif`）。

口径照 上游 sjp（`vendor/sjp/patches/emby_compat.py` 的 BIF 段）：同样的
`\\x89BIF\\r\\n\\x1a\\n` 魔数、64 字节头、`(index, offset)` 对 + 收尾哨兵；
差别只在数据源——这里复用本仓库 `endpoints/media.py` 的 sprite/VTT 缓存与
`cut_frame`，不再单独解码雪碧图。

客户端（Thru3D / 官方 Emby App）会在拖动进度条时按 `?Width=320` 取整份 BIF，
seek 时还可能带 `Range`。内存 LRU（BIF_MEMORY_MB）+ TTL（IMAGE_CACHE_TTL_HOURS），
不写盘。
"""
from __future__ import annotations

import asyncio
import io
import logging
import re
import struct
import time
from collections import OrderedDict
from typing import Any, Dict, Optional, Tuple

from fastapi import APIRouter, Request
from fastapi.responses import Response

from .. import runtime
from . import media

log = logging.getLogger("stashtool.emby.bif")

router = APIRouter()

_BIF_MAGIC = b"\x89BIF\r\n\x1a\n"
_BIF_VERSION = 0
_BIF_HEADER = 64

# key = (scene_id, width) → (写入时刻, bif 字节)
_MEM: "OrderedDict[Tuple[str, int], Tuple[float, bytes]]" = OrderedDict()
_MEM_BYTES = 0
_LOCKS: Dict[str, asyncio.Lock] = {}


def _cfg_int(name: str, default: int) -> int:
    try:
        value = getattr(runtime, name)
        return int(value)
    except (AttributeError, TypeError, ValueError):
        return default


def _enabled() -> bool:
    try:
        if not bool(runtime.BIF_ENABLED):
            return False
    except AttributeError:
        pass
    # 「仅缩略图」模式 = 不要 BIF
    try:
        return str(runtime.TRICKPLAY_MODE or "both").lower() != "thumb"
    except AttributeError:
        return True


def _memory_limit() -> int:
    return max(8, _cfg_int("BIF_MEMORY_MB", 96)) * 1024 * 1024


def _ttl_seconds() -> int:
    # 复用图片缓存时长；0 = 不缓存。
    return max(0, _cfg_int("IMAGE_CACHE_TTL_HOURS", 24)) * 3600


def _mem_get(key: Tuple[str, int]) -> Optional[bytes]:
    global _MEM_BYTES
    hit = _MEM.pop(key, None)
    if hit is None:
        return None
    ts, body = hit
    ttl = _ttl_seconds()
    if ttl and time.time() - ts > ttl:
        _MEM_BYTES -= len(body)
        return None
    _MEM[key] = (ts, body)  # 命中即刷新 LRU 顺序
    return body


def _mem_put(key: Tuple[str, int], body: bytes) -> None:
    global _MEM_BYTES
    if _ttl_seconds() <= 0:
        return
    old = _MEM.pop(key, None)
    if old is not None:
        _MEM_BYTES -= len(old[1])
    _MEM[key] = (time.time(), body)
    _MEM_BYTES += len(body)
    limit = _memory_limit()
    while _MEM_BYTES > limit and len(_MEM) > 1:
        _key, (_ts, _body) = _MEM.popitem(last=False)
        _MEM_BYTES -= len(_body)


def empty_bif() -> bytes:
    """零帧 BIF：Emby 用它表示「这个视频没有预览」，不是 404。"""
    return _BIF_MAGIC + struct.pack("<III", _BIF_VERSION, 0, 0) + b"\x00" * 44


def assemble_bif(frames: list, interval_ms: int) -> bytes:
    count = len(frames)
    offsets = []
    body = bytearray()
    pos = _BIF_HEADER + 8 * (count + 1)
    for jpeg in frames:
        offsets.append(pos + len(body))
        body += jpeg
    out = bytearray(_BIF_MAGIC)
    out += struct.pack("<III", _BIF_VERSION, count, max(0, int(interval_ms)))
    out += b"\x00" * 44
    for i, off in enumerate(offsets):
        out += struct.pack("<II", i, off)
    out += struct.pack("<II", count, _BIF_HEADER + 8 * (count + 1) + len(body))
    out += body
    return bytes(out)


def bif_frame(body: bytes, index: int) -> Optional[bytes]:
    """从 BIF 字节里切第 index 帧（完整 JPEG）。越界返回 None。"""
    if len(body) < _BIF_HEADER + 8:
        return None
    count = struct.unpack("<I", body[12:16])[0]
    if count == 0:
        return None
    index = max(0, min(index, count - 1))
    base = _BIF_HEADER + 8 * index
    start = struct.unpack("<I", body[base + 4:base + 8])[0]
    nxt = struct.unpack("<I", body[base + 12:base + 16])[0]
    if not (0 < start < nxt <= len(body)):
        return None
    return body[start:nxt]


async def build_bif(scene_id: str, width: int) -> Optional[bytes]:
    """用 Stash 的 sprite 表 + VTT 时间戳生成一份 BIF；没有素材返回 None。"""
    sprite_url, vtt_url, scene = await media.scene_sprite_info(scene_id)
    if not sprite_url:
        return None
    data = await media.get_sprite_data(scene_id, sprite_url)
    if not data:
        return None
    cues = await media.get_vtt_cues(scene_id, vtt_url) if vtt_url else None
    count = len(cues) if cues else media._sprite_frame_count(data)
    if count <= 0:
        return None
    count = min(count, max(1, _cfg_int("BIF_MAX_FRAMES", 324)))

    interval_ms = media._trickplay_interval_ms(cues) if cues else 0
    if interval_ms <= 0:
        duration = 0.0
        files = scene.get("files") or []
        if files:
            duration = float(files[0].get("duration") or 0)
        interval_ms = int(duration * 1000 / count) if duration and count else 10_000

    frames = []
    for index in range(count):
        image = await media.cut_frame(scene_id, index, cues, data=data)
        if image is None:
            continue
        if width and image.width != width:
            image = image.resize((width, max(1, round(image.height * width / image.width))))
        buf = io.BytesIO()
        image.save(buf, format="JPEG", quality=85)
        frames.append(buf.getvalue())
    if not frames:
        return None
    return assemble_bif(frames, interval_ms)


async def get_bif(scene_id: str, width: int) -> bytes:
    key = (scene_id, width)
    hit = _mem_get(key)
    if hit is not None:
        return hit
    lock = _LOCKS.setdefault(f"{scene_id}-{width}", asyncio.Lock())
    async with lock:
        hit = _mem_get(key)
        if hit is not None:
            return hit
        started = time.time()
        try:
            body = await build_bif(scene_id, width)
        except Exception as exc:  # noqa: BLE001 —— 生成失败不该 500
            log.warning("BIF build failed for scene-%s width=%s: %s", scene_id, width, exc)
            body = None
        if body is None or len(body) <= _BIF_HEADER:
            # 空结果不进缓存：雪碧图/预览可能还在生成，缓存 24 小时会让新场景
            # 一直显示「没有拖动预览」（实测：刚扫描完的场景命中过这个坑）。
            log.info("BIF empty scene-%s width=%s（素材未就绪，本次不缓存）", scene_id, width)
            return empty_bif()
        _mem_put(key, body)
        log.info("BIF built scene-%s width=%s %dB in %.1fs (cache %.1fMB/%dMB)",
                 scene_id, width, len(body), time.time() - started,
                 _MEM_BYTES / 1048576, _memory_limit() // 1048576)
        return body


def _range_response(request: Request, body: bytes) -> Response:
    """BIF 是二进制容器：客户端 seek 时会带 Range。"""
    headers = {
        "Accept-Ranges": "bytes",
        "Cache-Control": "public, max-age=86400",
        "Content-Type": "application/octet-stream",
    }
    rng = request.headers.get("range")
    if not rng:
        return Response(content=body, headers=headers)
    match = re.match(r"bytes=(\d*)-(\d*)$", rng.strip())
    if not match:
        return Response(content=body, headers=headers)
    total = len(body)
    start = int(match.group(1)) if match.group(1) else 0
    end = int(match.group(2)) if match.group(2) else total - 1
    if start >= total:
        return Response(status_code=416, headers={**headers, "Content-Range": f"bytes */{total}"})
    end = min(end, total - 1)
    chunk = body[start:end + 1]
    headers["Content-Range"] = f"bytes {start}-{end}/{total}"
    headers["Content-Length"] = str(len(chunk))
    return Response(content=chunk, status_code=206, headers=headers)


@router.api_route("/Videos/{item_id}/index.bif", methods=["GET", "HEAD"])
@router.api_route("/Items/{item_id}/index.bif", methods=["GET", "HEAD"])
async def index_bif(item_id: str, request: Request) -> Response:
    """`GET /Videos/{id}/index.bif?Width=320` —— Emby 拖动预览的标准入口。"""
    if not _enabled():
        return Response(status_code=404)
    if not item_id.startswith("scene-"):
        # 非场景条目没有素材：回零帧（404 会让客户端把预览路径整个判死）
        return _range_response(request, empty_bif())
    scene_id = item_id[len("scene-"):]
    try:
        width = int(request.query_params.get("Width")
                    or request.query_params.get("width")
                    or _cfg_int("BIF_WIDTH", 320))
    except (TypeError, ValueError):
        width = _cfg_int("BIF_WIDTH", 320)
    width = max(80, min(width, 640))
    body = await get_bif(scene_id, width)
    if request.method == "HEAD":
        return Response(status_code=200, headers={
            "Accept-Ranges": "bytes",
            "Content-Type": "application/octet-stream",
            "Content-Length": str(len(body)),
        })
    return _range_response(request, body)
