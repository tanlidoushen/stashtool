"""M2 播放与预览：ThumbnailSet（BIF 清单）、单帧裁图、章节图、Trickplay、
字幕、图片清单。

数据源全部是 Stash 的 sprite/vtt（`findScene { paths { sprite vtt } }`），
与 sjp `endpoints/images.py` 同一套算法。要点：
- sprite/vtt 的 URL 是**绝对地址**（形如 http://host:9997/scene/xxx_sprite.jpg），
  不能拿 StashClient.fetch_image(path) 拼 base；用 `fetch_from_stash(url)`。
- ThumbnailSet 的 ImageTag 是 `thumb_<i>`，帧坐标优先用 VTT 的 `#xywh`，
  没有 VTT 才按 160px 宽 16:9 网格推算。
- 上游 sjp 对 scene-29751 返回 121 帧 → 帧数由 VTT cue 数决定，不能凭空生成。

缓存（照 sjp 2026-08-16 定案）：sprite bytes / 解码后的 PIL Image / 单帧
JPEG / VTT cues 全部进程内缓存，LRU + 96MB 总量上限 + 1h TTL。拖动进度条
时是一帧一发请求，不能让每个请求都回源下载 700KB 的雪碧图。
"""
from __future__ import annotations

import asyncio
import hashlib
import io
import logging
import re
import struct
import time
from collections import OrderedDict
from typing import Any, Dict, List, Optional, Tuple

import httpx
from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, Response

from .. import media_cache, runtime
from ..mapping import scene as scene_map
from ..runtime import stash_query

log = logging.getLogger("stashtool.emby.media")

router = APIRouter()

# 与 sjp images.py 一致的缓存头
_IMAGE_CACHE_HEADERS = {"Cache-Control": "public, max-age=86400"}
_THUMB_CACHE_HEADERS = {"Cache-Control": "public, max-age=86400"}


# ===========================================================================
# 进程内缓存（sprite bytes / 解码 Image / 单帧 JPEG 共用一套预算）
# ===========================================================================

# 缓存实现与容量口径都在 media_cache（TTLCache）：帧 96MB / 1h，sprite·vtt·marker 1h。
_FRAME_CACHE = media_cache.frame_cache
_SPRITE_INFO_CACHE = media_cache.sprite_info_cache
_VTT_CACHE = media_cache.vtt_cache
_MARKER_CACHE = media_cache.marker_cache

_DECODE_LOCKS: Dict[int, asyncio.Lock] = {}
_HTTP_CLIENTS: Dict[int, httpx.AsyncClient] = {}


def _loop_key() -> int:
    return id(asyncio.get_running_loop())


def _decode_lock() -> asyncio.Lock:
    """解码锁（按事件循环隔离；--reload 换循环后重新建）。"""
    key = _loop_key()
    lock = _DECODE_LOCKS.get(key)
    if lock is None:
        lock = asyncio.Lock()
        _DECODE_LOCKS[key] = lock
    return lock


async def _http_client() -> httpx.AsyncClient:
    """复用 httpx.AsyncClient（按事件循环隔离，与 StashClient 同款）。"""
    key = _loop_key()
    client = _HTTP_CLIENTS.get(key)
    if client is None or client.is_closed:
        client = httpx.AsyncClient(
            timeout=httpx.Timeout(30.0, connect=10.0),
            verify=bool(runtime.STASH_VERIFY_TLS),
            follow_redirects=True,
        )
        _HTTP_CLIENTS[key] = client
    return client


# ===========================================================================
# Stash 取数（绝对 URL）
# ===========================================================================

async def fetch_from_stash(url: str, timeout: float = 15.0) -> Optional[Tuple[bytes, str]]:
    """下载 Stash 上的绝对 URL，返回 (bytes, content_type)；失败返回 None。

    sprite/vtt/preview/caption 全是 Stash 吐给客户端的**绝对地址**（端口可能
    与 STASH_URL 不同，例如 9997），所以不能走 fetch_image 的相对路径拼接；
    相对路径仍兜底拼 STASH_URL。任何异常（超时/404/连接断）都收敛成 None，
    端点层统一回 404，不把内部错误漏成 500。
    """
    if not url:
        return None
    target = url
    if not url.lower().startswith(("http://", "https://")):
        base = str(runtime.STASH_URL or "").rstrip("/")
        target = base + "/" + url.lstrip("/")
    headers: Dict[str, str] = {}
    api_key = runtime.STASH_API_KEY
    if api_key:
        headers["ApiKey"] = str(api_key)
    try:
        client = await _http_client()
        resp = await client.get(target, headers=headers, timeout=timeout)
        if resp.status_code >= 400:
            log.debug("fetch_from_stash %s -> HTTP %s", target, resp.status_code)
            return None
        content_type = resp.headers.get("content-type") or "application/octet-stream"
        return resp.content, content_type
    except Exception as exc:
        log.debug("fetch_from_stash %s failed: %s", target, exc)
        return None


async def scene_sprite_info(scene_id: str) -> Tuple[Optional[str], Optional[str], Dict[str, Any]]:
    """(sprite_url, vtt_url, scene{paths,files})，按 scene_id 缓存。"""
    cached = _SPRITE_INFO_CACHE.get(scene_id)
    if cached is not None:
        return cached
    result: Tuple[Optional[str], Optional[str], Dict[str, Any]] = (None, None, {})
    try:
        res = await stash_query(
            """query SceneSprite($id: ID!) {
                findScene(id: $id) {
                    paths { sprite vtt }
                    files { width height duration }
                }
            }""",
            {"id": scene_id},
        )
        scene = ((res or {}).get("data") or {}).get("findScene") or {}
        paths = scene.get("paths") or {}
        result = (paths.get("sprite"), paths.get("vtt"), scene)
    except Exception as exc:
        log.warning("sprite info %s failed: %s", scene_id, exc)
    _SPRITE_INFO_CACHE.put(scene_id, result)
    return result


async def get_sprite_data(scene_id: str, sprite_url: str) -> Optional[bytes]:
    """sprite 原始字节（缓存；拖动进度条时命中率极高）。"""
    key = ("sprite", scene_id)
    cached = _FRAME_CACHE.get(key)
    if cached is not None:
        return cached
    fetched = await fetch_from_stash(sprite_url, timeout=15)
    if not fetched or not fetched[0]:
        return None
    data = fetched[0]
    _FRAME_CACHE.put(key, data)
    return data


_TIMESTAMP_RE = re.compile(
    r"(\d+):(\d{2}):(\d{2})\.(\d{3})\s+-->\s+(\d+):(\d{2}):(\d{2})\.(\d{3})")
_XYWH_RE = re.compile(r"#xywh=(\d+),(\d+),(\d+),(\d+)")


def _parse_vtt(text: str) -> List[tuple]:
    """解析 Stash 的 WebVTT thumbs：cue 起点 + 下一行 `#xywh=x,y,w,h`。

    返回 [(start_ms, x, y, w, h), ...]，按起点排序。老场景的 VTT 时间戳
    可能全是 0，而 xywh 完好——几何照样可用（调用方兜底 interval）。
    """
    cues: List[tuple] = []
    lines = text.splitlines()
    i = 0
    while i < len(lines):
        m = _TIMESTAMP_RE.search(lines[i].strip())
        if not m:
            i += 1
            continue
        h1, m1, s1, ms1 = (int(m.group(1)), int(m.group(2)),
                           int(m.group(3)), int(m.group(4)))
        start_ms = h1 * 3600000 + m1 * 60000 + s1 * 1000 + ms1
        i += 1
        while i < len(lines) and not lines[i].strip():
            i += 1
        xywh = None
        if i < len(lines):
            mm = _XYWH_RE.search(lines[i])
            if mm:
                xywh = tuple(int(g) for g in mm.groups())
            i += 1
        cues.append((start_ms, *xywh) if xywh else (start_ms, None, None, None, None))
    cues.sort(key=lambda c: c[0])
    return cues


async def get_vtt_cues(scene_id: str, vtt_url: str) -> Optional[List[tuple]]:
    """解析后的 cue 列表 [(start_ms, x, y, w, h), ...]，无 VTT 返回 None。"""
    cached = _VTT_CACHE.get(scene_id)
    if cached is not None:
        return cached or None
    fetched = await fetch_from_stash(vtt_url, timeout=15)
    if not fetched or not fetched[0]:
        return None
    try:
        cues = _parse_vtt(fetched[0].decode("utf-8", errors="ignore"))
    except Exception:
        cues = []
    _VTT_CACHE.put(scene_id, cues)
    return cues or None


def _jpeg_size(data: bytes) -> Tuple[Optional[int], Optional[int]]:
    """从 JPEG SOF 段读 (width, height)。"""
    if not data or len(data) < 16:
        return None, None
    i = 2
    width = height = None
    while i < len(data) - 9:
        if data[i] != 0xFF:
            i += 1
            continue
        marker = data[i + 1]
        if marker in (0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7,
                      0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF):
            height, width = struct.unpack(">HH", data[i + 5:i + 9])
            break
        seglen = struct.unpack(">H", data[i + 2:i + 4])[0]
        i += 2 + seglen
    return width, height


def _sprite_geometry(data: bytes) -> Optional[Tuple[int, int, int, int]]:
    """(cols, frame_w, frame_h, rows)：Stash sprite 帧 16:9、基准宽 160。"""
    width, height = _jpeg_size(data)
    if not width or not height:
        return None
    cols = max(1, round(width / 160))
    frame_w = width // cols
    if frame_w <= 0:
        return None
    frame_h = max(1, round(frame_w * 9 / 16))
    rows = max(1, round(height / frame_h))
    return cols, frame_w, frame_h, rows


def _sprite_frame_count(data: bytes) -> int:
    geom = _sprite_geometry(data)
    if not geom:
        return 0
    cols, frame_w, frame_h, rows = geom
    if frame_w <= 0 or frame_h <= 0:
        return 0
    return cols * rows


def _frame_coords(img, index: int, cues=None) -> Optional[Tuple[int, int, int, int]]:
    """帧坐标：VTT 的 xywh 权威，否则按 160px 宽 16:9 网格推算。"""
    x = y = w = h = None
    if cues and 0 <= index < len(cues):
        _, x, y, w, h = cues[index]
    if not (x is not None and w and h):
        width, height = img.size
        cols = max(1, round(width / 160))
        frame_w = width // cols
        if frame_w <= 0:
            return None
        frame_h = max(1, round(frame_w * 9 / 16))
        rows = max(1, round(height / frame_h))
        if index < 0 or index >= cols * rows:
            return None
        x = (index % cols) * frame_w
        y = (index // cols) * frame_h
        w, h = frame_w, frame_h
    if x is None or y is None or w is None or h is None:
        return None
    return int(x), int(y), int(w), int(h)


def _crop_from_image(img, index: int, cues=None):
    """从已解码的 sprite Image 裁第 index 帧（不重复解码）。"""
    coords = _frame_coords(img, index, cues)
    if not coords:
        return None
    x, y, w, h = coords
    try:
        return img.crop((x, y, x + w, y + h))
    except Exception as exc:
        log.warning("sprite crop failed: %s", exc)
        return None


def _decode_sprite(data: bytes):
    from PIL import Image
    return Image.open(io.BytesIO(data)).convert("RGB")


async def cut_frame(scene_id: str, index: int, cues, data: Optional[bytes] = None):
    """从 sprite 裁第 index 帧，返回 PIL.Image（失败 None）。

    优先用缓存的解码 Image（毫秒级），没有则加锁解码一次（~40ms）后复用；
    调用方已下载的 `data` 作为缓存被挤掉时的兜底，避免拖动中途 404。
    """
    img = _FRAME_CACHE.get(("decoded", scene_id))
    if img is None:
        async with _decode_lock():
            img = _FRAME_CACHE.get(("decoded", scene_id))
            if img is None:
                sprite = _FRAME_CACHE.get(("sprite", scene_id))
                if sprite is None:
                    if not data:
                        return None
                    sprite = data
                    _FRAME_CACHE.put(("sprite", scene_id), sprite)
                try:
                    img = await asyncio.to_thread(_decode_sprite, sprite)
                except Exception as exc:
                    log.warning("sprite decode failed for %s: %s", scene_id, exc)
                    return None
                _FRAME_CACHE.put(("decoded", scene_id), img)
    return await asyncio.to_thread(_crop_from_image, img, index, cues)


# ===========================================================================
# 章节（Stash markers / sprite 伪章节）
# ===========================================================================

async def fetch_scene_markers(scene_id: str) -> List[Dict[str, Any]]:
    """Stash scene markers（→ Chapters）。按 scene_id 短缓存。

    `scenes: { value: [id], modifier: INCLUDES }` 是 MultiCriterionInput 的
    数组形态；字符串形态与 EQUALS 在 Stash v0.31 静默失效。
    """
    cached = _MARKER_CACHE.get(scene_id)
    if cached is not None:
        return cached
    markers: List[Dict[str, Any]] = []
    try:
        res = await stash_query(
            """query SceneMarkers($sid: ID!) {
                findSceneMarkers(
                    scene_marker_filter: { scenes: { value: [$sid], modifier: INCLUDES } },
                    filter: { per_page: -1, sort: "seconds", direction: ASC }
                ) {
                    scene_markers { id title seconds end_seconds screenshot preview primary_tag { id name } }
                }
            }""",
            {"sid": scene_id},
        )
        markers = (((res or {}).get("data") or {}).get("findSceneMarkers") or {}).get("scene_markers") or []
    except Exception as exc:
        log.warning("fetch markers %s failed: %s", scene_id, exc)
        return []
    _MARKER_CACHE.put(scene_id, markers)
    return markers


def _fmt_chapter_time(seconds: float) -> str:
    """H:MM:SS 章节标题（与 sjp items.py 的 _fmt_seconds 一致）。"""
    seconds = max(0, int(seconds))
    h, rem = divmod(seconds, 3600)
    m, s = divmod(rem, 60)
    return f"{h}:{m:02d}:{s:02d}"


async def build_sprite_chapters(scene_id: str) -> List[Dict[str, Any]]:
    """无 marker 时的伪章节（sprite 帧降采样到 ~180s 一章，带 sprite_index）。

    旧 sprite ≤81 帧（~108s 间隔）原样每帧一章；新 sprite >81 帧（10~30s
    间隔）降采样，sprite_index 保持真实帧索引（scene.py 的 ImageTag 用它
    防错位）。
    """
    PSEUDO_RAW_MAX = 81        # ≤81 帧豁免
    PSEUDO_INTERVAL = 180.0    # 降采样目标间隔（秒）
    pseudo: List[Dict[str, Any]] = []
    try:
        sprite_url, vtt_url, scene = await scene_sprite_info(scene_id)
        if not sprite_url:
            return []
        data = await get_sprite_data(scene_id, sprite_url)
        if not data:
            return []
        cues = await get_vtt_cues(scene_id, vtt_url) if vtt_url else None
        if cues:
            frame_count = len(cues)
            if frame_count > PSEUDO_RAW_MAX and frame_count >= 2:
                frame_interval = (cues[1][0] - cues[0][0]) / 1000.0 or 10.0
                step = max(1, int(round(PSEUDO_INTERVAL / frame_interval)))
                indexes = range(0, frame_count, step)
            else:
                indexes = range(frame_count)
            for i in indexes:
                start_ms = cues[i][0]
                pseudo.append({
                    "title": _fmt_chapter_time(start_ms / 1000),
                    "seconds": start_ms / 1000,
                    "sprite_index": i,
                })
        else:
            files = scene.get("files") or []
            duration = float(files[0].get("duration") or 0) if files else 0
            n = _sprite_frame_count(data)
            if n <= 0:
                return []
            if n > PSEUDO_RAW_MAX:
                frame_interval = (duration / n) if duration else 10.0
                step = max(1, int(round(PSEUDO_INTERVAL / frame_interval)))
                indexes = range(0, n, step)
            else:
                indexes = range(n)
            for i in indexes:
                t = i * duration / n if duration else i * 10
                pseudo.append({
                    "title": _fmt_chapter_time(t),
                    "seconds": t,
                    "sprite_index": i,
                })
    except Exception as exc:
        log.warning("build sprite chapters %s failed: %s", scene_id, exc)
        return []
    return pseudo


# ===========================================================================
# Trickplay（Jellyfin 原生拖动预览通道）
# ===========================================================================

def _trickplay_interval_ms(cues) -> int:
    """每格代表的时间 = 相邻 cue 起点差；取中位数防单个异常 cue 带偏。"""
    if not cues or len(cues) < 2:
        return 0
    deltas = sorted(cues[i + 1][0] - cues[i][0] for i in range(len(cues) - 1))
    deltas = [d for d in deltas if d > 0]
    return deltas[len(deltas) // 2] if deltas else 0


def _trickplay_info_from_cues(cues, duration_ms: int = 0) -> Optional[Dict[str, Any]]:
    """从 VTT cues 推 TrickplayInfoDto（读 #xywh 的真实几何，不假设方阵）。

    Jellyfin 语义：TileWidth = 每行缩略图数（列），TileHeight = 每列（行），
    Interval 单位毫秒。老场景 VTT 时间戳可能全 0，用 duration/帧数补。
    """
    rects = [c for c in cues if c[3] and c[4]]
    if not rects:
        return None
    _start, _x, _y, width, height = rects[0]
    if width <= 0 or height <= 0:
        return None
    cols = len({c[1] for c in rects})
    rows = len({c[2] for c in rects})
    interval = _trickplay_interval_ms(cues)
    if interval <= 0 and duration_ms > 0:
        interval = int(round(duration_ms / len(rects)))
    if cols <= 0 or rows <= 0 or interval <= 0:
        return None
    return {
        "Width": width,
        "Height": height,
        "TileWidth": cols,
        "TileHeight": rows,
        "ThumbnailCount": len(rects),
        "Interval": interval,
    }


async def _trickplay_info_for(scene_id: str) -> Tuple[Optional[Dict[str, Any]], Optional[bytes]]:
    """返回 (TrickplayInfoDto, 已下载的 sprite bytes 或 None)。

    取数优先级：VTT 的 xywh 几何（权威，不用下载图片）→ 图片几何兜底。
    """
    try:
        sprite_url, vtt_url, scene = await scene_sprite_info(scene_id)
    except Exception as exc:
        log.debug("trickplay sprite info failed for %s: %s", scene_id, exc)
        return None, None
    if not sprite_url:
        return None, None

    files = (scene or {}).get("files") or []
    duration = float((files[0].get("duration") if files else 0) or 0)
    duration_ms = int(round(duration * 1000))

    if vtt_url:
        try:
            cues = await get_vtt_cues(scene_id, vtt_url)
        except Exception:
            cues = None
        info = _trickplay_info_from_cues(cues or [], duration_ms)
        if info:
            return info, None

    data = await get_sprite_data(scene_id, sprite_url)
    geom = _sprite_geometry(data) if data else None
    if not geom:
        return None, None
    cols, frame_w, frame_h, rows = geom
    count = cols * rows
    interval = int(round(duration_ms / count)) if count and duration_ms > 0 else 0
    if interval <= 0:
        return None, None
    return ({
        "Width": frame_w, "Height": frame_h,
        "TileWidth": cols, "TileHeight": rows,
        "ThumbnailCount": count, "Interval": interval,
    }, data)


async def trickplay_manifest(item: Dict[str, Any], scene_id: str) -> Optional[Dict[str, Any]]:
    """详情 DTO 的 `Trickplay` 清单；无 sprite 时返回 None（客户端看不到该键）。

    形状是 `{mediaSourceId: {"<width>": TrickplayInfoDto}}`——key 必须是正在
    播放的 MediaSource 的 Id（客户端拿它查清单），不是场景 id。
    """
    info, _data = await _trickplay_info_for(scene_id)
    if not info:
        return None
    sources = item.get("MediaSources") or []
    source_id = (sources[0].get("Id") if sources else None) or item.get("Id") or ""
    if not source_id:
        return None
    return {str(source_id): {str(info.get("Width")): info}}


def _fmt_seconds(value: float) -> str:
    """Jellyfin 的 {0:0.###}（不变文化）：最多三位小数、去掉尾随零。"""
    text = ("%.3f" % value).rstrip("0").rstrip(".")
    return text or "0"


def _trickplay_playlist(info: Optional[Dict[str, Any]]) -> str:
    """tiles.m3u8 正文，形状照抄 Jellyfin 的 TrickplayManager.GetHlsPlaylist。"""
    if not info:
        return ""
    width = int(info.get("Width") or 0)
    height = int(info.get("Height") or 0)
    tile_w = int(info.get("TileWidth") or 0)
    tile_h = int(info.get("TileHeight") or 0)
    count = int(info.get("ThumbnailCount") or 0)
    interval_ms = int(info.get("Interval") or 0)
    if min(width, height, tile_w, tile_h, count, interval_ms) <= 0:
        return ""

    per_tile = tile_w * tile_h
    tile_count = max(1, -(-count // per_tile))
    thumb_seconds = interval_ms / 1000.0

    lines = [
        "#EXTM3U",
        "#EXT-X-TARGETDURATION:%d" % tile_count,
        "#EXT-X-VERSION:7",
        "#EXT-X-MEDIA-SEQUENCE:1",
        "#EXT-X-PLAYLIST-TYPE:VOD",
        "#EXT-X-IMAGES-ONLY",
    ]
    for index in range(tile_count):
        thumbs_on_tile = per_tile if index < tile_count - 1 else count - index * per_tile
        lines.append("#EXTINF:%s," % _fmt_seconds(thumb_seconds * thumbs_on_tile))
        lines.append("#EXT-X-TILES:RESOLUTION=%dx%d,LAYOUT=%dx%d,DURATION=%s"
                     % (width, height, tile_w, tile_h, _fmt_seconds(thumb_seconds)))
        lines.append("%d.jpg" % index)
    lines.append("#EXT-X-ENDLIST")
    return "\n".join(lines) + "\n"


def _scene_id_of(item_id: str) -> Optional[str]:
    """scene-<id> → <id>；其它条目返回 None（调用方回 404）。"""
    if not item_id or not item_id.startswith("scene-"):
        return None
    return item_id.split("-", 1)[1].split("-")[0] or None


# ===========================================================================
# 端点 1：ThumbnailSet（Emby 进度条帧表）
# ===========================================================================

@router.get("/Items/{item_id}/ThumbnailSet")
@router.get("/Users/{user_id}/Items/{item_id}/ThumbnailSet")
async def thumbnail_set(item_id: str, request: Request, user_id: str = "") -> Response:
    """GET /Items/{item_id}/ThumbnailSet — 进度条拖动预览的帧表（JSON）。

    帧位置来自 Stash 的 VTT cue（权威时间戳），没有 VTT 才按 sprite 网格
    推算；无 sprite 时返回 200 + 空 Thumbnails（404 会让客户端判断路径模糊）。
    """
    scene_id = _scene_id_of(item_id)
    if not scene_id:
        return Response(status_code=404)
    try:
        sprite_url, vtt_url, scene = await scene_sprite_info(scene_id)
        if not sprite_url:
            log.debug("ThumbnailSet: no sprite for %s", item_id)
            return JSONResponse({"AspectRatio": None, "Thumbnails": []})

        files = scene.get("files") or []
        width = height = None
        duration = 0.0
        if files:
            width = files[0].get("width")
            height = files[0].get("height")
            duration = float(files[0].get("duration") or 0)

        data = await get_sprite_data(scene_id, sprite_url)
        if not data:
            return Response(status_code=404)

        cues = await get_vtt_cues(scene_id, vtt_url) if vtt_url else None
        if cues:
            thumbnails = [
                {"PositionTicks": cue[0] * 10000, "ImageTag": f"thumb_{i}"}
                for i, cue in enumerate(cues)
            ]
            frame_count = len(cues)
        else:
            frame_count = _sprite_frame_count(data)
            if not frame_count:
                return Response(status_code=404)
            if duration <= 0 or frame_count <= 1:
                interval_ms = 10000
            else:
                interval_ms = int(duration * 1000 / frame_count)
            thumbnails = [
                {"PositionTicks": i * interval_ms * 10000, "ImageTag": f"thumb_{i}"}
                for i in range(frame_count)
            ]

        aspect = None
        if width and height and height > 0:
            aspect = round(width / height, 4)

        # URL 稳定、内容静态：长缓存 + ETag（sprite 重生成 → 帧数/时长变 → 自动失效）
        etag = f'"{scene_id}-{frame_count}-{int(duration)}"'
        headers = {"Cache-Control": "public, max-age=86400", "ETag": etag}
        if request.headers.get("if-none-match") == etag:
            return Response(status_code=304, headers=headers)
        return JSONResponse({"AspectRatio": aspect, "Thumbnails": thumbnails},
                            headers=headers)
    except Exception as exc:
        log.warning("ThumbnailSet %s failed: %s", item_id, exc)
        return Response(status_code=404)


# ===========================================================================
# 端点 2：单帧裁图
# ===========================================================================

@router.get("/Items/{item_id}/Images/Thumbnail")
@router.get("/Users/{user_id}/Items/{item_id}/Images/Thumbnail")
async def thumbnail_image(item_id: str, request: Request, user_id: str = "") -> Response:
    """GET /Items/{item_id}/Images/Thumbnail — 按 `tag=thumb_<i>` 裁一帧。

    输出 sprite 原始帧（160×90 量级，~4KB/帧），不做 maxWidth 放大。
    """
    scene_id = _scene_id_of(item_id)
    if not scene_id:
        return Response(status_code=404)
    tag = request.query_params.get("tag", "") or ""
    if not tag.startswith("thumb_"):
        return Response(status_code=404)
    try:
        index = int(tag[len("thumb_"):])
    except ValueError:
        return Response(status_code=404)

    cache_key = ("thumb", scene_id, index, 160)
    hit = _FRAME_CACHE.get(cache_key)
    if hit is not None:
        return Response(content=hit, media_type="image/jpeg", headers=_THUMB_CACHE_HEADERS)
    try:
        sprite_url, vtt_url, _scene = await scene_sprite_info(scene_id)
        if not sprite_url:
            return Response(status_code=404)
        data = await get_sprite_data(scene_id, sprite_url)
        if not data:
            return Response(status_code=404)
        cues = await get_vtt_cues(scene_id, vtt_url) if vtt_url else None
        frame = await cut_frame(scene_id, index, cues, data=data)
        if frame is None:
            return Response(status_code=404)
        buf = io.BytesIO()
        frame.save(buf, format="JPEG", quality=90)
        jpeg = buf.getvalue()
        _FRAME_CACHE.put(cache_key, jpeg)
        return Response(content=jpeg, media_type="image/jpeg", headers=_THUMB_CACHE_HEADERS)
    except Exception as exc:
        log.warning("Thumbnail image %s tag=%s failed: %s", item_id, tag, exc)
        return Response(status_code=404)


# ===========================================================================
# 端点 3：章节图
# ===========================================================================

@router.get("/Items/{item_id}/Images/Chapter/{index}")
@router.get("/Users/{user_id}/Items/{item_id}/Images/Chapter/{index}")
async def chapter_image(item_id: str, index: str, request: Request, user_id: str = "") -> Response:
    """GET /Items/{item_id}/Images/Chapter/{index} — 章节缩略图。

    客户端把章节序号放在 `tag=chapter_<i>` 里（路径 index 常固定为 0），所以
    tag 权威、路径只作兜底。有 Stash marker 时优先代理 marker 的
    preview/screenshot；没有就按 sprite 帧裁切。
    """
    scene_id = _scene_id_of(item_id)
    if not scene_id:
        return Response(status_code=404)

    idx = -1
    tag = request.query_params.get("tag", "") or ""
    if tag.startswith("chapter_"):
        try:
            idx = int(tag[len("chapter_"):])
        except ValueError:
            idx = -1
    if idx < 0:
        try:
            idx = int(index)
        except (TypeError, ValueError):
            return Response(status_code=404)
    if idx < 0:
        return Response(status_code=404)

    try:
        markers = await fetch_scene_markers(scene_id)
        marker = markers[idx] if markers and idx < len(markers) else None
        shot = None
        if marker:
            shot = marker.get("preview") or marker.get("screenshot")
        payload: Optional[bytes] = None
        content_type = "image/jpeg"
        if shot:
            fetched = await fetch_from_stash(shot, timeout=15)
            if fetched:
                payload, content_type = fetched[0], fetched[1] or "image/jpeg"
        if not payload:
            sprite_url, vtt_url, _scene = await scene_sprite_info(scene_id)
            if not sprite_url:
                return Response(status_code=404)
            data = await get_sprite_data(scene_id, sprite_url)
            if not data:
                return Response(status_code=404)
            cues = await get_vtt_cues(scene_id, vtt_url) if vtt_url else None
            frame = await cut_frame(scene_id, idx, cues, data=data)
            if frame is None:
                return Response(status_code=404)
            buf = io.BytesIO()
            frame.save(buf, format="JPEG", quality=90)
            payload, content_type = buf.getvalue(), "image/jpeg"
        if not payload:
            return Response(status_code=404)
        return Response(content=payload, media_type=content_type,
                        headers=_IMAGE_CACHE_HEADERS)
    except Exception as exc:
        log.warning("Chapter image %s/%s failed: %s", item_id, idx, exc)
        return Response(status_code=404)


# ===========================================================================
# 端点 4：图片清单
# ===========================================================================

def _primary_image_tag(scene_id: str, scene: Dict[str, Any]) -> str:
    """与 mapping.scene.format_jellyfin_item 一致的封面 tag。

    直接复用那份的 poster_crop_tags 读取与 md5 版本摘要算法，避免两处漂移
    （客户端按 (ItemId, ImageTag) 缓存图片，tag 不一致会出现「清单说有图、
    实际取到另一版」）。
    """
    tag_names = {t.get("name", "").strip().lower()
                 for t in scene.get("tags") or [] if t.get("name")}
    loader = getattr(scene_map, "_load_poster_crop_tags", None)
    try:
        crop_tags = set(loader()) if loader else set()
    except Exception:
        crop_tags = set(runtime.POSTER_CROP_TAGS or [])
    is_orig = (not bool(tag_names & crop_tags)) if crop_tags else False
    image_version = hashlib.md5(str(scene.get("updated_at") or "").encode()).hexdigest()[:8]
    tag = f"p{scene_id}-{image_version}"
    return tag + "-orig" if is_orig else tag


@router.get("/Items/{item_id}/Images")
@router.get("/Users/{user_id}/Items/{item_id}/Images")
async def item_images(item_id: str, request: Request, user_id: str = "") -> Response:
    """`GET /Items/{item_id}/Images` — 图片类型清单（详情页的封面/背景槽位）。

    scene 条目：Primary + Backdrop(截图) [+ Backdrop(1) 动画预览]；其余条目
    保持 Primary + Backdrop 两条占位。
    """
    if not item_id:
        return JSONResponse([])
    # 库磁贴的 32hex GUID（THRU3D_GUID_IDS）与 Images/{type} 同口径先还原，
    # 否则清单里的 Path 指回 GUID 那张不存在的图（延迟 import：router 引入了本模块）。
    from ..router import _resolve_library_id

    item_id = _resolve_library_id(request, item_id)

    if item_id.startswith("scene-"):
        sid = item_id.split("-", 1)[1]
        try:
            res = await stash_query(
                "query($id: ID!) { findScene(id: $id) { updated_at tags { name } paths { preview } } }",
                {"id": sid},
            )
            scene = ((res or {}).get("data") or {}).get("findScene") or {}
        except Exception as exc:
            log.warning("Images list %s failed: %s", item_id, exc)
            scene = {}
        primary_tag = _primary_image_tag(sid, scene)
        entries = [
            {"ImageIndex": 0, "ImageTag": primary_tag, "ImageType": "Primary",
             "Path": f"Items/{item_id}/Images/Primary"},
            {"ImageIndex": 0, "ImageTag": f"b{sid}", "ImageType": "Backdrop",
             "Path": f"Items/{item_id}/Images/Backdrop"},
        ]
        if (scene.get("paths") or {}).get("preview"):
            entries.append({
                "ImageIndex": 1,
                "ImageTag": f"b{sid}-prev",
                "ImageType": "Backdrop",
                "Path": f"Items/{item_id}/Images/Backdrop/1",
            })
        return JSONResponse(entries)

    return JSONResponse([
        {"ImageIndex": 0, "ImageTag": f"p{item_id}", "ImageType": "Primary",
         "Path": f"Items/{item_id}/Images/Primary"},
        {"ImageIndex": 0, "ImageTag": f"b{item_id}", "ImageType": "Backdrop",
         "Path": f"Items/{item_id}/Images/Backdrop"},
    ])


# ===========================================================================
# 端点 5：Jellyfin Trickplay
# ===========================================================================

@router.get("/Videos/{item_id}/Trickplay/{width}/tiles.m3u8")
async def trickplay_playlist_endpoint(item_id: str, width: str, request: Request) -> Response:
    """`GET /Videos/{id}/Trickplay/{width}/tiles.m3u8` — 图集清单。"""
    scene_id = _scene_id_of(item_id)
    if not scene_id:
        return Response(status_code=404)
    info, _data = await _trickplay_info_for(scene_id)
    body = _trickplay_playlist(info)
    if not body:
        return Response(status_code=404)
    return Response(content=body, media_type="application/vnd.apple.mpegurl",
                    headers={"Cache-Control": "no-cache"})


@router.get("/Videos/{item_id}/Trickplay/{width}/{index}.jpg")
async def trickplay_tile(item_id: str, width: str, index: str, request: Request) -> Response:
    """`GET /Videos/{id}/Trickplay/{width}/{index}.jpg` — 图集本体。

    Stash 只导出一张雪碧图（格数 ≥ 帧数），所以 index 恒为 0；其他 index
    一律 404，与「sprite 从未生成」的服务器表现同形。
    """
    scene_id = _scene_id_of(item_id)
    if not scene_id:
        return Response(status_code=404)
    try:
        if int(index) != 0:
            return Response(status_code=404)
    except (TypeError, ValueError):
        return Response(status_code=404)

    sprite_url, _vtt_url, _scene = await scene_sprite_info(scene_id)
    if not sprite_url:
        return Response(status_code=404)
    data = await get_sprite_data(scene_id, sprite_url)
    if not data:
        return Response(status_code=404)
    return Response(content=data, media_type="image/jpeg",
                    headers={"Cache-Control": "public, max-age=86400"})


# ===========================================================================
# 端点 6：字幕
# ===========================================================================

async def _subtitle_response(item_id: str, subtitle_index: str) -> Response:
    """把 Jellyfin 的 MediaStreams 序号映射回 Stash caption 并取字幕文件。

    Jellyfin 编号是「视频 + 可选音频 + 字幕」，所以先减 a/v 偏移，再退回
    1-based 兜底；取不到一律 404（客户端据此认为该条目无字幕）。
    """
    scene_id = _scene_id_of(item_id)
    if not scene_id:
        return Response(status_code=404)
    try:
        wanted = int(subtitle_index)
    except (TypeError, ValueError):
        return Response(status_code=404)

    try:
        res = await stash_query(
            """query FindScene($id: ID!) {
                findScene(id: $id) {
                    files { audio_codec }
                    captions { language_code caption_type }
                }
            }""",
            {"id": scene_id},
        )
        scene = ((res or {}).get("data") or {}).get("findScene") or {}
        captions = scene.get("captions") or []
        if not captions:
            return Response(status_code=404)

        files = scene.get("files") or []
        has_audio = bool(files and (files[0].get("audio_codec") or ""))
        offset = 2 if has_audio else 1
        idx = wanted - offset
        if idx < 0 or idx >= len(captions):
            idx = wanted - 1
        if idx < 0 or idx >= len(captions):
            return Response(status_code=404)

        caption = captions[idx] or {}
        caption_type = (caption.get("caption_type") or "").lower()
        if caption_type not in ("srt", "vtt"):
            caption_type = "vtt"
        lang = caption.get("language_code") or "en"
        base = str(runtime.STASH_URL or "").rstrip("/")
        url = f"{base}/scene/{scene_id}/caption?lang={lang}&type={caption_type}"
        fetched = await fetch_from_stash(url, timeout=30)
        if not fetched or not fetched[0]:
            return Response(status_code=404)
        media_type = "application/x-subrip" if caption_type == "srt" else "text/vtt"
        return Response(
            content=fetched[0],
            media_type=media_type,
            headers={"Content-Disposition": f'attachment; filename="subtitle.{caption_type}"'},
        )
    except Exception as exc:
        log.warning("subtitle %s/%s failed: %s", item_id, subtitle_index, exc)
        return Response(status_code=404)


@router.get("/Videos/{item_id}/Subtitles/{subtitle_index}/Stream.srt")
async def subtitle_srt(item_id: str, subtitle_index: str, request: Request) -> Response:
    return await _subtitle_response(item_id, subtitle_index)


@router.get("/Videos/{item_id}/Subtitles/{subtitle_index}/Stream.vtt")
async def subtitle_vtt(item_id: str, subtitle_index: str, request: Request) -> Response:
    return await _subtitle_response(item_id, subtitle_index)


@router.get("/Videos/{item_id}/Subtitles/{subtitle_index}/0/Stream.srt")
async def subtitle_srt_indexed(item_id: str, subtitle_index: str, request: Request) -> Response:
    return await _subtitle_response(item_id, subtitle_index)


@router.get("/Videos/{item_id}/Subtitles/{subtitle_index}/0/Stream.vtt")
async def subtitle_vtt_indexed(item_id: str, subtitle_index: str, request: Request) -> Response:
    return await _subtitle_response(item_id, subtitle_index)


@router.get("/Videos/{item_id}/{item_id2}/Subtitles/{subtitle_index}/0/Stream.srt")
async def subtitle_srt_media_source(item_id: str, item_id2: str, subtitle_index: str,
                                    request: Request) -> Response:
    return await _subtitle_response(item_id, subtitle_index)


@router.get("/Videos/{item_id}/{item_id2}/Subtitles/{subtitle_index}/0/Stream.vtt")
async def subtitle_vtt_media_source(item_id: str, item_id2: str, subtitle_index: str,
                                    request: Request) -> Response:
    return await _subtitle_response(item_id, subtitle_index)


@router.get("/Videos/{item_id}/{item_id2}/Subtitles/{subtitle_index}/Stream.srt")
async def subtitle_srt_media_source_plain(item_id: str, item_id2: str, subtitle_index: str,
                                          request: Request) -> Response:
    return await _subtitle_response(item_id, subtitle_index)


@router.get("/Videos/{item_id}/{item_id2}/Subtitles/{subtitle_index}/Stream.vtt")
async def subtitle_vtt_media_source_plain(item_id: str, item_id2: str, subtitle_index: str,
                                          request: Request) -> Response:
    return await _subtitle_response(item_id, subtitle_index)
