"""客户端筛选参数 → Stash 过滤条件（类型 / 标签 / 年份 / 收藏 / 已看）。

网页端库页的「类型」「标签」两个 tab、以及筛选面板，都不是换 ParentId，而是把
选中条目的 id 塞进 `/Items` 的查询串回传：

    GenreIds=genre-<stash tag id>        可重复，也可逗号分隔
    TagIds=tag-<stash tag id> | <标签名>
    Genres=<名字> / Tags=<名字>          Swiftfin 等客户端用
    Years=2024[,2025]
    Filters=IsFavorite[,IsPlayed|IsUnplayed]   或  IsFavorite=true

旧实现完全不看这些参数：点进「类型」后按整库返回（实测 28109 条，同一个
「后入式」应是 3163 条），「收藏」tab 也永远是整库——两块 UI 都等于点了没反应。

⚠️ Stash 0.31 的 `AND`/`OR`/`NOT` 只在 scene_filter **没有同级条件**时生效：
`{tags: A, AND: {tags: B}}` 实测按 A 过滤（B 被忽略）。所以多个标签条件必须
合并成**一条** tags 条件，不能靠嵌套 AND。
"""
from __future__ import annotations

import logging
from typing import Any, Dict, Iterable, List, Optional

from fastapi import Request

from .. import entity_ids, runtime

log = logging.getLogger("stashtool.emby.filters")

# 客户端回传的条目 id 前缀 → 与 Stash 标签 id 的对应关系
_ID_PREFIXES = ("genre-", "tagitem-", "tag-")


def _multi(request: Request, *keys: str) -> List[str]:
    """重复参数 + 逗号分隔 + 大小写两种写法，去重保序。

    `|` 也当分隔符：Thru3D 这类客户端把多选的类型/标签/片商拼成
    `Genres=a|b`（Emby 的管道写法），只按逗号切会把 `a|b` 当成一个名字，
    查不到标签就静默退化成「整库」。
    """
    out: List[str] = []
    qp = request.query_params
    for key in keys:
        values = qp.getlist(key) if hasattr(qp, "getlist") else []
        for raw in values:
            for piece in (raw or "").replace("|", ",").split(","):
                piece = piece.strip()
                if piece and piece not in out:
                    out.append(piece)
    return out


def _stash_tag_id(token: str) -> Optional[str]:
    """`genre-3076` / `tag-5625` / `tagitem-88` / 裸数字 → Stash 标签 id。"""
    token = (token or "").strip()
    for prefix in _ID_PREFIXES:
        if token.startswith(prefix):
            rest = token[len(prefix):]
            return rest if rest.isdigit() else None
    return token if token.isdigit() else None


async def _tag_id_by_name(stash, name: str) -> Optional[str]:
    return await entity_ids.resolve_entity_id(stash.query, "tag", name, cached=False)


async def resolve_tag_ids(stash, tokens: Iterable[str]) -> List[str]:
    """标签 id / 名字混着来都能解析；解析不出来的静默丢弃。"""
    ids: List[str] = []
    for token in tokens:
        tid = _stash_tag_id(token)
        if tid is None:
            try:
                tid = await _tag_id_by_name(stash, token)
            except Exception as exc:  # 名字查不到不该让整页 500
                log.debug("tag lookup failed for %r: %s", token, exc)
                tid = None
        if tid and tid not in ids:
            ids.append(tid)
    return ids


def tag_criterion(ids: List[str]) -> Dict[str, Any]:
    logic = str(runtime.GENRE_FILTER_LOGIC or "AND").upper()
    crit: Dict[str, Any] = {
        "value": ids,
        "modifier": "INCLUDES_ALL" if logic == "AND" else "INCLUDES",
    }
    if runtime.FILTER_TAGS_WALK_HIERARCHY:
        crit["depth"] = -1
    return crit


def merge(scope: Dict[str, Any], extra: Dict[str, Any]) -> Dict[str, Any]:
    """ParentId 作用域 + 客户端筛选 → 一个 scene_filter。

    两组条件里可能都有 `tags`（标签库/自定义库作用域 + 类型筛选 + 收藏），
    合并成一条 INCLUDES_ALL：Stash 的同级字段是与关系，重复键只留一个。
    """
    if not scope:
        return dict(extra)
    if not extra:
        return dict(scope)
    out = dict(scope)
    for key, value in extra.items():
        if key == "studios" and key in out:
            # 库作用域（比如按片商建的自定义库）与用户筛选同时存在时取交集，
            # 否则筛选会把库的限定覆盖掉、返回库外的片。
            scoped = list(out["studios"].get("value") or [])
            picked = [s for s in (value.get("value") or []) if s in scoped]
            merged = dict(out["studios"])
            merged["value"] = picked
            merged["modifier"] = "INCLUDES"
            out["studios"] = merged
            continue
        if key != "tags" or key not in out:
            out[key] = value
            continue
        ids = list(out["tags"].get("value") or [])
        for tid in value.get("value") or []:
            if tid not in ids:
                ids.append(tid)
        merged = dict(out["tags"])
        merged["value"] = ids
        merged["modifier"] = "INCLUDES_ALL"
        # depth 取两边里更宽的（-1 = 走层级）
        if value.get("depth") == -1:
            merged["depth"] = -1
        out["tags"] = merged
        if str(runtime.GENRE_FILTER_LOGIC or "AND").upper() != "AND":
            log.debug("merged tag criteria coerced to INCLUDES_ALL (scope=%s)", scope)
    return out


def wants_favorite(request: Request) -> bool:
    """`Filters=IsFavorite` 或 `IsFavorite=true`（网页端两种都会发）。"""
    filters = {f.lower() for f in _multi(request, "Filters", "filters")}
    flag = (request.query_params.get("IsFavorite")
            or request.query_params.get("isFavorite") or "").strip().lower()
    return "isfavorite" in filters or flag in ("1", "true", "yes", "on")


def wants_cover(request: Request) -> bool:
    """`HasCover=1|true|yes|on` —— 只返回 Stash 里有封面的场景。

    首页轮播（avdb-daily 的 getItems）带这个参数：轮播位是 16:9 大图，
    没有 cover 的场景只能用截帧兜底，观感是「推荐了没封面的片」。
    SJP 时代就约定成扩展参数；客户端不带时行为不变。

    ⚠️ Stash 的 NOT 必须挂在 AND 里（顶层 NOT 会被当成同级字段，结果 0 条）；
    而 AND 与同级条件并存时 Stash 0.31 只认同级条件（见模块头）。
    目前只有轮播用到它，请求只带 ParentId，不会撞上这个坑。
    """
    flag = (request.query_params.get("HasCover")
            or request.query_params.get("hasCover") or "").strip().lower()
    return flag in ("1", "true", "yes", "on")


async def scene_extra(request: Request, stash) -> Dict[str, Any]:
    """类型/标签/年份/收藏/已看 → 场景过滤条件（不含 ParentId 作用域）。"""
    tokens = (_multi(request, "GenreIds", "genreIds")
              + _multi(request, "Genres", "genres")
              + _multi(request, "TagIds", "tagIds")
              + _multi(request, "Tags", "tags"))
    out: Dict[str, Any] = {}
    tag_sets: List[List[str]] = []

    ids = await resolve_tag_ids(stash, tokens)
    if ids:
        tag_sets.append(ids)

    # 片商筛选：Thru3D / 网页端筛选菜单发 `StudioIds=studio-123|studio-456`
    # （多个用管道拼）。只认 GenreIds/TagIds 的话这条筛选静默失效。
    studio_tokens = _multi(request, "StudioIds", "studioIds")
    studio_ids: List[str] = []
    for token in studio_tokens:
        raw_id = token[len("studio-"):] if token.startswith("studio-") else token
        if raw_id.isdigit() and raw_id not in studio_ids:
            studio_ids.append(raw_id)
    if studio_ids:
        out["studios"] = {"value": studio_ids, "modifier": "INCLUDES"}

    if wants_favorite(request):
        fav_id = None
        if runtime.FAVORITE_TAG:
            try:
                fav_id = await _tag_id_by_name(stash, runtime.FAVORITE_TAG)
            except Exception as exc:
                log.debug("favorite tag lookup failed: %s", exc)
        # 收藏标签还没建 = 收藏是空集（用不存在的 id 表达，别退化成整库）
        tag_sets.append([fav_id] if fav_id else ["0"])

    all_ids: List[str] = []
    for group in tag_sets:
        for tid in group:
            if tid not in all_ids:
                all_ids.append(tid)
    if all_ids:
        out["tags"] = tag_criterion(all_ids)

    years = sorted({int(y) for y in _multi(request, "Years", "years")
                    if str(y).strip().isdigit()})
    if years:
        lo, hi = years[0], years[0]
        for year in years[1:]:
            if year == hi + 1:
                hi = year
            else:
                break
        out["date"] = {"value": f"{lo}-01-01", "value2": f"{hi}-12-31",
                       "modifier": "BETWEEN"}

    filters = {f.lower() for f in _multi(request, "Filters", "filters")}
    if "isplayed" in filters:
        out["play_count"] = {"value": 0, "modifier": "GREATER_THAN"}
    elif "isunplayed" in filters:
        out["play_count"] = {"value": 0, "modifier": "EQUALS"}

    # Thru3D 这类客户端不用 `Filters=`，而是单独发 `IsPlayed=true|false`
    # （界面的「已看 / 未看」）。不认这条就等于筛选按钮点了没反应、回整库。
    if "play_count" not in out:
        played_raw = (request.query_params.get("IsPlayed")
                      or request.query_params.get("isPlayed") or "").strip().lower()
        if played_raw in ("true", "1"):
            out["play_count"] = {"value": 0, "modifier": "GREATER_THAN"}
        elif played_raw in ("false", "0"):
            out["play_count"] = {"value": 0, "modifier": "EQUALS"}

    # 最低评分：客户端发 0..10 的 `MinCommunityRating`（min_rating / 10），
    # Stash 是 0..100 的整数 `rating100`。Stash 没有 GREATER_THAN_OR_EQUAL，
    # 用「> v-1」表达 >= v。
    try:
        min_rating = float(request.query_params.get("MinCommunityRating")
                           or request.query_params.get("minCommunityRating") or 0)
    except (TypeError, ValueError):
        min_rating = 0.0
    if min_rating > 0:
        out["rating100"] = {"value": max(0, int(round(min(min_rating, 10.0) * 10)) - 1),
                            "modifier": "GREATER_THAN"}

    # 只取有封面的影片（首页轮播）：Stash 的 NOT 必须挂在 AND 里
    if wants_cover(request):
        out["AND"] = {"NOT": {"is_missing": "cover"}}

    return out
