"""Emby 端点（M0 最小集）。

约定
- 所有响应都是 **Emby 形状**；没有任何 Jellyfin 分支。
- 未知路径不返回 404，而是空 Items（sjp 实测：客户端拿到 404 会整块空白甚至放弃），
  但会打 warning 并带 `X-StashTool-Unhandled: 1` 头，方便自查缺了哪个端点。
"""
from __future__ import annotations

import asyncio
import hashlib
import logging
import os
import time
from typing import Any, Dict, List, Optional, Tuple

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, RedirectResponse, Response, StreamingResponse
from .entity_ids import filter_resolver as _filter_resolver
from .item_query import public_scene_limit, tag_id as _tag_id
from .request_params import paging, settings_of, stash_of

from . import compat, dto, item_query, media_cache, media_source as media_source_builder, runtime
from .. import library_filters, library_paths
from .auth import client_token, require_client_auth
from . import library_cards
from .public_mode import (public_test_video_url, router as public_mode_router)
from .endpoints import avdb as avdb_endpoints
from .endpoints import customcssjs as custom_endpoints
from .endpoints import homescreen as home_endpoints
from .endpoints import bif as bif_endpoints
from .endpoints import media as media_endpoints
from .endpoints import panels as panel_endpoints
from .endpoints import playback_progress as progress_endpoints
from .endpoints import playlists as playlist_endpoints
from .endpoints import user_actions as action_endpoints
from .endpoints import webclient as web_endpoints
from .endpoints import similar as similar_endpoints
from .endpoints import stubs_extra as stub_endpoints
from .endpoints import theme_media as theme_endpoints
from .mapping import genre as genre_map
from . import stream_link
from .mapping.scene import format_jellyfin_item, is_group_favorite, is_series_scene
from .mapping.user import build_user_dto
from .folder_view import (
    _CONTAINER_LIBS, _custom_container, _custom_folders, _folder_detail,
    _folder_item, _folder_rows, _folder_scenes, _folder_sort, _folder_view,
    _folders, _library_scope, _performer_marker_page, _scenes_by_ids,
)
from .util import folder_tree
from .util import performer_stats
from .util import scene_filters
from .util.sort import sort_name_for
from .util.sortmap import (
    MARKER_EARLIEST, MARKER_RUNTIME,
    folder_sort_field, sort_direction, sort_field,
)

log = logging.getLogger("stashtool.emby")

from . import account_routes
from .account_routes import (
    _apply_public_mode, _libraries, _library_id, _public_mode, _resolve_library_id,
    libraries, user_views,
)

router = APIRouter()
router.include_router(account_routes.router)
# 子路由先注册（更具体的路径要赢过下面 /Items/{item_id}/Images/{image_type}
# 与本文件末尾的 catch-all）。
router.include_router(custom_endpoints.router)
router.include_router(public_mode_router)
router.include_router(avdb_endpoints.router)
router.include_router(action_endpoints.router)
router.include_router(home_endpoints.router)
router.include_router(web_endpoints.router)
router.include_router(playlist_endpoints.router)
router.include_router(panel_endpoints.router)
router.include_router(progress_endpoints.router)
router.include_router(similar_endpoints.router)
router.include_router(stub_endpoints.router)
router.include_router(theme_endpoints.router)
router.include_router(bif_endpoints.router)
router.include_router(media_endpoints.router)

# 与 sjp endpoints/items.py 的 scene_fields 逐字一致（客户端字段契约）
SCENE_FIELDS = (
    "id title code date details play_count resume_time last_played_at "
    "files { path basename duration size video_codec audio_codec width height frame_rate bit_rate } "
    "studio { id name tags { name id } parent_studio { id name tags { name id } } } "
    "tags { name id } performers { name id image_path gender birthdate } "
    "captions { language_code caption_type } created_at updated_at "
    "url urls stash_ids { endpoint stash_id } paths { preview }"
)

# 场景/演员/工作室/合集的 SortBy → Stash 字段映射在 util/sortmap.py（按实体白名单）

# ------------------------------------------------------------------ helpers
_custom_library_by_id = library_filters.find_library


def _server_id(request: Request) -> str:
    return str(settings_of(request).get("SERVER_ID"))


def _sort(request: Request, context: str = "scenes", parent_id: str = "") -> Tuple[str, str]:
    """客户端排序参数 → (Stash 字段, 方向)。

    无 SortBy 时的默认值对着 上游 sjp 实测行为：场景库按 DateCreated 倒序，
    标签库（tag-*）按 PlayCount 倒序（sjp 的标签组默认排序）。
    """
    q = request.query_params
    raw = (q.get("SortBy") or q.get("sortBy") or "").strip()
    order = (q.get("SortOrder") or q.get("sortOrder") or "").lower()
    field = sort_field(raw, "scenes")
    if field is None:  # 没给 / 客户端发的是 `default`、`Album` 之类
        if parent_id.startswith("tag-"):
            raw = "playcount"
        elif parent_id.startswith("clib-"):
            # 自定义库可以在配置里带默认排序（导入已保存筛选器时连排序一起搬过来）；
            # 没配时沿用 sjp 的 TAG_GROUPS_DEFAULT_SORT = PlayCount。
            lib = _custom_library_by_id(settings_of(request), parent_id)
            default = library_filters.find_of(lib) if lib else {}
            if default.get("sort"):
                return default["sort"], default.get("direction") or "DESC"
            raw = "playcount"
        else:
            raw = "datecreated" if context == "scenes" else "sortname"
        order = order or ("descending" if context == "scenes" else "ascending")
        field = sort_field(raw, "scenes") or "created_at"
    return field, sort_direction(order)


def _query(request: Request) -> str:
    return (request.query_params.get("searchTerm")
            or request.query_params.get("SearchTerm")
            or request.query_params.get("q") or "").strip()


async def _custom_library(request: Request, lib_id: str) -> Optional[Dict[str, Any]]:
    for lib in settings_of(request).get("CUSTOM_LIBRARIES") or []:
        if isinstance(lib, dict) and lib.get("id") == lib_id:
            return lib
    return None


async def _scene_scope(request: Request, parent_id: str) -> Dict[str, Any]:
    """ParentId → Stash scene_filter 的一部分（实现在 item_query.scene_scope）。"""
    return await item_query.scene_scope(stash_of(request), settings_of(request), parent_id)



@router.get("/Users/{user_id}/Items")
async def users_items(user_id: str, request: Request):
    return await _items(request)


@router.get("/Items")
async def items(request: Request):
    return await _items(request)


async def _items(request: Request) -> Any:
    stash = stash_of(request)
    settings = settings_of(request)
    # 刷新「哪些标签算 Genre」的快照（format_jellyfin_item 同步读它）
    try:
        await genre_map.genre_allowed_names()
    except Exception as exc:  # 快照失败不该让列表挂掉
        log.debug("genre snapshot failed: %s", exc)
    parent_raw = request.query_params.get("ParentId") or request.query_params.get("parentId") or ""
    parent_id = _resolve_library_id(request, parent_raw)
    limit, start = paging(request)
    q = _query(request)

    # 影片详情页的「所属合集」（item.html 的 appearsOnListsItemsContainer）：
    # `/Items?IncludeItemTypes=Playlist,BoxSet&Recursive=true&ListItemIds=<id>`。
    # sjp 没实现这条（上游 sjp 回空），客户端整块不显示；这里按 Emby 语义真做。
    list_item_ids = (request.query_params.get("ListItemIds")
                     or request.query_params.get("listItemIds") or "")
    if list_item_ids:
        return await _included_in(request, list_item_ids, limit, start)

    # 演员页「出演的视频」：网页端 / Swiftfin 发 `PersonIds=performer-<id>`
    # 而不是 ParentId。不接管就会按整库场景返回（页面塞满别人的片，
    # 上游 sjp 对同一个演员只回 8 条，我们曾回 28109 条）。
    person_ids = (request.query_params.get("PersonIds")
                  or request.query_params.get("personIds")
                  or request.query_params.get("PersonId") or "").strip()

    # 库页的 tab：合集 → Stash 合集库；类型 → Genre 列表。
    # 不接管的话两页都会拿到场景列表（上游 sjp 就是这么分的）。
    types = (request.query_params.get("IncludeItemTypes")
             or request.query_params.get("includeItemTypes") or "").lower()
    type_items = {t.strip() for t in types.split(",") if t.strip()}
    if person_ids:
        return await _person_scenes(request, person_ids, type_items, limit, start)

    # 「文件夹」视图：真 Emby 上这是「按磁盘目录浏览」。旧 sjp 对这套请求恒回 0 条
    # （文件夹 tab 永远空），这里按 scene.files[].path 现建目录树。
    #   - 不带 Recursive=true + IncludeItemTypes 含 Folder → 列该库的目录；
    #   - ParentId=folder-* → 列该目录；带 Recursive=true → 目录下所有场景。
    recursive_param = (request.query_params.get("Recursive")
                       or request.query_params.get("recursive") or "").strip().lower()
    recursive = recursive_param == "true"
    # 「明确说不要递归」才算列目录：不带 Recursive 是「默认递归」（Emby 口径），
    # 客户端不带这个参数时依旧是全区影片列表。
    recursive_false = recursive_param == "false"
    sort_by_raw = (request.query_params.get("SortBy")
                   or request.query_params.get("sortBy") or "").lower()
    folder_mode = ("folder" in type_items) or ("isfolder" in sort_by_raw)
    if folder_tree.is_folder_id(parent_id):
        library_id, folder_path = folder_tree.decode(parent_id) or ("", "")
        if recursive:
            return await _folder_scenes(request, library_id, folder_path, limit, start)
        return await _folder_view(request, library_id, parent_id, folder_path, limit, start)
    # Emby 语义：`Recursive=false` + 不带 IncludeItemTypes = 列直属子项（目录 + 文件）。
    # Thru3D 的「文件夹」浏览正是这条（它只发 Recursive=false + ExcludeItemTypes），
    # 不认就退化成整库影片墙，目录导航整块失效。只对「库根」生效，磁贴库/自定义
    # 容器库不算（它们没有磁盘目录）。
    if (parent_id and recursive_false and not folder_mode and not type_items and not q
            and parent_id in {lib["id"] for lib in _libraries(request)}
            and parent_id not in _CONTAINER_LIBS
            and not await _custom_container(request, parent_id)):
        folder_mode = True
    if parent_id and folder_mode and not recursive:
        return await _folder_view(request, parent_id, parent_id, "", limit, start)

    if parent_id:
        if await _custom_container(request, parent_id):
            # 自定义的演员/工作室/合集库：和内置磁贴库同一套列表
            return await _folders(request, parent_id, limit, start, q)
        if "boxset" in type_items:
            return await _folders(request, "stash-groups", limit, start, q)
        if "genre" in type_items:
            from .endpoints.panels import endpoint_genres

            return await endpoint_genres(request)

    # 侧栏「播放列表 / 合集」分组是全局查询（不带 ParentId）：
    # 不接管就会按场景查询，分组里塞满场景（客户端按 Type 过滤后表现为空）。
    if not parent_id and type_items:
        if type_items == {"playlist"}:
            return await playlist_endpoints.list_playlists(request, start, limit)
        if type_items == {"boxset"}:
            return await _folders(request, "stash-groups", limit, start, q)
        # 其余非场景类型（Person/Studio/Series/Season/Genre…）上游 sjp 回空。
        # 不拦就会被当成「整库场景」返回 28109 条：客户端演员页/片商页的
        # 类型探针全变成同一份整库列表（上游 sjp 对这些请求是 0 条）。
        if not (type_items & {"movie", "episode", "video", "folder"}):
            return {"Items": [], "TotalRecordCount": 0, "StartIndex": start}

    # 磁贴行：演员/工作室/合集
    if parent_id in _CONTAINER_LIBS:
        return await _folders(request, parent_id, limit, start, q)

    scope = await _scene_scope(request, parent_id)
    # 客户端筛选：类型(GenreIds)/标签(TagIds)/年份/收藏/已看。
    # 不接这几个参数，「点类型」与「收藏 tab」都退化成整库（旧行为）。
    extra = await scene_filters.scene_extra(request, stash)
    if extra:
        scope = scene_filters.merge(scope, extra)
    sort, direction = _sort(request, parent_id=parent_id)
    # `SortBy=Random&RandomSeed=N`（Thru3D 的随机排序）：Stash 的 `sort: random`
    # 每页重新抽，翻页会重复/漏。按 seed 定序后我们自己在这份顺序上切片。
    seed_raw = (request.query_params.get("RandomSeed")
                or request.query_params.get("randomSeed") or "").strip()
    if sort == "random" and seed_raw.isdigit() and int(seed_raw) > 0:
        all_ids = await item_query.seeded_random_ids(stash, scope, q, int(seed_raw), parent_id)
        window = all_ids[start:start + limit]
        scenes_map = await _scenes_by_ids(stash, window)
        crop_tags = list(getattr(runtime, "POSTER_CROP_TAGS", []) or [])
        items_out = [
            compat.apply_scene_aspect(
                format_jellyfin_item(scenes_map[sid],
                                     parent_id=parent_id or "stash-scenes"),
                scenes_map[sid], crop_tags)
            for sid in window if sid in scenes_map
        ]
        total = len(all_ids)
        cap = public_scene_limit(settings)
        if cap and total > cap:
            total = cap
            items_out = items_out[:max(0, cap - start)]
        return {"Items": items_out, "TotalRecordCount": total, "StartIndex": start}
    variables: Dict[str, Any] = {
        "filter": {"per_page": limit, "page": start // limit + 1,
                   "sort": sort, "direction": direction},
    }
    if q:
        variables["filter"]["q"] = q
    if scope:
        variables["scene_filter"] = scope

    data = await stash.query(
        f"query($filter: FindFilterType, $scene_filter: SceneFilterType) {{"
        f"  findScenes(filter: $filter, scene_filter: $scene_filter) {{"
        f"    count scenes {{ {SCENE_FIELDS} }} }} }}", variables)
    payload = data.get("findScenes") or {}
    scenes = payload.get("scenes") or []
    crop_tags = list(getattr(runtime, "POSTER_CROP_TAGS", []) or [])
    items_out = [compat.apply_scene_aspect(
                     format_jellyfin_item(s, parent_id=parent_id or "stash-scenes"), s, crop_tags)
                 for s in scenes]
    total = int(payload.get("count") or len(items_out))
    cap = public_scene_limit(settings)
    if cap and total > cap:
        total = cap
        items_out = items_out[:max(0, cap - start)]
    return {"Items": items_out, "TotalRecordCount": total, "StartIndex": start}


async def _person_scenes(request: Request, person_ids: str,
                         type_items: set, limit: int, start: int) -> Dict[str, Any]:
    """`PersonIds=performer-<id>` → 该演员出演的场景（上游 sjp 语义）。

    网页端演员页与 Swiftfin 都不用 ParentId，而是把演员名下的场景单独查一遍；
    不接管时 `_items` 会按「整库场景」返回，演员页的「项目」里全是别人的片。
    同一个演员页还会并发探一排 IncludeItemTypes（Person/BoxSet/Series/Video…），
    只有 Movie/Episode 该出场景，其余一律空 —— 否则每条轨都是同一份场景列表。
    """
    stash = stash_of(request)
    empty = {"Items": [], "TotalRecordCount": 0, "StartIndex": start}
    if type_items and not (type_items & {"movie", "episode"}):
        return empty

    raw = str(person_ids).split(",")[0].strip()
    for prefix in ("person-performer-", "performer-", "person-"):
        if raw.startswith(prefix):
            raw = raw[len(prefix):]
            break
    if not raw:
        return empty
    # 客户端（Thru3D / 网页筛选菜单）可以一次勾多个演员，逗号拼起来：
    # 只取第一个会让「多选演员」返回一个人的作品。
    person_raws: List[str] = [raw]
    for token in str(person_ids).split(",")[1:]:
        token = token.strip()
        for prefix in ("person-performer-", "performer-", "person-"):
            if token.startswith(prefix):
                token = token[len(prefix):]
                break
        if token and token not in person_raws:
            person_raws.append(token)

    # Swiftfin 的演员页写死 Limit=20 且不翻页（界面上没有「查看全部」），
    # 上游 sjp 在 start=0 时把一页抬到 MAX_PAGE_SIZE，让人能一次翻完大分部作品。
    max_page = int(runtime.MAX_PAGE_SIZE or 200)
    if start == 0 and limit < max_page:
        limit = max_page

    parent = f"person-{raw}"
    sort, direction = _sort(request, parent_id=parent)
    variables: Dict[str, Any] = {
        "pid": person_raws,
        "filter": {"per_page": limit, "page": start // limit + 1,
                   "sort": sort, "direction": direction},
    }
    data = await stash.query(
        "query($pid: [ID!], $filter: FindFilterType) {"
        "  findScenes(scene_filter: {performers: {value: $pid, modifier: INCLUDES}},"
        "             filter: $filter) { count scenes { " + SCENE_FIELDS + " } } }",
        variables)
    payload = data.get("findScenes") or {}
    scenes = payload.get("scenes") or []
    crop_tags = list(getattr(runtime, "POSTER_CROP_TAGS", []) or [])
    # 网页端会为同一个演员分别探 Movie 与 Episode：上游 sjp 按 SERIES 标签把场景
    # 分成「电影/剧集」两类，Episode 探针在全是单体作品时必须是 0 条。
    wants_episode_only = ("episode" in type_items
                          and "movie" not in type_items
                          and "video" not in type_items)
    wants_movie_only = (("movie" in type_items or "video" in type_items)
                        and "episode" not in type_items)
    items_out: List[Dict[str, Any]] = []
    for scene in scenes:
        is_episode = is_series_scene(scene)
        if wants_episode_only and not is_episode:
            continue
        if wants_movie_only and is_episode:
            continue
        items_out.append(compat.apply_scene_aspect(
            format_jellyfin_item(scene, parent_id=parent), scene, crop_tags))
    total = int(payload.get("count") or len(items_out))
    if (wants_episode_only or wants_movie_only) and len(items_out) < len(scenes):
        # 这一页被类型过滤掉了一部分：按页命中率折算总数，翻页才不会停在 limit。
        total = 0 if not items_out else int(total * len(items_out) / max(len(scenes), 1))
    return {"Items": items_out, "TotalRecordCount": total, "StartIndex": start}


async def _included_in(request: Request, raw_ids: str, limit: int, start: int) -> Dict[str, Any]:
    """`ListItemIds` 反查：某条目属于哪些合集 / 播放列表（详情页「所属合集」）。

    Emby 语义是「Items 里 IncludeItemTypes 指定、包含 ListItemIds 中任一条目」。
    本代理只有场景会被收进合集，所以只解析 `scene-<id>`：
      - Stash 合集（Movie，客户端侧 BoxSet）
      - 播放列表（`PLAYLIST_PARENT_TAG` 命名空间下的标签）
    ids 不认识（或不是 scene）时回空列表 —— 详情页会自己隐藏区块。
    """
    stash = stash_of(request)
    types = {t.strip() for t in
             (request.query_params.get("IncludeItemTypes")
              or request.query_params.get("includeItemTypes") or "").lower().split(",")
             if t.strip()}
    want_groups = not types or "boxset" in types
    want_playlists = not types or "playlist" in types

    scene_ids: List[str] = []
    for piece in str(raw_ids).split(","):
        token = piece.strip()
        if token.startswith("scene-"):
            scene_ids.append(token[len("scene-"):])

    empty = {"Items": [], "TotalRecordCount": 0, "StartIndex": start}
    if not scene_ids:
        return empty

    items: List[Dict[str, Any]] = []
    if want_groups:
        try:
            data = await stash.query(
                "query($ids: [ID!]) { findScenes(ids: $ids, filter: {per_page: -1})"
                " { scenes { id groups { scene_index group {"
                " id name scene_count tags { name } } } } } }",
                {"ids": scene_ids})
        except Exception as exc:  # noqa: BLE001 —— 详情页反查失败不该 500
            log.debug("反查合集失败: %s", exc)
            data = {}
        groups: Dict[str, Dict[str, Any]] = {}
        for scene in ((data.get("findScenes") or {}).get("scenes") or []):
            for link in scene.get("groups") or []:
                group = link.get("group") or {}
                if group.get("id"):
                    groups[group["id"]] = group
        items.extend(
            compat.boxset_dto(
                f"group-{g['id']}", g.get("name") or "",
                scene_count=g.get("scene_count") or 0,
                favorite=is_group_favorite(g),
                sort_name=sort_name_for(g.get("name") or ""),
            )
            for g in groups.values()
        )
    if want_playlists:
        items.extend(
            await playlist_endpoints.included_in_playlists(request, scene_ids))

    items.sort(key=lambda i: (i.get("SortName") or i.get("Name") or "").lower())
    total = len(items)
    return {"Items": items[start:start + limit], "TotalRecordCount": total,
            "StartIndex": start}


# ------------------------------------------------------------------ items detail

@router.get("/Users/{user_id}/Items/{item_id}")
async def user_item(user_id: str, item_id: str, request: Request):
    return await _item(item_id, request)


@router.get("/Items/{item_id}")
async def item(item_id: str, request: Request):
    return await _item(item_id, request)


async def _item(item_id: str, request: Request) -> Any:
    stash = stash_of(request)
    settings = settings_of(request)
    server_id = settings.get("SERVER_ID")
    item_id = _resolve_library_id(request, item_id)
    if folder_tree.is_folder_id(item_id):
        decoded = folder_tree.decode(item_id) or ("", "")
        library_id, path = decoded
        rows = await _folder_rows(request, path)
        view = folder_tree.listing(rows, base=path)
        return JSONResponse(_folder_detail(
            settings, library_id, path, len(view["dirs"]) + len(view["files"]),
            folder_tree.cover_scene(rows, path)))
    if item_id.startswith("scene-"):
        raw = item_id.split("-", 1)[1]
        data = await stash.query(
            f"query($id: ID!) {{ findScene(id: $id) {{ {SCENE_FIELDS} }} }}", {"id": raw})
        scene = data.get("findScene")
        if not scene:
            return JSONResponse({"error": "not found"}, status_code=404)
        # Chapters：Stash marker 优先，没 marker 时用 sprite 帧当伪章节
        # （上游 sjp 对无 marker 的场景也给 Chapters，客户端的章节列表才不会空）
        markers: List[Dict[str, Any]] = []
        try:
            markers = await media_endpoints.fetch_scene_markers(raw)
            if not markers:
                markers = await media_endpoints.build_sprite_chapters(raw)
        except Exception as exc:
            log.debug("chapters for %s failed: %s", item_id, exc)
        crop_tags = list(getattr(runtime, "POSTER_CROP_TAGS", []) or [])
        item = compat.apply_scene_aspect(
            format_jellyfin_item(scene, markers=markers), scene, crop_tags)
        # Trickplay 只能在详情 DTO 上宣告；没有 sprite 时不加这个键，
        # 客户端表现与「服务器没生成过 trickplay」一致。
        try:
            manifest = await media_endpoints.trickplay_manifest(item, raw)
        except Exception as exc:
            log.debug("trickplay manifest for %s failed: %s", item_id, exc)
            manifest = None
        if manifest:
            item["Trickplay"] = manifest
        return compat.enrich_item_detail(item)
    if item_id.startswith(("performer-", "person-")):
        from .mapping.image_policy import performer_item_type
        from .mapping.performer import performer_detail

        item = await performer_detail(
            stash, request, item_id, server_id,
            item_type=performer_item_type(request))
        if not item:
            return JSONResponse({"Items": [], "TotalRecordCount": 0}, status_code=404)
        return JSONResponse(item)
    if item_id.startswith(("studio-", "group-")):
        kind, raw = item_id.split("-", 1)
        # 收藏状态必须读回：工作室内建 favorite 布尔，合集是我们打的 FAVORITE_TAG 标签。
        # 不读的话收藏写成功、详情页仍显示未收藏（上游 sjp 也有这个 bug，未沿用）。
        query = ("query($id: ID!) { findStudio(id: $id) { id name favorite } }" if kind == "studio"
                 else "query($id: ID!) { findGroup(id: $id) { id name tags { name } } }")
        data = await stash.query(query, {"id": raw})
        obj = data.get(f"find{kind.capitalize()}") or {}
        favorite = (bool(obj.get("favorite")) if kind == "studio"
                    else is_group_favorite(obj))
        return compat.boxset_dto(item_id, obj.get("name") or raw, favorite=favorite)
    # 「类型」/「标签」条目自身的详情：网页端从类型 tab 点进去时会先取这一个，
    # 拿 404 就整页「出错」（上游 sjp 这里回的是 {"error":"Not found"}，同样不对）。
    if item_id.startswith("genre-") or (
            item_id.startswith(("tagitem-", "tag-"))
            and item_id.split("-", 1)[1].isdigit()):
        kind, raw = item_id.split("-", 1)
        data = await stash.query(
            "query($id: ID!) { findTag(id: $id) { id name } }", {"id": raw})
        tag = data.get("findTag") or {}
        if not tag:
            return JSONResponse({"error": "not found"}, status_code=404)
        name = (tag.get("name") or raw).strip()
        return JSONResponse({
            "Name": name,
            "SortName": sort_name_for(name),
            "Id": item_id,
            "ServerId": server_id,
            "Type": "Genre" if kind == "genre" else "Tag",
            "IsFolder": False,
            "ImageTags": {"Primary": "img"},
            "ImageBlurHashes": {"Primary": {"img": "000000"}},
            "BackdropImageTags": [],
            "UserData": {"PlaybackPositionTicks": 0, "PlayCount": 0,
                         "IsFavorite": False, "Played": False,
                         "ItemId": item_id, "Key": item_id},
        })
    for lib in _libraries(request):
        if lib["id"] == item_id:
            ct = lib.get("collection_type") or "movies"
            return compat.folder_dto(
                _library_id(request, lib["id"]), lib["name"], ct,
                subviews=compat.library_subviews(ct),
                child_count=await _library_item_count(request, item_id))
    return JSONResponse({}, status_code=404)


async def _library_item_count(request: Request, lib_id: str) -> int:
    """库条目上的 ChildCount/RecursiveItemCount（上游 sjp 给真实总数）。

    磁贴库里数的是磁贴个数（演员/工作室/合集），场景库（含标签库、自定义库）
    数的是 `_scene_scope` 过滤后的场景数。失败回 0：库页还要能打开。
    """
    stash = stash_of(request)
    try:
        lib = _custom_library_by_id(settings_of(request), lib_id)
        if lib and library_filters.is_container(lib):
            mode = library_filters.mode_of(lib)
            spec = library_filters.MODES[mode]
            scope = await _library_scope(request, lib)
            if scope:
                data = await stash.query(
                    f"query($flt: {spec['filter_var']}) {{ {spec['finder']}"
                    f"({spec['filter_arg']}: $flt, filter: {{per_page: 1}}) {{ count }} }}",
                    {"flt": scope})
            else:
                data = await stash.query(
                    f"query {{ {spec['finder']}(filter: {{per_page: 1}}) {{ count }} }}")
            return int(((data or {}).get(spec["finder"]) or {}).get("count") or 0)
        if lib_id == "stash-performers":
            data = await stash.query(
                "query { findPerformers(filter: {per_page: 1}) { count } }")
            return int((data.get("findPerformers") or {}).get("count") or 0)
        if lib_id == "stash-studios":
            # 上游 sjp 数全部工作室（2012），磁贴列表才过滤 scene_count>0（1594）
            data = await stash.query(
                "query { findStudios(filter: {per_page: 1}) { count } }")
            return int((data.get("findStudios") or {}).get("count") or 0)
        if lib_id == "stash-groups":
            data = await stash.query("query { findGroups { count } }")
            return int((data.get("findGroups") or {}).get("count") or 0)
        scope = await _scene_scope(request, lib_id)
        variables: Dict[str, Any] = {"filter": {"per_page": 1}}
        if scope:
            variables["scene_filter"] = scope
            query = ("query($filter: FindFilterType, $scene_filter: SceneFilterType)"
                     " { findScenes(filter: $filter, scene_filter: $scene_filter) { count } }")
        else:
            query = "query($filter: FindFilterType) { findScenes(filter: $filter) { count } }"
        data = await stash.query(query, variables)
        return int((data.get("findScenes") or {}).get("count") or 0)
    except Exception as exc:  # noqa: BLE001 —— 计数失败不该让库页打不开
        log.debug("库条目计数失败 %s: %s", lib_id, exc)
        return 0


# ------------------------------------------------------------------ images

# 原图/整形图（TTL=IMAGE_CACHE_TTL_HOURS，put 时给）与文字图标负缓存（120s / 512 条）：
# 实现都在 media_cache.TTLCache；`_IMAGE_CACHE` 这个别名仍被 admin/api.py 统计与清空。
_IMAGE_CACHE = media_cache.image_cache
_FALLBACK_CACHE = media_cache.fallback_cache

# 生成图标不是真图：客户端/中间层别缓存（上游 sjp `_ICON_CACHE_HEADERS`）。
_ICON_HEADERS = {"Cache-Control": "no-cache, must-revalidate", "Pragma": "no-cache"}


@router.get("/Items/{item_id}/Images/{image_type}")
@router.get("/Items/{item_id}/Images/{image_type}/{index}")
@router.get("/Users/{user_id}/Items/{item_id}/Images/{image_type}")
@router.get("/Users/{user_id}/Items/{item_id}/Images/{image_type}/{index}")
async def item_image(item_id: str, image_type: str, request: Request,
                     user_id: str = "", index: str = "0"):
    stash = stash_of(request)
    settings = settings_of(request)
    if image_type.lower() not in {"primary", "backdrop", "thumb", "logo"}:
        return Response(status_code=404)
    # THRU3D_GUID_IDS 下 /Views 把库磁贴 id 换成 32hex GUID 给 Android 客户端，
    # 它会把同一串 GUID 拼进 `/Items/{id}/Images/Primary`。不还原成
    # stash-*/tag-*/clib-* 就走不到 library_cards → 磁贴图空白（404）。
    item_id = _resolve_library_id(request, item_id)
    path = _image_path(item_id)
    if not path and item_id.startswith("playlist-"):
        # 播放列表没有自己的图：拿列表里的一张场景截图当封面（上游 sjp 无此物）。
        path = await _playlist_cover_path(stash, item_id)
    if not path:
        # 库/标签/自定义库磁贴：上游 sjp 由离线生成器的 APNG 或「场景截图+压暗+库名」
        # 合成卡兜底；Logo 没有对应物，安静回 404（客户端会退回文字标题）。
        if image_type.lower() != "logo":
            art = await library_cards.artwork_for(request, item_id)
            if art:
                return Response(content=art[0], media_type=art[1],
                                headers={"Cache-Control": "public, max-age=86400"})
            # 空播放列表 / 保存的筛选器没有截图可用，上游 sjp 回的是名字文字卡
            if item_id.startswith(("playlist-", "filter-", "filters-")):
                fb = await _image_fallback(stash, item_id, image_type)
                if fb is not None:
                    return Response(content=fb[0], media_type=fb[1],
                                    headers=_ICON_HEADERS)
        return Response(status_code=404)
    # 场景的 Backdrop index 1 是 Stash 动画预览（WebP），不是截图：
    # 上游 sjp 实测 index 0/2/5 都是静态截图（jpeg），只有 1 是 image/webp 的预览片。
    # `BACKDROP_WEBP_FIRST` 打开时顺序反转（0 变预览、1 变截图）——与
    # mapping.scene.format_jellyfin_item 里 BackdropImageTags 的顺序保持一致。
    if path and image_type.lower() == "backdrop" and item_id.startswith("scene-"):
        # avdb 剧照（详情页「剧照」横条里 tag=avdb-<b64番号> 的那些）：
        # 先于原生 index 判定拦下来，否则 index 撞上 preview 槽位会回错图。
        backdrop_tag = request.query_params.get("tag") or ""
        if backdrop_tag.startswith("avdb-"):
            from .endpoints.avdb import avdb_backdrop_image

            try:
                avdb_index = max(0, int(index or 0))
            except (TypeError, ValueError):
                avdb_index = 0
            avdb_response = await avdb_backdrop_image(request, backdrop_tag, avdb_index)
            if avdb_response is not None:
                return avdb_response

        from .mapping.scene import _load_backdrop_webp_first

        try:
            want_index = max(0, int(index or 0))
        except (TypeError, ValueError):
            want_index = 0
        preview_index = 0 if _load_backdrop_webp_first() else 1
        if want_index == preview_index:
            # 上游 sjp 用 Stash 的动画 WebP（/scene/{id}/webp）；新版 Stash 的
            # /preview 已改成 mp4，客户端按静态背景处理会闪一张首帧，
            # 所以优先 webp，个别场景没生成再退 preview。
            data = None
            preview_ttl = int(settings.get("IMAGE_CACHE_TTL_HOURS") or 0) * 3600
            for preview_path in (f"/scene/{item_id.split('-', 1)[1]}/webp",
                                 f"/scene/{item_id.split('-', 1)[1]}/preview"):
                data = _IMAGE_CACHE.get(preview_path) if preview_ttl else None
                if not data:
                    data = await stash.fetch_image(preview_path)
                    if data and preview_ttl:
                        _IMAGE_CACHE.put(preview_path, data, ttl=preview_ttl)
                if data:
                    break
            if not data:
                # 没生成过预览片：静默 404，客户端会退回静态截图槽位
                return Response(status_code=404)
            return Response(content=data["body"], media_type=data["content_type"],
                            headers={"Cache-Control": "public, max-age=86400"})

    ttl = int(settings.get("IMAGE_CACHE_TTL_HOURS") or 0) * 3600
    tag = request.query_params.get("tag") or ""
    max_w, max_h = _requested_size(request)
    variant = await _image_variant(request, stash, item_id, image_type, tag, max_w, max_h)
    cache_key = f"{path}|{variant}|{max_w}x{max_h}"
    cached = _IMAGE_CACHE.get(cache_key) if ttl else None
    if cached:
        body, ctype = cached
    else:
        # 兜底图标只是「此刻 Stash 没有可用图」的临时替代，不能按图片 TTL
        # 常驻（上游 sjp 的报文就叫禁缓存 + 120s 负缓存）：场景补了封面后要能
        # 很快换成真图，否则客户端会一直看到那张文字卡。
        neg = _FALLBACK_CACHE.get(cache_key)
        if neg is not None:
            return Response(content=neg[0], media_type=neg[1],
                            headers=_ICON_HEADERS)
        data = await stash.fetch_image(path)
        body, ctype = (data or {}).get("body"), (data or {}).get("content_type") or ""
        if not body or len(body) < 500 or not str(ctype).startswith("image/") \
                or ctype == "image/svg+xml":
            fb = await _image_fallback(stash, item_id, image_type)
            if fb is None:
                return Response(status_code=404)
            body, ctype = fb
            # 兜底图同样按请求尺寸缩（上游 sjp 的文字图标也吃 maxWidth/maxHeight）
            if max_w and max_h:
                from .util.images import _resize_to_box

                resized = await asyncio.to_thread(_resize_to_box, body, max_w, max_h)
                # _resize_to_box 真缩了就是 JPEG 重编码，Content-Type 得跟着改
                # （上游 sjp 在这些尺寸回 image/jpeg；不改会对不上）
                if resized is not body:
                    body, ctype = resized, "image/jpeg"
            _FALLBACK_CACHE.put(cache_key, (body, ctype))
            return Response(content=body, media_type=ctype, headers=_ICON_HEADERS)
        else:
            body, ctype = await asyncio.to_thread(
                _shape_image, body, ctype, variant, max_w, max_h)
            _FALLBACK_CACHE.pop(cache_key, None)
        if ttl:
            _IMAGE_CACHE.put(cache_key, (body, ctype), ttl=ttl)
    return Response(content=body, media_type=ctype,
                    headers={"Cache-Control": "public, max-age=86400"})


# 原生客户端 UA：命中这些就不是 Emby 网页端（网页端图片请求不带 X-Emby-Client，
# 只能靠 UA 判）。与上游 sjp 的 is_emby_web 同一份名单。
_NATIVE_UA_MARKERS = ("dalvik", "yamby", "infuse", "swiftfin", "senplayer",
                      "okhttp", "exoplayer", "python-urllib", "curl/", "kxmovie")

# scene id → (过期时间, 标签口径, 是否竖版海报)：poster_crop_tags 判定要查 Stash，
# 缓存 10 分钟；标签口径进缓存键，设置页一改标签立刻按新口径重判。
_PORTRAIT_CACHE = media_cache.TTLCache(default_ttl=600)


def _is_web_client(request: Request) -> bool:
    client = (request.headers.get("x-emby-client") or "").lower() \
        or (request.query_params.get("X-Emby-Client") or "").lower()
    if "emby web" in client:
        return True
    ua = (request.headers.get("user-agent") or "").lower()
    return "mozilla/" in ua and not any(m in ua for m in _NATIVE_UA_MARKERS)


def _requested_size(request: Request) -> Tuple[int, int]:
    q = request.query_params

    def _int(*keys: str) -> int:
        for key in keys:
            raw = q.get(key)
            if raw:
                try:
                    return max(0, int(float(raw)))
                except (TypeError, ValueError):
                    continue
        return 0

    return _int("maxWidth", "width", "fillWidth"), _int("maxHeight", "height", "fillHeight")


async def _scene_is_portrait(stash, item_id: str) -> bool:
    """场景是否在 `POSTER_CROP_TAGS`（日本影片）里 —— 决定竖版还是横版。"""
    from .mapping.scene import _load_poster_crop_tags

    crop = {str(t).strip().lower() for t in (_load_poster_crop_tags() or [])}
    signature = tuple(sorted(crop))
    hit = _PORTRAIT_CACHE.get(item_id)
    if hit and hit[0] == signature:
        return hit[1]
    portrait = False
    try:
        if crop:
            raw = item_id.split("-", 1)[1]
            data = await stash.query(
                "query($id: ID!) { findScene(id: $id) { tags { name } } }", {"id": raw})
            names = {str(t.get("name") or "").strip().lower()
                     for t in ((data.get("findScene") or {}).get("tags") or [])}
            portrait = bool(names & crop)
    except Exception as exc:  # noqa: BLE001 —— 判定失败按横版走
        log.debug("portrait check %s failed: %s", item_id, exc)
    _PORTRAIT_CACHE.put(item_id, (signature, portrait))
    return portrait


async def _image_variant(request: Request, stash, item_id: str, image_type: str,
                         tag: str, max_w: int, max_h: int) -> str:
    """图片整形策略：portrait（2:3 裁切）/ landscape（16:9 补边）/ orig（原图）/ raw。

    上游 sjp 的口径：只有 `poster_crop_tags` 里的场景出 2:3 竖版（横框请求除外），
    其余场景横版；`-orig` 后缀是「原图」模式，但网页端会忽略它强制竖版
    （否则 16:9 横图塞进 2:3 卡位就是上下黑边）。
    """
    if not item_id.startswith("scene-") or image_type.lower() not in {"primary", "thumb"}:
        return "raw"
    landscape_request = bool(max_w and max_h and max_w > max_h)
    if tag.endswith("-orig") and not _is_web_client(request):
        return "orig"
    if landscape_request:
        return "landscape"
    return "portrait" if await _scene_is_portrait(stash, item_id) else "landscape"


def _shape_image(body: bytes, ctype: str, variant: str,
                 max_w: int, max_h: int) -> Tuple[bytes, str]:
    """按策略裁切 + 缩到请求尺寸（JPEG 重编码）。"""
    from . import runtime
    from .util.images import crop_to_portrait, fit_to_landscape, _resize_to_box

    try:
        if variant == "portrait":
            anchor = getattr(runtime, "POSTER_CROP_ANCHOR", "center") or "center"
            body, ctype = crop_to_portrait(body, 400, 600, anchor=anchor)
        elif variant == "landscape":
            body, ctype = fit_to_landscape(body)
        if max_w and max_h:
            body = _resize_to_box(body, max_w, max_h)
    except Exception as exc:  # noqa: BLE001 —— 整形失败就发原图
        log.debug("shape image failed (%s): %s", variant, exc)
    return body, ctype


async def _image_fallback(stash, item_id: str, image_type: str
                          ) -> Optional[Tuple[bytes, str]]:
    """Stash 没图时的兜底（逐条对齐 上游 sjp `endpoints/images.py`）：

    group → 占位图标；studio/series/season → 父工作室 logo → 该工作室随机场景截图
    → 名字文字图标；performer/person → 名字文字图标；scene → 标题文字图标；
    genre/tagitem → 标签名文字图标（标签库条目用 10 字×6 行版）；
    playlist → 播放列表名文字图标。
    """
    from .util.images import (generate_filter_icon, generate_placeholder_icon,
                              generate_text_icon)

    if image_type.lower() == "logo":
        return None
    if item_id.startswith("group-"):
        return generate_placeholder_icon("group")
    # tagitem（标签库条目）用窄版文字卡；其余（genre / 播放列表）用宽版，
    # 与上游 sjp 的 generate_filter_icon / generate_text_icon 分工一致。
    icon = generate_filter_icon if item_id.startswith(("tagitem-", "filter-", "playlist-")) \
        else generate_text_icon
    raw = _raw_stash_id(item_id)
    name = None
    try:
        if item_id.startswith(("studio-", "series-", "season-")):
            data = await stash.query(
                "query($id: ID!) { findStudio(id: $id) { name parent_studio { id } } }",
                {"id": raw})
            studio = data.get("findStudio") or {}
            parent_id = (studio.get("parent_studio") or {}).get("id")
            if parent_id:
                got = await stash.fetch_image(f"/studio/{parent_id}/image")
                body = (got or {}).get("body") or b""
                ctype = str((got or {}).get("content_type") or "")
                if len(body) > 500 and ctype.startswith("image/") and ctype != "image/svg+xml":
                    return body, ctype
            scenes = await stash.query(
                "query($sid: [ID!]) { findScenes(scene_filter: {studios: {value: $sid, "
                "modifier: INCLUDES}}, filter: {per_page: 1, sort: \"random\"}) "
                "{ scenes { id } } }", {"sid": [raw]})
            sid = (((scenes.get("findScenes") or {}).get("scenes") or [{}])[0] or {}).get("id")
            if sid:
                got = await stash.fetch_image(f"/scene/{sid}/screenshot")
                body = (got or {}).get("body") or b""
                ctype = str((got or {}).get("content_type") or "")
                if len(body) > 500 and ctype.startswith("image/"):
                    from . import runtime
                    from .util.images import crop_to_portrait
                    anchor = getattr(runtime, "POSTER_CROP_ANCHOR", "center") or "center"
                    return crop_to_portrait(body, 400, 600, anchor=anchor)
            name = studio.get("name")
        elif item_id.startswith("scene-"):
            data = await stash.query(
                "query($id: ID!) { findScene(id: $id) { title } }", {"id": raw})
            name = (data.get("findScene") or {}).get("title")
        elif item_id.startswith(("genre-", "tagitem-", "playlist-")):
            data = await stash.query(
                "query($id: ID!) { findTag(id: $id) { name } }", {"id": raw})
            name = (data.get("findTag") or {}).get("name")
        else:  # performer / person
            data = await stash.query(
                "query($id: ID!) { findPerformer(id: $id) { name } }", {"id": raw})
            name = (data.get("findPerformer") or {}).get("name")
    except Exception as exc:  # noqa: BLE001
        log.debug("image fallback name lookup %s failed: %s", item_id, exc)
        name = None
    return icon(str(name or item_id))


async def _playlist_cover_path(stash, item_id: str) -> Optional[str]:
    """播放列表封面：取列表里任意一张场景截图（列表本身没有图片）。"""
    tag_id = item_id.split("-", 1)[1]
    if not tag_id:
        return None
    try:
        data = await stash.query(
            "query($t: [ID!]) { findScenes("
            "scene_filter: {tags: {value: $t, modifier: INCLUDES}},"
            " filter: {per_page: 1, sort: \"random\"}) { scenes { id } } }",
            {"t": [tag_id]})
    except Exception as exc:  # noqa: BLE001 —— 没有封面不该 500
        log.debug("播放列表封面查询失败 %s: %s", item_id, exc)
        return None
    scenes = ((data.get("findScenes") or {}).get("scenes") or [])
    if not scenes:
        return None
    return f"/scene/{scenes[0]['id']}/screenshot"


def _raw_stash_id(item_id: str) -> str:
    """`performer-123` / `person-123` / `person-performer-123` / `season-9-2`
    → Stash 里的裸 id（season 取工作室 id，与上游 sjp 一致）。"""
    for prefix in ("person-performer-", "performer-", "person-", "scene-", "studio-",
                   "series-", "season-", "group-", "genre-", "tagitem-", "playlist-"):
        if item_id.startswith(prefix):
            rest = item_id[len(prefix):]
            return rest.rsplit("-", 1)[0] if prefix == "season-" else rest
    return item_id


def _image_path(item_id: str) -> Optional[str]:
    """条目 id → Stash 图片路径；返回 None 表示「没有对应的 Stash 图」。

    覆盖 上游 sjp `endpoints/images.py` 的全部分支：scene/performer(person)/
    studio/series/season/group/genre/tagitem。`tag-*`（标签库）与
    `stash-*`/`clib-*` 磁贴走 library_cards，不在这里。
    """
    if item_id.startswith("scene-"):
        return f"/scene/{_raw_stash_id(item_id)}/screenshot"
    if item_id.startswith(("person-performer-", "performer-", "person-")):
        return f"/performer/{_raw_stash_id(item_id)}/image"
    if item_id.startswith(("studio-", "series-", "season-")):
        return f"/studio/{_raw_stash_id(item_id)}/image"
    if item_id.startswith("group-"):
        # Stash 的路径是 frontimage（无下划线）；front_image 会 404
        return f"/group/{_raw_stash_id(item_id)}/frontimage"
    if item_id.startswith(("genre-", "tagitem-")):
        # 类型 tab / 标签库里的条目：Stash 标签自带图就用，没有（SVG 占位）
        # 由 _image_fallback 出文字图标。
        return f"/tag/{_raw_stash_id(item_id)}/image"
    return None


# ------------------------------------------------------------------ playback

# PlaybackInfo 用**精简**的 MediaSource（上游 sjp 实测 18 键，视频流 16 键），
# 和详情页 Items/{id} 里 format_jellyfin_item 产出的 MediaSources 不是同一个形状：
# 客户端只从 PlaybackInfo 取播放地址与音轨信息，多了字段反而会被严格校验器拒。
_PLAYBACK_FIELDS = (
    "id title "
    "files { path basename duration size video_codec audio_codec width height frame_rate bit_rate } "
    "captions { language_code caption_type }"
)

_LANG_NAMES = {
    "en": "English", "de": "German", "es": "Spanish", "fr": "French",
    "it": "Italian", "nl": "Dutch", "pt": "Portuguese", "ja": "Japanese",
    "ko": "Korean", "zh": "Chinese", "ru": "Russian", "und": "Unknown",
}

_CONTAINERS = {"mkv", "avi", "wmv", "flv", "webm", "mov", "ts", "m4v", "mp4"}


def playback_payload(item_id: str, scene: Dict[str, Any],
                     public_url: str = "") -> Dict[str, Any]:
    """Stash scene → Emby PlaybackInfo（逐字段对齐 sjp endpoints/playback.py + Emby 层）。

    每个场景都报 Direct-Play 能力（不做转码）；MediaStreams 固定 0=视频、1=音频
    （没有音轨也合成一条 stereo AAC，否则有的客户端拒绝播放），字幕从 2 起。
    """
    files = scene.get("files") or []
    file_data = files[0] if files else {}
    path = file_data.get("path") or ""
    duration = float(file_data.get("duration") or 0)
    captions = scene.get("captions") or []
    video_codec = (file_data.get("video_codec") or "h264").lower()
    audio_codec = (file_data.get("audio_codec") or "").lower()
    vid_w = file_data.get("width") or 0
    vid_h = file_data.get("height") or 0
    frame_rate = file_data.get("frame_rate") or 0
    bit_rate = file_data.get("bit_rate") or 0
    file_size = file_data.get("size") or 0
    ext = os.path.splitext(path)[1].lower().lstrip(".") if path else ""
    container = ext if ext in _CONTAINERS else "mp4"

    video_stream: Dict[str, Any] = {
        "Index": 0, "Type": "Video", "Codec": video_codec,
        "IsDefault": True, "IsForced": False, "IsExternal": False,
        "IsInterlaced": False,
    }
    if vid_w and vid_h:
        video_stream["Width"] = vid_w
        video_stream["Height"] = vid_h
        video_stream["AspectRatio"] = f"{vid_w}:{vid_h}"
        label = f"{video_codec.upper()} {vid_w}x{vid_h}"
        video_stream["DisplayTitle"] = label
        video_stream["Title"] = label
    if bit_rate:
        video_stream["BitRate"] = bit_rate
    if frame_rate:
        video_stream["RealFrameRate"] = frame_rate
        video_stream["AverageFrameRate"] = frame_rate
    video_stream["VideoRange"] = "SDR"

    media_streams: List[Dict[str, Any]] = [video_stream]

    effective_audio = audio_codec or "aac"
    media_streams.append({
        "Index": 1, "Type": "Audio", "Codec": effective_audio,
        "Language": "und", "DisplayLanguage": "Unknown",
        "IsDefault": True, "IsForced": False, "IsExternal": False,
        "IsInterlaced": False, "IsTextSubtitleStream": False,
        "SupportsExternalStream": False,
        "DisplayTitle": f"{effective_audio.upper()} - Stereo",
        "Channels": 2, "ChannelLayout": "stereo", "SampleRate": 48000,
    })

    for idx, caption in enumerate(captions):
        lang_code = caption.get("language_code") or "und"
        caption_type = (caption.get("caption_type") or "").lower()
        if caption_type not in ("srt", "vtt"):
            caption_type = "vtt"
        display_lang = _LANG_NAMES.get(lang_code, lang_code.upper())
        media_streams.append({
            "Index": 2 + idx, "Type": "Subtitle",
            "Codec": "srt" if caption_type == "srt" else "webvtt",
            "Language": lang_code, "DisplayLanguage": display_lang,
            "DisplayTitle": f"{display_lang} ({caption_type.upper()})",
            "Title": display_lang,
            "IsDefault": idx == 0, "IsForced": False, "IsExternal": True,
            "IsTextSubtitleStream": True, "SupportsExternalStream": True,
            "DeliveryMethod": "External",
            "DeliveryUrl": f"Subtitles/{idx + 1}/0/Stream.{caption_type}",
        })

    media_source = media_source_builder.scene_media_source(
        item_id=item_id, name=scene.get("title") or os.path.basename(path),
        path=path, container=container, duration=duration, size=file_size,
        bitrate=bit_rate, media_streams=media_streams, public_url=public_url)
    return {"MediaSources": [media_source], "PlaySessionId": f"session-{item_id}"}


@router.post("/Items/{item_id}/PlaybackInfo")
@router.get("/Items/{item_id}/PlaybackInfo")
@router.post("/Users/{user_id}/Items/{item_id}/PlaybackInfo")
@router.get("/Users/{user_id}/Items/{item_id}/PlaybackInfo")
async def playback_info(item_id: str, request: Request, user_id: str = ""):
    # 主题视频/预告片是虚拟条目（preview-scene-*），有自己的 MediaSource
    theme_payload = await theme_endpoints.playback_for_theme(item_id, request)
    if theme_payload is not None:
        return theme_payload
    stash = stash_of(request)
    if not item_id.startswith("scene-"):
        # 非场景条目也回同形状（空 MediaStreams），别用 404 —— 客户端会当成播放不了
        return {"MediaSources": [{
            "Id": item_id or "src1", "Protocol": "File", "MediaStreams": [],
            "SupportsDirectPlay": True, "SupportsTranscoding": False,
        }], "PlaySessionId": "session-1"}
    raw = item_id.split("-", 1)[1]
    data = await stash.query(
        f"query($id: ID!) {{ findScene(id: $id) {{ {_PLAYBACK_FIELDS} }} }}", {"id": raw})
    scene = data.get("findScene")
    if not scene:
        return JSONResponse({}, status_code=404)
    return playback_payload(item_id, scene, public_test_video_url(settings_of(request)))


# 上游 3xx 与「回什么 Content-Type」这类小工具放这里，供 stream / alist-d 共用
def _upstream_location(stash, location: str) -> str:
    """把 Stash 302 的 Location 归一成客户端能直接用的绝对地址。"""
    target = str(location or "").strip()
    if not target:
        return ""
    base = str(stash.base or "").rstrip("/")
    if target.startswith("//"):
        # 协议相对地址：沿用 Stash 自己的协议
        return ("https:" if base.lower().startswith("https") else "http:") + target
    if target.lower().startswith(("http://", "https://")):
        return target
    return base + (target if target.startswith("/") else "/" + target)


def _video_ctype(resp, request) -> str:
    ctype = (resp.headers.get("content-type") or "").split(";")[0].strip().lower()
    if ctype and ctype != "application/octet-stream":
        return ctype
    # 网盘 CDN 一律回 octet-stream：按扩展名改写，否则浏览器当附件下载
    suffix = os.path.splitext(request.url.path)[1].lower()
    return {".mp4": "video/mp4", ".m4v": "video/mp4", ".mkv": "video/x-matroska",
            ".webm": "video/webm", ".ts": "video/mp2t", ".mov": "video/quicktime",
            ".m3u8": "application/vnd.apple.mpegurl"}.get(suffix, "video/mp4")


def _stream_from(cm, resp, request) -> StreamingResponse:
    """把上游响应包装成 StreamingResponse；**调用方必须把 cm 的收尾交给它**。"""
    passthrough = {k: v for k, v in resp.headers.items()
                   if k.lower() in {"content-length", "content-range",
                                    "accept-ranges", "etag", "last-modified"}}
    passthrough["accept-ranges"] = passthrough.get("accept-ranges") or "bytes"

    async def _body():
        # 上游连接必须活到 body 发完：在生成器里收尾，不能提前 __aexit__
        try:
            async for chunk in resp.aiter_raw():
                yield chunk
        finally:
            await cm.__aexit__(None, None, None)

    return StreamingResponse(_body(), status_code=resp.status_code,
                             headers=passthrough, media_type=_video_ctype(resp, request))


async def _proxy_scene_stream(stash, raw: str, request: Request, headers: Dict[str, str]):
    """服务器跟 302 取字节再转发（`STREAM_MODE=proxy` 与所有兜底共用）。"""
    cm = await stash.open(f"/scene/{raw}/stream", headers, follow_redirects=True, timeout=60.0)
    resp = await cm.__aenter__()
    handed_off = False
    try:
        if resp.status_code >= 400:
            return Response(status_code=resp.status_code)
        streamed = _stream_from(cm, resp, request)
        handed_off = True
        return streamed
    finally:
        if not handed_off:
            await cm.__aexit__(None, None, None)


@router.get("/Videos/{item_id}/stream")
@router.get("/videos/{item_id}/stream")
@router.get("/Videos/{item_id}/stream.{ext}")
@router.get("/videos/{item_id}/stream.{ext}")
async def video_stream(item_id: str, request: Request, ext: str = ""):
    """`/Videos/{id}/stream` 与 Jellyfin/第三方播放器常用的 `/stream.mp4`。

    MX Player / Infuse / 4XVR 这类客户端拿的是 `Videos/{id}/stream.mp4?static=true`；
    没有 `.{ext}` 变体时请求落 catch-all，客户端收到一段 JSON 当视频，表现是
    「拉起就失败」或网页端「没有可用的兼容流」。ext 只用于 Content-Type 判断。

    取流顺序（`STREAM_MODE`，见「Emby 网关 → 直链加速」）：
    1. `alist` / `cd2`：自己映射路径算直链（原 stash2Alist 的完整能力）；
    2. `redirect`（默认）：Stash 的 302 `Location` 原样透传给客户端，
       服务器既不下行也不上行视频流量；网页端靠 `webclient.py` 的播放器补丁
       去掉 `<video>` 的 crossOrigin，否则跨域直链会被 CORS 拦；
    3. `proxy`：服务器跟 302 转发字节（客户端连不到网盘时的兜底）。
    直链协议与页面不一致（https 页面 + http 直链 = 浏览器拦混合内容）时，
    自动往后落一级，绝不把浏览器会拦的地址丢给播放器。
    """
    settings = settings_of(request)
    public_url = public_test_video_url(settings)
    if public_url:
        # 不只改 PlaybackInfo：直接请求真实流/下载/卡片预览也统一去公开测试片。
        return RedirectResponse(public_url, status_code=302)
    if item_id.startswith("preview-scene-"):
        return await theme_endpoints.stream_preview(item_id, request)
    stash = stash_of(request)
    if not item_id.startswith("scene-"):
        return Response(status_code=404)
    raw = item_id.split("-", 1)[1]
    headers = {}
    if request.headers.get("range"):
        headers["Range"] = request.headers["range"]

    mode = stream_link.mode_of(settings)
    if mode in ("alist", "cd2"):
        target, info = await stream_link.resolve(settings, request, stash, raw)
        if stream_link.should_redirect(request, settings, target):
            log.info("直链直通 %s → %.140s（页面 %s / 基址 %s）", item_id, target,
                     info.get("page_scheme"), info.get("base") or "-")
            return stream_link.redirect_response(target)
        if target:
            log.info("直链与页面协议不一致（页面 %s、直链 %.60s、策略 %s），回落",
                     stream_link.page_scheme(request), target,
                     stream_link.mixed_policy(settings))
        else:
            log.info("直链不可用，回落（%s）：%s", info.get("reason"), item_id)

    if mode != "proxy":
        cm = await stash.open(f"/scene/{raw}/stream", headers,
                              follow_redirects=False, timeout=60.0)
        resp = await cm.__aenter__()
        handed_off = False
        try:
            if resp.status_code in stream_link.REDIRECT_CODES:
                target = _upstream_location(stash, resp.headers.get("location", ""))
                if target and not stream_link.scheme_mismatch(request, target):
                    # 直通：Location 原样给客户端（网盘 CDN 支持 Range，拖进度条照常）
                    code = resp.status_code if resp.status_code in (307, 308) else 302
                    return stream_link.redirect_response(target, code)
                if target:
                    log.info("Stash 直链也是 http（页面 https），改走代理：%s", item_id)
                    await cm.__aexit__(None, None, None)
                    handed_off = True
                    return await _proxy_scene_stream(stash, raw, request, headers)
            elif resp.status_code >= 400:
                return Response(status_code=resp.status_code)
            else:
                # 原生 Stash 不 302：它自己从挂载读字节（200）→ 直接转发，别二次请求
                streamed = _stream_from(cm, resp, request)
                handed_off = True
                return streamed
        finally:
            if not handed_off:
                await cm.__aexit__(None, None, None)

    return await _proxy_scene_stream(stash, raw, request, headers)


@router.get("/alist-d/{stash_path:path}")
async def alist_download(stash_path: str, request: Request):
    """Alist 直接回字节（本地存储等不支持 302 的驱动）时，由本服务代取。"""
    settings = settings_of(request)
    base = str(settings.get("ALIST_URL") or "").strip().rstrip("/")
    if not base:
        return Response(status_code=404)
    headers = {"Accept-Encoding": "identity"}
    user_agent = request.headers.get("user-agent")
    if user_agent:
        headers["User-Agent"] = user_agent
    token = str(settings.get("ALIST_TOKEN") or "")
    if token:
        headers["Authorization"] = token
    if request.headers.get("range"):
        headers["Range"] = request.headers["range"]
    url = f"{base}/d/{stream_link.encode_path(stash_path)}"
    cm = stream_link.client().stream("GET", url, headers=headers, follow_redirects=True)
    resp = await cm.__aenter__()
    handed_off = False
    try:
        if resp.status_code >= 400:
            return Response(status_code=resp.status_code)
        streamed = _stream_from(cm, resp, request)
        handed_off = True
        return streamed
    finally:
        if not handed_off:
            await cm.__aexit__(None, None, None)


@router.get("/Items/{item_id}/Download")
@router.get("/Items/{item_id}/File")
async def item_download(item_id: str, request: Request):
    """Emby 客户端的「下载」按钮走这里；上游 sjp 直接回视频字节（inline）。

    落 catch-all 会回 `{Items:[]}` —— App 里下载任务立刻「完成」但拿到的是 JSON。
    """
    return await video_stream(item_id, request)


# ------------------------------------------------------------------ stubs & fallback

@router.get("/Sessions")
async def sessions(request: Request):
    return []


@router.get("/{rest:path}")
@router.post("/{rest:path}")
async def fallback(rest: str, request: Request):
    log.warning("UNHANDLED %s %s", request.method, request.url.path)
    return JSONResponse({"Items": [], "TotalRecordCount": 0, "StartIndex": 0},
                        headers={"X-StashTool-Unhandled": "1"})
