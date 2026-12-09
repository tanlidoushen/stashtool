"""相关推荐批：`/Items/{id}/Similar`、`/Items/{id}/InstantMix`、`/Items/Suggestions`。

上游（sjp 旧版）这三条都是空 stub，导致：
  * 客户端详情页底部「相似内容 / More Like This」一排空白；
  * Yamby 打开厂商/演员页时，内容轨只靠 `/Similar` 填充，恒空；
  * `/Items/Suggestions` 回 `{}`，Roku / Streamyfin 的「为你推荐」轨整块不出。

Stash 没有「相似场景」关系，只能自己算（口径照 上游 sjp `endpoints/items.py`）：
  scene-<id>                        → 演员/标签/片商共现代码打分（TF-IDF 余弦）
  studio-/performer-/person-/group- → 该容器下的场景，按日期倒序
  tagitem-/tag-/clib-               → 同上（作用域解析走 panels.scene_filter_clause_for_parent）

打分不用「演员×3 + 标签×1 + 厂商×1」那套：标签多的库上会退化成「谁标签多谁
第一」（75 标签的欧美场景共享 48 个通用标签就有 48 分，同演员才 3 分）。改成
TF-IDF 余弦（共享标签稀有度之和 / 向量长度）+ 演员/厂商硬加分。
"""
from __future__ import annotations

import asyncio
import logging
import math
import random
import time
from typing import Any, Dict, List, Optional, Tuple

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from .. import runtime
from ... import library_paths
from ..mapping.scene import format_jellyfin_item
from ..runtime import stash_query
from .panels import scene_filter_clause_for_parent

log = logging.getLogger("stashtool.emby")

router = APIRouter()

_RELATED_PERFORMER_WEIGHT = 6.0
_RELATED_STUDIO_WEIGHT = 3.0
_RELATED_POOL_PERFORMER = 120
_RELATED_POOL_TAG = 120
_RELATED_POOL_STUDIO = 60
_RELATED_SEED_TAG_EDGES = 25      # 种子标签只取最稀有的 N 个参与候选池
_RELATED_CONTAINER_LIMIT = 200    # 容器型宽页：Yamby 固定 Limit=10 会砍成 10 条
_RELATED_MIN_COS = 0.02           # 纯标签噪声下限（无共享演员/厂商时生效）
_TAG_IDF_TTL = 3600.0

_TAG_IDF_CACHE: Dict[str, Any] = {"ts": 0.0, "idf": {}, "total": 0}


def _scene_fields() -> str:
    """与 `router.SCENE_FIELDS` 逐字一致；延迟导入避免循环依赖。"""
    from ..router import SCENE_FIELDS

    return SCENE_FIELDS


# ------------------------------------------------------------------ 参数/条目

def _paging(request: Request, default_limit: int) -> Tuple[int, int]:
    """(limit, start_index)；大小写两种拼写都收（Jellyfin 用 startIndex，Emby 用小写 limit）。"""
    try:
        start_index = max(0, int(request.query_params.get("startIndex")
                                 or request.query_params.get("StartIndex") or 0))
    except (TypeError, ValueError):
        start_index = 0
    try:
        limit = int(request.query_params.get("limit") or request.query_params.get("Limit")
                    or default_limit)
    except (TypeError, ValueError):
        limit = default_limit
    try:
        max_page = int(runtime.MAX_PAGE_SIZE or 200)
    except (TypeError, ValueError):
        max_page = 200
    return max(1, min(limit, max_page)), start_index


def _items_for(scenes: List[Dict[str, Any]], parent_id: str = "stash-scenes") -> List[Dict[str, Any]]:
    """场景 → Emby 条目（与 `/Items` 列表同一套加工：封面比例/预览片标记）。"""
    from .. import compat

    crop = list(getattr(runtime, "POSTER_CROP_TAGS", []) or [])
    return [compat.apply_scene_aspect(format_jellyfin_item(s, parent_id=parent_id), s, crop)
            for s in scenes]


def _public_cap(total: int, items: List[Dict[str, Any]], start: int) -> Tuple[int, List[Dict[str, Any]]]:
    """公共模式的场景数量上限（PUBLIC_SCENE_LIMIT，0 = 不限）。"""
    from .. import runtime as _rt
    from ..router import public_scene_limit

    cap = public_scene_limit(_rt._settings) if _rt._settings is not None else 0
    if not cap or total <= cap:
        return total, items
    return cap, items[:max(0, cap - start)]


# ------------------------------------------------------------------ 标签稀有度

async def _tag_idf_table() -> Tuple[Dict[str, float], int]:
    """标签稀有度表：idf = log(场景总数 / 该标签场景数)，缓存 1 小时。

    库里 `吮阳` 7151 次、`颜射` 4164 次这类通用标签 idf 只有 1~2；而 `他人女儿`
    （1 次）、`Pleasure`（3 次）能到 9~10。不加这层加权，共现标签数就只是
    「谁的标签表更长」。
    """
    now = time.monotonic()
    cached = _TAG_IDF_CACHE
    if cached["idf"] and now - cached["ts"] < _TAG_IDF_TTL:
        return cached["idf"], cached["total"]

    res = await stash_query("query { findTags(filter: {per_page: -1}) { tags { id scene_count } } }")
    tags = (res.get("data") or {}).get("findTags", {}).get("tags") or []
    count_res = await stash_query("query { findScenes { count } }")
    total = (count_res.get("data") or {}).get("findScenes", {}).get("count") or 1

    idf: Dict[str, float] = {}
    for tag in tags:
        scenes = tag.get("scene_count") or 0
        idf[str(tag.get("id"))] = math.log(total / scenes) if scenes > 0 else math.log(total + 1)

    cached.update({"ts": now, "idf": idf, "total": total})
    log.debug("Similar: tag idf table built (%d tags, %d scenes)", len(idf), total)
    return idf, total


# ------------------------------------------------------------------ 打分

def _related_title_key(scene: Dict[str, Any]) -> str:
    """去重键：同标题的重复入库场景只留一条（重复项比缺项更难忍）。"""
    title = " ".join((scene.get("title") or "").lower().split())
    return title or "id:%s" % scene.get("id")


def _related_score(scene: Dict[str, Any], seed_perf: set, seed_tag: set, seed_studio: str,
                   idf: Dict[str, float], seed_norm: float):
    """返回 (score, shared_performers, shared_tags, same_studio, cosine)；无可比即 None。"""
    shared_perf = sum(1 for p in (scene.get("performers") or []) if str(p.get("id")) in seed_perf)
    shared_tags = [str(t.get("id")) for t in (scene.get("tags") or []) if str(t.get("id")) in seed_tag]
    same_studio = 1 if seed_studio and str((scene.get("studio") or {}).get("id")) == seed_studio else 0

    if shared_perf == 0 and not shared_tags and not same_studio:
        return None

    cosine = 0.0
    if shared_tags:
        cand_norm = math.sqrt(
            sum(idf.get(str(t.get("id")), 1.0) ** 2 for t in (scene.get("tags") or []))
        ) or 1.0
        cosine = sum(idf.get(t, 1.0) for t in shared_tags) / (seed_norm * cand_norm)

    if shared_perf == 0 and same_studio == 0 and cosine < _RELATED_MIN_COS:
        return None

    score = cosine * 100.0 + shared_perf * _RELATED_PERFORMER_WEIGHT + same_studio * _RELATED_STUDIO_WEIGHT
    return (score, shared_perf, len(shared_tags), same_studio, cosine)


async def _related_seed(scene_id: str) -> Optional[Dict[str, Any]]:
    """种子场景的演员/标签/片商边（Similar 与 InstantMix 共用）。"""
    res = await stash_query(
        "query RelatedSeed($id: ID!) { findScene(id: $id) { "
        "id performers { id } tags { id } studio { id } } }",
        {"id": scene_id},
    )
    scene = (res.get("data") or {}).get("findScene") or {}
    perf = {str(p.get("id")) for p in (scene.get("performers") or []) if p.get("id")}
    tags = [str(t.get("id")) for t in (scene.get("tags") or []) if t.get("id")]
    studio = str((scene.get("studio") or {}).get("id") or "")
    if not perf and not tags and not studio:
        return None
    return {"id": str(scene.get("id")), "perf": perf, "tags": tags, "studio": studio}


async def _related_candidate_pool(seed: Dict[str, Any], idf: Dict[str, float]) -> Dict[str, Dict[str, Any]]:
    """三路并发取候选池：共享演员 / 共享稀有标签 / 同片商。

    种子标签动辄 70+ 个，全拿去查询会把候选池淹成「整个库」，所以查询条件只取
    最稀有的 N 个；打分时仍用全部种子标签。
    """
    tag_edges = sorted(seed["tags"], key=lambda t: -idf.get(t, 1.0))[:_RELATED_SEED_TAG_EDGES]

    async def _pool(edge: str, ids: List[str], size: int) -> List[Dict[str, Any]]:
        if not ids:
            return []
        q = (
            "query RelatedPool($ids: [ID!], $per_page: Int!) {\n"
            "  findScenes(\n"
            "    scene_filter: {%s: {value: $ids, modifier: INCLUDES}},\n"
            '    filter: {per_page: $per_page, sort: "date", direction: DESC}\n'
            "  ) { scenes { %s } }\n"
            "}" % (edge, _scene_fields())
        )
        res = await stash_query(q, {"ids": ids, "per_page": size})
        return (res.get("data") or {}).get("findScenes", {}).get("scenes") or []

    pool_lists = await asyncio.gather(
        _pool("performers", sorted(seed["perf"]), _RELATED_POOL_PERFORMER),
        _pool("tags", tag_edges, _RELATED_POOL_TAG),
        _pool("studios", [seed["studio"]] if seed["studio"] else [], _RELATED_POOL_STUDIO),
    )

    pool: Dict[str, Dict[str, Any]] = {}
    for scenes in pool_lists:
        for scene in scenes:
            pool[str(scene.get("id"))] = scene
    return pool


def _related_rank(seed: Dict[str, Any], pool: Dict[str, Dict[str, Any]],
                  idf: Dict[str, float], exclude_id: str) -> List[Dict[str, Any]]:
    """打分 → 排序 → 同标题去重。"""
    seed_norm = math.sqrt(sum(idf.get(t, 1.0) ** 2 for t in seed["tags"])) or 1.0
    seed_tag_set = set(seed["tags"])

    scored = []
    for raw_id, scene in pool.items():
        if raw_id == exclude_id:
            continue
        result = _related_score(scene, seed["perf"], seed_tag_set, seed["studio"], idf, seed_norm)
        if result:
            scored.append((result, scene))

    scored.sort(key=lambda pair: (pair[0][0], pair[1].get("date") or "", pair[1].get("id") or ""),
                reverse=True)

    seen_titles = set()
    ranked = []
    for _result, scene in scored:
        key = _related_title_key(scene)
        if key in seen_titles:
            continue
        seen_titles.add(key)
        ranked.append(scene)
    return ranked


# ------------------------------------------------------------------ 取数

async def _similar_scenes_for(scene_id: str, limit: int, start_index: int = 0) -> Dict[str, Any]:
    """按演员/标签/片商共现给场景算「相似」列表。"""
    empty = {"Items": [], "TotalRecordCount": 0, "StartIndex": start_index}

    seed = await _related_seed(scene_id)
    if not seed:
        log.debug("Similar: seed scene %s has no edges", scene_id)
        return empty

    idf, _total = await _tag_idf_table()
    pool = await _related_candidate_pool(seed, idf)
    ranked = _related_rank(seed, pool, idf, seed["id"])

    total = len(ranked)
    page = ranked[start_index:start_index + limit]
    log.debug("Similar: scene-%s seed(演员%d/标签%d/片商%s) pool=%d ranked=%d",
              scene_id, len(seed["perf"]), len(seed["tags"]), seed["studio"] or "-", len(pool), total)
    items = _items_for(page)
    total, items = _public_cap(total, items, start_index)
    return {
        "Items": items,
        "TotalRecordCount": total,
        "StartIndex": start_index,
    }


async def _paged_scenes(clause: Optional[str], clause_vars: Optional[Dict[str, Any]],
                        sort: str, direction: str, limit: int, start_index: int,
                        parent_id: str = "stash-scenes") -> Dict[str, Any]:
    """带可选 `scene_filter` 子句的 count + 分页场景查询。

    ⚠️ 两条会把整页变成静默空响应的 Stash 校验规则：
    * 子句必须**原样插入**——它自带 `scene_filter: {…}` 前缀，再包一层会得到
      `scene_filter: { scene_filter: {…} }` → `Field "scene_filter" is not defined
      by type "SceneFilterType"`；
    * 变量**只在子句真的引用时才声明**，声明了却不使用会报
      `Variable "$x" is never used`。无子句的形态（Suggestions、全库随机）必须
      退化成 `findScenes { count }`。
    """
    filter_arg = clause or ""
    page = (start_index // limit) + 1
    edge_vars = {k: v for k, v in (clause_vars or {}).items() if "$%s" % k in filter_arg}
    # 变量类型按 `library_paths.VAR_TYPES` 取：标签库是 [ID!]，按路径圈的自定义库是 String
    edge_decl = library_paths.var_decls(edge_vars)
    count_decl = "query CountPaged(%s)" % edge_decl if edge_decl else "query CountPaged"
    page_decl = ", ".join([x for x in (
        edge_decl,
        "$page: Int!, $per_page: Int!, $sort: String!, $direction: SortDirectionEnum!",
    ) if x])
    scenes_args = "(%s)" % filter_arg if filter_arg else ""
    filter_clause = "%s, " % filter_arg if filter_arg else ""

    count_q = "%s { findScenes%s { count } }" % (count_decl, scenes_args)
    list_q = ("query PagedScenes(%s) { findScenes(%s"
              "filter: {page: $page, per_page: $per_page, sort: $sort, direction: $direction})"
              " { scenes { %s } } }" % (page_decl, filter_clause, _scene_fields()))
    list_vars = dict(edge_vars)
    list_vars.update({"page": page, "per_page": limit, "sort": sort, "direction": direction})

    count_res, list_res = await asyncio.gather(
        stash_query(count_q, dict(edge_vars)),
        stash_query(list_q, list_vars),
    )
    total = (count_res.get("data") or {}).get("findScenes", {}).get("count", 0)
    scenes = (list_res.get("data") or {}).get("findScenes", {}).get("scenes") or []
    items = _items_for(scenes, parent_id=parent_id)
    total, items = _public_cap(int(total or 0), items, start_index)
    return {"Items": items, "TotalRecordCount": total, "StartIndex": start_index}


async def _similar_container_for(request: Request, parent_id: str, limit: int,
                                 start_index: int = 0) -> Dict[str, Any]:
    """容器型条目（厂商/演员/合集/标签/自定义库）的内容轨：该容器下的场景。"""
    empty = {"Items": [], "TotalRecordCount": 0, "StartIndex": start_index}

    clause, clause_vars = await scene_filter_clause_for_parent(request, parent_id)
    if not clause:
        return empty

    out = await _paged_scenes(clause, clause_vars, "date", "DESC",
                              limit, start_index, parent_id=parent_id)
    log.debug("Similar: container %s -> %d scenes (total %d)",
              parent_id, len(out["Items"]), out["TotalRecordCount"])
    return out


async def _instant_mix_for(request: Request, item_id: str, limit: int, start_index: int = 0) -> Dict[str, Any]:
    """随机播放队列。

    * scene-<id> → 该场景的相关池（同演员 / 同稀有标签 / 同片商）洗牌
    * 容器 id    → 容器内随机
    * 其他/库根  → 全库随机

    场景型不用 Stash 的 `sort: "random"`：那是全库抽，抽出来的和当前场景毫无
    关系——「基于此场景的随机播放」应该先圈相关池再洗牌。
    """
    if item_id.startswith("scene-"):
        numeric = item_id.split("-", 1)[1].split("-")[0]
        seed = await _related_seed(numeric)
        if not seed:
            return {"Items": [], "TotalRecordCount": 0, "StartIndex": start_index}
        idf, _total = await _tag_idf_table()
        pool = await _related_candidate_pool(seed, idf)
        ranked = _related_rank(seed, pool, idf, seed["id"])
        random.shuffle(ranked)
        page = ranked[start_index:start_index + limit]
        log.debug("InstantMix: scene-%s pool=%d shuffled", numeric, len(ranked))
        return {"Items": _items_for(page), "TotalRecordCount": len(ranked), "StartIndex": start_index}

    clause, clause_vars = await scene_filter_clause_for_parent(request, item_id)
    return await _paged_scenes(clause, clause_vars, "random", "DESC", limit, start_index)


# ------------------------------------------------------------------ 端点

@router.get("/Items/{item_id}/Similar")
@router.get("/Users/{user_id}/Items/{item_id}/Similar")
async def endpoint_similar(item_id: str, request: Request, user_id: str = ""):
    if item_id.startswith("scene-"):
        limit, start = _paging(request, int(runtime.DEFAULT_PAGE_SIZE or 50))
        return JSONResponse(await _similar_scenes_for(item_id.split("-", 1)[1].split("-")[0],
                                                      limit, start))

    if item_id.startswith(("studio-", "performer-", "person-", "group-",
                           "tagitem-", "tag-", "clib-")):
        # 容器型宽页：Yamby 只用这一条轨填厂商/演员页，且固定 Limit=10
        return JSONResponse(await _similar_container_for(request, item_id,
                                                         _RELATED_CONTAINER_LIMIT, 0))

    return JSONResponse({"Items": [], "TotalRecordCount": 0, "StartIndex": 0})


@router.get("/Items/{item_id}/InstantMix")
@router.get("/Users/{user_id}/Items/{item_id}/InstantMix")
async def endpoint_instant_mix(item_id: str, request: Request, user_id: str = ""):
    limit, start = _paging(request, int(runtime.DEFAULT_PAGE_SIZE or 50))
    return JSONResponse(await _instant_mix_for(request, item_id, limit, start))


@router.get("/Items/Suggestions")
async def endpoint_suggestions(request: Request):
    """`/Items/Suggestions` —— 首页「为你推荐」轨，填「最近添加」。

    Jellyfin 把它定义为个性化推荐（官方服务端按观看历史算）。代理没有观看
    历史模型，「最近添加」是诚实的填充，够 Streamyfin / Roku 把推荐轨渲染出来。
    """
    limit, start = _paging(request, 20)
    return JSONResponse(await _paged_scenes(None, None, "created_at", "DESC", limit, start))
