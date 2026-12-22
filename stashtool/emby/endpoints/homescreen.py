"""Emby 4.10 网页端首页：分区清单 + 分区数据。

Emby 4.10 的首页不是直接拉 `/Items/Latest`，而是：

1. `GET /Users/{uid}/HomeSections` → **数组**，每个元素描述一个分区
   （分区类型 `userviews` / `resume` / `resumeaudio` / `latestmedia`）；
2. 客户端按分区再打 `GET /Users/{uid}/Sections/{sectionId}/Items`。

这两条缺任何一条，网页端首页就只剩「sections.splice is not a function / 重试」
——因为 fallback 返回的是 `{Items: [], …}` 对象，客户端会对它调 `.splice`。
"""
from __future__ import annotations

import logging
from typing import Any, Dict, List

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from ..request_params import settings_of

log = logging.getLogger("stashtool.emby.homescreen")

router = APIRouter()

_SCENE_FIELDS = (
    "id title code date details play_count resume_time last_played_at "
    "files { path basename duration size video_codec audio_codec width height frame_rate bit_rate } "
    "studio { id name tags { name id } parent_studio { id name tags { name id } } } "
    "tags { name id } performers { name id image_path gender birthdate } "
    "captions { language_code caption_type } created_at updated_at "
    "url urls stash_ids { endpoint stash_id } paths { preview }"
)


async def _views(request: Request) -> List[Dict[str, Any]]:
    """当前媒体库磁贴（与 /Users/{uid}/Views 同一份，含公共模式过滤）。"""
    from ..router import _libraries  # 延迟导入，避免与 router 循环

    return _libraries(request)


async def _recent_scenes(request: Request, parent_id: str, limit: int) -> List[Dict[str, Any]]:
    from .. import compat, runtime
    from ..mapping.scene import format_jellyfin_item
    from ..request_params import stash_of
    from ..router import _scene_scope

    stash = stash_of(request)
    variables: Dict[str, Any] = {
        "filter": {"per_page": limit, "page": 1, "sort": "created_at", "direction": "DESC"}}
    scope = await _scene_scope(request, parent_id) if parent_id else {}
    if scope:
        variables["scene_filter"] = scope
    data = await stash.query(
        "query($filter: FindFilterType, $scene_filter: SceneFilterType) {"
        " findScenes(filter: $filter, scene_filter: $scene_filter) "
        f"{{ scenes {{ {_SCENE_FIELDS} }} }} }}", variables)
    scenes = (data.get("findScenes") or {}).get("scenes") or []
    crop = list(getattr(runtime, "POSTER_CROP_TAGS", []) or [])
    return [compat.apply_scene_aspect(
        format_jellyfin_item(s, parent_id=parent_id or "stash-scenes"), s, crop)
        for s in scenes]


async def _latest_items(request: Request, parent_id: str, limit: int) -> List[Dict[str, Any]]:
    """首页「最新<库名>」一行的条目。

    磁贴型库（演员 / 工作室 / 合集）出的是**容器本身**（BoxSet），按入库时间倒序；
    其余（场景库 / 标签库 / 自定义库 / 系列…）出该库范围内的场景。
    上游 sjp 的行为一致：`/Items/Latest?ParentId=<演员库>` 回 BoxSet 数组。
    """
    from ..router import _CONTAINER_LIBS, _folders

    if parent_id in _CONTAINER_LIBS:
        res = await _folders(request, parent_id, limit, 0, "",
                             sort="created_at", direction="DESC")
        return list(res.get("Items") or [])
    return await _recent_scenes(request, parent_id, limit)


@router.get("/Users/{user_id}/HomeSections")
async def home_sections(user_id: str, request: Request):
    """首页分区清单（数组）。结构照 Emby 4.10：我的媒体 / 继续观看 / 每个库的「最新」。"""
    views = await _views(request)
    sections: List[Dict[str, Any]] = [
        {"Name": "我的媒体", "Id": "smalllibrarytiles", "SectionType": "userviews",
         "CardSizeOffset": -1, "Monitor": [], "ItemTypes": [], "ExcludedFolders": [],
         "Query": {"StudioIds": [], "TagIds": [], "GenreIds": [], "CollectionTypes": []}},
        {"Name": "继续观看", "Id": "resume", "SectionType": "resume", "CardSizeOffset": 0},
        {"Name": "继续收听", "Id": "resumeaudio", "SectionType": "resumeaudio",
         "CardSizeOffset": 0},
    ]
    for view in views:
        # router.libraries() 的输出是内部形状（小写 id/name），Emby 形状在端点里才转换
        vid = view.get("id") or view.get("Id")
        if not vid:
            continue
        label = view.get("name") or view.get("Name") or ""
        sections.append({
            "Name": f"最新{label}",
            "Id": f"latestmedia_{vid}",
            "SectionType": "latestmedia",
            "CollectionType": view.get("collection_type") or view.get("CollectionType"),
            "ParentId": vid,
            "Monitor": [],
            "ItemTypes": [],
            "ExcludedFolders": [],
            "CardSizeOffset": 0,
            "IncludeNextUpInResume": True,
            "Query": {"StudioIds": [], "TagIds": [], "GenreIds": [],
                      "CollectionTypes": [], "ParentId": vid},
        })
    return sections


@router.get("/Users/{user_id}/Sections/{section_id}/Items")
async def sections_items(user_id: str, section_id: str, request: Request):
    """分区内容。`latestmedia_<库id>` 走该库的场景；`smalllibrarytiles` 走库列表。"""
    low = (section_id or "").lower()

    if low.startswith("latestmedia_"):
        parent_id = section_id[len("latestmedia_"):]
        try:
            limit = int(request.query_params.get("Limit") or 16)
        except (TypeError, ValueError):
            limit = 16
        limit = max(1, min(limit, 100))
        try:
            items = await _latest_items(request, parent_id, limit)
        except Exception as exc:  # noqa: BLE001
            log.warning("section %s failed: %s", section_id, exc)
            items = []
        return {"Items": items, "TotalRecordCount": len(items), "StartIndex": 0}

    if low in ("smalllibrarytiles", "userviews", "librarytiles"):
        from ..router import user_views

        return await user_views(user_id, request)

    if low == "resume":
        # 与 /Users/{uid}/Items/Resume 共用同一份实现（别各写一份，字段包会漂）
        from .user_actions import endpoint_user_items_resume

        return await endpoint_user_items_resume(request, user_id)

    if low == "resumeaudio":
        return {"Items": [], "TotalRecordCount": 0, "StartIndex": 0}

    log.debug("section %s 未实现，回空列表", section_id)
    return {"Items": [], "TotalRecordCount": 0, "StartIndex": 0}
