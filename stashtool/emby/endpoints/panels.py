"""M1-b 面板端点：/Years /Tags /Genres /Persons /Studios /Items/Filters*
/Items/Counts /Search/Hints。

签名与响应形状以 上游 sjp（stash-jellyfin-proxy-zh）实测为准，实现照
`/tmp/sjp_pkg/stash_jellyfin_proxy/endpoints/search.py`（重新取：
`docker cp stash-jellyfin-proxy-zh:/app/stash_jellyfin_proxy /tmp/sjp_pkg`）。

约定
- 数据源一律 `from ..runtime import stash_query`（返回 `{"data": ...}`）；
  分支判断/常量读 `from .. import runtime`（`runtime.SERVER_ID` 等）。
- 面板列表必须带 `_PANEL_NO_STORE`（`Cache-Control: no-store, no-cache, must-revalidate`），
  否则 Yamby 会把一次空列表长期缓存，筛选行永久空白。
- 出错的兜底形状要和正常响应同键集（不是空对象）。
- id 体系与 sjp 不同：库 id 为 stash-scenes / stash-performers / stash-studios /
  stash-groups / tag-<标签名> / clib-<id>，条目 id 为 performer-<数字> 等。
  sjp 的 query_helpers 只认数字 id，所以作用域解析在本文件内自带一份。
"""
from __future__ import annotations

import asyncio
import logging
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import unquote

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from .. import runtime
from ... import library_filters, library_paths
from ..mapping.genre import genre_allowed_names
from ..runtime import stash_query
from ..util.sortmap import folder_sort_field, sort_direction

log = logging.getLogger("stashtool.emby")

router = APIRouter()

# 筛选面板（Years/Tags/Genres…）**不能**被客户端缓存：Yamby 会把一次空列表
# 长期缓存下来，之后即使服务端修好也不再重新请求 → 筛选行永久空白。
_PANEL_NO_STORE = {"Cache-Control": "no-store, no-cache, must-revalidate"}

# 场景库自身（无父级）不是过滤条件
_GLOBAL_PARENT_IDS = {"", "stash-scenes", "scenes"}


# ------------------------------------------------------------------ helpers

def _settings(request: Request):
    return request.app.state.settings


def _param(request: Request, *names: str, default: str = "") -> str:
    """按顺序取第一个存在的查询参数；大小写两种写法都认（照 sjp）。"""
    for name in names:
        value = request.query_params.get(name)
        if value is not None:
            return value
    return default


def _int_param(request: Request, *names: str, default: int = 0) -> int:
    raw = _param(request, *names)
    if raw is None or str(raw).strip() == "":
        return default
    try:
        return int(str(raw).strip())
    except (TypeError, ValueError):
        return default


def _paging(request: Request, default_limit: int, max_limit: int) -> Tuple[int, int]:
    """(StartIndex, Limit)；Limit 缺省 default_limit、封顶 max_limit（Emby 口径）。"""
    start = max(0, _int_param(request, "StartIndex", "startIndex", default=0))
    raw = _param(request, "Limit", "limit")
    limit = min(_int_param(request, "Limit", "limit", default=default_limit), max_limit) if raw else default_limit
    return start, max(1, limit)


def _folder_sort(request: Request, kind: str = "performer") -> Tuple[str, str]:
    """演员/工作室面板排序：客户端 SortBy/SortOrder → Stash 字段，默认按名升序。

    `/Persons`、`/Studios` 是平面列表（Person/Studio 条目），不做聚合排序，
    标记型 SortBy（最早作品日期/参演总时长）回落成真实字段。
    """
    raw = _param(request, "SortBy", "sortBy")
    order = _param(request, "SortOrder", "sortOrder") or "Ascending"
    return (folder_sort_field(raw, kind, markers=False),
            sort_direction(order))


async def _tag_id_by_name(name: str) -> Optional[str]:
    """标签名 → Stash tag id（EQUALS 精确匹配，再按大小写不敏感兜一次）。"""
    if not name:
        return None
    res = await stash_query(
        """query FindTag($n: String!) {
            findTags(tag_filter: {name: {value: $n, modifier: EQUALS}}, filter: {per_page: 5}) {
                tags { id name }
            }
        }""",
        {"n": name},
    )
    tags = ((res or {}).get("data", {}).get("findTags") or {}).get("tags") or []
    match = next((t for t in tags if (t.get("name") or "").strip().lower() == name.strip().lower()), None)
    return (match or {}).get("id")


def _custom_library(request: Request, lib_id: str) -> Optional[Dict[str, Any]]:
    for lib in _settings(request).get("CUSTOM_LIBRARIES") or []:
        if isinstance(lib, dict) and str(lib.get("id") or "").lower() == lib_id.lower():
            return lib
    return None


_LIB_ENTITY_QUERY = {
    "tag": ("findTags", "tags", "tag_filter"),
    "performer": ("findPerformers", "performers", "performer_filter"),
    "studio": ("findStudios", "studios", "studio_filter"),
    "movie": ("findMovies", "movies", "movie_filter"),
    "gallery": ("findGalleries", "galleries", "gallery_filter"),
}


async def _resolve_library_entity(kind: str, name: str) -> Optional[str]:
    """自定义库筛选条件里的「名字 → id」（旧配置只存标签名时用）。"""
    spec = _LIB_ENTITY_QUERY.get(kind)
    label = str(name or "").strip()
    if not spec or not label:
        return None
    finder, plural, arg = spec
    res = await stash_query(
        f"query($n: String!) {{ {finder}({arg}: {{name: {{value: $n, modifier: EQUALS}}}})"
        f" {{ {plural} {{ id name }} }} }}", {"n": label})
    rows = ((res or {}).get("data", {}).get(finder) or {}).get(plural) or []
    match = next((r for r in rows
                  if str(r.get("name") or "").strip().casefold() == label.casefold()), None)
    return str(match["id"]) if match and match.get("id") is not None else None


def _filter_resolver():
    return _resolve_library_entity


async def scene_filter_clause_for_parent(request: Request, parent_id: Optional[str]):
    """ParentId → Stash `scene_filter:` 子句 + 变量；全局/未知返回 (None, None)。

    与 sjp `query_helpers.scene_filter_clause_for_parent` 等价，只是 id 体系
    换成 stashtool 的（条目 id 前缀 + tag-<名字> + clib-<配置 id>）。
    """
    if not parent_id or parent_id in _GLOBAL_PARENT_IDS:
        return None, None

    if parent_id.startswith(("performer-", "person-")):
        pid = parent_id.split("-", 1)[1]
        return ("scene_filter: {performers: {value: $ids, modifier: INCLUDES}}",
                {"ids": [pid]})
    if parent_id.startswith("studio-"):
        return ("scene_filter: {studios: {value: $ids, modifier: INCLUDES}}",
                {"ids": [parent_id.split("-", 1)[1]]})
    if parent_id.startswith("group-"):
        # Stash 的合集在 scene_filter 里叫 movies
        return ("scene_filter: {movies: {value: $ids, modifier: INCLUDES}}",
                {"ids": [parent_id.split("-", 1)[1]]})
    if parent_id.startswith("tagitem-"):
        return ("scene_filter: {tags: {value: $ids, modifier: INCLUDES}}",
                {"ids": [parent_id.split("-", 1)[1]]})

    if parent_id.startswith("clib-"):
        # 自定义媒体库：筛选条件与 Stash「已保存筛选器」同构，整体作为
        # `SceneFilterType` 变量传下去（只有这一条路，不再分标签/路径两支）。
        lib = _custom_library(request, parent_id)
        if not lib:
            return None, None
        if library_filters.is_container(lib):
            # 演员/工作室/合集型库不是场景父级
            return None, None
        scope = await library_filters.to_graphql(
            library_filters.filter_of(lib), "scenes", _filter_resolver())
        if not scope:
            return None, None
        return "scene_filter: $sf", {"sf": scope}

    if not parent_id.startswith("tag-"):
        return None, None

    # 标签库（旧 tag-<标签名> 磁贴，客户端会 URL 编码）：按标签名直查
    name = unquote(parent_id[4:])
    tid = await _tag_id_by_name(name)
    if not tid:
        return None, None
    return "scene_filter: {tags: {value: $ids, modifier: INCLUDES}}", {"ids": [tid]}


def _filter_exclude_set_lower() -> set:
    """筛选/标签面板永不展示的「管道标记」标签（大小写不敏感）。"""
    out = set()
    for name in (runtime.SERIES_TAG, runtime.FAVORITE_TAG,
                 runtime.GENRE_PARENT_TAG, runtime.PLAYLIST_PARENT_TAG):
        if name:
            out.add(name.strip().lower())
    return out


def _split_tag_counts(tag_counts: Dict[str, int], allowed, excludes: set, cap: int):
    """(Genres, 残余 Tags)：先按场景数取前 cap 个，再按名字排序显示。

    `allowed` 来自 genre_allowed_names()；None = all_tags 模式（除系统标签外全是 genre）。
    """
    genres: List[str] = []
    residual: List[str] = []
    for name, count in sorted(tag_counts.items(), key=lambda kv: (-kv[1], kv[0].lower())):
        lc = name.lower()
        if lc in excludes or lc.startswith("rating:"):
            continue
        if allowed is None or lc in allowed:
            genres.append(name)
        else:
            residual.append(name)
    genres = sorted(genres[:cap], key=str.lower)
    residual = sorted(residual[:cap], key=str.lower)
    return genres, residual


async def _global_filter_data():
    """全库口径：标签场景数（前 300）+ 最早/最新场景年份。"""
    tags_q = """query { findTags(filter: {per_page: 300, sort: "scenes_count", direction: DESC}) {
        tags { name scene_count } } }"""
    # 无日期的场景在 ASC 下排最前，会把 min_year 变成 None；用 date GREATER_THAN
    # 排掉（不写 `NOT: {is_missing: "date"}`——公共模式要在同一层补 AND，
    # Stash v0.32 同层 AND+NOT 会直接报错）。
    oldest_q = """query { findScenes(scene_filter: {date: {value: "1900-01-01",
        modifier: GREATER_THAN}},
        filter: {per_page: 1, sort: "date", direction: ASC}) { scenes { date } } }"""
    newest_q = """query { findScenes(filter: {per_page: 1, sort: "date", direction: DESC}) {
        scenes { date } } }"""

    tags_res, oldest_res, newest_res = await asyncio.gather(
        stash_query(tags_q), stash_query(oldest_q), stash_query(newest_q))

    tag_counts: Dict[str, int] = {}
    tags = ((tags_res or {}).get("data", {}).get("findTags") or {}).get("tags") or []
    for t in tags:
        name = (t.get("name") or "").strip()
        count = int(t.get("scene_count") or 0)
        if name and count > 0:
            tag_counts[name] = count

    def _year(res) -> Optional[int]:
        scenes = ((res or {}).get("data", {}).get("findScenes") or {}).get("scenes") or []
        if scenes and scenes[0].get("date"):
            try:
                return int(scenes[0]["date"][:4])
            except (ValueError, TypeError):
                return None
        return None

    return tag_counts, _year(oldest_res), _year(newest_res)


def _var_decl(variables: Optional[Dict[str, Any]]) -> str:
    """作用域子句的 GraphQL 变量声明（含括号）。

    变量类型不能硬写 `$ids: [ID!]`：按文件路径圈的自定义库带的是
    `$pathre: String!`（见 `library_paths.VAR_TYPES`；`StringCriterionInput.value`
    是 `String!`，声明成可空的 `String` 会被 Stash 直接 400）。声明了子句没引用的变量
    Stash 会回 `Variable "$x" is never used`，所以只按 clause 变量表声明。
    """
    decl = library_paths.var_decls(variables)
    return f"({decl})" if decl else ""


async def _scoped_filter_data(clause: str, cvars: Optional[Dict[str, Any]]):
    """父级作用域口径：一次拉全该父级场景的 (date, tags)，本地聚合。"""
    q = ("query ScopedFilterData" + _var_decl(cvars) + " { findScenes(" + clause
         + ", filter: {per_page: -1}) { scenes { date tags { name } } } }")
    res = await stash_query(q, cvars)
    scenes = ((res or {}).get("data", {}).get("findScenes") or {}).get("scenes") or []

    tag_counts: Dict[str, int] = {}
    min_year: Optional[int] = None
    max_year: Optional[int] = None
    for s in scenes:
        date = s.get("date")
        if date:
            try:
                yr = int(date[:4])
                min_year = yr if min_year is None or yr < min_year else min_year
                max_year = yr if max_year is None or yr > max_year else max_year
            except (ValueError, TypeError):
                pass
        for t in s.get("tags") or []:
            name = (t.get("name") or "").strip()
            if name:
                tag_counts[name] = tag_counts.get(name, 0) + 1
    return tag_counts, min_year, max_year


def _year_list(min_year: Optional[int], max_year: Optional[int]) -> List[int]:
    if min_year and max_year:
        return list(range(int(max_year), int(min_year) - 1, -1))
    return []


async def _collect_filter_options(request: Request):
    """/Items/Filters 与 /Items/Filters2 共用的 (genres, tags, years)。"""
    parent_id = _param(request, "ParentId", "parentId")
    clause, cvars = await scene_filter_clause_for_parent(request, parent_id)
    allowed = await genre_allowed_names()
    excludes = _filter_exclude_set_lower()

    if clause:
        tag_counts, min_year, max_year = await _scoped_filter_data(clause, cvars)
    else:
        tag_counts, min_year, max_year = await _global_filter_data()

    genre_names, tag_names = _split_tag_counts(
        tag_counts, allowed, excludes, int(runtime.FILTER_TAGS_MAX or 50))
    return genre_names, tag_names, _year_list(min_year, max_year)


# ------------------------------------------------------------------ /Years

@router.get("/Years")
async def endpoint_years(request: Request):
    """年份筛选面板：Items 只有 `{"Name": "2026"}`（Emby 不带 Id，客户端原样发 Years=）。"""
    parent_id = _param(request, "ParentId", "parentId")
    order = (_param(request, "SortOrder", "sortOrder") or "Descending").strip().lower()
    start, limit = _paging(request, default_limit=100, max_limit=100)
    try:
        clause, cvars = await scene_filter_clause_for_parent(request, parent_id)
        if clause:
            _, min_year, max_year = await _scoped_filter_data(clause, cvars)
        else:
            _, min_year, max_year = await _global_filter_data()

        years = _year_list(min_year, max_year)
        if order == "ascending":
            years.reverse()

        return JSONResponse({
            "Items": [{"Name": str(y)} for y in years[start:start + limit]],
            "TotalRecordCount": len(years),
            "StartIndex": start,
        }, headers=_PANEL_NO_STORE)
    except Exception as e:
        log.error("Years 面板失败（ParentId=%s）：%s", parent_id, e)
        return JSONResponse({"Items": [], "TotalRecordCount": 0, "StartIndex": 0},
                            headers=_PANEL_NO_STORE)


# ------------------------------------------------------------------ /Tags

@router.get("/Tags")
async def endpoint_tags(request: Request):
    """标签行：Id = `tag-<stash tag id>`，客户端回传成 TagIds。默认 1000 条、升序。"""
    parent_id = _param(request, "ParentId", "parentId")
    order = (_param(request, "SortOrder", "sortOrder") or "Ascending").strip().lower()
    start, limit = _paging(request, default_limit=1000, max_limit=5000)
    try:
        clause, cvars = await scene_filter_clause_for_parent(request, parent_id)
        excludes = _filter_exclude_set_lower()

        if clause:
            q = ("query FindSceneTags" + _var_decl(cvars) + " { findScenes(" + clause
                 + ", filter: {per_page: -1}) { scenes { tags { id name } } } }")
            res = await stash_query(q, cvars)
            scenes = ((res or {}).get("data", {}).get("findScenes") or {}).get("scenes") or []
            seen: Dict[str, str] = {}
            for s in scenes:
                for t in s.get("tags") or []:
                    if t.get("id"):
                        seen[str(t["id"])] = (t.get("name") or "").strip()
        else:
            q = """query { findTags(filter: {per_page: -1, sort: "name", direction: ASC}) {
                tags { id name scene_count } } }"""
            res = await stash_query(q)
            seen = {
                str(t["id"]): (t.get("name") or "").strip()
                for t in ((res or {}).get("data", {}).get("findTags") or {}).get("tags") or []
                if t.get("id") and (t.get("scene_count") or 0) > 0
            }

        entries = [(tid, name) for tid, name in seen.items()
                   if name and name.lower() not in excludes]
        entries.sort(key=lambda kv: kv[1].lower(), reverse=(order == "descending"))
        items = [
            {"Name": name, "Id": f"tag-{tid}", "ServerId": runtime.SERVER_ID,
             "Type": "Tag", "BackdropImageTags": []}
            for tid, name in entries[start:start + limit]
        ]
        return JSONResponse({
            "Items": items,
            "TotalRecordCount": len(entries),
            "StartIndex": start,
        }, headers=_PANEL_NO_STORE)
    except Exception as e:
        log.error("Tags 面板失败（ParentId=%s）：%s", parent_id, e)
        return JSONResponse({"Items": [], "TotalRecordCount": 0, "StartIndex": 0},
                            headers=_PANEL_NO_STORE)


# ------------------------------------------------------------------ /Genres

def _genre_item(tag_id: str, name: str) -> Dict[str, Any]:
    return {
        "Name": name,
        "Id": f"genre-{tag_id}",
        "ServerId": runtime.SERVER_ID,
        "Type": "Genre",
        "ImageTags": {"Primary": "img"},
        "ImageBlurHashes": {"Primary": {"img": "000000"}},
        "BackdropImageTags": [],
    }


@router.get("/Genres")
@router.get("/MusicGenres")
async def endpoint_genres(request: Request):
    """Stash 标签 → Genre 项；带 ParentId 时只列该父级场景实际含有的标签。"""
    parent_id = _param(request, "ParentId", "parentId")
    try:
        clause, cvars = await scene_filter_clause_for_parent(request, parent_id)

        if clause:
            q = ("query FindSceneTags" + _var_decl(cvars) + " { findScenes(" + clause
                 + ", filter: {per_page: -1}) { scenes { tags { id name } } } }")
            res = await stash_query(q, cvars)
            scenes = ((res or {}).get("data", {}).get("findScenes") or {}).get("scenes") or []
            seen: Dict[str, str] = {}
            for s in scenes:
                for t in s.get("tags") or []:
                    if t.get("id"):
                        seen[str(t["id"])] = t.get("name") or ""
            items = [_genre_item(tid, name)
                     for tid, name in sorted(seen.items(), key=lambda kv: kv[1])]
        else:
            q = """query { findTags(filter: {per_page: -1, sort: "name", direction: ASC}) {
                tags { id name scene_count } } }"""
            res = await stash_query(q)
            tags = ((res or {}).get("data", {}).get("findTags") or {}).get("tags") or []
            items = [_genre_item(str(t["id"]), t.get("name") or "")
                     for t in tags if t.get("id") and (t.get("scene_count") or 0) > 0]

        return JSONResponse({"Items": items, "TotalRecordCount": len(items), "StartIndex": 0},
                            headers=_PANEL_NO_STORE)
    except Exception as e:
        log.error("Genres 面板失败（ParentId=%s）：%s", parent_id, e)
        return JSONResponse({"Items": [], "TotalRecordCount": 0, "StartIndex": 0},
                            headers=_PANEL_NO_STORE)


# ------------------------------------------------------------------ /Persons

_GENDER_VALUES = {"MALE", "FEMALE", "TRANSGENDER_MALE", "TRANSGENDER_FEMALE",
                  "INTERSEX", "NON_BINARY", "UNKNOWN"}


@router.get("/Persons")
async def endpoint_persons(request: Request):
    """演员列表：支持 searchTerm / Filters=IsFavorite / ExcludeGender / RequireImage。"""
    start, limit = _paging(request, default_limit=int(runtime.DEFAULT_PAGE_SIZE or 50),
                           max_limit=int(runtime.MAX_PAGE_SIZE or 200))

    # 「参数存在但为空」= 搜索结果为空（Swiftfin 的搜索页会发 searchTerm=）；
    # 「参数不存在」= 演员库浏览，列出全部。
    has_search_param = any(k.lower() == "searchterm" for k in request.query_params.keys())
    search_term = _param(request, "searchTerm", "SearchTerm").strip()
    if has_search_param and not search_term:
        return JSONResponse({"Items": [], "TotalRecordCount": 0, "StartIndex": start})
    if search_term and not runtime.SEARCH_INCLUDE_PERFORMERS:
        return JSONResponse({"Items": [], "TotalRecordCount": 0, "StartIndex": start})

    filter_favorites = "isfavorite" in _param(request, "Filters", "filters").lower()

    raw_gender = _param(request, "ExcludeGender", "excludeGender").strip().upper()
    exclude_gender = raw_gender if raw_gender in _GENDER_VALUES else ""
    require_image = _param(request, "RequireImage", "requireImage").strip().lower() in {
        "1", "true", "yes", "on"}

    pf_parts: List[str] = []
    if filter_favorites:
        pf_parts.append("filter_favorites: true")
    if exclude_gender:
        pf_parts.append("gender: {value: " + exclude_gender + ", modifier: NOT_EQUALS}")
    if require_image:
        pf_parts.append('NOT: {is_missing: "image"}')
    pf_arg = (", performer_filter: {" + ", ".join(pf_parts) + "}") if pf_parts else ""

    sort, direction = _folder_sort(request, "performer")
    page = (start // max(1, limit)) + 1

    try:
        if search_term:
            clean = search_term.strip("\"'")
            q = ("query FindPerformers($q: String!, $page: Int!, $per_page: Int!,"
                 " $sort: String!, $direction: SortDirectionEnum!) {"
                 " findPerformers(filter: {q: $q, page: $page, per_page: $per_page,"
                 " sort: $sort, direction: $direction}" + pf_arg + ") {"
                 " count performers { id name image_path scene_count } } }")
            variables: Dict[str, Any] = {"q": clean, "page": page, "per_page": limit,
                                         "sort": sort, "direction": direction}
        else:
            q = ("query FindPerformers($page: Int!, $per_page: Int!, $sort: String!,"
                 " $direction: SortDirectionEnum!) { findPerformers("
                 + (pf_arg.lstrip(", ") + ", " if pf_arg else "")
                 + "filter: {page: $page, per_page: $per_page, sort: $sort,"
                 " direction: $direction}) {"
                 " count performers { id name image_path scene_count } } }")
            variables = {"page": page, "per_page": limit, "sort": sort, "direction": direction}

        res = await stash_query(q, variables)
        payload = ((res or {}).get("data", {}) or {}).get("findPerformers") or {}
        total_count = int(payload.get("count") or 0)

        items = []
        for p in payload.get("performers") or []:
            item: Dict[str, Any] = {
                "Name": p.get("name") or "",
                "Id": f"performer-{p['id']}",
                "ServerId": runtime.SERVER_ID,
                "Type": "Person",
                "ImageTags": {"Primary": "img"},
                "ImageBlurHashes": {"Primary": {"img": "000000"}},
                "BackdropImageTags": [],
            }
            if p.get("scene_count") is not None:
                item["ChildCount"] = p["scene_count"]
            items.append(item)
        return JSONResponse({"Items": items, "TotalRecordCount": total_count,
                             "StartIndex": start})
    except Exception as e:
        log.error("Persons 面板失败：%s", e)
        return JSONResponse({"Items": [], "TotalRecordCount": 0, "StartIndex": start})


# ------------------------------------------------------------------ /Studios

def _studio_item(studio_id: str, name: str) -> Dict[str, Any]:
    return {
        "Name": name,
        "Id": f"studio-{studio_id}",
        "ServerId": runtime.SERVER_ID,
        "Type": "Studio",
        "ImageTags": {"Primary": "img"},
        "ImageBlurHashes": {"Primary": {"img": "000000"}},
        "BackdropImageTags": [],
    }


@router.get("/Studios")
async def endpoint_studios(request: Request):
    """片商列表；带 ParentId 时只列该父级场景出现过的片商。"""
    start, limit = _paging(request, default_limit=int(runtime.DEFAULT_PAGE_SIZE or 50),
                           max_limit=int(runtime.MAX_PAGE_SIZE or 200))
    parent_id = _param(request, "ParentId", "parentId")
    sort, direction = _folder_sort(request, "studio")
    try:
        clause, cvars = await scene_filter_clause_for_parent(request, parent_id)
        if clause:
            q = ("query FindSceneStudios" + _var_decl(cvars) + " { findScenes(" + clause
                 + ", filter: {per_page: -1}) { scenes { studio { id name } } } }")
            res = await stash_query(q, cvars)
            scenes = ((res or {}).get("data", {}).get("findScenes") or {}).get("scenes") or []
            seen: Dict[str, str] = {}
            for s in scenes:
                studio = s.get("studio")
                if studio and studio.get("id"):
                    seen[str(studio["id"])] = studio.get("name") or ""
            items = [_studio_item(sid, name)
                     for sid, name in sorted(seen.items(), key=lambda kv: kv[1])]
            return JSONResponse({"Items": items, "TotalRecordCount": len(items),
                                 "StartIndex": 0})

        page = (start // max(1, limit)) + 1
        q = """query FindStudios($page: Int!, $per_page: Int!, $sort: String!,
            $direction: SortDirectionEnum!) {
            findStudios(filter: {page: $page, per_page: $per_page, sort: $sort,
                                 direction: $direction}) { count studios { id name } }
        }"""
        res = await stash_query(q, {"page": page, "per_page": limit,
                                    "sort": sort, "direction": direction})
        payload = ((res or {}).get("data", {}) or {}).get("findStudios") or {}
        items = [_studio_item(str(s["id"]), s.get("name") or "")
                 for s in payload.get("studios") or []]
        return JSONResponse({"Items": items,
                             "TotalRecordCount": int(payload.get("count") or 0),
                             "StartIndex": start})
    except Exception as e:
        log.error("Studios 面板失败（ParentId=%s）：%s", parent_id, e)
        return JSONResponse({"Items": [], "TotalRecordCount": 0, "StartIndex": start})


# ------------------------------------------------------------------ /Items/Counts

def _counts_payload(scenes: int, performers: int, movies: int) -> Dict[str, int]:
    """Emby 的 12 键计数对象（其余类型我们都没有）。"""
    return {
        "MovieCount": scenes,
        "SeriesCount": 0,
        "EpisodeCount": 0,
        "ArtistCount": performers,
        "ProgramCount": 0,
        "TrailerCount": 0,
        "SongCount": 0,
        "AlbumCount": 0,
        "MusicVideoCount": 0,
        "BoxSetCount": movies,
        "BookCount": 0,
        "ItemCount": scenes,
    }


@router.get("/Items/Counts")
async def endpoint_items_counts(request: Request):
    """各类型条目数：场景/演员/合集三类有真值，其余恒 0。"""
    try:
        q = """query { findScenes { count } findPerformers { count } findMovies { count } }"""
        res = await stash_query(q)
        data = (res or {}).get("data", {}) or {}
        return JSONResponse(_counts_payload(
            int((data.get("findScenes") or {}).get("count") or 0),
            int((data.get("findPerformers") or {}).get("count") or 0),
            int((data.get("findMovies") or {}).get("count") or 0),
        ))
    except Exception as e:
        log.error("Items/Counts 失败：%s", e)
        return JSONResponse(_counts_payload(0, 0, 0))


# ------------------------------------------------------------------ /Items/Filters*

@router.get("/Items/Filters")
async def endpoint_items_filters(request: Request):
    """Swiftfin/Emby 旧版筛选抽屉：Genres/Tags 是名字数组，Years 是倒序年份。"""
    parent_id = _param(request, "ParentId", "parentId")
    try:
        genre_names, tag_names, years = await _collect_filter_options(request)
        return JSONResponse({
            "Genres": genre_names,
            "Tags": tag_names,
            "OfficialRatings": [runtime.OFFICIAL_RATING],
            "Years": years,
        })
    except Exception as e:
        log.error("Items/Filters 失败（ParentId=%s）：%s", parent_id, e)
        return JSONResponse({
            "Genres": [], "Tags": [],
            "OfficialRatings": [runtime.OFFICIAL_RATING], "Years": [],
        })


@router.get("/Items/Filters2")
async def endpoint_items_filters2(request: Request):
    """Jellyfin 的 QueryFilters：Genres/Tags 是 {Name, Id} 对，Id 直接用名字。"""
    parent_id = _param(request, "ParentId", "parentId")
    try:
        genre_names, tag_names, years = await _collect_filter_options(request)
        return JSONResponse({
            "Genres": [{"Name": n, "Id": n} for n in genre_names],
            "Tags": [{"Name": n, "Id": n} for n in tag_names],
            "AudioLanguages": [],
            "Subtitles": [],
            "Years": years,
        }, headers=_PANEL_NO_STORE)
    except Exception as e:
        log.error("Items/Filters2 失败（ParentId=%s）：%s", parent_id, e)
        return JSONResponse({
            "Genres": [], "Tags": [], "AudioLanguages": [], "Subtitles": [], "Years": [],
        }, headers=_PANEL_NO_STORE)


# ------------------------------------------------------------------ /Search/Hints

@router.get("/Search/Hints")
async def endpoint_search_hints(request: Request):
    """Swiftfin 统一搜索：场景 + 演员的 hint 混排在 SearchHints，无 Items/StartIndex。"""
    search_term = _param(request, "searchTerm", "SearchTerm")
    limit = _int_param(request, "limit", "Limit", default=20)
    limit = max(1, min(limit, 50))

    include_item_types: List[str] = []
    for key, val in request.query_params.multi_items():
        if key.lower() == "includeitemtypes":
            include_item_types.extend([t.strip().lower() for t in val.split(",") if t.strip()])

    if not search_term.strip():
        return JSONResponse({"SearchHints": [], "TotalRecordCount": 0})

    # 客户端 IncludeItemTypes 与 runtime 搜索范围开关取交集
    search_scenes = (
        (not include_item_types or "movie" in include_item_types or "video" in include_item_types)
        and runtime.SEARCH_INCLUDE_SCENES
    )
    search_persons = (
        (not include_item_types or "person" in include_item_types)
        and runtime.SEARCH_INCLUDE_PERFORMERS
    )

    clean_search = search_term.strip("\"'")
    hints: List[Dict[str, Any]] = []
    total_count = 0
    try:
        if search_scenes:
            q = """query FindScenes($q: String!, $per_page: Int!) {
                findScenes(filter: {q: $q, per_page: $per_page, sort: "date", direction: DESC}) {
                    count scenes { id title date files { duration } }
                }
            }"""
            res = await stash_query(q, {"q": clean_search, "per_page": limit})
            data = ((res or {}).get("data", {}) or {}).get("findScenes") or {}
            total_count += int(data.get("count") or 0)
            for s in data.get("scenes") or []:
                duration = 0
                if s.get("files"):
                    duration = s["files"][0].get("duration") or 0
                hint: Dict[str, Any] = {
                    "Name": s.get("title") or f"Scene {s['id']}",
                    "Id": f"scene-{s['id']}",
                    "ServerId": runtime.SERVER_ID,
                    "Type": "Movie",
                    "MediaType": "Video",
                    "RunTimeTicks": int(duration * 10000000),
                    "PrimaryImageTag": "img",
                    "ImageTag": "img",
                }
                date = s.get("date")
                if date:
                    try:
                        hint["ProductionYear"] = int(date[:4])
                    except (ValueError, TypeError):
                        pass
                hints.append(hint)

        if search_persons:
            perf_limit = max(5, limit // 2)
            q = """query FindPerformers($q: String!, $per_page: Int!) {
                findPerformers(filter: {q: $q, per_page: $per_page}) {
                    count performers { id name image_path }
                }
            }"""
            res = await stash_query(q, {"q": clean_search, "per_page": perf_limit})
            data = ((res or {}).get("data", {}) or {}).get("findPerformers") or {}
            total_count += int(data.get("count") or 0)
            for p in data.get("performers") or []:
                hint = {
                    "Name": p.get("name") or "",
                    "Id": f"performer-{p['id']}",
                    "ServerId": runtime.SERVER_ID,
                    "Type": "Person",
                    "MediaType": "",
                }
                if p.get("image_path"):
                    hint["PrimaryImageTag"] = "img"
                hints.append(hint)
    except Exception as e:
        log.error("Search/Hints 失败（q=%s）：%s", clean_search, e)

    return JSONResponse({"SearchHints": hints, "TotalRecordCount": total_count})
