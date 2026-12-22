"""主题视频 / 预告片（`preview-scene-*` 虚拟条目）—— 逐函数移植自 sjp
`vendor/sjp/patches/emby_compat.py` 的 ThemeMedia 段，只换依赖：

    stash_jellyfin_proxy.stash.client.stash_query  → stashtool.emby.runtime.stash_query
    runtime.SERVER_ID / STASH_URL                  → 同上（runtime 桥到 Settings）
    _cfg("THEME_VIDEO_BACKDROP"/"TRAILER_PREVIEW") → settings.get(...)

为什么值得整段搬：Emby 网页端的背景主题视频/预告片是**播放器行为**，
Id 前缀、MediaSource 形态、OwnerId、moov 尾部取时长这些细节任何一个错位，
表现都是"背景视频不切换 / 一直挂在那 / 预告片点不动"。这些结论是线上调出来的，
重写一遍只会重新踩一遍。
"""
from __future__ import annotations

import logging
import struct
import time
from collections import OrderedDict
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, Response
from ..request_params import settings_of

from .. import media_cache, media_source as media_source_builder, runtime
from ..public_mode import public_test_video_url
from ..runtime import stash_query

log = logging.getLogger("stashtool.emby.theme")

router = APIRouter()

THEME_ITEM_PREFIX = "preview-scene-"

# 缓存实现/TTL/容量都在 media_cache（theme_info 600s、theme_ticks 6h、各 512 条）
_THEME_INFO = media_cache.theme_info_cache
_THEME_TICKS = media_cache.theme_ticks_cache
_MISS = object()


def _flag(request: Request, key: str) -> bool:
    raw = settings_of(request).get(key)
    if raw is None or raw == "":
        return True
    return str(raw).strip().lower() not in ("0", "false", "no", "off")


def theme_scene_id(item_id: str) -> Optional[str]:
    """`preview-scene-179` → `179`；不是这类 id 返回 None。"""
    if not item_id or not item_id.startswith(THEME_ITEM_PREFIX):
        return None
    sid = item_id[len(THEME_ITEM_PREFIX):].split("?")[0]
    return sid if sid.isdigit() else None


async def theme_scene_info(scene_id: str) -> Optional[Dict[str, Any]]:
    """场景标题 + 有没有预览片（TTL 缓存：详情页每次 itemshow 只查一次）。"""
    hit = _THEME_INFO.get(scene_id, _MISS)
    if hit is not _MISS:
        return hit
    info = None
    try:
        res = await stash_query(
            "query ThemeScene($id: ID!) { findScene(id: $id) { id title code paths { preview } } }",
            {"id": scene_id})
        scene = ((res or {}).get("data") or {}).get("findScene")
        if scene:
            info = {
                "title": scene.get("title") or scene.get("code") or "",
                "preview": bool((scene.get("paths") or {}).get("preview")),
            }
    except Exception as exc:  # noqa: BLE001
        log.debug("theme scene lookup failed for %s: %s", scene_id, exc)
    _THEME_INFO.put(scene_id, info)
    return info


async def theme_preview_ticks(scene_id: str) -> Optional[int]:
    """预览片时长（ticks）。Stash 生成的 mp4 moov 在尾部：取尾部 256KB 解 mvhd。"""
    hit = _THEME_TICKS.get(scene_id, _MISS)
    if hit is not _MISS:
        return hit
    ticks = None
    try:
        import httpx

        url = f"{str(runtime.STASH_URL).rstrip('/')}/scene/{scene_id}/preview"
        headers = {"Range": "bytes=-262144"}
        if runtime.STASH_API_KEY:
            headers["ApiKey"] = str(runtime.STASH_API_KEY)
        async with httpx.AsyncClient(timeout=httpx.Timeout(20.0, connect=10.0),
                                     follow_redirects=True) as client:
            resp = await client.get(url, headers=headers)
        body = resp.content
        j = body.rfind(b"mvhd")
        if j >= 0 and len(body) >= j + 24:
            version = body[j + 4]
            if version == 0:
                timescale, duration = struct.unpack(">II", body[j + 16:j + 24])
            elif len(body) >= j + 32:
                timescale = struct.unpack(">I", body[j + 20:j + 24])[0]
                duration = struct.unpack(">Q", body[j + 24:j + 32])[0]
            else:
                timescale = duration = 0
            if timescale:
                ticks = int(duration / timescale * 10_000_000)
    except Exception as exc:  # noqa: BLE001
        log.debug("theme preview ticks failed for %s: %s", scene_id, exc)
    _THEME_TICKS.put(scene_id, ticks)
    return ticks


def theme_media_source(item_id: str, ticks: Optional[int],
                       public_url: str = "") -> Dict[str, Any]:
    ms_id = "preview-" + (item_id[len(THEME_ITEM_PREFIX):] or item_id)
    return media_source_builder.preview_media_source(
        ms_id=ms_id, item_id=item_id, ticks=ticks, public_url=public_url)



def theme_video_item(scene_id: str, info: Dict[str, Any], ticks: Optional[int]) -> Dict[str, Any]:
    item_id = THEME_ITEM_PREFIX + scene_id
    title = info.get("title") or f"场景 {scene_id}"
    return {
        "Name": f"{title} · 预览",
        "SortName": title,
        "Id": item_id,
        "ServerId": runtime.SERVER_ID,
        "Type": "Video",
        "MediaType": "Video",
        "IsFolder": False,
        "IsVirtual": True,
        "Container": "mp4",
        "VideoType": "VideoFile",
        "ExtraType": "ThemeVideo",
        "RunTimeTicks": ticks,
        "Chapters": [],
        "People": [],
        "Genres": [],
        "TagItems": [],
        "UserData": {
            "Played": False, "PlayCount": 0, "IsFavorite": False,
            "PlaybackPositionTicks": 0, "Key": item_id, "ItemId": item_id,
        },
    }


def theme_trailer_item(scene_id: str, info: Dict[str, Any], ticks: Optional[int]) -> Dict[str, Any]:
    """Emby 4.10 的 LocalTrailers 条目：Type/ExtraType 都是 Trailer，裸数组。"""
    item_id = THEME_ITEM_PREFIX + scene_id
    title = info.get("title") or f"场景 {scene_id}"
    return {
        "Name": f"{title} · 预告",
        "SortName": title,
        "Id": item_id,
        "ServerId": runtime.SERVER_ID,
        "Type": "Trailer",
        "ExtraType": "Trailer",
        "MediaType": "Video",
        "IsFolder": False,
        "IsVirtual": True,
        "Container": "mp4",
        "VideoType": "VideoFile",
        "RunTimeTicks": ticks,
        "ImageTags": {},
        "BackdropImageTags": [],
        "UserData": {
            "Played": False, "PlayCount": 0, "IsFavorite": False,
            "PlaybackPositionTicks": 0, "Key": item_id, "ItemId": item_id,
        },
    }


def _theme_result(items: List[Dict[str, Any]], owner_id: str = "") -> Dict[str, Any]:
    """ThemeMediaResult。**OwnerId 必须给**：客户端拿它跟 currentOwnerId 比较，
    缺了会导致第一条之后再也不切换（背景视频一直挂着）。"""
    return {"Items": items, "TotalRecordCount": len(items), "OwnerId": owner_id}


async def _theme_media_payload(item_id: str, request: Request) -> Dict[str, Any]:
    want_videos = (request.query_params.get("EnableThemeVideos") or "true").strip().lower() != "false"
    videos: List[Dict[str, Any]] = []
    scene_id = item_id[len("scene-"):] if item_id.startswith("scene-") else ""
    if want_videos and scene_id.isdigit() and _flag(request, "THEME_VIDEO_BACKDROP"):
        info = await theme_scene_info(scene_id)
        if info and info.get("preview"):
            videos.append(theme_video_item(scene_id, info, await theme_preview_ticks(scene_id)))
    return {
        "ThemeVideosResult": _theme_result(videos, item_id),
        "ThemeSongsResult": _theme_result([], item_id),
        "SoundtrackSongsResult": _theme_result([], ""),
    }


@router.get("/Items/{item_id}/ThemeMedia")
@router.get("/Users/{user_id}/Items/{item_id}/ThemeMedia")
async def theme_media(item_id: str, request: Request, user_id: str = ""):
    return JSONResponse(await _theme_media_payload(item_id, request))


@router.get("/Items/{item_id}/ThemeVideos")
@router.get("/Users/{user_id}/Items/{item_id}/ThemeVideos")
async def theme_videos(item_id: str, request: Request, user_id: str = ""):
    return JSONResponse((await _theme_media_payload(item_id, request))["ThemeVideosResult"])


@router.get("/Items/{item_id}/ThemeSongs")
@router.get("/Users/{user_id}/Items/{item_id}/ThemeSongs")
async def theme_songs(item_id: str, request: Request, user_id: str = ""):
    return JSONResponse(_theme_result([], item_id))


@router.get("/Items/{item_id}/LocalTrailers")
@router.get("/Users/{user_id}/Items/{item_id}/LocalTrailers")
async def local_trailers(item_id: str, request: Request, user_id: str = ""):
    """裸数组（Emby 官方只有带 UserId 的形态）。"""
    items: List[Dict[str, Any]] = []
    scene_id = item_id[len("scene-"):] if item_id.startswith("scene-") else ""
    if scene_id.isdigit() and _flag(request, "TRAILER_PREVIEW"):
        info = await theme_scene_info(scene_id)
        if info and info.get("preview"):
            items.append(theme_trailer_item(scene_id, info, await theme_preview_ticks(scene_id)))
    return JSONResponse(items)


async def playback_for_theme(item_id: str, request: Request) -> Optional[Dict[str, Any]]:
    """`preview-scene-*` 的 PlaybackInfo；不是这类 id 返回 None 交给普通实现。"""
    scene_id = theme_scene_id(item_id)
    if not scene_id:
        return None
    info = await theme_scene_info(scene_id)
    if not (info and info.get("preview")):
        return {"MediaSources": [], "PlaySessionId": f"theme-{scene_id}"}
    return {
        "MediaSources": [theme_media_source(
            item_id, await theme_preview_ticks(scene_id),
            public_test_video_url(settings_of(request)))],
        "PlaySessionId": f"theme-{scene_id}",
    }


async def stream_preview(item_id: str, request: Request):
    """`/Videos/preview-scene-N/stream` —— 代理 Stash 预览片（透传 Range）。"""
    scene_id = theme_scene_id(item_id)
    if not scene_id:
        return None
    if not _flag(request, "THEME_VIDEO_BACKDROP"):
        return JSONResponse({"error": "theme backdrop disabled"}, status_code=404)

    import httpx
    from fastapi.responses import StreamingResponse

    headers: Dict[str, str] = {}
    if request.headers.get("range"):
        headers["Range"] = request.headers["range"]
    if runtime.STASH_API_KEY:
        headers["ApiKey"] = str(runtime.STASH_API_KEY)
    url = f"{str(runtime.STASH_URL).rstrip('/')}/scene/{scene_id}/preview"
    client = httpx.AsyncClient(timeout=httpx.Timeout(60.0, connect=10.0),
                               follow_redirects=True)
    req = client.build_request("GET", url, headers=headers)
    resp = await client.send(req, stream=True)
    passthrough = {k: v for k, v in resp.headers.items()
                   if k.lower() in {"content-type", "content-length", "content-range",
                                    "accept-ranges", "etag", "last-modified"}}

    async def _iter():
        try:
            async for chunk in resp.aiter_raw():
                yield chunk
        finally:
            await resp.aclose()
            await client.aclose()

    return StreamingResponse(_iter(), status_code=resp.status_code, headers=passthrough,
                             media_type=resp.headers.get("content-type", "video/mp4"))
