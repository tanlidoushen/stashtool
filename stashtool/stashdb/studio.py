"""工作室详情页的数据层（docs/90 §14）。

对照 stash-box 开源前端 `frontend/src/pages/studios/Studio.tsx`：头部（名字/收藏/父工作室/别名/主页链接/
logo）+ 子工作室预览 + 链接 + 标签页（场景 / 子工作室 / 演员 / 链接）。只读，不做编辑/删除。

部署版（stashdb.org，2026-12 实测）与开源 develop 分支的差异，决定了这里的取数方式：

- `Studio` 上**没有** `scene_count`、`StudioSortEnum` 只有 `NAME/CREATED_AT/UPDATED_AT`；
  作品数只能用 `queryScenes{count}` 现算：`parentStudio`（含子工作室）与 `studios: INCLUDES`（仅本店）各一次。
- `SceneQueryInput.parentStudio` 是 **String**（父工作室 id），实测「Vixen Media Group」含子店 4652 条、自身 0 条。
- 演员走 `queryPerformers(studio_id:)`；父工作室通常是 0（演员挂在子店），页面要按这个口径提示。
- 子工作室走 `Studio.sub_studios(input: StudioQueryInput)`（分页/名字/排序都在 input 里）。

缓存：详情 10 分钟 / 场景页 5 分钟 / 演员页 10 分钟 / 子工作室页 10 分钟（进程内 TTL）。
"""
from __future__ import annotations

import asyncio
import logging
import time
from typing import Any, Dict, List, Optional
from urllib.parse import urlsplit

from . import labels, queries
from .client import StashDBError
from .performer import (ALL_SCENES_CAP, ALL_SCENES_TTL, TTLStore,
                        _as_days, _scene_date_key, _scene_submissions,
                        _youngest_female_age, normalize_page, normalize_per_page)

log = logging.getLogger("stashtool.stashdb.studio")

DETAIL_TTL = 10 * 60
SCENES_TTL = 5 * 60
PERFORMERS_TTL = 10 * 60
SUBSTUDIOS_TTL = 10 * 60
# 本地排序/两端日期时全量抓取的每页条数（上游接受 250，与窗口爬取同口径）
LOCAL_FETCH_PER = 250

# 子工作室排序（上游只有这三个枚举）。
SUB_STUDIO_SORTS = {"name": "NAME", "created_at": "CREATED_AT", "updated_at": "UPDATED_AT"}
DEFAULT_SUB_STUDIO_SORT = "name"


def normalize_studio_sort(value: Any) -> str:
    text = str(value or "").strip().lower()
    return text if text in SUB_STUDIO_SORTS else DEFAULT_SUB_STUDIO_SORT


def normalize_scope(value: Any) -> str:
    """场景范围：`self`（只本店）/ 其它一律 `all`（含子工作室）。"""
    return "self" if str(value or "").strip().lower() == "self" else "all"


def _scene_date_key_of(scene: Dict[str, Any]) -> int:
    """排序键：场景的发行日期（YYYYMMDD 整数，空/非法 → 0 排在最前/最后）。"""
    return _scene_date_key((scene or {}).get("date"))


def _domain(url: str) -> str:
    try:
        host = urlsplit(str(url)).hostname or ""
    except ValueError:
        return ""
    return host[4:] if host.startswith("www.") else host


def _urls(raw: Any) -> List[Dict[str, str]]:
    out: List[Dict[str, str]] = []
    for item in raw or []:
        url = str((item or {}).get("url") or "").strip()
        if not url:
            continue
        site = ((item.get("site") or {}).get("name")) or ""
        out.append({"url": url, "site": site, "domain": _domain(url)})
    return out


def _images(raw: Any) -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    for item in raw or []:
        if not (item or {}).get("id"):
            continue
        out.append({
            "id": item.get("id"),
            "width": int(item.get("width") or 0),
            "height": int(item.get("height") or 0),
        })
    return out


class StudioService:
    def __init__(self, runtime):
        self.rt = runtime
        self._detail = TTLStore(DETAIL_TTL)
        self._scenes = TTLStore(SCENES_TTL)
        self._all = TTLStore(ALL_SCENES_TTL)
        self._performers = TTLStore(PERFORMERS_TTL)
        self._subs = TTLStore(SUBSTUDIOS_TTL)
        self._all_locks: Dict[str, asyncio.Lock] = {}
        self._all_loop: Optional[int] = None

    def _all_lock(self, key: str) -> asyncio.Lock:
        loop_id = id(asyncio.get_running_loop())
        if self._all_loop != loop_id:
            self._all_locks = {}
            self._all_loop = loop_id
        return self._all_locks.setdefault(key, asyncio.Lock())

    # ---------------------------------------------------------------- 详情
    async def detail(self, sid: str, refresh: bool = False) -> Dict[str, Any]:
        if not refresh:
            cached = self._detail.get(sid)
            if cached is not None:
                return cached

        async def _detail() -> Dict[str, Any]:
            return await self.rt.session.graphql(queries.build_studio_detail_query(), {"id": sid})

        detail_task = _detail()
        all_task = self._count_scenes(sid, "all")
        detail_data, all_count = await asyncio.gather(detail_task, all_task)
        raw = detail_data.get("findStudio")
        if not raw:
            raise StashDBError("not_found", sid)

        sub_count = int(((raw.get("sub_studios") or {}).get("count")) or 0)
        performer_count = int(((raw.get("performers") or {}).get("count")) or 0)
        if sub_count:
            own_count = await self._count_scenes(sid, "self")
        else:
            own_count = all_count      # 没有子店时两个口径相同，省一次请求

        urls = _urls(raw.get("urls"))
        home = next((u for u in urls if u["site"].lower() == "home"), urls[0] if urls else None)
        parent = raw.get("parent") or None

        payload = {
            "siteUrl": self.rt.session.base,
            "studio": {
                "id": raw.get("id") or "",
                "name": raw.get("name") or "",
                "aliases": [str(a) for a in (raw.get("aliases") or []) if a],
                "deleted": bool(raw.get("deleted")),
                "isFavorite": bool(raw.get("is_favorite")),
                "parent": {"id": parent.get("id"), "name": parent.get("name") or ""} if parent else None,
                "urls": urls,
                "homeUrl": home,
                "images": _images(raw.get("images")),
                "subStudioCount": sub_count,
                "performerCount": performer_count,
                "sceneCount": all_count,
                "ownSceneCount": own_count,
            },
        }
        self._detail.put(sid, payload)
        return payload

    async def _count_scenes(self, sid: str, scope: str) -> int:
        query = queries.build_studio_scenes_query(scope)
        variables: Dict[str, Any] = {"page": 1, "per": 1, "sort": "DATE", "dir": "DESC"}
        if scope == "self":
            variables["id"] = sid
        else:
            variables["parent"] = sid
        data = await self.rt.session.graphql(query, variables)
        return int((data.get("queryScenes") or {}).get("count") or 0)

    # ---------------------------------------------------------------- 场景
    async def scenes(self, sid: str, page: Any = 1, per_page: Any = 40, scope: str = "all",
                     tags: Optional[List[str]] = None, tag_modifier: str = "ALL",
                     sort: Any = "", direction: Any = "", date_from: Any = 0, date_to: Any = 0,
                     refresh: bool = False, tag_group: str = "") -> Dict[str, Any]:
        """工作室场景（docs/90 §14.2 / §25）。

        条件与演员页/浏览页同口径：标签（全部包含 / 任一 / 排除）、发行日期区间
        （两端都真筛）、排序（默认 / 女演员年龄 / 提交数 / 发行日期 / 人气 + 方向）。
        能下推的（标签、单个日期边界、上游排序枚举）都下推；`age` / `submissions`
        与「两端日期都填」走本地全量（单次 ≤5000 条，5 分钟缓存）。
        """
        page_no = normalize_page(page)
        per = normalize_per_page(per_page, 40)
        scope_key = normalize_scope(scope)
        # 筛选「标签组」条件（语料组 key）：展开成该组 tagIds + OR/AND
        group_key = str(tag_group or "").strip()
        if group_key:
            cond = None
            try:
                quick = self.rt.quick()
                quick.reload()
                cond = quick.group_condition(group_key)
            except Exception as exc:  # noqa: BLE001
                log.warning("[studio] 标签组 %s 解析失败（忽略该条件）：%s", group_key, exc)
            if cond is not None:
                tags = list(cond[0])
                tag_modifier = "AND" if cond[1] == "AND" else "OR"
            else:
                log.info("[studio] 标签组 key 不存在（忽略条件）：%s", group_key)
        tag_ids = sorted({str(t).strip() for t in (tags or []) if str(t).strip()})
        mod = queries.normalize_tag_modifier(tag_modifier)
        sort_key = queries.normalize_performer_scene_sort(sort)
        # 「有没有给方向」要记住：年龄排序的默认（没给 dir）= 最年轻在前，给了 DESC 才反过来
        dir_given = bool(str(direction or "").strip())
        dir_enum = "ASC" if str(direction or "").strip().upper() == "ASC" else "DESC"
        from_bound = _as_days(date_from)
        to_bound = _as_days(date_to)
        if from_bound > to_bound:
            from_bound, to_bound = to_bound, from_bound     # 起止颠倒时按区间处理，不静默丢弃
        both_bounds = bool(from_bound and to_bound)
        # 人气排序 + 两端日期互斥：区间要按日期序抓窗口，人气序没法「前缀切片」。
        if sort_key == "popularity" and both_bounds:
            sort_key = "date"
        local_sort = both_bounds or sort_key in queries.LOCAL_SCENE_SORTS
        # 缓存键带上「方向是不是用户明确给的」：age 的自然方向(asc) 与显式 DESC 是两种序
        key = "|".join([sid, scope_key, str(page_no), str(per), ",".join(tag_ids),
                        mod if tag_ids else "", sort_key, dir_enum,
                        "1" if dir_given else "0", str(from_bound), str(to_bound)])
        if not refresh:
            cached = self._scenes.get(key)
            if cached is not None:
                return cached

        if local_sort:
            payload = await self._local_page(sid, scope_key, tag_ids, mod, page_no, per,
                                             sort_key, dir_enum, from_bound, to_bound, refresh,
                                             dir_given)
        else:
            variables: Dict[str, Any] = {
                "page": page_no, "per": per,
                "sort": queries.PERFORMER_SCENE_SORTS[sort_key], "dir": dir_enum,
            }
            if scope_key == "self":
                variables["id"] = sid
            else:
                variables["parent"] = sid
            data = await self.rt.session.graphql(
                queries.build_studio_scenes_query(scope_key, tag_ids, mod, from_bound, to_bound),
                variables)
            result = data.get("queryScenes") or {}
            payload = {
                "count": int(result.get("count") or 0),
                "page": page_no,
                "perPage": per,
                "scope": scope_key,
                "tags": tag_ids,
                "tagModifier": mod if tag_ids else "",
                "sort": sort_key,
                "direction": dir_enum,
                "dateFrom": from_bound,
                "dateTo": to_bound,
                "truncated": False,
                "scenes": list(result.get("scenes") or []),
            }
        self._scenes.put(key, payload)
        return payload

    async def _local_page(self, sid: str, scope_key: str, tag_ids: List[str], mod: str,
                          page_no: int, per: int, sort_key: str, dir_enum: str,
                          date_from: int, date_to: int, dir_given: bool = False, refresh: bool = False) -> Dict[str, Any]:
        """本地排序 / 两端日期的一页：抓全量（下推标签与单个日期边界）→ 本地过滤排序 → 切片。

        `age` / `submissions` / `default` 的口径与演员页完全一致（同一份实现）。
        """
        bag = await self._all_scenes(sid, scope_key, tag_ids, mod, date_from, date_to, refresh)
        scenes = list(bag["scenes"])
        if date_from or date_to:
            kept: List[Dict[str, Any]] = []
            for scene in scenes:
                date_key = _scene_date_key(scene.get("date"))
                if date_key == 0:
                    continue
                if date_from and date_key < date_from:
                    continue
                if date_to and date_key > date_to:
                    continue
                kept.append(scene)
            scenes = kept
        if sort_key == "age":
            # 年龄：ASC（默认）最年轻在前；DESC 最年长在前；无年龄恒末尾
            asc = (not dir_given) or dir_enum != "DESC"

            def age_key(item):
                age = item[0]
                if age < 0:
                    return (1, 0)
                return (0, age if asc else -age)

            pairs = [(_youngest_female_age(scene), scene) for scene in scenes]
            pairs.sort(key=age_key)
            scenes = [scene for _, scene in pairs]
        elif sort_key == "submissions":
            scenes.sort(key=_scene_submissions, reverse=(dir_enum != "ASC"))
        elif sort_key == "date":
            # 两端日期时走的就是这条本地路：必须按「场景发行日期」排，不能按 updated
            scenes.sort(key=_scene_date_key_of, reverse=(dir_enum == "DESC"))
        else:
            scenes.sort(key=lambda scene: str(scene.get("updated") or ""),
                        reverse=(dir_enum == "DESC"))
        start = (page_no - 1) * per
        return {
            "count": len(scenes),
            "page": page_no,
            "perPage": per,
            "scope": scope_key,
            "tags": tag_ids,
            "tagModifier": mod if tag_ids else "",
            "sort": sort_key,
            "direction": dir_enum,
            "dateFrom": date_from,
            "dateTo": date_to,
            "truncated": bool(bag.get("truncated")),
            "scenes": scenes[start:start + per],
        }

    async def _all_scenes(self, sid: str, scope_key: str, tag_ids: List[str], mod: str,
                          date_from: int, date_to: int,
                          refresh: bool = False) -> Dict[str, Any]:
        """当前工作室条件下的全部场景（本地排序用），5 分钟缓存；单次最多 5000 条。"""
        key = "|".join([sid, scope_key, ",".join(tag_ids), mod if tag_ids else "",
                        str(date_from), str(date_to)])
        if not refresh:
            cached = self._all.get(key)
            if cached is not None:
                return cached
        lock = self._all_lock(key)
        async with lock:
            if not refresh:
                cached = self._all.get(key)
                if cached is not None:
                    return cached
            return await self._all_scenes_fetch(key, sid, scope_key, tag_ids, mod,
                                                date_from, date_to)

    async def _all_scenes_fetch(self, key: str, sid: str, scope_key: str, tag_ids: List[str],
                                mod: str, date_from: int, date_to: int) -> Dict[str, Any]:
        # 上游单页可以给到 250（窗口爬取同一口径）：657 部 3 次请求、4653 部 19 次，
        # 比演员页的 100 条/页少一半以上的往返。
        page_size = LOCAL_FETCH_PER
        page_count = max(1, (ALL_SCENES_CAP + page_size - 1) // page_size)
        # 全量翻页并发：4 → 8。大演员（1k+ 部）本地排序要拉十几页，
        # 实测 4 并发要 60–70 秒，8 并发降到 ~30 秒（上游没见限流）
        sem = asyncio.Semaphore(8)
        query = queries.build_studio_scenes_query(scope_key, tag_ids, mod, date_from, date_to)

        async def fetch(page_no: int) -> Dict[str, Any]:
            async with sem:
                variables: Dict[str, Any] = {"page": page_no, "per": page_size,
                                             "sort": "DATE", "dir": "DESC"}
                if scope_key == "self":
                    variables["id"] = sid
                else:
                    variables["parent"] = sid
                data = await self.rt.session.graphql(query, variables)
            return data.get("queryScenes") or {}

        first = await fetch(1)
        total = int(first.get("count") or 0)
        scenes = list(first.get("scenes") or [])
        pages = min((total + page_size - 1) // page_size, page_count)
        if pages > 1:
            rest = await asyncio.gather(*[fetch(page_no) for page_no in range(2, pages + 1)])
            for result in rest:
                scenes.extend(result.get("scenes") or [])
        scenes = scenes[:ALL_SCENES_CAP]
        payload = {"scenes": scenes, "total": total, "truncated": total > len(scenes)}
        self._all.put(key, payload)
        return payload

    # ---------------------------------------------------------------- 演员
    async def performers(self, sid: str, page: Any = 1, per_page: Any = 24, q: str = "",
                         gender: str = "", sort: str = "", direction: str = "",
                         refresh: bool = False) -> Dict[str, Any]:
        page_no = normalize_page(page)
        per = normalize_per_page(per_page, 24)
        names = str(q or "").strip()[:80]
        gender_enum = queries.normalize_pairing_gender(gender)
        sort_key = queries.normalize_pairing_sort(sort)
        dir_enum = "ASC" if str(direction or "").strip().upper() == "ASC" else "DESC"
        key = "|".join([sid, str(page_no), str(per), names, gender_enum, sort_key, dir_enum])
        if not refresh:
            cached = self._performers.get(key)
            if cached is not None:
                return cached
        data = await self.rt.session.graphql(queries.build_studio_performers_query(), {
            "id": sid,
            "names": names or None,
            "gender": gender_enum or None,
            "page": page_no,
            "per": per,
            "sort": queries.PAIRING_SORTS[sort_key],
            "dir": dir_enum,
        })
        result = data.get("queryPerformers") or {}
        rows = []
        for item in result.get("performers") or []:
            if not (item or {}).get("id"):
                continue
            gender_value = item.get("gender") or ""
            rows.append({
                "id": item.get("id"),
                "name": item.get("name") or "",
                "gender": gender_value,
                "genderIcon": labels.gender_icon(gender_value),
                "genderLabel": labels.gender_label(gender_value),
                "age": int(item.get("age") or 0),
                "country": item.get("country") or "",
                "countryName": labels.country_label(item.get("country")),
                "breastLabel": labels.label(labels.BREAST_ZH, item.get("breast_type")),
                "isFavorite": bool(item.get("is_favorite")),
                "deleted": bool(item.get("deleted")),
                "sceneCount": int(item.get("scene_count") or 0),
                "images": [{"id": img.get("id")} for img in (item.get("images") or []) if img.get("id")],
            })
        payload = {
            "count": int(result.get("count") or 0),
            "page": page_no,
            "perPage": per,
            "sort": sort_key,
            "direction": dir_enum,
            "gender": gender_enum,
            "query": names,
            "performers": rows,
        }
        self._performers.put(key, payload)
        return payload

    # ---------------------------------------------------------------- 子工作室
    async def substudios(self, sid: str, page: Any = 1, per_page: Any = 24, q: str = "",
                         sort: str = "", direction: str = "",
                         refresh: bool = False) -> Dict[str, Any]:
        page_no = normalize_page(page)
        per = normalize_per_page(per_page, 24)
        names = str(q or "").strip()[:80]
        sort_key = normalize_studio_sort(sort)
        dir_enum = "DESC" if str(direction or "").strip().upper() == "DESC" else "ASC"
        key = "|".join([sid, str(page_no), str(per), names, sort_key, dir_enum])
        if not refresh:
            cached = self._subs.get(key)
            if cached is not None:
                return cached
        data = await self.rt.session.graphql(queries.build_sub_studios_query(), {
            "id": sid,
            "names": names or None,
            "page": page_no,
            "per": per,
            "sort": SUB_STUDIO_SORTS[sort_key],
            "dir": dir_enum,
        })
        node = ((data.get("findStudio") or {}).get("sub_studios")) or {}
        rows = []
        for item in node.get("studios") or []:
            if not (item or {}).get("id"):
                continue
            rows.append({
                "id": item.get("id"),
                "name": item.get("name") or "",
                "deleted": bool(item.get("deleted")),
                "isFavorite": bool(item.get("is_favorite")),
                "images": [{"id": img.get("id")} for img in (item.get("images") or []) if img.get("id")],
            })
        payload = {
            "count": int(node.get("count") or 0),
            "page": page_no,
            "perPage": per,
            "sort": sort_key,
            "direction": dir_enum,
            "query": names,
            "studios": rows,
        }
        self._subs.put(key, payload)
        return payload

    # ---------------------------------------------------------------- 缓存
    def invalidate(self) -> None:
        self._detail.clear()
        self._scenes.clear()
        self._all.clear()
        self._performers.clear()
        self._subs.clear()


__all__ = ["StudioService", "normalize_studio_sort", "normalize_scope"]
