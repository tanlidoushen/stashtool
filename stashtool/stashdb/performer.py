"""演员详情页的数据层（docs/90 §13）。

1. `detail(pid)`：`findPerformer` 一次取全 + 中文标签（`labels.py`）；
2. `scenes(pid, page, per, studios, tags)`：出演场景，固定 `sort: DATE DESC`，字段 = `SCENE_FIELDS`；
3. `pairings(pid, …)`：场景搭档（`queryPerformers(performed_with:)`）+ 逐行现算共同作品数；
4. `set_favorite(pid, favorite)`：收藏/取消收藏——**唯一的写操作**（`favoritePerformer`），
   其余编辑/合并/投票仍回 StashDB 原站。

为什么共同作品数是现算的：部署版 stashdb.org 的 `PerformerSortEnum` 没有
`SHARED_SCENE_COUNT`、`Performer` 上也没有 `queryScenes`（只有不支持分页的 `scenes(input:)`），
所以「两人同片数」只能一条搭档一次 `queryScenes(INCLUDES_ALL){count}`（实测 0.35s/条），
必须并发限流 + 缓存 6 小时，否则一页 24 个搭档要 5 秒以上。

排序口径（docs/90 §22.7）：stash-box 的 `SceneSortEnum` 只有 `DATE / DURATION / CREATED_AT /
UPDATED_AT / TITLE / TRENDING / POPULARITY`，而 `Scene` 上**没有**任何热度数值字段，所以
「人气」无法在本地复现（不从上游要就排不出来）——该排序已移除。其余四项各自对应一个本地可算的
原始字段：默认 = `updated`、发行日期 = `date`、年龄 = `performers.birth_date`、提交数 =
`fingerprints.submissions`。因此**一份全量数据就能排出全部排序**：
`_all_scenes()` 拉到的全量（按 DATE DESC 翻页，上限 5000 条）既是本地排序的唯一数据源，
也会按 `(pid, 工作室, 标签, 网络)` 落盘（默认 24h），一份数据管所有排序与方向。

缓存：进程内 TTL + 全量落盘。详情 10 分钟 / 场景页 5 分钟 / 搭档页 10 分钟 / 共同作品数 6 小时；
全量列表内存 1 小时、磁盘 `STASHDB_PERFORMER_FULL_TTL_HOURS`（默认 24h，0=不落盘）。
首屏仍走上游分页（2–4s 出图），同时后台静默预取全量；全量到手后切排序/方向/翻页都不再回源。
`POST /admin/api/stashdb/cache/clear` 会调 `invalidate()` 一起清掉（含落盘目录）。
"""
from __future__ import annotations

import asyncio
import hashlib
import logging
import time
from typing import Any, Dict, List, Optional
from urllib.parse import urlsplit

from . import labels, queries
from .client import StashDBError
from .store import Store
from .window import FEMALE_GENDERS, age_at_scene

log = logging.getLogger("stashtool.stashdb.performer")

DETAIL_TTL = 10 * 60
SCENES_TTL = 5 * 60
PAIRINGS_TTL = 10 * 60
# 日期区间口径（A/B/U 三个 count）缓存 5 分钟：区间是真按年筛，count 每次冷启要 1s 上下
RANGE_TTL = 5 * 60
SHARED_TTL = 6 * 3600
# 全量列表是所有排序的唯一数据源（§22.7）：内存 1 小时，落盘 TTL 可配（默认 24h）。
# 单次最多抓 5000 条（演员页量级 1k~2k，够用且能兜住异常大的）
ALL_SCENES_TTL = 60 * 60
ALL_SCENES_CAP = 5000
ALL_SCENES_PER = 100
# 全量落盘：`{config}/stashdb/cache/performer-full/<sha1(key)>.json`（实测 307 部 ≈ 1.66 MB）
FULL_TTL_HOURS_DEFAULT = 24
FULL_CACHE_MB_DEFAULT = 512
# 同时进行的「后台预取全量」条数（每条约 4–50 个上游请求，内部再 8 并发）
PREFETCH_CONCURRENCY = 2
# 能由全量数据本地算出等价序的排序键（其余只有上游有）
LOCAL_READY_SORTS = ("default", "date", "age", "submissions")

PER_PAGE_MAX = 100
# 共同作品数单条 0.35–2s（实测），一页 24 个搭档：4 并发 3.6s、8 并发 2.5s。
# 取 6 兼顾「页面等得起」与「别把上游打成并发风暴」。
SHARED_CONCURRENCY = 6


class TTLStore:
    """极简 TTL 缓存：{key: (ts, value)}；读时顺手丢过期项（条目数量级很小）。"""

    def __init__(self, ttl: int):
        self.ttl = ttl
        self._data: Dict[str, tuple[float, Any]] = {}

    def get(self, key: str) -> Any:
        item = self._data.get(key)
        if not item:
            return None
        stamp, value = item
        if time.time() - stamp > self.ttl:
            self._data.pop(key, None)
            return None
        return value

    def put(self, key: str, value: Any) -> None:
        if len(self._data) > 4096:      # 防长期运行内存只增不减
            self.clear()
        self._data[key] = (time.time(), value)

    def clear(self) -> None:
        self._data.clear()


def normalize_page(value: Any, default: int = 1) -> int:
    try:
        page = int(value)
    except (TypeError, ValueError):
        return default
    return max(1, page)


def normalize_per_page(value: Any, default: int = 40) -> int:
    try:
        per = int(value)
    except (TypeError, ValueError):
        return default
    return max(1, min(PER_PAGE_MAX, per))


def _as_days(value: Any) -> int:
    """YYYYMMDD 整数（空/非法 → 0）；与浏览页 view.releaseFrom/releaseTo 同口径。"""
    try:
        number = int(value or 0)
    except (TypeError, ValueError):
        return 0
    return number if number > 0 else 0


def _scene_date_key(value: Any) -> int:
    """场景日期 → YYYYMMDD 整数（`2019` / `2019-05` / `2019-05-12` 都收）；空/非法 → 0。"""
    digits = "".join(ch for ch in str(value or "") if ch.isdigit())
    if not digits:
        return 0
    if len(digits) == 4:
        return int(digits) * 10000 + 101
    if len(digits) == 6:
        return int(digits) * 100 + 1
    return int(digits[:8])


def _youngest_female_age(scene: Dict[str, Any]) -> int:
    """场景里最年轻女演员的年龄（口径同浏览页：女 = FEMALE + 跨性别女）；算不出 → -1。"""
    ages: List[int] = []
    for row in scene.get("performers") or []:
        performer = (row or {}).get("performer") or {}
        if str(performer.get("gender") or "") not in FEMALE_GENDERS:
            continue
        age = age_at_scene(performer.get("birth_date"), scene.get("date"))
        if age >= 0:
            ages.append(age)
    return min(ages) if ages else -1


def _scene_submissions(scene: Dict[str, Any]) -> int:
    """指纹提交数合计（浏览页「提交数」同一口径）。"""
    total = 0
    for fingerprint in scene.get("fingerprints") or []:
        try:
            total += int((fingerprint or {}).get("submissions") or 0)
        except (TypeError, ValueError):
            continue
    return total


def _domain(url: str) -> str:
    try:
        host = urlsplit(str(url)).hostname or ""
    except ValueError:
        return ""
    return host[4:] if host.startswith("www.") else host


class PerformerService:
    def __init__(self, runtime):
        self.rt = runtime
        self._detail = TTLStore(DETAIL_TTL)
        self._scenes = TTLStore(SCENES_TTL)
        self._range = TTLStore(RANGE_TTL)
        self._all = TTLStore(ALL_SCENES_TTL)
        self._pairings = TTLStore(PAIRINGS_TTL)
        self._shared = TTLStore(SHARED_TTL)
        self._shared_sem = asyncio.Semaphore(SHARED_CONCURRENCY)
        # 后台预取全量：key → task（同一条件的预取只跑一份）
        self._prefetch_tasks: Dict[str, "asyncio.Task[Any]"] = {}
        self._prefetch_sem = asyncio.Semaphore(PREFETCH_CONCURRENCY)
        # 同一条件全量抓取单飞：并发请求/refresh 不会重复打上游
        self._all_locks: Dict[str, asyncio.Lock] = {}
        self._all_loop: Optional[int] = None

    def _all_lock(self, key: str) -> asyncio.Lock:
        loop_id = id(asyncio.get_running_loop())
        if self._all_loop != loop_id:
            self._all_locks = {}
            self._all_loop = loop_id
        return self._all_locks.setdefault(key, asyncio.Lock())

    # ---------------------------------------------------------------- 详情
    async def detail(self, pid: str, refresh: bool = False) -> Dict[str, Any]:
        if not refresh:
            cached = self._detail.get(pid)
            if cached is not None:
                return cached
        data = await self.rt.session.graphql(queries.build_performer_query(), {"id": pid})
        raw = data.get("findPerformer")
        if not raw:
            raise StashDBError("not_found", pid)
        payload = {"siteUrl": self.rt.session.base, "performer": self._payload(raw)}
        self._detail.put(pid, payload)
        return payload

    def _payload(self, raw: Dict[str, Any]) -> Dict[str, Any]:
        """上游 actor → 页面载荷：枚举翻中文（`labels`），空值给空串（前端按空隐藏行）。"""
        studios = []
        for item in raw.get("studios") or []:
            studio = (item or {}).get("studio") or {}
            if not studio.get("id"):
                continue
            parent = studio.get("parent") or {}
            studios.append({
                "id": studio.get("id") or "",
                "name": studio.get("name") or "",
                "parentId": parent.get("id") or "",
                "parentName": parent.get("name") or "",
                "sceneCount": int(item.get("scene_count") or 0),
            })
        studios.sort(key=lambda s: (-int(s["sceneCount"]), str(s["name"]).lower()))

        urls = []
        for item in raw.get("urls") or []:
            url = str((item or {}).get("url") or "").strip()
            if not url:
                continue
            site = ((item.get("site") or {}).get("name")) or ""
            urls.append({"url": url, "site": site, "domain": _domain(url)})

        images = []
        for item in raw.get("images") or []:
            if not (item or {}).get("id"):
                continue
            images.append({
                "id": item.get("id"),
                "width": int(item.get("width") or 0),
                "height": int(item.get("height") or 0),
            })

        gender = raw.get("gender") or ""
        return {
            "id": raw.get("id") or "",
            "name": raw.get("name") or "",
            "disambiguation": raw.get("disambiguation") or "",
            "aliases": [str(a) for a in (raw.get("aliases") or []) if a],
            "deleted": bool(raw.get("deleted")),
            "mergedInto": raw.get("merged_into_id") or "",
            "gender": gender,
            "genderLabel": labels.gender_label(gender),
            "genderIcon": labels.gender_icon(gender),
            "isFavorite": bool(raw.get("is_favorite")),
            "age": int(raw.get("age") or 0),
            "birthDate": raw.get("birth_date") or "",
            "deathDate": raw.get("death_date") or "",
            "career": labels.career_text(raw.get("career_start_year"), raw.get("career_end_year")),
            "careerStart": int(raw.get("career_start_year") or 0),
            "careerEnd": int(raw.get("career_end_year") or 0),
            "height": labels.height_text(raw.get("height")),
            "measurements": labels.measurements_text(
                raw.get("band_size"), raw.get("cup_size"), raw.get("waist_size"), raw.get("hip_size")),
            "breastType": raw.get("breast_type") or "",
            "breastLabel": labels.label(labels.BREAST_ZH, raw.get("breast_type")),
            "country": raw.get("country") or "",
            "countryName": labels.country_label(raw.get("country")),
            "ethnicity": raw.get("ethnicity") or "",
            "ethnicityLabel": labels.label(labels.ETHNICITY_ZH, raw.get("ethnicity")),
            "eyeColor": raw.get("eye_color") or "",
            "eyeColorLabel": labels.label(labels.EYE_ZH, raw.get("eye_color")),
            "hairColor": raw.get("hair_color") or "",
            "hairColorLabel": labels.label(labels.HAIR_ZH, raw.get("hair_color")),
            "tattoos": list(raw.get("tattoos") or []),
            "piercings": list(raw.get("piercings") or []),
            "tattooText": labels.body_mod_text(raw.get("tattoos")),
            "piercingText": labels.body_mod_text(raw.get("piercings")),
            "sceneCount": int(raw.get("scene_count") or 0),
            "studios": studios,
            "urls": urls,
            "images": images,
        }

    # ---------------------------------------------------------------- 收藏
    async def set_favorite(self, pid: str, favorite: bool) -> Dict[str, Any]:
        """收藏/取消收藏（唯一的写操作；走 `favoritePerformer`，按 API Key 的账号记账）。

        成功后同步改详情缓存里的 `isFavorite`，页面不用再打一次详情；
        场景/搭档缓存不动（它们只读，下次自然刷新）。
        """
        want = bool(favorite)
        data = await self.rt.session.graphql(
            queries.build_favorite_performer_mutation(), {"id": pid, "favorite": want})
        if data.get("favoritePerformer") is not True:
            raise StashDBError("upstream_failed", "收藏未生效（上游返回 false）")
        cached = self._detail.get(pid)
        if cached is not None:
            performer = cached.get("performer") or {}
            performer["isFavorite"] = want
            cached["performer"] = performer
        return {"id": pid, "isFavorite": want}

    # ---------------------------------------------------------------- 场景
    async def scenes(self, pid: str, page: Any = 1, per_page: Any = 40,
                     studios: Optional[List[str]] = None, tags: Optional[List[str]] = None,
                     tag_modifier: str = "ALL", sort: Any = "", direction: Any = "",
                     date_from: Any = 0, date_to: Any = 0, parent: str = "",
                     refresh: bool = False, local_filter: str = "",
                     tag_group: str = "") -> Dict[str, Any]:
        """演员出演场景（docs/90 §13.2 / §20.2）。

        `local_filter`（none / hide / only）与浏览页「本地库」筛选同口径：hide = 隐藏已在库的、
        only = 只看已在库的。它**必须**在全量数据上过滤（先筛后分页），否则每页筛掉几条会
        让页码与条数对不上——所以只要它非 none，就走「拉全量 → 过滤 → 切片」这条路径
        （与 `age` / `submissions` 排序共用同一份全量缓存）。
        """
        page_no = normalize_page(page)
        per = normalize_per_page(per_page, 40)
        studio_ids = sorted({str(s).strip() for s in (studios or []) if str(s).strip()})
        # 筛选「标签组」条件（语料组 key）：展开成该组 tagIds + OR/AND（150 个标签不走 URL）
        group_key = str(tag_group or "").strip()
        if group_key:
            cond = None
            try:
                quick = self.rt.quick()
                quick.reload()
                cond = quick.group_condition(group_key)
            except Exception as exc:  # noqa: BLE001
                log.warning("[performer] 标签组 %s 解析失败（忽略该条件）：%s", group_key, exc)
            if cond is not None:
                tags = list(cond[0])
                tag_modifier = "AND" if cond[1] == "AND" else "OR"
            else:
                log.info("[performer] 标签组 key 不存在（忽略条件）：%s", group_key)
        tag_ids = sorted({str(t).strip() for t in (tags or []) if str(t).strip()})
        mod = queries.normalize_tag_modifier(tag_modifier)
        sort_key = queries.normalize_performer_scene_sort(sort)
        # 「有没有给方向」要记住：年龄排序的默认（没给 dir）= 最年轻在前，给了 DESC 才反过来
        dir_given = bool(str(direction or "").strip())
        dir_enum = "ASC" if str(direction or "").strip().upper() == "ASC" else "DESC"
        # 日期区间与浏览页同口径：收 YYYYMMDD 整数，非法/空 = 不限
        from_bound = _as_days(date_from)
        to_bound = _as_days(date_to)
        if from_bound > to_bound:
            from_bound, to_bound = to_bound, from_bound     # 起止颠倒时按区间处理，不静默丢弃
        both_bounds = bool(from_bound and to_bound)
        parent_id = str(parent or "").strip()
        local_mode = str(local_filter or "").strip().lower()
        if local_mode not in ("hide", "only"):
            local_mode = "none"
        # 必须走本地全量的三种情形：`age` / `submissions` 上游没有枚举；
        # `default`（UPDATED_AT）遇上两端日期时没法用「前缀切片」那套（区间要按日期序覆盖）；
        # 本地库筛选（hide/only）必须先筛后分页，同样只能在全量上做。
        needs_local = sort_key in queries.LOCAL_SCENE_SORTS or (
            sort_key == "default" and both_bounds) or local_mode != "none"
        # 缓存键要带上「方向是不是用户明确给的」：age 的自然方向(asc) 与显式 DESC 是两种序
        key = "|".join([pid, str(page_no), str(per), ",".join(studio_ids), ",".join(tag_ids),
                        mod if tag_ids else "", sort_key, dir_enum,
                        "1" if dir_given else "0",
                        str(from_bound), str(to_bound), parent_id, local_mode])
        if not refresh:
            cached = self._scenes.get(key)
            if cached is not None:
                return cached

        # ① 手上已有一份全量（内存或落盘）→ 所有能本地算的排序都从这份数据切片，不回源。
        if not needs_local and sort_key in LOCAL_READY_SORTS:
            bag = await self._full_lookup(pid, studio_ids, tag_ids, mod, parent_id)
            if bag is not None:
                payload = self._page_from_full(bag, page_no, per, studio_ids, tag_ids, mod,
                                               parent_id, sort_key, dir_enum, dir_given,
                                               from_bound, to_bound, local_mode, None)
                self._scenes.put(key, payload)
                return payload

        if needs_local:
            # 后台预取正在跑同一份全量时，等它就好——别把同一批页再抓一遍
            bag = None if refresh else await self._await_prefetch(
                self._all_key(pid, studio_ids, tag_ids, mod, parent_id))
            if bag is None:
                bag = await self._all_scenes(pid, studio_ids, tag_ids, mod, parent_id, refresh)
            local_ids = None
            if local_mode != "none":
                local_ids = await self._local_ids(bag.get("scenes") or [])
            payload = self._page_from_full(bag, page_no, per, studio_ids, tag_ids, mod,
                                           parent_id, sort_key, dir_enum, dir_given,
                                           from_bound, to_bound, local_mode, local_ids)
            self._scenes.put(key, payload)
            return payload

        total: Optional[int] = None
        if both_bounds:
            total = await self._range_total(pid, studio_ids, tag_ids, mod,
                                            from_bound, to_bound, parent_id, refresh)
            fetch_from, fetch_to = (from_bound, 0) if dir_enum == "ASC" else (0, to_bound)
        else:
            fetch_from, fetch_to = from_bound, to_bound

        scenes: List[Dict[str, Any]] = []
        if total is None or (page_no - 1) * per < total:
            data = await self.rt.session.graphql(
                queries.build_performer_scenes_query(tag_ids, mod, fetch_from, fetch_to,
                                                     parent_id),
                {"id": pid, "page": page_no, "per": per, "studios": studio_ids or None,
                 "sort": queries.PERFORMER_SCENE_SORTS[sort_key], "dir": dir_enum},
            )
            result = data.get("queryScenes") or {}
            count = int(result.get("count") or 0)
            scenes = list(result.get("scenes") or [])
            if total is None:
                total = count
            else:
                # 最后一页只留区间内的条目（多出来的另一端日期不是筛选结果）
                keep = total - (page_no - 1) * per
                scenes = scenes[:max(0, keep)]
        payload = {
            "count": int(total or 0),
            "page": page_no,
            "perPage": per,
            "studios": studio_ids,
            "tags": tag_ids,
            "tagModifier": mod if tag_ids else "",
            "parent": parent_id,
            "sort": sort_key,
            "direction": dir_enum,
            "dateFrom": from_bound,
            "dateTo": to_bound,
            "localFilter": local_mode,
            "scenes": scenes,
        }
        self._scenes.put(key, payload)
        # 首屏用上游分页顶着（2–4s 出图），后台把全量拉回来；全量到手后切排序就不再回源。
        if sort_key in LOCAL_READY_SORTS:
            self._schedule_prefetch(pid, studio_ids, tag_ids, mod, parent_id, refresh)
        return payload

    async def _range_total(self, pid: str, studios: List[str], tags: List[str],
                           mod: str, date_from: int, date_to: int, parent: str = "",
                           refresh: bool = False) -> int:
        """发行日期区间的真实条数 = |A| + |B| - |全集|（A=截至结束端，B=自起始端起）。

        上游 `date` 一次只能带一个边界，所以两端区间要靠两次 count 反推交集；
        结果集在「单端条件」的结果里一定是前缀（按日期排序），分页才有解。
        """
        key = "|".join([pid, ",".join(studios), ",".join(tags), mod,
                        str(date_from), str(date_to), parent])
        if not refresh:
            cached = self._range.get(key)
            if cached is not None:
                return cached

        async def count(lo: int, hi: int) -> int:
            data = await self.rt.session.graphql(
                queries.build_performer_scenes_query(tags, mod, lo, hi, parent),
                {"id": pid, "page": 1, "per": 1, "studios": studios or None,
                 "sort": "DATE", "dir": "DESC"},
            )
            return int((data.get("queryScenes") or {}).get("count") or 0)

        end_count = await count(0, date_to)
        start_count = await count(date_from, 0)
        universe = await count(0, 0)
        total = max(0, min(end_count, start_count, end_count + start_count - universe))
        self._range.put(key, total)
        return total

    def _page_from_full(self, bag: Dict[str, Any], page_no: int, per: int,
                        studios: List[str], tags: List[str], mod: str, parent: str,
                        sort_key: str, dir_enum: str, dir_given: bool,
                        date_from: int, date_to: int,
                        local_mode: str = "none",
                        local_ids: Optional[set] = None) -> Dict[str, Any]:
        """从同一份全量里切出第 N 页：本地库过滤 → 日期区间过滤 → 排序 → 切片（§22.7）。

        四个排序都由这份数据算出、与上游枚举等价（`人气` 没有原始字段可算，已移除）：
        `default` = `updated`、`date` = `date`、`age` = 最年轻女演员、`submissions` = 指纹提交合计。
        主键相同的条目用 id 兜底排序，保证同一份数据每次切出的页序一致（翻页不跳条）。

        `local_mode`（hide/only）+ `local_ids`（在库的 stashdb 场景 id 集合）与浏览页
        `window.apply_view` 同口径：`local_ids` 为 None 表示本次不做本地筛选；索引不可用时
        调用方传空集——`hide` 保留全部、`only` 命中空集（绝不静默变成「不过滤」）。
        """
        scenes = list(bag.get("scenes") or [])
        if local_mode in ("hide", "only") and local_ids is not None:
            in_local = {str(sid) for sid in local_ids}
            scenes = [scene for scene in scenes
                      if (str(scene.get("id") or "") in in_local) == (local_mode == "only")]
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

        def by_id(items: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
            items.sort(key=lambda scene: str(scene.get("id") or ""))
            return items

        if sort_key == "age":
            # 年龄：默认（没给方向）最年轻在前；显式 DESC 最年长在前；无年龄恒末尾
            asc = (not dir_given) or dir_enum != "DESC"
            pairs = [(_youngest_female_age(scene), scene) for scene in scenes]
            known = [(age, scene) for age, scene in pairs if age >= 0]
            missing = [scene for age, scene in pairs if age < 0]
            by_id([scene for _, scene in known])
            known.sort(key=lambda pair: pair[0], reverse=not asc)
            scenes = [scene for _, scene in known] + by_id(missing)
        elif sort_key == "submissions":
            scenes = by_id(scenes)
            scenes.sort(key=_scene_submissions, reverse=(dir_enum != "ASC"))
        elif sort_key == "date":
            present = [s for s in scenes if _scene_date_key(s.get("date")) > 0]
            missing = [s for s in scenes if _scene_date_key(s.get("date")) <= 0]
            present = by_id(present)
            present.sort(key=lambda scene: _scene_date_key(scene.get("date")),
                         reverse=(dir_enum == "DESC"))
            scenes = present + by_id(missing)
        else:                                   # default = UPDATED_AT
            present = [s for s in scenes if str(s.get("updated") or "")]
            missing = [s for s in scenes if not str(s.get("updated") or "")]
            present = by_id(present)
            present.sort(key=lambda scene: str(scene.get("updated") or ""),
                         reverse=(dir_enum == "DESC"))
            scenes = present + by_id(missing)

        total = len(scenes)
        start = (page_no - 1) * per
        return {
            "count": total,
            "page": page_no,
            "perPage": per,
            "studios": studios,
            "tags": tags,
            "tagModifier": mod if tags else "",
            "parent": parent,
            "sort": sort_key,
            "direction": dir_enum,
            "dateFrom": date_from,
            "dateTo": date_to,
            "localFilter": local_mode,
            "truncated": bool(bag.get("truncated")),
            "scenes": scenes[start:start + per],
        }

    async def _local_ids(self, scenes: List[Dict[str, Any]]) -> Optional[set]:
        """这批场景里哪些已在本地库（stashdb 场景 id 集合）。

        与浏览页 `window._local_ids` 同口径：开关 `STASHDB_LOCAL_MATCH` 关着 → 直接不做
        本地筛选（返回 None 会让 `_page_from_full` 跳过过滤，等于「不过滤」，与用户预期相符，
        因为前端在未开启比对时会禁用这个下拉）；索引模块缺失/刷新失败 → 返回空集
        （`hide` 保留全部、`only` 命中空集，绝不静默变成「显示全库」）。
        """
        settings = getattr(self.rt, "settings", None)
        if settings is not None and not settings.get("STASHDB_LOCAL_MATCH"):
            return None
        try:
            index = self.rt.local()
        except Exception as exc:  # noqa: BLE001 —— 模块缺失（ImportError）等
            log.warning("[stashdb] 本地索引不可用，本地库筛选按无匹配处理：%s", exc)
            return set()
        try:
            await index.ensure_fresh()
        except Exception as exc:  # noqa: BLE001 —— 刷新失败用旧索引继续
            log.warning("[stashdb] 本地索引刷新失败（用旧索引继续）：%s", exc)
        found: set = set()
        for scene in scenes:
            scene_id = str(scene.get("id") or "")
            if not scene_id:
                continue
            try:
                if index.resolve(scene_id):
                    found.add(scene_id)
            except Exception:  # noqa: BLE001 —— 单条解析失败不影响整批
                continue
        return found

    @staticmethod
    def _all_key(pid: str, studios: List[str], tags: List[str], mod: str, parent: str) -> str:
        return "|".join([pid, ",".join(studios), ",".join(tags), mod if tags else "", parent])

    def _full_config(self) -> tuple[int, int]:
        """(落盘 TTL 小时, 上限 MB)：0 表示不落盘 / 不限。"""
        ttl_hours, cap_mb = FULL_TTL_HOURS_DEFAULT, FULL_CACHE_MB_DEFAULT
        settings = getattr(self.rt, "settings", None)
        if settings is not None:
            try:
                raw = settings.get("STASHDB_PERFORMER_FULL_TTL_HOURS")
                if raw not in (None, ""):
                    ttl_hours = int(raw)
                raw = settings.get("STASHDB_PERFORMER_FULL_CACHE_MB")
                if raw not in (None, ""):
                    cap_mb = int(raw)
            except (TypeError, ValueError):
                ttl_hours, cap_mb = FULL_TTL_HOURS_DEFAULT, FULL_CACHE_MB_DEFAULT
        return max(0, ttl_hours), max(0, cap_mb)

    def _full_path(self, key: str):
        directory = self.rt.store.sub("cache", "performer-full")
        return directory / (hashlib.sha1(key.encode("utf-8")).hexdigest() + ".json")

    def _full_read(self, key: str) -> Optional[Dict[str, Any]]:
        """读落盘全量（同步，调用方包在 to_thread 里）；过期/损坏/键不符一律当没有。"""
        ttl_hours, _ = self._full_config()
        if ttl_hours <= 0:
            return None
        data = Store.read_json(self._full_path(key))
        if not isinstance(data, dict) or data.get("key") != key:
            return None
        try:
            saved_at = float(data.get("savedAt") or 0)
        except (TypeError, ValueError):
            return None
        if not saved_at or time.time() - saved_at > ttl_hours * 3600:
            return None
        scenes = data.get("scenes")
        if not isinstance(scenes, list):
            return None
        return {"scenes": scenes,
                "total": int(data.get("total") or len(scenes)),
                "truncated": bool(data.get("truncated")),
                "savedAt": saved_at}

    def _full_write(self, key: str, payload: Dict[str, Any]) -> None:
        """落盘全量（同步，调用方包在 to_thread 里）；写坏不影响本次请求。"""
        ttl_hours, cap_mb = self._full_config()
        if ttl_hours <= 0:
            return
        body = {"key": key, "savedAt": int(time.time()),
                "total": int(payload.get("total") or 0),
                "truncated": bool(payload.get("truncated")),
                "scenes": payload.get("scenes") or []}
        path = self._full_path(key)
        Store.write_json(path, body)
        if cap_mb > 0:
            self.rt.store.enforce_capacity(path.parent, cap_mb * 1024 * 1024, suffix=".json")

    async def _full_lookup(self, pid: str, studios: List[str], tags: List[str], mod: str,
                           parent: str) -> Optional[Dict[str, Any]]:
        """内存 → 落盘 取全量（不触发抓取）。拿到就说明「一份数据」已在手，可以直接本地排。"""
        key = self._all_key(pid, studios, tags, mod, parent)
        bag = self._all.get(key)
        if bag is not None:
            return bag
        try:
            bag = await asyncio.to_thread(self._full_read, key)
        except Exception:  # noqa: BLE001 —— 落盘读失败就当没有
            bag = None
        if bag is not None:
            self._all.put(key, bag)
        return bag

    async def _all_scenes(self, pid: str, studios: List[str], tags: List[str], mod: str,
                          parent: str, refresh: bool = False) -> Dict[str, Any]:
        """该演员在当前工作室/标签/网络条件下的全部场景——本地排序的唯一数据源。

        内存 1 小时、落盘 `STASHDB_PERFORMER_FULL_TTL_HOURS`（默认 24h）：
        一份数据排出默认/发行日期/女演员年龄/提交数四种序，切排序不再回源。
        """
        key = self._all_key(pid, studios, tags, mod, parent)
        if not refresh:
            cached = self._all.get(key)
            if cached is not None:
                return cached
            try:
                disk = await asyncio.to_thread(self._full_read, key)
            except Exception:  # noqa: BLE001
                disk = None
            if disk is not None:
                self._all.put(key, disk)
                return disk
        lock = self._all_lock(key)
        async with lock:
            # 等锁期间别的请求可能已经抓完（写进内存/落盘）：再查一次
            if not refresh:
                cached = self._all.get(key)
                if cached is not None:
                    return cached
                try:
                    disk = await asyncio.to_thread(self._full_read, key)
                except Exception:  # noqa: BLE001
                    disk = None
                if disk is not None:
                    self._all.put(key, disk)
                    return disk
            return await self._all_scenes_fetch(key, pid, studios, tags, mod, parent)

    async def _all_scenes_fetch(self, key: str, pid: str, studios: List[str], tags: List[str],
                                mod: str, parent: str) -> Dict[str, Any]:
        page_count = max(1, (ALL_SCENES_CAP + ALL_SCENES_PER - 1) // ALL_SCENES_PER)
        # 全量翻页并发：4 → 8。大演员（1k+ 部）本地排序要拉十几页，
        # 实测 4 并发要 60–70 秒，8 并发降到 ~30 秒（上游没见限流）
        sem = asyncio.Semaphore(8)

        async def fetch(page_no: int) -> Dict[str, Any]:
            async with sem:
                data = await self.rt.session.graphql(
                    queries.build_performer_scenes_query(tags, mod, 0, 0, parent),
                    {"id": pid, "page": page_no, "per": ALL_SCENES_PER,
                     "studios": studios or None, "sort": "DATE", "dir": "DESC"},
                )
            return data.get("queryScenes") or {}

        first = await fetch(1)
        total = int(first.get("count") or 0)
        scenes = list(first.get("scenes") or [])
        pages = min((total + ALL_SCENES_PER - 1) // ALL_SCENES_PER, page_count)
        if pages > 1:
            rest = await asyncio.gather(*[fetch(page_no) for page_no in range(2, pages + 1)])
            for result in rest:
                scenes.extend(result.get("scenes") or [])
        scenes = scenes[:ALL_SCENES_CAP]
        payload = {"scenes": scenes, "total": total, "truncated": total > len(scenes)}
        self._all.put(key, payload)
        try:
            await asyncio.to_thread(self._full_write, key, payload)
        except Exception as exc:  # noqa: BLE001 —— 落盘失败只是下次要重抓
            log.debug("[stashdb] 演员全量落盘失败 %s：%s", pid, exc)
        return payload

    async def _await_prefetch(self, key: str) -> Optional[Dict[str, Any]]:
        """等一个正在跑的预取任务落地（没有/已失败就返回 None，由调用方自己抓）。"""
        task = self._prefetch_tasks.get(key)
        if task is not None and not task.done():
            try:
                await task
            except Exception:  # noqa: BLE001 —— 预取失败就回落到同步抓取
                return None
        return self._all.get(key)

    def _schedule_prefetch(self, pid: str, studios: List[str], tags: List[str], mod: str,
                           parent: str, refresh: bool = False) -> None:
        """后台把全量拉回来（不阻塞当前请求；同一条件下的预取只跑一份，失败静默）。"""
        key = self._all_key(pid, studios, tags, mod, parent)
        running = self._prefetch_tasks.get(key)
        if running is not None and not running.done():
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        self._prefetch_tasks[key] = loop.create_task(
            self._prefetch(key, pid, studios, tags, mod, parent, refresh))

    async def _prefetch(self, key: str, pid: str, studios: List[str], tags: List[str],
                        mod: str, parent: str, refresh: bool) -> None:
        try:
            async with self._prefetch_sem:
                if not refresh and self._all.get(key) is not None:
                    return
                await self._all_scenes(pid, studios, tags, mod, parent, refresh)
                log.debug("[stashdb] 演员全量预取完成 %s（%s）", pid, key)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 —— 预取是增强，不打扰浏览
            log.debug("[stashdb] 演员全量预取失败 %s：%s", pid, exc)
        finally:
            self._prefetch_tasks.pop(key, None)

    # ---------------------------------------------------------------- 搭档
    async def pairings(self, pid: str, page: Any = 1, per_page: Any = 24, q: str = "",
                       gender: str = "", sort: str = "", direction: str = "",
                       refresh: bool = False) -> Dict[str, Any]:
        page_no = normalize_page(page)
        per = normalize_per_page(per_page, 24)
        names = str(q or "").strip()[:80]
        gender_enum = queries.normalize_pairing_gender(gender)
        sort_key = queries.normalize_pairing_sort(sort)
        dir_enum = "ASC" if str(direction or "").strip().upper() == "ASC" else "DESC"
        key = "|".join([pid, str(page_no), str(per), names, gender_enum, sort_key, dir_enum])
        if not refresh:
            cached = self._pairings.get(key)
            if cached is not None:
                return cached

        data = await self.rt.session.graphql(queries.build_pairings_query(), {
            "id": pid,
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
            rows.append(self._pairing_row(item))

        await self._fill_shared(pid, rows)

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
        self._pairings.put(key, payload)
        return payload

    @staticmethod
    def _pairing_row(item: Dict[str, Any]) -> Dict[str, Any]:
        """上游 performer 行 → 前端要的形状。"""
        gender_value = item.get("gender") or ""
        return {
            "id": item.get("id"),
            "name": item.get("name") or "",
            "gender": gender_value,
            "genderIcon": labels.gender_icon(gender_value),
            "genderLabel": labels.gender_label(gender_value),
            "isFavorite": bool(item.get("is_favorite")),
            "deleted": bool(item.get("deleted")),
            "sceneCount": int(item.get("scene_count") or 0),
            "images": [{"id": img.get("id")} for img in (item.get("images") or []) if img.get("id")],
            "sharedCount": None,
        }

    async def _fill_shared(self, pid: str, rows: List[Dict[str, Any]]) -> None:
        """逐行补共同作品数（拿不到留 None，前端显示「—」，不让整页失败）。"""
        if not rows:
            return
        counts = await asyncio.gather(
            *[self._shared_count(pid, str(row["id"])) for row in rows],
            return_exceptions=True,
        )
        for row, value in zip(rows, counts):
            row["sharedCount"] = value if isinstance(value, int) else None

    async def _shared_count(self, pid: str, other: str) -> Optional[int]:
        key = pid + "\x00" + other if pid < other else other + "\x00" + pid
        cached = self._shared.get(key)
        if cached is not None:
            return cached
        async with self._shared_sem:
            cached = self._shared.get(key)      # 排队期间可能已被别的请求填上
            if cached is not None:
                return cached
            data = await self.rt.session.graphql(
                queries.build_shared_count_query(), {"a": pid, "b": other})
            count = int((data.get("queryScenes") or {}).get("count") or 0)
            self._shared.put(key, count)
            return count

    # ---------------------------------------------------------------- 缓存
    def invalidate(self) -> None:
        """清空所有缓存（含落盘的全量目录，由 `Store.clear("performer")` 负责）。"""
        self._detail.clear()
        self._scenes.clear()
        self._range.clear()
        self._all.clear()
        self._pairings.clear()
        self._shared.clear()
        for task in list(self._prefetch_tasks.values()):
            if not task.done():
                task.cancel()
        self._prefetch_tasks.clear()


__all__ = ["PerformerService", "normalize_page", "normalize_per_page"]
