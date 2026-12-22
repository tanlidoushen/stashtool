"""文件夹视图与磁贴库列表（从 `emby/router.py` 抽出的独立 module）。

负责两件互相配合的事：
- **磁贴库**：演员 / 工作室 / 合集库（内置 `stash-*` 与自定义容器库 `clib-*`）
  出 BoxSet 列表（`_folders` / `_performer_marker_page` / `_custom_folders`）；
- **文件夹视图**：按 `scene.files[].path` 现建磁盘目录树，列子目录 + 文件
  （`_folder_view` / `_folder_scenes` / 目录 DTO / 详情）。

router 只保留路由声明与薄转发，并重导出这里的名字（homescreen、user_actions
等旧导入路径不受影响）。本 module 不 import router —— 作用域走 `item_query`。
"""
from __future__ import annotations

import hashlib
from typing import Any, Dict, List, Optional, Tuple

from fastapi import Request

from .. import library_filters
from . import compat, item_query, runtime
from .entity_ids import filter_resolver
from .mapping.scene import format_jellyfin_item, is_group_favorite
from .request_params import settings_of, stash_of
from .util import folder_tree, performer_stats, scene_filters
from .util.sort import sort_name_for
from .util.sortmap import (
    MARKER_EARLIEST, MARKER_RUNTIME, folder_sort_field, sort_direction,
)

# 「磁贴型」库：列表出 BoxSet（演员/片商/合集），不是场景。
# `_items` 与「最新」轨（/Items/Latest、首页 latestmedia 分区）都按它分发。
_CONTAINER_LIBS = frozenset({"stash-performers", "stash-studios", "stash-groups"})


async def _tag_id(stash, name: str) -> Optional[str]:
    return await item_query.tag_id(stash, name)


def _custom_library_by_id(settings, lib_id: str) -> Optional[Dict[str, Any]]:
    return library_filters.find_library(settings, lib_id)


async def _custom_container(request: Request, parent_id: str) -> Optional[Dict[str, Any]]:
    """自定义库里的「磁贴型」库（演员/工作室/合集）→ 返回该库配置，否则 None。"""
    if not parent_id.startswith("clib-"):
        return None
    lib = _custom_library_by_id(settings_of(request), parent_id)
    if lib and library_filters.is_container(lib):
        return lib
    return None


async def _library_scope(request: Request, lib: Dict[str, Any]) -> Dict[str, Any]:
    """自定义库 → 该实体类型的 GraphQL 过滤输入（保存筛选器形状的翻译）。"""
    mode = library_filters.mode_of(lib)
    raw = library_filters.filter_of(lib)
    return await library_filters.to_graphql(raw, mode, filter_resolver(stash_of(request)))


async def _scene_scope(request: Request, parent_id: str) -> Dict[str, Any]:
    return await item_query.scene_scope(stash_of(request), settings_of(request), parent_id)


def _folder_sort(request: Request, parent_id: str, sort: Optional[str] = None,
                 direction: Optional[str] = None) -> Tuple[str, str]:
    """磁贴行排序：客户端 SortBy/SortOrder → Stash 字段；默认按名字升序。

    `sort` / `direction` 用于「最新」轨：网页端首页的最新磁贴不是名字序，
    而是按入库时间倒序（上游 sjp 实测 `/Items/Latest?ParentId=<演员库>` 同此序）。

    返回的字段可能是 util/sortmap 的 Python 侧排序标记
    （`_earliest_scene_date` / `_performer_runtime`），调用方负责聚合排序。
    """
    if sort:
        return sort, direction or "ASC"
    q = request.query_params
    kind = "group"
    lib = _custom_library_by_id(settings_of(request), parent_id) if parent_id.startswith("clib-") else None
    if lib:
        kind = {"performers": "performer", "studios": "studio",
                "movies": "group"}.get(library_filters.mode_of(lib), "group")
    elif parent_id == "stash-performers":
        kind = "performer"
    elif parent_id == "stash-studios":
        kind = "studio"
    raw = q.get("SortBy") or q.get("sortBy") or ""
    if not raw and lib:
        # 自定义库可以带默认排序（导入已保存筛选器时连排序一起搬过来）
        default = library_filters.find_of(lib)
        if default.get("sort"):
            return default["sort"], default.get("direction") or "ASC"
    return (folder_sort_field(raw, kind),
            sort_direction(q.get("SortOrder") or q.get("sortOrder") or ""))


async def _performer_marker_page(request: Request, marker: str, limit: int, start: int,
                                 q: str, favorite: bool = False) -> Dict[str, Any]:
    """演员库的 Python 侧排序（Stash 没有「最早参演日期」「参演总时长」排序）。

    全量拉取筛选后的演员 → 按聚合值排序 → 切片；上游 sjp 同款。
    """
    stash = stash_of(request)
    flt: Dict[str, Any] = {"per_page": -1}
    if q:
        flt["q"] = q
    pf = ", performer_filter: {filter_favorites: true}" if favorite else ""
    data = await stash.query(
        f"query($f: FindFilterType) {{ findPerformers(filter: $f{pf}) {{ count "
        "performers { id name image_path scene_count favorite birthdate } } }",
        {"f": flt})
    payload = data.get("findPerformers") or {}
    performers = list(payload.get("performers") or [])
    direction = _folder_sort(request, "stash-performers")[1]
    if marker == MARKER_RUNTIME:
        durations = await performer_stats.performer_runtime(stash)
        if direction == "DESC":
            performers.sort(key=lambda p: durations.get(p["id"], -1.0), reverse=True)
        else:
            performers.sort(key=lambda p: durations.get(p["id"], float("inf")))
    else:
        dates = await performer_stats.earliest_scene_dates(stash)
        performers.sort(key=lambda p: (dates.get(p["id"]) is not None,
                                       dates.get(p["id"]) or "0000-00-00"))
        if direction == "DESC":
            dated = [p for p in performers if dates.get(p["id"])]
            undated = [p for p in performers if not dates.get(p["id"])]
            dated.reverse()
            performers = dated + undated
    page = performers[start:start + limit]
    items_out = [
        compat.boxset_dto(
            f"performer-{p['id']}", p.get("name") or "",
            scene_count=p.get("scene_count") or 0,
            image=bool(p.get("image_path")),
            birthdate=p.get("birthdate"),
            favorite=bool(p.get("favorite")),
            sort_name=sort_name_for(p.get("name") or ""),
        )
        for p in page
    ]
    return {"Items": items_out,
            "TotalRecordCount": int(payload.get("count") or len(performers)),
            "StartIndex": start}


_CONTAINER_FIELDS = {
    "performers": "id name image_path scene_count favorite birthdate",
    "studios": "id name image_path scene_count favorite",
    "movies": "id name scene_count tags { name }",
}
_CONTAINER_PREFIX = {"performers": "performer", "studios": "studio", "movies": "group"}


async def _custom_folders(request: Request, lib: Dict[str, Any], limit: int, start: int,
                          q: str, sort: Optional[str] = None,
                          direction: Optional[str] = None) -> Dict[str, Any]:
    """自定义的演员/工作室/合集库 → 磁贴列表（与内置同名库同一套 DTO）。

    筛选条件走 `library_filters` 翻译出来的 `performer_filter`/`studio_filter`/
    `movie_filter`；「收藏」tab 与内置库同口径（演员/工作室用原生 favorite，
    合集用 FAVORITE_TAG 标签）。
    """
    stash = stash_of(request)
    mode = library_filters.mode_of(lib)
    spec = library_filters.MODES[mode]
    sort, direction = _folder_sort(request, lib["id"], sort, direction)
    page = start // max(1, limit) + 1
    flt: Dict[str, Any] = {"per_page": limit, "page": page,
                           "sort": sort, "direction": direction}
    if q:
        flt["q"] = q

    scope = await _library_scope(request, lib)
    if scene_filters.wants_favorite(request):
        if mode == "performers":
            scope["filter_favorites"] = True
        elif mode == "studios":
            scope["favorite"] = True
        elif mode == "movies" and runtime.FAVORITE_TAG:
            gtag = await _tag_id(stash, runtime.FAVORITE_TAG) or "0"
            scope = scene_filters.merge(scope, {
                "tags": {"value": [gtag], "modifier": "INCLUDES", "depth": -1}})

    args = "filter: $f"
    decl = "$f: FindFilterType"
    variables: Dict[str, Any] = {"f": flt}
    if scope:
        args = f"{spec['filter_arg']}: $flt, " + args
        decl += f", $flt: {spec['filter_var']}"
        variables["flt"] = scope

    data = await stash.query(
        f"query({decl}) {{ {spec['finder']}({args}) {{ count "
        f"{spec['plural']} {{ {_CONTAINER_FIELDS[mode]} }} }} }}", variables)
    payload = (data or {}).get(spec["finder"]) or {}
    prefix = _CONTAINER_PREFIX[mode]
    items_out: List[Dict[str, Any]] = []
    for row in payload.get(spec["plural"]) or []:
        ident = row.get("id")
        if ident is None:
            continue
        if mode == "movies":
            items_out.append(compat.boxset_dto(
                f"{prefix}-{ident}", row.get("name") or "",
                scene_count=row.get("scene_count") or 0,
                favorite=is_group_favorite(row),
                sort_name=sort_name_for(row.get("name") or "")))
        else:
            items_out.append(compat.boxset_dto(
                f"{prefix}-{ident}", row.get("name") or "",
                scene_count=row.get("scene_count") or 0,
                image=bool(row.get("image_path")),
                birthdate=row.get("birthdate") if mode == "performers" else None,
                favorite=bool(row.get("favorite")),
                sort_name=sort_name_for(row.get("name") or "")))
    return {"Items": items_out,
            "TotalRecordCount": int(payload.get("count") or len(items_out)),
            "StartIndex": start}


async def _folders(request: Request, parent_id: str, limit: int, start: int, q: str,
                   sort: Optional[str] = None,
                   direction: Optional[str] = None) -> Dict[str, Any]:
    """演员 / 工作室 / 合集磁贴的子项列表（Emby 侧统一 BoxSet）。

    上游 sjp 的形状（16 键）：SortName、Type=BoxSet、IsFolder、CollectionType=movies、
    ChildCount/RecursiveItemCount（场景数）、PrimaryImageAspectRatio=0.6667、
    ImageTags={Primary:"img"}（无封面时是 {}）、UserData.Key；
    演员多 PremiereDate/ProductionYear（birthdate 推出）。
    工作室只列 scene_count > 0 的（空壳网络/片商子品牌不占磁贴）。
    """
    container = await _custom_container(request, parent_id)
    if container:
        return await _custom_folders(request, container, limit, start, q, sort, direction)
    stash = stash_of(request)
    settings = settings_of(request)
    fav = scene_filters.wants_favorite(request)
    sort, direction = _folder_sort(request, parent_id, sort, direction)
    if sort in (MARKER_EARLIEST, MARKER_RUNTIME) and parent_id == "stash-performers":
        return await _performer_marker_page(request, sort, limit, start, q, favorite=fav)
    page = start // max(1, limit) + 1
    flt: Dict[str, Any] = {"per_page": limit, "page": page,
                           "sort": sort, "direction": direction}
    if q:
        flt["q"] = q

    if parent_id == "stash-performers":
        # 收藏 tab：Stash 演员有原生 favorite 布尔，用 performer_filter 而不是标签
        pf = ", performer_filter: {filter_favorites: true}" if fav else ""
        data = await stash.query(
            f"query($f: FindFilterType) {{ findPerformers(filter: $f{pf}) {{ count "
            "performers { id name image_path scene_count favorite birthdate } } }",
            {"f": flt})
        payload = data.get("findPerformers") or {}
        items_out = [
            compat.boxset_dto(
                f"performer-{p['id']}", p.get("name") or "",
                scene_count=p.get("scene_count") or 0,
                image=bool(p.get("image_path")),
                birthdate=p.get("birthdate"),
                favorite=bool(p.get("favorite")),
                sort_name=sort_name_for(p.get("name") or ""),
            )
            for p in payload.get("performers") or []
        ]
    elif parent_id == "stash-studios":
        # 工作室也有原生 favorite 布尔，和「只列有片的工作室」同级与起来
        studio_filter = "{scene_count: {value: 0, modifier: GREATER_THAN}"
        studio_filter += ", favorite: true}" if fav else "}"
        count = await stash.query(
            f"query {{ findStudios(studio_filter: {studio_filter}) {{ count }} }}")
        total = int((count.get("findStudios") or {}).get("count") or 0)
        data = await stash.query(
            "query($f: FindFilterType) { findStudios("
            f"studio_filter: {studio_filter}, filter: $f) "
            "{ studios { id name image_path scene_count favorite } } }", {"f": flt})
        payload = {"count": total, **(data.get("findStudios") or {})}
        items_out = [
            compat.boxset_dto(
                f"studio-{s['id']}", s.get("name") or "",
                scene_count=s.get("scene_count") or 0,
                image=bool(s.get("image_path")),
                favorite=bool(s.get("favorite")),
                sort_name=sort_name_for(s.get("name") or ""),
            )
            for s in payload.get("studios") or []
        ]
    elif parent_id == "stash-groups":
        # 合集的「收藏」是我们自己打的 FAVORITE_TAG 标签（Stash 的 MovieFilter 没有
        # favorite 字段），所以用标签条件过滤，和场景同一套口径。
        mf = ""
        if fav and runtime.FAVORITE_TAG:
            gtag = await _tag_id(stash, runtime.FAVORITE_TAG) or "0"
            mf = ('movie_filter: {tags: {value: ["%s"], modifier: INCLUDES, '
                  'depth: -1}}, ' % gtag)
        data = await stash.query(
            "query($f: FindFilterType) { findMovies(" + mf + "filter: $f) { count "
            "movies { id name scene_count tags { name } } } }", {"f": flt})
        payload = data.get("findMovies") or {}
        items_out = [
            compat.boxset_dto(
                f"group-{g['id']}", g.get("name") or "",
                scene_count=g.get("scene_count") or 0,
                favorite=is_group_favorite(g),
                sort_name=sort_name_for(g.get("name") or ""),
            )
            for g in payload.get("movies") or []
        ]
    else:
        # 未知/已下线库 id（旧配置里的聚合磁贴）：回空页，别退化成整库场景
        items_out = []
        payload = {"count": 0}
    return {"Items": items_out, "TotalRecordCount": int(payload.get("count") or len(items_out)),
            "StartIndex": start}


async def _scenes_by_ids(stash, ids: List[str]) -> Dict[str, Dict[str, Any]]:
    if not ids:
        return {}
    from .router import SCENE_FIELDS   # 延迟导入避免与 router 的循环依赖（同 similar.py 口径）
    data = await stash.query(
        "query($ids: [ID!]) { findScenes(ids: $ids) { scenes { "
        + SCENE_FIELDS + " } } }", {"ids": ids})
    return {str(s.get("id")): s
            for s in ((data.get("findScenes") or {}).get("scenes") or [])}


# 随机排序的「稳定分页」缓存：key → (写入时刻, id 顺序)。
# Thru3D 发 `SortBy=Random&RandomSeed=N` 并按 StartIndex 翻页，Stash 的
# `sort: random` 每页都重新抽 → 翻页会重复/漏条目。按 seed 做哈希定序，
# 同一份顺序上切片才能对上。

def _folder_item(settings, library_id: str, path: str,
                 cover: Optional[str]) -> Dict[str, Any]:
    """目录卡片（8096 官方实例实测 12 键）。

    没有 ImageTags（目录自己没图），封面靠 `PrimaryImageItemId` 指向一张子场景，
    客户端拿它拼 `/Items/{id}/Images/Primary?tag=…`。
    """
    name = folder_tree.folder_name(path)
    dto: Dict[str, Any] = {
        "Name": name,
        "ServerId": settings.get("SERVER_ID"),
        "Id": folder_tree.folder_id(library_id, path),
        "SupportsSync": True,
        "IsFolder": True,
        "Type": "Folder",
        "UserData": {"PlaybackPositionTicks": 0, "PlayCount": 0,
                     "IsFavorite": False, "Played": False},
        "PrimaryImageAspectRatio": 0.6666666666666666,
        "ImageTags": {},
        "BackdropImageTags": [],
    }
    if cover:
        dto["PrimaryImageItemId"] = f"scene-{cover}"
        dto["PrimaryImageTag"] = "img"
    return dto


def _folder_detail(settings, library_id: str, path: str, child_count: int,
                   cover: Optional[str]) -> Dict[str, Any]:
    """目录详情（8096 实测）：**没有** Subviews / CollectionType，面包屑靠 ParentId。"""
    name = folder_tree.folder_name(path)
    item_id = folder_tree.folder_id(library_id, path)
    digest = hashlib.md5(item_id.encode()).hexdigest()
    sort = sort_name_for(name) or name
    dto: Dict[str, Any] = {
        "Name": name,
        "ServerId": settings.get("SERVER_ID"),
        "Id": item_id,
        "Etag": digest,
        "DateCreated": "1970-01-01T00:00:00.0000000Z",
        "DateModified": "0001-01-01T00:00:00.0000000Z",
        "CanDelete": False,
        "CanDownload": False,
        "PresentationUniqueKey": digest,
        "SupportsSync": True,
        "SortName": sort,
        "ForcedSortName": sort,
        "ExternalUrls": [],
        "Path": path,
        "Taglines": [],
        "FileName": name,
        "RemoteTrailers": [],
        "ProviderIds": {},
        "IsFolder": True,
        "ParentId": folder_tree.PARENTS.get(item_id, library_id),
        "Type": "Folder",
        "TagItems": [],
        "UserData": {"PlaybackPositionTicks": 0, "PlayCount": 0,
                     "IsFavorite": False, "Played": False},
        "ChildCount": int(child_count),
        "DisplayPreferencesId": hashlib.md5(f"{item_id}:display".encode()).hexdigest(),
        "PrimaryImageAspectRatio": 0.6666666666666666,
        "ImageTags": {},
        "BackdropImageTags": [],
        "LockedFields": [],
        "LockData": False,
    }
    if cover:
        dto["PrimaryImageItemId"] = f"scene-{cover}"
        dto["PrimaryImageTag"] = "img"
    return dto


def _folder_rows_key(path: str) -> str:
    return f"path:{path}"


async def _folder_rows(request: Request, path: str) -> List[Tuple[str, str]]:
    """某目录下的场景行（含子目录），子串命中再按前缀精确过滤。"""
    stash = stash_of(request)
    rows = await folder_tree.scan(stash, _folder_rows_key(path), path_prefix=path)
    return folder_tree.subtree(rows, path)


async def _folder_view(request: Request, library_id: str, parent_id: str, path: str,
                       limit: int, start: int) -> Dict[str, Any]:
    """「文件夹」视图的一页：子目录在前、文件（场景）在后（Emby 的 IsFolder,Filename）。"""
    settings = settings_of(request)
    if library_id in _CONTAINER_LIBS:
        # 演员/工作室/合集是磁贴库，没有磁盘目录可翻
        return {"Items": [], "TotalRecordCount": 0, "StartIndex": start}

    if path:
        rows = await _folder_rows(request, path)
        view = folder_tree.listing(rows, base=path)
    else:
        stash = stash_of(request)
        scope = await _scene_scope(request, library_id)
        key = (f"lib:{library_id}:{sorted(scope.items())!r}" if scope
               else f"lib:{library_id}")
        rows = await folder_tree.scan(stash, key, scope=scope)
        view = folder_tree.listing(rows)

    dirs_out = []
    for d in view["dirs"]:
        item = _folder_item(settings, library_id, d["path"],
                            folder_tree.cover_scene(rows, d["path"]))
        # 面包屑按用户实际翻到的层级走（单链合并掉的层级不记）
        folder_tree.PARENTS[item["Id"]] = parent_id
        dirs_out.append(item)

    total = len(dirs_out) + len(view["files"])
    window = range(start, min(start + limit, total))
    file_ids = [view["files"][idx - len(dirs_out)][0]
                for idx in window if idx >= len(dirs_out)]
    scenes = await _scenes_by_ids(stash_of(request), file_ids)
    crop_tags = list(getattr(runtime, "POSTER_CROP_TAGS", []) or [])
    items: List[Dict[str, Any]] = []
    for idx in window:
        if idx < len(dirs_out):
            items.append(dirs_out[idx])
            continue
        scene = scenes.get(view["files"][idx - len(dirs_out)][0])
        if scene:
            items.append(compat.apply_scene_aspect(
                format_jellyfin_item(scene, parent_id=parent_id), scene, crop_tags))
    return {"Items": items, "TotalRecordCount": total, "StartIndex": start}


async def _folder_scenes(request: Request, library_id: str, path: str, limit: int,
                         start: int) -> Dict[str, Any]:
    """目录（含子目录）下的场景：目录页里按影片列表看一整个目录。"""
    rows = await _folder_rows(request, path)
    total = len(rows)
    page = rows[start:start + limit]
    scenes = await _scenes_by_ids(stash_of(request), [sid for sid, _ in page])
    crop_tags = list(getattr(runtime, "POSTER_CROP_TAGS", []) or [])
    parent = folder_tree.folder_id(library_id, path)
    items = [compat.apply_scene_aspect(
                 format_jellyfin_item(scenes[sid], parent_id=parent),
                 scenes[sid], crop_tags)
             for sid, _ in page if sid in scenes]
    return {"Items": items, "TotalRecordCount": total, "StartIndex": start}
