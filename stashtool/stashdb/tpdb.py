"""演员详情页「TPDB 场景」页签（docs/90 §34）。

链路（用户口径：点一下按钮，用本地 Stash 里那条 theporndb 链接生成场景卡）：

1. **找链接**：按 StashDB 的演员 UUID 在本地 Stash 里反查这位演员，读它身上的
   `stash_ids` / `urls`：
   - `stash_ids` 里 endpoint 含 `theporndb.net`（排除 `?type=JAV`）→ 拿 TPDB UUID；
   - `urls` 里有 `https://theporndb.net/performers/<slug>` → 拿 slug。
   两者都能直接喂给 TPDB API（实测 `GET /performers/{uuid}` 与 `{slug}` 等价）。
2. **拉场景**：`GET {TPDB_API}/performers/{uuid|slug}/scenes?page&per_page`
   （key 取自 Stash `stashBoxes` 里 theporndb 那条，不在 stashtool 里存第二份）。
3. **筛选 / 搜索 / 排序**：TPDB 的接口只给「按日期倒序 + 翻页」，没有任何筛选参数，
   所以分两条路（同一个端点，前端无感）：
   - 不带条件 → 上游分页（1 次请求，快）；
   - 带搜索词 / 站点 / 标签 / 日期区间 / 在库筛选，或排序不是「默认」→ 先把这个演员的
     全量拉下来（25/页、并发 3、上限 5000）缓存 30 分钟，再本地过滤 + 排序 + 切片。
     全量顺手算出「站点 / 标签」的候选与条数（`facets`），筛选面板直接拿来用。
4. **在库比对**：本地 Stash 里 `stash_id_endpoint` 指向 theporndb 的场景一次全量拉完
   （实测 1681 条 / 0.06s），建成 `TPDB uuid → 本地场景 id` 索引（30 分钟）：
   「在库」角标与「只看 / 隐藏在库」都吃这一份，不为每张卡片各打一次本地查询。

为什么走 API 不抓网页：ThePornDB 演员页（Inertia 载荷）的 `scenes` 每页 12 条、
**没有场景 UUID**——没有 UUID 就没法跟本地库比对「在库」；API 一条记录就给
uuid / slug / site / tags / performers / 封面，`per_page` 实测上限 25（30 直接 422）。

缓存：链接 10 分钟、场景页 5 分钟、全量 30 分钟、本地索引 30 分钟（`refresh=1` 全绕）；
`POST /admin/api/stashdb/cache/clear` 会一起清。
"""
from __future__ import annotations

import asyncio
import logging
import math
import re
from typing import Any, Dict, List, Optional

import httpx

from ..emby.public_filter import public_bypass
from .client import StashDBError
from .performer import TTLStore, normalize_page

log = logging.getLogger("stashtool.stashdb.tpdb")

TPDB_WEB = "https://theporndb.net"
TPDB_API = "https://api.theporndb.net"
TPDB_HOST = "theporndb.net"

# urls 里的演员链接（抓削流程补的就是这一种），尾段是 slug
PERFORMER_URL_RE = re.compile(r"^https?://(?:www\.)?theporndb\.net/performers/([^/?#]+)", re.I)

LINK_TTL = 10 * 60
SCENES_TTL = 5 * 60
ALL_TTL = 30 * 60            # 全量（本地筛选/排序的唯一数据源）
LOCAL_TTL = 30 * 60          # 本地库 TPDB 索引
PER_PAGE_DEFAULT = 24
PER_PAGE_MAX = 25            # 实测：25 可用，30 起 422
ALL_PER_PAGE = 25
ALL_CAP = 5000               # 单演员最多拉这么多（1k+ 的演员也够，防疯跑）
# ThePornDB 前面是 Cloudflare：并发一高就 1015 限流（实测并发 3 拉 117 页，7 秒内 429）。
# 所以全量是**串行 + 小间隔 + 退避重试**，并且有时间预算；超预算/中途被限流就带着已拿到的
# 部分返回（`truncated: true`），不让整个筛选挂掉。
ALL_DELAY = 0.12
ALL_BUDGET_SECONDS = 120.0
ALL_RETRY_SLEEPS = (1.5, 3.0, 6.0)
API_TIMEOUT = httpx.Timeout(40.0, connect=15.0)
LOCAL_TIMEOUT = 30.0
SORTS = ("default", "date", "duration", "title")
MAX_FILTER_ITEMS = 50        # 站点/标签条件与候选的上限（超出截断）

# 本地 Stash：按 stash_id 反查演员
PERFORMER_LOOKUP = (
    "query($f: PerformerFilterType) { findPerformers(performer_filter: $f, filter: {per_page: 1}) "
    "{ performers { id name scene_count urls stash_ids { endpoint stash_id } } } }"
)
# 本地库里所有带 theporndb stash_id 的场景（实测 0.06s / 1681 条）。
# 按 endpoint + NOT_NULL 取，别把 28k 条全库拖回来再在 Python 里筛。
LOCAL_INDEX_QUERY = (
    'query { findScenes(scene_filter: {stash_id_endpoint: {endpoint: "https://theporndb.net/graphql", '
    'modifier: NOT_NULL}}, filter: {per_page: -1}) { scenes { id stash_ids { endpoint stash_id } } } }'
)

# TPDB 的性别文案 → stash-box 的枚举
_GENDER_MAP = {
    "female": "FEMALE",
    "male": "MALE",
    "transgender female": "TRANSGENDER_FEMALE",
    "trans female": "TRANSGENDER_FEMALE",
    "transgender male": "TRANSGENDER_MALE",
    "trans male": "TRANSGENDER_MALE",
    "non-binary": "NON_BINARY",
    "non binary": "NON_BINARY",
    "intersex": "INTERSEX",
}


def normalize_per_page(value: Any, default: int = PER_PAGE_DEFAULT) -> int:
    try:
        per = int(value)
    except (TypeError, ValueError):
        return default
    return max(1, min(PER_PAGE_MAX, per))


def _text(value: Any) -> str:
    return "" if value is None else str(value).strip()


def _dict(value: Any) -> Dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _list(value: Any) -> List[Any]:
    return value if isinstance(value, list) else []


def _csv_ids(value: Any, limit: int = MAX_FILTER_ITEMS) -> List[str]:
    """`a,b,c` → 去空去重的字符串列表（站点/标签的 uuid）。"""
    out: List[str] = []
    for chunk in str(value or "").split(","):
        item = chunk.strip()
        if item and item not in out:
            out.append(item)
    return out[:limit]


def _date_key(value: Any) -> int:
    """`2026` / `2026-12` / `2026-12-10` / `20261210` → YYYYMMDD 整数；空/非法 → 0。"""
    digits = "".join(ch for ch in str(value or "") if ch.isdigit())
    if not digits:
        return 0
    if len(digits) == 4:
        return int(digits) * 10000 + 101
    if len(digits) == 6:
        return int(digits) * 100 + 1
    if len(digits) >= 8:
        return int(digits[:8])
    return 0


def _duration(value: Any) -> int:
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


def _image_url(value: Any, *preferred: str) -> str:
    """TPDB 的图是 dict（full/large/medium/small）或直链字符串；按偏好顺序取第一个非空。"""
    if isinstance(value, str):
        return value.strip()
    if not isinstance(value, dict):
        return ""
    for key in preferred:
        candidate = _text(value.get(key))
        if candidate:
            return candidate
    return ""


def performer_gender(raw: Dict[str, Any]) -> str:
    """TPDB 演员对象的性别 → stash-box 枚举；认不出给空串（前端不画性别符号）。"""
    for holder in (raw.get("extra"), raw.get("extras")):
        if isinstance(holder, dict):
            mapped = _GENDER_MAP.get(_text(holder.get("gender")).casefold())
            if mapped:
                return mapped
    return _GENDER_MAP.get(_text(raw.get("gender")).casefold(), "")


def tpdb_link_of(performer: Dict[str, Any]) -> Optional[Dict[str, str]]:
    """演员的 theporndb 链接：优先 `stash_ids` 的 UUID，其次 `urls` 里的主页链接。"""
    for row in performer.get("stash_ids") or []:
        if not isinstance(row, dict):
            continue
        endpoint = _text(row.get("endpoint")).casefold()
        stash_id = _text(row.get("stash_id"))
        if not stash_id or TPDB_HOST not in endpoint or "type=" in endpoint:
            continue
        return {"kind": "stash_id", "id": stash_id, "url": f"{TPDB_WEB}/performers/{stash_id}"}
    for row in performer.get("urls") or []:
        url = _text(row.get("url") if isinstance(row, dict) else row)
        found = PERFORMER_URL_RE.match(url)
        if found:
            return {"kind": "url", "id": found.group(1), "url": url}
    return None


def row_matches_needle(row: Dict[str, Any], needle: str) -> bool:
    """搜索口径：标题 / 演员名 / 站点名 / 标签名 任一命中（大小写不敏感）。"""
    haystack = [_text(row.get("title")), _text(_dict(row.get("site")).get("name"))]
    for item in _list(row.get("performers")):
        if isinstance(item, dict):
            haystack.append(_text(item.get("name")))
    for item in _list(row.get("tags")):
        if isinstance(item, dict):
            haystack.append(_text(item.get("name")))
    return any(needle in value.casefold() for value in haystack if value)


def facet_items(rows: List[Dict[str, Any]]) -> Dict[str, Any]:
    """全量里的「站点 / 标签」候选与条数（筛选面板的候选项）。"""
    sites: Dict[str, Dict[str, Any]] = {}
    tags: Dict[str, Dict[str, Any]] = {}
    for row in rows:
        site = _dict(row.get("site"))
        site_id = _text(site.get("uuid")) or _text(site.get("short_name")) or _text(site.get("name"))
        if site_id:
            item = sites.setdefault(site_id, {"id": site_id, "name": _text(site.get("name")), "count": 0})
            item["count"] += 1
        for tag in _list(row.get("tags")):
            if not isinstance(tag, dict):
                continue
            tag_id = _text(tag.get("uuid")) or _text(tag.get("name"))
            if not tag_id:
                continue
            item = tags.setdefault(tag_id, {"id": tag_id, "name": _text(tag.get("name")), "count": 0})
            item["count"] += 1

    def ordered(items: Dict[str, Dict[str, Any]]) -> List[Dict[str, Any]]:
        return sorted(items.values(), key=lambda item: (-item["count"], item["name"].casefold()))[
            :MAX_FILTER_ITEMS]

    return {"sites": ordered(sites), "tags": ordered(tags), "total": len(rows)}


# ---------------------------------------------------------------- 上游 HTTP

_client: Optional[httpx.AsyncClient] = None
_client_key: Any = ()


async def aclose() -> None:
    """关掉 TPDB 的全局连接池（运行时停止时调用）。"""
    global _client, _client_key
    client, _client, _client_key = _client, None, ()
    if client is not None and not client.is_closed:
        try:
            await client.aclose()
        except Exception:  # noqa: BLE001
            pass


async def _api_json(path: str, settings, key: str) -> Dict[str, Any]:
    """GET TPDB API，返回整份 JSON（调用方自己取 `data` / `meta`）。"""
    global _client, _client_key
    from ..scrape.sources import proxy_url

    proxy = proxy_url(settings)
    raw_verify = settings.get("STASHDB_VERIFY_TLS")
    verify = True if raw_verify in (None, "") else bool(raw_verify)
    cache_key = (key, str(proxy or ""), verify)
    if _client is None or _client.is_closed or _client_key != cache_key:
        if _client is not None and not _client.is_closed:
            try:
                await _client.aclose()
            except Exception:  # noqa: BLE001 —— 关旧连接池失败不影响新建
                pass
        _client = httpx.AsyncClient(
            proxy=proxy, verify=verify, timeout=API_TIMEOUT, follow_redirects=False,
            headers={"Authorization": f"Bearer {key}", "Accept": "application/json",
                     "User-Agent": "Mozilla/5.0 (stashtool)"},
        )
        _client_key = cache_key
    try:
        response = await _client.get(TPDB_API + path)
    except httpx.HTTPError as exc:
        raise StashDBError("upstream_failed", f"TPDB 连不上：{exc}") from exc
    if response.status_code == 429:
        raise StashDBError("rate_limited", "TPDB 限流（429）：稍微等一下再试，或先用小一点的日期/标签条件。")
    if response.status_code in (401, 403):
        raise StashDBError("tpdb_key_missing",
                           "TPDB 拒绝了这把 API Key（401/403）：去 Stash 的 stash-box 设置里更新 theporndb.net 的 Key。")
    if response.status_code >= 400:
        raise StashDBError("upstream_failed",
                           f"TPDB API {response.status_code}：{response.text[:200]}")
    try:
        payload = response.json()
    except ValueError as exc:
        raise StashDBError("upstream_failed", "TPDB 返回的不是 JSON（可能被拦截）") from exc
    if isinstance(payload, dict) and payload.get("message") and not payload.get("data"):
        raise StashDBError("upstream_failed", f"TPDB API：{payload.get('message')}")
    return payload if isinstance(payload, dict) else {}


class TpdbService:
    """演员页「TPDB 场景」：链接解析 + 场景页 + 全量筛选 + 在库比对（进程内 TTL 缓存）。"""

    def __init__(self, runtime):
        self.runtime = runtime
        self._stash = None
        self._link = TTLStore(LINK_TTL)
        self._scenes = TTLStore(SCENES_TTL)
        self._all = TTLStore(ALL_TTL)
        self._local = TTLStore(LOCAL_TTL)
        self._local_lock: Optional[asyncio.Lock] = None
        self._local_loop: Optional[int] = None
        self._all_locks: Dict[str, asyncio.Lock] = {}
        self._all_loop: Optional[int] = None

    @property
    def settings(self):
        return self.runtime.settings

    def set_stash(self, stash) -> None:
        """注入本地 Stash 客户端（`request.app.state.stash`），端点每次调用前传进来。"""
        self._stash = stash

    def invalidate(self) -> None:
        self._link.clear()
        self._scenes.clear()
        self._all.clear()
        self._local.clear()
        self._all_locks.clear()

    # ---------------------------------------------------------------- 链接
    async def link(self, pid: str, refresh: bool = False) -> Dict[str, Any]:
        key = f"link|{pid}"
        if not refresh:
            hit = self._link.get(key)
            if hit is not None:
                return hit
        info = await self._resolve_link(pid)
        self._link.put(key, info)
        return info

    async def _resolve_link(self, pid: str) -> Dict[str, Any]:
        stash = self._stash
        if stash is None:
            return {"found": False, "reason": "stash_unavailable",
                    "detail": "本地 Stash 客户端不可用：先确认「设置 → 连接」里的 Stash 地址与 API Key。"}
        try:
            data = await stash.query(
                PERFORMER_LOOKUP,
                {"f": {"stash_id_endpoint": {"stash_id": pid, "modifier": "EQUALS"}}},
            )
        except Exception as exc:  # noqa: BLE001 —— 本地库失败不该 500
            raise StashDBError("upstream_failed", f"本地 Stash 查询失败：{exc}") from exc
        rows = _list(_dict(_dict(data).get("findPerformers")).get("performers"))
        row = rows[0] if rows and isinstance(rows[0], dict) else None
        if row is None:
            return {"found": False, "reason": "not_in_stash",
                    "detail": "本地 Stash 里没有这位演员（没有对应的 stash_id 映射）。"}
        local = {"id": _text(row.get("id")), "name": _text(row.get("name")),
                 "sceneCount": int(row.get("scene_count") or 0)}
        link = tpdb_link_of(row)
        if link is None:
            return {"found": False, "reason": "no_tpdb_link", "stashPerformer": local,
                    "detail": "这位演员在本地 Stash 里没有 theporndb 链接："
                              "去「文件刮削」补一次（来源勾 ThePornDB），链接就写进演员条目了。"}
        return {"found": True, "stashPerformer": local, **link}

    # ---------------------------------------------------------------- 场景
    async def scenes(self, pid: str, page: Any = None, per_page: Any = None,
                     refresh: bool = False, *,
                     query: str = "", sites: str = "", tags: str = "",
                     tag_modifier: str = "ALL", date_from: Any = 0, date_to: Any = 0,
                     sort: str = "", direction: str = "", local: str = "",
                     facets: bool = False) -> Dict[str, Any]:
        """一页场景：无条件下推上游分页；带条件时拉全量本地过滤（见模块说明）。"""
        page = normalize_page(page)
        per = normalize_per_page(per_page)
        link = await self.link(pid, refresh=refresh)
        if not link.get("found"):
            return {"linked": False, **link}

        needle = _text(query).casefold()
        site_ids = _csv_ids(sites)
        tag_ids = _csv_ids(tags)
        modifier = tag_modifier if tag_modifier in ("ALL", "OR", "EXCLUDE") else "ALL"
        start_key = _date_key(date_from)
        end_key = _date_key(date_to)
        local_mode = local if local in ("hide", "only") else "none"
        if local_mode != "none" and not self.settings.get("STASHDB_LOCAL_MATCH"):
            local_mode = "none"          # 设置里关掉本地比对时，这个条件不生效
        sort = sort if sort in SORTS else "default"
        direction = "ASC" if str(direction or "").upper() == "ASC" else "DESC"

        # 「已筛选」只看条件（排序不算筛选）；但排序不是「默认」时同样要吃全量
        has_conditions = bool(needle or site_ids or tag_ids or start_key or end_key
                              or local_mode != "none")
        if not has_conditions and sort == "default" and not facets:
            return await self._page_from_api(link, page, per, refresh=refresh)

        full = await self._all_scenes(link["id"], refresh=refresh)
        rows = self._filter_rows(full["scenes"], needle, site_ids, tag_ids, modifier,
                                 start_key, end_key)
        # 在库索引：条件里要它（只看/隐藏在库），角标也要它 —— 一次查询、缓存 30 分钟
        local_index = await self._local_index()
        if local_mode == "only":
            rows = [row for row in rows if _text(row.get("id")) in local_index]
        elif local_mode == "hide":
            rows = [row for row in rows if _text(row.get("id")) not in local_index]
        rows = self._sort_rows(rows, sort, direction)

        count = len(rows)
        pages = max(1, math.ceil(count / per)) if count else 0
        page = min(page, pages or 1)
        start = (page - 1) * per
        window = rows[start:start + per]
        return self._result(link, page, per, count, pages, window, local_index,
                            truncated=bool(full.get("truncated")),
                            filtered=has_conditions, facets=full.get("facets") or {},
                            total_all=int(full.get("total") or 0),
                            collected=int(full.get("collected") or 0))

    async def _page_from_api(self, link: Dict[str, Any], page: int, per: int,
                             refresh: bool = False) -> Dict[str, Any]:
        """上游分页（不带条件时的快路径）。"""
        key = f"{link['id']}|{page}|{per}"
        if not refresh:
            hit = self._scenes.get(key)
            if hit is not None:
                return hit
        api_key = await self._api_key()
        payload = await _api_json(
            f"/performers/{link['id']}/scenes?per_page={per}&page={page}", self.settings, api_key)
        rows = [row for row in _list(payload.get("data")) if isinstance(row, dict)]
        meta = _dict(payload.get("meta"))
        result = self._result(
            link,
            int(meta.get("current_page") or page),
            int(meta.get("per_page") or per),
            int(meta.get("total") or 0),
            int(meta.get("last_page") or 0) or (1 if rows else 0),
            rows, await self._local_index(),
            truncated=False, filtered=False, facets=None)
        self._scenes.put(key, result)
        return result

    def _result(self, link: Dict[str, Any], page: int, per: int, count: int, pages: int,
                rows: List[Dict[str, Any]], local_index: Dict[str, str], *,
                truncated: bool, filtered: bool,
                facets: Optional[Dict[str, Any]],
                total_all: int = 0, collected: int = 0) -> Dict[str, Any]:
        """统一拼响应：本页的「在库」映射只取本页用得到的 uuid。"""
        uuid_to_local = self._local_ids_for(rows, local_index)
        return {
            "linked": True,
            "source": "api",
            "link": {"kind": link["kind"], "id": link["id"], "url": link["url"]},
            "stashPerformer": link.get("stashPerformer") or {},
            "page": page,
            "perPage": per,
            "count": count,
            "pages": pages,
            "truncated": truncated,
            "filtered": filtered,
            "totalAll": total_all,
            "collected": collected,
            "facets": facets,
            "scenes": [self._scene_row(row, uuid_to_local) for row in rows],
        }

    def _local_ids_for(self, rows: List[Dict[str, Any]],
                       index: Dict[str, str]) -> Dict[str, Dict[str, Any]]:
        """本页 uuid → {id,url}：吃已经建好的索引，不在这里发查询。"""
        if not index:
            return {}
        out: Dict[str, Dict[str, Any]] = {}
        for row in rows:
            uuid = _text(row.get("id"))
            local_id = index.get(uuid) if uuid else None
            if local_id:
                out[uuid] = {"id": local_id, "url": self._play_url(local_id)}
        return out

    async def _api_key(self) -> str:
        stash = self._stash
        if stash is None:
            raise StashDBError("tpdb_key_missing",
                               "读不到 TPDB 的 API Key：本地 Stash 客户端不可用。")
        from ..scrape.sources import stash_boxes
        try:
            boxes = await stash_boxes(stash)
        except Exception as exc:  # noqa: BLE001
            raise StashDBError("tpdb_key_missing",
                               f"读 Stash 的 stash-box 配置失败：{exc}") from exc
        for endpoint, key in (boxes or {}).items():
            lowered = _text(endpoint).casefold()
            if TPDB_HOST in lowered and "type=" not in lowered and _text(key):
                return _text(key)
        raise StashDBError(
            "tpdb_key_missing",
            "Stash 的 stash-box 里没有 theporndb.net 的实例：在 Stash 设置里加一个"
            "（Endpoints 选 ThePornDB、填 API Key），这里就能用了。")

    # ---------------------------------------------------------------- 全量
    async def all_scenes(self, pid: str, refresh: bool = False) -> Dict[str, Any]:
        """该演员的全量场景 + 候选项（筛选面板预取用）。没链路时返回 `linked:false`。"""
        link = await self.link(pid, refresh=refresh)
        if not link.get("found"):
            return {"linked": False, **link}
        full = await self._all_scenes(link["id"], refresh=refresh)
        return {"linked": True, "facets": full.get("facets") or {},
                "total": int(full.get("total") or 0),
                "truncated": bool(full.get("truncated"))}

    async def _all_scenes(self, tpdb_id: str, refresh: bool = False) -> Dict[str, Any]:
        key = f"all|{tpdb_id}"
        if not refresh:
            hit = self._all.get(key)
            if hit is not None:
                return hit
        lock = self._lock_for(tpdb_id)
        async with lock:
            if not refresh:
                hit = self._all.get(key)
                if hit is not None:
                    return hit
            result = await self._fetch_all_scenes(tpdb_id)
            self._all.put(key, result)
            return result

    def _lock_for(self, tpdb_id: str) -> asyncio.Lock:
        """每个演员一把锁（绑当前事件循环：dev 热重载会换 loop）。"""
        loop = asyncio.get_running_loop()
        if self._all_loop != id(loop):
            self._all_locks = {}
            self._all_loop = id(loop)
        return self._all_locks.setdefault(tpdb_id, asyncio.Lock())

    async def _fetch_all_scenes(self, tpdb_id: str) -> Dict[str, Any]:
        loop = asyncio.get_running_loop()
        started = loop.time()
        api_key = await self._api_key()
        first = await _api_json(
            f"/performers/{tpdb_id}/scenes?per_page={ALL_PER_PAGE}&page=1", self.settings, api_key)
        meta = _dict(first.get("meta"))
        rows = [row for row in _list(first.get("data")) if isinstance(row, dict)]
        last_page = max(1, int(meta.get("last_page") or 1))
        total = int(meta.get("total") or len(rows))
        pages = min(last_page, max(1, math.ceil(ALL_CAP / ALL_PER_PAGE)))
        truncated = last_page > pages

        if pages > 1:
            deadline = started + ALL_BUDGET_SECONDS
            for number in range(2, pages + 1):
                if loop.time() > deadline:
                    truncated = True
                    log.warning("[stashdb] TPDB 全量 %s 超时间预算，只拿到前 %d 页", tpdb_id, number - 1)
                    break
                await asyncio.sleep(ALL_DELAY)
                try:
                    batch = await self._fetch_page(tpdb_id, number, api_key)
                except StashDBError as exc:
                    if exc.code != "rate_limited":
                        truncated = True
                        log.warning("[stashdb] TPDB 全量 %s 第 %d 页失败（用已拿到的）：%s",
                                    tpdb_id, number, exc)
                        break
                    retried = False
                    for pause in ALL_RETRY_SLEEPS:
                        await asyncio.sleep(pause)
                        try:
                            batch = await self._fetch_page(tpdb_id, number, api_key)
                            retried = True
                            break
                        except StashDBError as retry_exc:
                            if retry_exc.code != "rate_limited":
                                raise
                    if not retried:
                        truncated = True
                        log.warning("[stashdb] TPDB 全量 %s 被限流，停在第 %d 页", tpdb_id, number)
                        break
                rows.extend(batch)

        seen = set()
        unique: List[Dict[str, Any]] = []
        for row in rows:
            uuid = _text(row.get("id"))
            if not uuid or uuid in seen:
                continue
            seen.add(uuid)
            unique.append(row)

        result = {"scenes": unique, "facets": facet_items(unique),
                  "truncated": truncated, "total": total, "collected": len(unique)}
        log.info("[stashdb] TPDB 全量 %s：%d 部 / %d 页（%s），用时 %.1fs",
                 tpdb_id, len(unique), pages, "截断" if truncated else "完整", loop.time() - started)
        return result

    async def _fetch_page(self, tpdb_id: str, number: int, api_key: str) -> List[Dict[str, Any]]:
        payload = await _api_json(
            f"/performers/{tpdb_id}/scenes?per_page={ALL_PER_PAGE}&page={number}",
            self.settings, api_key)
        return [row for row in _list(payload.get("data")) if isinstance(row, dict)]

    def _filter_rows(self, rows: List[Dict[str, Any]], needle: str, site_ids: List[str],
                     tag_ids: List[str], modifier: str,
                     start_key: int, end_key: int) -> List[Dict[str, Any]]:
        wanted_sites = {item.casefold() for item in site_ids}
        wanted_tags = {item.casefold() for item in tag_ids}
        out: List[Dict[str, Any]] = []
        for row in rows:
            if needle and not row_matches_needle(row, needle):
                continue
            if wanted_sites:
                site = _dict(row.get("site"))
                keys = {_text(site.get("uuid")).casefold(),
                        _text(site.get("short_name")).casefold(),
                        _text(site.get("name")).casefold()} - {""}
                if not (keys & wanted_sites):
                    continue
            if wanted_tags:
                row_tags = {(_text(tag.get("uuid")) or _text(tag.get("name"))).casefold()
                            for tag in _list(row.get("tags")) if isinstance(tag, dict)}
                row_tags.discard("")
                if modifier == "OR":
                    if not (row_tags & wanted_tags):
                        continue
                elif modifier == "EXCLUDE":
                    if row_tags & wanted_tags:
                        continue
                elif not wanted_tags <= row_tags:
                    continue
            if start_key or end_key:
                key = _date_key(row.get("date"))
                if not key:
                    continue
                if start_key and key < start_key:
                    continue
                if end_key and key > end_key:
                    continue
            out.append(row)
        return out

    def _sort_rows(self, rows: List[Dict[str, Any]], sort: str,
                   direction: str) -> List[Dict[str, Any]]:
        """默认 = 上游给的顺序（日期倒序）；其余三种本地排，方向可翻，同值按 id 稳定。

        日期/时长缺失的（TPDB 上有 `duration: null` 的条目）**恒排末尾**，
        不随方向跑到最前面 —— 与演员页「无年龄恒末尾」同口径。
        """
        if sort == "default":
            return list(reversed(rows)) if direction == "ASC" else list(rows)
        if sort == "title":
            ordered = sorted(rows, key=lambda row: (_text(row.get("title")).casefold(),
                                                    _text(row.get("id"))))
            return list(reversed(ordered)) if direction == "DESC" else ordered
        value_of = _date_key if sort == "date" else (lambda value: _duration(value))
        field = "date" if sort == "date" else "duration"
        known = [row for row in rows if value_of(row.get(field)) > 0]
        unknown = [row for row in rows if value_of(row.get(field)) <= 0]
        known.sort(key=lambda row: (value_of(row.get(field)), _text(row.get("id"))),
                   reverse=(direction == "DESC"))
        return known + unknown

    # ---------------------------------------------------------------- 在库
    async def _local_index(self) -> Dict[str, str]:
        """TPDB 场景 UUID → 本地场景 id（一次全量本地查询，缓存 30 分钟）。"""
        if not self.settings.get("STASHDB_LOCAL_MATCH"):
            return {}
        stash = self._stash
        if stash is None:
            return {}
        hit = self._local.get("tpdb")
        if hit is not None:
            return hit
        lock = self._local_lock_obj()
        async with lock:
            hit = self._local.get("tpdb")
            if hit is not None:
                return hit
            try:
                with public_bypass():
                    data = await asyncio.wait_for(stash.query(LOCAL_INDEX_QUERY),
                                                  timeout=LOCAL_TIMEOUT)
            except Exception as exc:  # noqa: BLE001 —— 在库只是增强信息
                log.warning("[stashdb] TPDB 本地索引构建失败（本次无「在库」标记）：%s", exc)
                return {}
            scenes = _list(_dict(_dict(data).get("findScenes")).get("scenes"))
            mapping: Dict[str, str] = {}
            for scene in scenes:
                if not isinstance(scene, dict):
                    continue
                local_id = _text(scene.get("id"))
                if not local_id:
                    continue
                for stash_id in _list(scene.get("stash_ids")):
                    if not isinstance(stash_id, dict):
                        continue
                    if TPDB_HOST not in _text(stash_id.get("endpoint")).casefold():
                        continue
                    uuid = _text(stash_id.get("stash_id"))
                    if uuid:
                        mapping.setdefault(uuid, local_id)
            self._local.put("tpdb", mapping)
            log.info("[stashdb] TPDB 本地索引：%d 条（%d 部本地场景）", len(mapping), len(scenes))
            return mapping

    def _local_lock_obj(self) -> asyncio.Lock:
        loop = asyncio.get_running_loop()
        if self._local_lock is None or self._local_loop != id(loop):
            self._local_lock = asyncio.Lock()
            self._local_loop = id(loop)
        return self._local_lock

    def _play_url(self, local_id: str) -> str:
        base = (_text(self.settings.get("STASHDB_PLAYER_URL"))
                or _text(self.settings.get("STASH_URL")))
        return (base.rstrip("/") + "/scenes/" + local_id) if base and local_id else ""

    # ---------------------------------------------------------------- 行
    def _scene_row(self, raw: Dict[str, Any], local_map: Dict[str, Dict[str, Any]]) -> Dict[str, Any]:
        site = _dict(raw.get("site"))
        uuid = _text(raw.get("id"))
        slug = _text(raw.get("slug"))
        site_slug = _text(site.get("short_name"))
        site_id = _text(site.get("uuid")) or site_slug or _text(site.get("name"))
        performers = []
        for item in _list(raw.get("performers")):
            if not isinstance(item, dict):
                continue
            performer_id = _text(item.get("id"))
            performer_slug = _text(item.get("slug"))
            performers.append({
                "id": performer_id,
                "name": _text(item.get("name")),
                "gender": performer_gender(item),
                "url": (f"{TPDB_WEB}/performers/{performer_slug or performer_id}"
                        if (performer_slug or performer_id) else ""),
            })
        return {
            "id": uuid,
            "title": _text(raw.get("title")),
            "date": _text(raw.get("date"))[:10],
            "duration": _duration(raw.get("duration")),
            "url": f"{TPDB_WEB}/scenes/{slug}" if slug else "",
            "thumbnail": _image_url(raw.get("background"), "medium", "small", "large", "full")
                         or _text(raw.get("image")),
            "poster": _image_url(raw.get("posters"), "medium", "large", "small", "full")
                      or _text(raw.get("poster")),
            "site": {
                "id": site_id,
                "name": _text(site.get("name")),
                "url": _text(site.get("url")),
                "tpdbUrl": f"{TPDB_WEB}/sites/{site_slug}" if site_slug else "",
            },
            "tags": [{"id": _text(tag.get("uuid")) or _text(tag.get("name")),
                      "name": _text(tag.get("name"))}
                     for tag in _list(raw.get("tags")) if isinstance(tag, dict)],
            "performers": performers,
            "local": (local_map.get(uuid) if uuid else None) or None,
        }
