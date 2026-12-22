"""StashDB 标签索引：本地 Stash 全量标签（中文名/别名/stash_id/scene_count）。

三个能力（对应 docs/90 §7.5）：

1. `sync_all()`：一次性拉本地 Stash `findTags(filter:{per_page:-1})`，建三张表并按
   stashdb.org 映射打标；**必须绕过公共模式**（`public_bypass()`），否则公共模式开着时
   索引只剩子集，中文搜索与「在库」标记会大面积缺失。
2. `search_local()` / `search()`：子串命中主名/别名，本地优先 + 可选 stashdb `searchTag` 兜底。
3. `resolve()` / `lookup()`：名字 → 本地主名（别名反查）。云端结果回填中文就靠它。

排序口径与 Go 侧 `tagIndex.search` 逐条一致：有映射 > 前缀命中 > scene_count 降序 >
名字短 > 字典序。**同一标签被多个词命中必须合并成一条**——不合并时结果顺序会随
map 遍历顺序抖动，同一次会话里下拉列表的次序都稳不住。
"""
from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple

from .client import StashDBError

log = logging.getLogger("stashtool.stashdb.tags")

# 本地 Stash 全量标签（per_page: -1 = 不分页）。字段集与 Go 侧 syncAll 一致。
FIND_TAGS_QUERY = (
    "query FindTags { findTags(filter: {per_page: -1}) { tags {"
    " id name aliases scene_count stash_ids { endpoint stash_id } } } }"
)

# stashdb 云端兜底（search-box 的标准查询）
SEARCH_TAG_QUERY = (
    "query SearchTags($term: String!, $limit: Int) {"
    " searchTag(term: $term, limit: $limit) { id name deleted } }"
)

_DEFAULT_REFRESH_MINUTES = 60


@dataclass(frozen=True)
class TagEntry:
    """一条本地 Stash 标签。`stashdb_id` 为空表示没有云端映射（前端灰显不可选）。"""

    id: str
    name: str
    aliases: Tuple[str, ...]
    stashdb_id: str
    scene_count: int


def _norm(text: Any) -> str:
    return str(text or "").strip().lower()


def _is_english(text: str) -> bool:
    """粗判英文词：全 ASCII 且至少含一个字母（中文名不会误判）。"""
    return bool(text) and text.isascii() and any(ch.isalpha() for ch in text)


class TagIndex:
    """进程级标签索引。`runtime.tags()` 给出单例。"""

    def __init__(self, runtime):
        self.runtime = runtime
        self.settings = runtime.settings

        self._by_name: Dict[str, TagEntry] = {}
        self._by_alias: Dict[str, TagEntry] = {}
        self._by_stashdb: Dict[str, TagEntry] = {}
        self._terms: Dict[str, Tuple[TagEntry, ...]] = {}
        self._stashdb_name: Dict[str, str] = {}

        self._synced = False
        self._last_at = 0.0
        self._lock: Optional[asyncio.Lock] = None
        self._lock_loop: Optional[int] = None

        # 本地 Stash 客户端：API 层每请求注入（app.state.stash）；脱离 app 单独使用
        # （门禁脚本/后台任务）时自建一个同参数客户端。
        self._stash = None
        self._own_stash = None

    # ---------------------------------------------------------------- 客户端
    def bind_stash(self, stash: Any) -> "TagIndex":
        """注入本地 Stash 客户端（`request.app.state.stash`）。"""
        if stash is not None:
            self._stash = stash
        return self

    def _stash_client(self):
        if self._stash is not None:
            return self._stash
        if self._own_stash is None:
            from ..stash.client import StashClient
            self._own_stash = StashClient(self.settings)
        return self._own_stash

    def enabled(self) -> bool:
        """本地 Stash 是否配置（没配就只做云端搜索，前端降级）。"""
        return bool(str(self.settings.get("STASH_URL") or "").strip())

    # ---------------------------------------------------------------- 刷新
    def _refresh_seconds(self) -> int:
        try:
            minutes = int(self.settings.get("STASHDB_REFRESH_MINUTES") or 0)
        except (TypeError, ValueError):
            minutes = 0
        if minutes <= 0:
            minutes = _DEFAULT_REFRESH_MINUTES
        return minutes * 60

    def _is_fresh(self) -> bool:
        return self._synced and (time.time() - self._last_at) < self._refresh_seconds()

    def _lock_obj(self) -> asyncio.Lock:
        """锁绑当前事件循环（dev 热重载/测试会换 loop）。"""
        loop = asyncio.get_running_loop()
        if self._lock is None or self._lock_loop != id(loop):
            self._lock = asyncio.Lock()
            self._lock_loop = id(loop)
        return self._lock

    def invalidate(self) -> None:
        """下次查询强制刷新（保留旧表，刷新失败时搜索仍可用）。"""
        self._synced = False
        self._last_at = 0.0

    async def ensure_fresh(self) -> bool:
        """单飞 + TTL；刷新失败保留旧索引，返回 False（不抛）。"""
        if self._is_fresh():
            return True
        async with self._lock_obj():
            if self._is_fresh():
                return True
            try:
                await self.sync_all()
                return True
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 —— 拉不到索引不该让请求 500
                log.warning("[stashdb] 本地标签索引刷新失败（沿用上一份 %d 条）：%s",
                            len(self._by_name), exc)
                return False

    async def sync_all(self) -> int:
        """全量拉取并重建索引，返回主名条数。失败由调用方（ensure_fresh）吞掉。"""
        stash = self._stash_client()
        # 公共模式会改写 findTags 之外的查询；这里显式清掉上下文，保证是全库口径。
        from ..emby.public_filter import public_bypass
        with public_bypass():
            data = await stash.query(FIND_TAGS_QUERY, {})

        rows = ((data or {}).get("findTags") or {}).get("tags") or []

        by_name: Dict[str, TagEntry] = {}
        by_alias: Dict[str, TagEntry] = {}
        by_stashdb: Dict[str, TagEntry] = {}
        terms: Dict[str, List[TagEntry]] = {}

        def add_term(term: str, entry: TagEntry) -> None:
            key = _norm(term)
            if not key:
                return
            bucket = terms.setdefault(key, [])
            if entry not in bucket:
                bucket.append(entry)

        for row in rows:
            if not isinstance(row, dict):
                continue
            name = str(row.get("name") or "").strip()
            local_id = str(row.get("id") or "").strip()
            if not name or not local_id:
                continue
            # 只认 stashdb 的映射：云端筛选走的就是 stashdb tag id
            stashdb_id = ""
            for link in row.get("stash_ids") or []:
                if not isinstance(link, dict):
                    continue
                endpoint = str(link.get("endpoint") or "")
                value = str(link.get("stash_id") or "").strip()
                if value and "stashdb" in endpoint.lower():
                    stashdb_id = value
                    break
            aliases = tuple(str(a).strip() for a in (row.get("aliases") or [])
                            if str(a or "").strip())
            entry = TagEntry(
                id=local_id,
                name=name,
                aliases=aliases,
                stashdb_id=stashdb_id,
                scene_count=int(row.get("scene_count") or 0),
            )
            name_key = _norm(name)
            by_name[name_key] = entry
            add_term(name, entry)
            if stashdb_id:
                # 同 stashdb id 多个本地标签时先出现的赢（稳定顺序），别让后建的抢走
                by_stashdb.setdefault(stashdb_id, entry)
            for alias in aliases:
                key = _norm(alias)
                if not key:
                    continue
                # 别名撞车时先出现的赢（与 Go 一致），避免后建的标签抢走短名
                by_alias.setdefault(key, entry)
                add_term(alias, entry)

        stashdb_name = self._load_snapshot_names()
        for entry in by_name.values():
            if entry.stashdb_id:
                english = self._english_alias(entry)
                if english:
                    stashdb_name.setdefault(entry.stashdb_id, english)

        # 整表替换：读侧没有锁也不会看到半成品
        self._by_name = by_name
        self._by_alias = by_alias
        self._by_stashdb = by_stashdb
        self._terms = {key: tuple(items) for key, items in terms.items()}
        self._stashdb_name = stashdb_name
        self._synced = True
        self._last_at = time.time()
        log.info("[stashdb] 标签索引已刷新：%d 主名 / %d 别名 / %d 云端英文名",
                 len(by_name), len(by_alias), len(stashdb_name))
        return len(by_name)

    @staticmethod
    def _english_alias(entry: TagEntry) -> str:
        for alias in entry.aliases:
            text = str(alias or "").strip()
            if _is_english(text) and text.lower() != entry.name.strip().lower():
                return text
        return ""

    def _load_snapshot_names(self) -> Dict[str, str]:
        """可选补充来源：`{config}/stashdb-tags.json`（`{tags:[{id,name}]}` 快照）。

        文件缺失或损坏时安静返回空表——索引应该能从本地标签自身推导出英文名。
        """
        out: Dict[str, str] = {}
        try:
            config_dir = Path(str(getattr(self.settings, "config_dir", "") or ""))
        except (TypeError, ValueError):
            return out
        if not str(config_dir):
            return out
        for path in (config_dir / "stashdb-tags.json",
                     config_dir / "stashdb" / "stashdb-tags.json"):
            data = self.runtime.store.read_json(path, None)
            if not isinstance(data, dict):
                continue
            for row in data.get("tags") or []:
                if not isinstance(row, dict):
                    continue
                tid = str(row.get("id") or "").strip()
                name = str(row.get("name") or "").strip()
                if tid and name:
                    out.setdefault(tid, name)
        return out

    # ---------------------------------------------------------------- 解析
    def resolve_one(self, name: str) -> Tuple[str, bool, bool]:
        """`(本地主名, 是否别名, 是否找到)`。"""
        key = _norm(name)
        if not key:
            return "", False, False
        entry = self._by_name.get(key)
        if entry is not None:
            return entry.name, False, True
        entry = self._by_alias.get(key)
        if entry is not None:
            return entry.name, True, True
        return "", False, False

    def lookup(self, name: str) -> Optional[TagEntry]:
        """按主名或别名精确取条目（快捷标签解析 stashdb 映射用）。"""
        key = _norm(name)
        if not key:
            return None
        return self._by_name.get(key) or self._by_alias.get(key)

    def name_for_stashdb_id(self, stashdb_id: str) -> str:
        """stashdb tag id → 本地 Stash 标签主名（中文翻译）；没映射给空串。"""
        entry = self._by_stashdb.get(str(stashdb_id or "").strip())
        return entry.name if entry is not None else ""

    def info_for_stashdb_id(self, stashdb_id: str) -> Dict[str, Any]:
        """stashdb tag id → `{id, zh, en, sceneCount}`（面板按 id 回显标签名用）。

        没本地映射也返回一行（zh/en 为空），调用方按 id 兜底展示，别把 id 弄丢。
        """
        key = str(stashdb_id or "").strip()
        if not key:
            return {}
        entry = self._by_stashdb.get(key)
        if entry is not None:
            return {
                "id": key,
                "zh": entry.name,
                "en": self._orig(entry),
                "sceneCount": int(entry.scene_count),
            }
        return {"id": key, "zh": "", "en": self._stashdb_name.get(key, ""), "sceneCount": 0}

    async def info_many(self, ids: Iterable[str]) -> List[Dict[str, Any]]:
        """批量按 stashdb tag id 取展示信息（去重保序；未映射的也保留一行）。"""
        await self.ensure_fresh()
        out: List[Dict[str, Any]] = []
        seen = set()
        for raw in ids or []:
            key = str(raw or "").strip()
            if not key or key in seen:
                continue
            seen.add(key)
            info = self.info_for_stashdb_id(key)
            if info:
                out.append(info)
        return out

    async def resolve(self, names: Iterable[str]) -> Dict[str, Any]:
        """批量解析页面标签名（去重、保序）。"""
        await self.ensure_fresh()
        results: List[Dict[str, Any]] = []
        seen = set()
        for raw in names or []:
            name = str(raw or "").strip()
            if not name or name in seen:
                continue
            seen.add(name)
            primary, is_alias, found = self.resolve_one(name)
            results.append({
                "name": name,
                "zh": primary,
                "isAlias": bool(is_alias),
                "found": bool(found),
            })
        return {"enabled": True, "results": results}

    # ---------------------------------------------------------------- 搜索
    def _orig(self, entry: TagEntry) -> str:
        """云端英文原名：优先用已知的 stashdb id 映射，其次取英文别名。"""
        if entry.stashdb_id:
            known = self._stashdb_name.get(entry.stashdb_id)
            if known:
                return known
        return self._english_alias(entry)

    def _search_local_sync(self, q: str, limit: int = 0) -> List[Dict[str, Any]]:
        """子串匹配主名/别名；同一标签多词命中合并成一条，排序与 limit 见模块注释。"""
        query = _norm(q)
        if not query:
            return []
        hits: List[Dict[str, Any]] = []
        seen: Dict[str, int] = {}
        for term in sorted(self._terms):
            if query not in term:
                continue
            prefix = term.startswith(query)
            for entry in self._terms[term]:
                idx = seen.get(entry.id)
                if idx is not None:
                    hit = hits[idx]
                    # 任一命中词是前缀就算前缀：不这样合并，排序会随遍历顺序抖
                    if prefix:
                        hit["prefix"] = True
                    # 展示词取最短（同长取字典序小），副标题才不会随机变
                    current = hit["term"]
                    if len(term) < len(current) or (len(term) == len(current) and term < current):
                        hit["term"] = term
                    continue
                seen[entry.id] = len(hits)
                hits.append({"entry": entry, "term": term, "prefix": prefix})

        hits.sort(key=lambda h: (
            0 if h["entry"].stashdb_id else 1,   # 有映射优先
            0 if h["prefix"] else 1,             # 前缀命中优先
            -h["entry"].scene_count,             # 影片多优先
            len(h["entry"].name),                # 名字短优先
            h["entry"].name,                     # 字典序
            h["entry"].id,                       # 兜底：完全并列时也不能抖
        ))
        if limit > 0:
            hits = hits[:limit]
        return [self._shape(hit["entry"], hit["term"]) for hit in hits]

    async def search_local(self, q: str, limit: int = 0) -> List[Dict[str, Any]]:
        """`_search_local_sync` 的异步壳（对外契约用，纯内存计算不占事件循环）。"""
        return self._search_local_sync(q, limit)

    def _shape(self, entry: TagEntry, term: str) -> Dict[str, Any]:
        mapped = bool(entry.stashdb_id)
        return {
            "id": entry.stashdb_id if mapped else "",   # 未映射给空串，前端灰显
            "localId": entry.id,
            "zh": entry.name,
            "en": term,
            "orig": self._orig(entry),
            "aliases": list(entry.aliases),
            "sceneCount": entry.scene_count,
            "mapped": mapped,
        }

    def _cloud_config(self) -> Tuple[bool, int]:
        conf = self.settings.get("STASHDB_TAG_SEARCH") or {}
        if not isinstance(conf, dict):
            return False, 0
        try:
            limit = int(conf.get("limit") or 0)
        except (TypeError, ValueError):
            limit = 0
        return bool(conf.get("cloudFallback")), max(0, limit)

    async def _cloud_search(self, term: str, limit: int) -> List[Dict[str, str]]:
        variables = {"term": term, "limit": limit if limit > 0 else None}
        data = await self.runtime.session.graphql(SEARCH_TAG_QUERY, variables)
        out: List[Dict[str, str]] = []
        for row in (data or {}).get("searchTag") or []:
            if not isinstance(row, dict) or row.get("deleted"):
                continue
            tid = str(row.get("id") or "").strip()
            name = str(row.get("name") or "").strip()
            if not tid or not name:
                continue
            out.append({"id": tid, "name": name})
        return out

    async def search(self, q: str, limit: int = 0) -> Dict[str, Any]:
        """本地命中 + （可选）stashdb 兜底；按 `id or localId` 去重、本地优先。"""
        query = str(q or "").strip()
        try:
            limit = max(0, int(limit or 0))
        except (TypeError, ValueError):
            limit = 0
        if not query:
            return {"enabled": True, "results": []}

        fresh = await self.ensure_fresh()
        merged: List[Dict[str, Any]] = []
        seen = set()
        if fresh:
            for item in self._search_local_sync(query, limit):
                key = item.get("id") or item.get("localId") or ""
                if key in seen:
                    continue
                seen.add(key)
                merged.append(item)

        cloud_fallback, _cfg_limit = self._cloud_config()
        if cloud_fallback:
            try:
                cloud = await self._cloud_search(query, limit)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 —— 兜底失败不能把本地结果一起丢掉
                log.warning("[stashdb] 云端标签兜底失败：%s", exc)
                cloud = []
            for row in cloud:
                if row["id"] in seen:
                    continue
                seen.add(row["id"])
                # 云端只知道英文：用本地索引反查中文主名（别名命中才有中文）
                primary, is_alias, found = self.resolve_one(row["name"])
                zh = primary if (found and is_alias) else ""
                if row["id"] not in self._stashdb_name:
                    self._stashdb_name[row["id"]] = row["name"]
                merged.append({
                    "id": row["id"],
                    "localId": "",
                    "zh": zh,
                    "en": row["name"].lower(),
                    "orig": row["name"],
                    "aliases": [],
                    "sceneCount": 0,
                    "mapped": True,
                })
        elif not fresh:
            # 本地索引没建起来又关了兜底：明确报错，不回空列表冒充「没有这个标签」
            raise StashDBError("upstream_failed", "本地标签索引不可用")

        if limit > 0 and len(merged) > limit:
            merged = merged[:limit]
        return {"enabled": True, "results": merged}
