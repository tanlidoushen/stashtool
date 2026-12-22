"""实体名 → Stash id 的解析（筛选条件与自定义库共用一份口径）。

过去 router / library_cards / panels 各写一份（缓存口径也不同）。这里统一：
- `resolve_entity_id(query, kind, name, cached=...)`：`query(gql, variables)` 直接返回
  GraphQL data（不是 `{"data": ...}` 信封）；名字大小写不敏感二次匹配；可选 15 分钟缓存；
- `filter_resolver(stash)`：给 `library_filters.to_graphql` 用的回调（`stash.query` 口径）；
- `envelope_query(query)`：把 sjp 信封口径的 `runtime.stash_query` 包装成 data 口径。
"""
from __future__ import annotations

import logging
import time
from typing import Any, Awaitable, Callable, Dict, Optional, Tuple

log = logging.getLogger("stashtool.emby.entity_ids")

# 名字 → Stash id 的解析（旧配置只存名字；导入的筛选器自带 id，一般用不到）
ENTITY_SPEC = {
    "tag": ("findTags", "tags", "tag_filter"),
    "performer": ("findPerformers", "performers", "performer_filter"),
    "studio": ("findStudios", "studios", "studio_filter"),
    "movie": ("findMovies", "movies", "movie_filter"),
    "group": ("findGroups", "groups", "group_filter"),
    "gallery": ("findGalleries", "galleries", "gallery_filter"),
}
ENTITY_TTL = 900.0
_CACHE: Dict[Tuple[Any, str, str], Tuple[float, Optional[str]]] = {}

Query = Callable[[str, Dict[str, Any]], Awaitable[Dict[str, Any]]]


def _cache_target(query: Query) -> Any:
    """缓存键里的「谁在查」：绑定方法用 __self__（同一 stash 实例共享），闭包用自身。"""
    return getattr(query, "__self__", query)


async def resolve_entity_id(query: Query, kind: str, name: str, *,
                            cached: bool = True) -> Optional[str]:
    """实体名 → id（大小写不敏感二次匹配）；失败返回 None（不让整页挂掉）。"""
    label = str(name or "").strip()
    if not label:
        return None
    spec = ENTITY_SPEC.get(kind)
    if not spec:
        return None
    key = (_cache_target(query), kind, label.casefold())
    now = time.time()
    if cached:
        hit = _CACHE.get(key)
        if hit and hit[0] > now:
            return hit[1]
    finder, plural, arg = spec
    try:
        data = await query(
            f"query($n: String!) {{ {finder}({arg}: {{name: {{value: $n, modifier: EQUALS}}}})"
            f" {{ {plural} {{ id name }} }} }}", {"n": label})
    except Exception as exc:  # noqa: BLE001 —— 名字里带 GraphQL 特殊字符不该让整页挂掉
        log.debug("library filter: 解析 %s「%s」失败：%s", kind, label, exc)
        return None
    rows = ((data or {}).get(finder) or {}).get(plural) or []
    match = next((r for r in rows
                  if str(r.get("name") or "").strip().casefold() == label.casefold()), None)
    ident = str(match["id"]) if match and match.get("id") is not None else None
    if cached:
        _CACHE[key] = (now + ENTITY_TTL, ident)
    return ident


def filter_resolver(stash) -> Callable[[str, str], Awaitable[Optional[str]]]:
    """`library_filters.to_graphql` 的回调（stash.query 直接返回 data）。"""
    return query_filter_resolver(stash.query)


def query_filter_resolver(query: Query) -> Callable[[str, str], Awaitable[Optional[str]]]:
    async def resolve(kind: str, name: str) -> Optional[str]:
        return await resolve_entity_id(query, kind, name)
    return resolve


def envelope_query(query: Query) -> Query:
    """把返回 `{"data": ...}` 的 `runtime.stash_query` 包装成 data 口径。"""
    async def run(gql: str, variables: Dict[str, Any]) -> Dict[str, Any]:
        res = await query(gql, variables)
        return ((res or {}).get("data") or {}) if isinstance(res, dict) else {}
    return run
