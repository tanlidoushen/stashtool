"""条目查询：ParentId → Stash 作用域，以及公共模式上限 / 随机种子定序分页。

过去这套知识散在 router（`_scene_scope` / `public_scene_limit` / `_seeded_random_ids`）与
panels（`scene_filter_clause_for_parent`）两处，映射与回退口径已经出现过差异。现在：
- `resolve_scope` 统一解析 ParentId 前缀（performer/person、studio、group、tagitem、
  tag-<名字>、clib-<配置 id>）；
- `scene_scope` 给 router/子路由用（scene_filter 字典，空 dict=全局）；
- `scope_clause` 给 panels/similar 用（`scene_filter: …` 内联子句 + 变量）；
- `public_scene_limit` / `seeded_random_ids` 也从 router 收入这里。
"""
from __future__ import annotations

import hashlib
from typing import Any, Awaitable, Callable, Dict, List, Optional, Tuple
from urllib.parse import unquote

from .. import library_filters
from . import media_cache
from .entity_ids import resolve_entity_id

GLOBAL_PARENTS = frozenset({"", "stash-scenes", "scenes"})

# 同一个前缀在「字典输入」和「内联子句」两种形态里的字段名（Stash 的合集在
# 内联子句里叫 movies —— 与 panels/sjp 口径一致；router 字典路径维持 groups）。
_FIELD_DICT = {"performer": "performers", "studio": "studios",
               "group": "groups", "tag": "tags"}
_FIELD_CLAUSE = {"performer": "performers", "studio": "studios",
                 "group": "movies", "tag": "tags"}

Resolver = Callable[[str, str], Awaitable[Optional[str]]]


async def resolve_scope(stash, settings, parent_id: Optional[str], *, resolver: Optional[Resolver] = None,
                        unquote_tag: bool = False) -> Tuple[str, Any]:
    """ParentId → (kind, payload)。

    - `("none", None)`：全局 / 未知 / 容器型 clib（调用方按全局处理）；
    - `("empty", None)`：`tag-<名字>` 查不到（空集，不能退化成整库）；
    - `("ids", (kind, id))`：单 id 条件（kind ∈ performer/studio/group/tag）；
    - `("filter", scope)`：自定义库保存筛选器翻译后的完整 scene_filter。
    """
    pid = str(parent_id or "")
    if not pid or pid in GLOBAL_PARENTS:
        return "none", None
    if pid.startswith(("performer-", "person-")):
        return "ids", ("performer", pid.split("-", 1)[1])
    if pid.startswith("studio-"):
        return "ids", ("studio", pid.split("-", 1)[1])
    if pid.startswith("group-"):
        return "ids", ("group", pid.split("-", 1)[1])
    if pid.startswith("tagitem-"):
        return "ids", ("tag", pid.split("-", 1)[1])
    if pid.startswith("clib-"):
        lib = next((item for item in (settings.get("CUSTOM_LIBRARIES") or [])
                    if isinstance(item, dict) and item.get("id") == pid), None)
        if not lib or library_filters.is_container(lib):
            return "none", None
        if resolver is None:
            async def resolver(kind: str, name: str) -> Optional[str]:
                return await resolve_entity_id(stash.query, kind, name)
        scope = await library_filters.to_graphql(library_filters.filter_of(lib), "scenes", resolver)
        return ("filter", scope) if scope else ("none", None)
    if pid.startswith("tag-"):
        name = pid[4:]
        if unquote_tag:
            name = unquote(name)
        tid = await resolve_entity_id(stash.query, "tag", name, cached=False)
        return ("ids", ("tag", tid)) if tid else ("empty", None)
    return "none", None


async def scene_scope(stash, settings, parent_id: Optional[str], *,
                      resolver: Optional[Resolver] = None) -> Dict[str, Any]:
    """ParentId → Stash `scene_filter` 输入（空 dict = 全局/不过滤）。"""
    kind, payload = await resolve_scope(stash, settings, parent_id, resolver=resolver)
    if kind == "ids":
        field, ident = payload
        if ident:
            return {_FIELD_DICT[field]: {"value": [ident], "modifier": "INCLUDES"}}
        return {"ids": {"value": [], "modifier": "INCLUDES"}}
    if kind == "empty":
        return {"ids": {"value": [], "modifier": "INCLUDES"}}
    if kind == "filter":
        return payload
    return {}


async def scope_clause(stash, settings, parent_id: Optional[str], *,
                       resolver: Optional[Resolver] = None
                       ) -> Tuple[Optional[str], Optional[Dict[str, Any]]]:
    """ParentId → `(scene_filter: … 子句, 变量)`；全局/未知/空集返回 `(None, None)`。"""
    kind, payload = await resolve_scope(stash, settings, parent_id, resolver=resolver,
                                        unquote_tag=True)
    if kind == "ids":
        field, ident = payload
        if not ident:
            return None, None
        return (f"scene_filter: {{{_FIELD_CLAUSE[field]}: {{value: $ids, modifier: INCLUDES}}}}",
                {"ids": [str(ident)]})
    if kind == "filter":
        return "scene_filter: $sf", {"sf": payload}
    return None, None


async def tag_id(stash, name: str) -> Optional[str]:
    """标签名 → Stash tag id（同名第一条；找不到 None）。"""
    data = await stash.query(
        "query($n: String!) { findTags(tag_filter: {name: {value: $n, modifier: EQUALS}}) "
        "{ tags { id name } } }", {"n": name})
    tags = (data.get("findTags") or {}).get("tags") or []
    return tags[0]["id"] if tags else None


def public_scene_limit(settings) -> int:
    """公共模式的场景数量上限（0 = 不限）。"""
    if not settings.get("PUBLIC_MODE"):
        return 0
    try:
        return max(0, int(settings.get("PUBLIC_SCENE_LIMIT") or 0))
    except (TypeError, ValueError):
        return 0


# 随机种子定序（SortBy=Random&RandomSeed=N）：同一 seed 的整段顺序稳定，翻页不重复/不漏
_SEED_ORDER = media_cache.TTLCache(default_ttl=600, max_entries=32)


async def seeded_random_ids(stash, scope: Dict[str, Any], q: str, seed: int,
                            parent_id: str) -> List[str]:
    key = (seed, repr(sorted(scope.items())) if scope else "", q or "", parent_id or "")
    hit = _SEED_ORDER.get(key)
    if hit is not None:
        return hit
    variables: Dict[str, Any] = {"filter": {"per_page": -1}}
    if q:
        variables["filter"]["q"] = q
    if scope:
        variables["scene_filter"] = scope
    data = await stash.query(
        "query($filter: FindFilterType, $scene_filter: SceneFilterType) {"
        " findScenes(filter: $filter, scene_filter: $scene_filter) { scenes { id } } }",
        variables)
    ids = [str(s["id"]) for s in ((data.get("findScenes") or {}).get("scenes") or [])
           if s.get("id")]
    salt = f"stashtool-random:{seed}:"
    ids.sort(key=lambda sid: hashlib.md5((salt + sid).encode()).hexdigest())
    _SEED_ORDER.put(key, ids)
    return ids
