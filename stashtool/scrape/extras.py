"""场景「合集 / 章节（标记） / 章节图预览」：从 timestamp.trade 与 ThePornDB 补全。

为什么这两样不在主刮削链里：stash-box 的 `ScrapedScene` **不返回 groups/markers**
（`pkg/stashbox` 客户端里根本没有这两个字段），所以合集与章节只能从这两个站单独拿：

| 数据 | 来源 | 凭据 |
|---|---|---|
| 章节（scene_markers） | `timestamp.trade`（按 stashdb id 反查） / `api.theporndb.net`（按 tpdb id） | tt 免登录；TPDB 用 Stash stashBoxes 里的 key |
| 合集（Group） | 同上两站的 `movies`（tt 带 `scene_index`，TPDB 带 front/back 封面） | 同上 |
| 章节图预览 | Stash `metadataGenerate(markers/markerImagePreviews/markerScreenshots)` | — |

口径照 `stash-webhook-scanner` 的 `scrape/marker_sync*.py`（生产跑了一年多）：
- tt 先跑全量（含覆盖更新），TPDB 后跑**补缺**（`skip_existing=True`）；
- 标记以「秒」为唯一键：同秒已存在同名+同主标签 → 跳过；同秒不同 → 覆盖更新；
- 合集按 url 找、再按名称找，命中只补缺字段（synopsis/director/date/封面）；
  场景原有合集一律保留（并集），不删。
"""
from __future__ import annotations

import asyncio
import logging
import re
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple
from urllib.parse import urlparse

import httpx

from ..media_rules import setting_text

log = logging.getLogger("stashtool.scrape.extras")

TT_BASE = "https://timestamp.trade"
TT_MOVIE_URL = TT_BASE + "/movie/%s"
TPDB_API_BASE = "https://api.theporndb.net"
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36")

SCENE_FOR_EXTRAS = """
query($id: ID!) {
  findScene(id: $id) {
    id title
    stash_ids { endpoint stash_id }
    groups { group { id name } scene_index }
    scene_markers { id title seconds preview primary_tag { id name } }
  }
}
"""

FIND_GROUP = """
query($f: GroupFilterType) {
  findGroups(group_filter: $f, filter: {per_page: 5}) {
    groups { id name urls synopsis director date
             front_image_path back_image_path studio { id } }
  }
}
"""

GROUP_CREATE = "mutation($input: GroupCreateInput!) { groupCreate(input: $input) { id } }"
GROUP_UPDATE = "mutation($input: GroupUpdateInput!) { groupUpdate(input: $input) { id } }"
SCENE_UPDATE = "mutation($input: SceneUpdateInput!) { sceneUpdate(input: $input) { id } }"
MARKER_CREATE = ("mutation($input: SceneMarkerCreateInput!) "
                 "{ sceneMarkerCreate(input: $input) { id } }")
MARKER_UPDATE = ("mutation($input: SceneMarkerUpdateInput!) "
                 "{ sceneMarkerUpdate(input: $input) { id } }")
GENERATE = "mutation($input: GenerateMetadataInput!) { metadataGenerate(input: $input) }"


def _norm(text: Any) -> str:
    return re.sub(r"\s+", " ", str(text or "")).strip()


def _domain(endpoint: str) -> str:
    try:
        return urlparse(endpoint or "").hostname or endpoint
    except Exception:  # noqa: BLE001
        return endpoint or ""


def _endpoint_of(scene: Dict[str, Any], needle: str) -> Tuple[str, str]:
    """场景 stash_ids 里挑出域名含 `needle` 的那条 → (endpoint, stash_id)。"""
    for row in scene.get("stash_ids") or []:
        endpoint = str(row.get("endpoint") or "")
        if needle in endpoint and row.get("stash_id"):
            return endpoint, str(row["stash_id"])
    return "", ""


def _proxy(settings) -> Optional[str]:
    from .sources import proxy_url
    return proxy_url(settings)


# ── 外部取数 ────────────────────────────────────────────────


class _Http:
    """一次性 httpx 客户端（同一场景的 tt/tpdb 请求共用一个连接池）。"""

    def __init__(self, settings):
        self._client = httpx.AsyncClient(timeout=httpx.Timeout(30.0, connect=15.0),
                                         proxy=_proxy(settings), verify=False,
                                         headers={"User-Agent": UA,
                                                  "Accept": "application/json"})

    async def get_json(self, url: str, headers: Optional[Dict[str, str]] = None) -> Optional[Any]:
        try:
            resp = await self._client.get(url, headers=headers or {})
        except Exception as exc:  # noqa: BLE001
            log.warning("[scrape] 请求失败 %s：%s", url, exc)
            return None
        if resp.status_code >= 400:
            log.info("[scrape] 请求 %s → HTTP %s", url, resp.status_code)
            return None
        try:
            return resp.json()
        except Exception:  # noqa: BLE001
            return None

    async def aclose(self) -> None:
        await self._client.aclose()


async def fetch_tt_scene(http: _Http, stashdb_id: str) -> Optional[Dict[str, Any]]:
    """stashdb id → tt 场景全量（含 markers/movies）。"""
    mapping = await http.get_json(f"{TT_BASE}/get-markers/{stashdb_id}")
    if not isinstance(mapping, dict):
        return None
    tt_id = str(mapping.get("scene_id") or "")
    if not tt_id:
        return None
    scene = await http.get_json(f"{TT_BASE}/json-scene/{tt_id}")
    if not isinstance(scene, dict):
        return None
    scene["scene_id"] = tt_id
    return scene


async def fetch_tpdb_scene(http: _Http, endpoint: str, key: str,
                           tpdb_id: str) -> Optional[Dict[str, Any]]:
    """ThePornDB REST 场景：**注意主机是 `api.theporndb.net`**，不是 Stash 里配的
    graphql 端点主机（`theporndb.net` 上没有 /scenes REST）。"""
    if not key:
        return None
    base = str(endpoint or "").split("/graphql")[0]
    if "api.theporndb.net" not in base:
        base = TPDB_API_BASE
    payload = await http.get_json(f"{base}/scenes/{tpdb_id}",
                                 {"Authorization": f"Bearer {key}"})
    if isinstance(payload, dict):
        data = payload.get("data")
        if isinstance(data, dict):
            return data
    return None


async def tpdb_api_key(stash) -> Tuple[str, str]:
    """(endpoint, key)：Stash stashBoxes 里 theporndb 的普通实例（排除 `?type=JAV`）。"""
    from .sources import stash_boxes
    boxes = await stash_boxes(stash)
    for endpoint, key in boxes.items():
        if "theporndb.net" in endpoint and "type=" not in endpoint and key:
            return endpoint, key
    return "", ""


# ── 标记（章节） ────────────────────────────────────────────


def normalize_markers(ext: Sequence[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """tt（毫秒 + name/tag_name）与 TPDB（秒 + title）→ 统一 {seconds,title,tag_name}。"""
    out: List[Dict[str, Any]] = []
    seen: set = set()
    for row in ext or []:
        if not isinstance(row, dict):
            continue
        if "name" in row:  # tt
            seconds = int((row.get("start_time") or 0) / 1000)
            title = _norm(row.get("name"))
            tag_name = _norm(row.get("tag_name")) or title
        else:  # TPDB / stash-marker-sync 风格
            seconds = int(row.get("start_time") or 0)
            title = _norm(row.get("title"))
            tag_name = _norm(row.get("tag_name")) or title
        if not title:
            continue
        key = (seconds, title, tag_name)
        if key in seen:
            continue
        seen.add(key)
        out.append({"seconds": seconds, "title": title, "tag_name": tag_name})
    return out


async def sync_markers(stash, scene: Dict[str, Any], ext_markers: Sequence[Dict[str, Any]], *,
                       label: str, add_tag: bool = False, add_title: bool = False,
                       source_tag: str = "", title_prefix: str = "",
                       skip_existing: bool = False) -> Dict[str, int]:
    """外部标记 → 本地 scene_markers。返回 {created, updated, skipped}。"""
    from .write import ensure_tag_ids

    rows = normalize_markers(ext_markers)
    local = scene.get("scene_markers") or []
    by_second: Dict[int, List[Dict[str, Any]]] = {}
    for row in local:
        by_second.setdefault(int(row.get("seconds") or 0), []).append(row)

    extra_tag_ids: List[str] = []
    if add_tag and source_tag:
        extra_tag_ids = await ensure_tag_ids(stash, [source_tag])

    stats = {"created": 0, "updated": 0, "skipped": 0}
    for row in rows:
        seconds = row["seconds"]
        title = f"{title_prefix}{row['title']}" if add_title else row["title"]
        tag_name = row["tag_name"]
        tag_ids = await ensure_tag_ids(stash, [tag_name])
        if not tag_ids:
            log.info("[scrape] %s 标记 %s 无主标签，跳过", label, title)
            stats["skipped"] += 1
            continue
        primary = tag_ids[0]
        candidates = by_second.get(seconds) or []
        if not candidates:
            await stash.query(MARKER_CREATE, {"input": {
                "scene_id": str(scene.get("id")),
                "seconds": float(seconds),
                "primary_tag_id": primary,
                "title": title,
                **({"tag_ids": extra_tag_ids} if extra_tag_ids else {}),
            }})
            stats["created"] += 1
            continue
        if skip_existing:
            stats["skipped"] += 1
            continue
        same = next((c for c in candidates
                     if _norm(c.get("title")) == title
                     and str((c.get("primary_tag") or {}).get("id") or "") == str(primary)), None)
        if same:
            stats["skipped"] += 1
            continue
        await stash.query(MARKER_UPDATE, {"input": {
            "id": str(candidates[0]["id"]),
            "seconds": float(seconds),
            "primary_tag_id": primary,
            "title": title,
            **({"tag_ids": extra_tag_ids} if extra_tag_ids else {}),
        }})
        stats["updated"] += 1
    return stats


PLACEHOLDER_PREVIEW_BYTES = 2048   # 产物缺失时 Stash 回内置占位 PNG（实测 1199 字节）


def _marker_preview_path(url: str) -> str:
    try:
        return urlparse(url or "").path or ""
    except Exception:  # noqa: BLE001
        return ""


async def marker_previews_missing(stash, scene: Dict[str, Any], *,
                                  concurrency: int = 4) -> int:
    """有标记、但动图预览产物不存在（Stash 回占位图 / 404）的条数。

    只在「这次真的改了标记」时才提交生成任务，漏掉的产物就永远补不上——实测场景
    29764 / 29761：生成 job 提交时还有 16 条标记（tt + TPDB 重复），随后重复标记被删，
    job 处理时那些 marker 已经不在了，剩下 8 条的预览一直是 1199 字节的占位图。
    这里用 Range 只读头部一小段放大判断成本，正常产物几百 KB，占位图 1199 字节。
    """
    markers = [m for m in (scene.get("scene_markers") or [])
               if m.get("id") and m.get("preview")]
    if not markers:
        return 0
    sem = asyncio.Semaphore(max(1, int(concurrency)))

    async def one(marker: Dict[str, Any]) -> int:
        path = _marker_preview_path(str(marker.get("preview") or ""))
        if not path:
            return 0
        async with sem:
            info = await stash.probe(path, limit=4096)
        if not info:                       # 探测失败不算缺（别据此误提交）
            return 0
        if int(info.get("status") or 0) >= 400:
            return 1
        return 1 if int(info.get("length") or 0) <= PLACEHOLDER_PREVIEW_BYTES else 0

    return sum(await asyncio.gather(*(one(m) for m in markers)))


async def generate_marker_assets(stash, scene_id: str, *,
                                 enabled: bool = True) -> str:
    """触发 Stash 生成标记三件套（mp4 流 / 动图预览 / 截图）→ 返回 job id。"""
    if not enabled:
        return ""
    data = await stash.query(GENERATE, {"input": {
        "sceneIDs": [str(scene_id)],
        "markers": True,
        "markerImagePreviews": True,
        "markerScreenshots": True,
        "overwrite": False,
    }})
    return str((data or {}).get("metadataGenerate") or "")


# ── 合集（Group） ───────────────────────────────────────────


async def find_group(stash, *, url: str = "", name: str = "") -> Optional[Dict[str, Any]]:
    criteria: Dict[str, Any] = {}
    if url:
        criteria = {"url": {"value": url, "modifier": "EQUALS"}}
    elif name:
        criteria = {"name": {"value": name, "modifier": "EQUALS"}}
    else:
        return None
    data = await stash.query(FIND_GROUP, {"f": criteria})
    rows = (((data or {}).get("findGroups") or {}).get("groups")) or []
    return rows[0] if rows else None


async def _group_input(stash, movie: Dict[str, Any], *, url: str) -> Dict[str, Any]:
    """把 tt / TPDB 的 movie dict 收敛成 GroupCreateInput（字段名两边不一样）。"""
    name = _norm(movie.get("title") or movie.get("name"))
    inp: Dict[str, Any] = {"name": name}
    if url:
        inp["urls"] = [url]
    synopsis = _norm(movie.get("description") or movie.get("synopsis"))
    if synopsis:
        inp["synopsis"] = synopsis
    if movie.get("director"):
        inp["director"] = _norm(movie["director"])
    date = _norm(movie.get("release_date") or movie.get("date"))
    if date:
        inp["date"] = date
    front = movie.get("image") or movie.get("front_image")
    back = movie.get("back_image")
    if front:
        inp["front_image"] = front
    if back:
        inp["back_image"] = back
    studio_name = movie.get("studio_name") or _tpdb_site_name(movie.get("site"))
    if studio_name:
        from .write import create_or_find_studio
        sid = await create_or_find_studio(stash, {"name": _norm(studio_name)})
        if sid:
            inp["studio_id"] = sid
    return inp


def _tpdb_site_name(site: Any) -> str:
    if isinstance(site, str):
        return site
    if isinstance(site, dict):
        return str(site.get("name") or "")
    return ""


async def apply_movies(stash, scene: Dict[str, Any], movies: Iterable[Dict[str, Any]], *,
                       label: str, url_of, index_of=None,
                       skip_existing: bool = False) -> Dict[str, int]:
    """movies → 本地 Group，并把场景关联上（并集，原有合集保留）。

    `url_of(movie)` 给该集合的规范 URL（找/建都用它，idempotent）；
    `index_of(movie)` 返回本场景在该集合里的序号（tt 有，TPDB 没有）。
    """
    stats = {"created": 0, "updated": 0, "linked": 0}
    current: List[Dict[str, Any]] = []
    seen_ids: set = set()
    for row in scene.get("groups") or []:
        group = row.get("group") or {}
        gid = str(group.get("id") or "")
        if gid:
            seen_ids.add(gid)
            current.append({"group_id": gid, "scene_index": row.get("scene_index")})

    linked: List[Dict[str, Any]] = []
    for movie in movies or []:
        if not isinstance(movie, dict):
            continue
        name = _norm(movie.get("title") or movie.get("name"))
        if not name:
            continue
        url = str(url_of(movie) or "")
        existing = await find_group(stash, url=url) if url else None
        if not existing:
            existing = await find_group(stash, name=name)
        if existing:
            gid = str(existing.get("id"))
            if skip_existing:
                stats["updated"] += 0
            else:
                inp = {"id": gid}
                if url and url not in (existing.get("urls") or []):
                    inp["urls"] = list(existing.get("urls") or []) + [url]
                if not existing.get("synopsis") and movie.get("description"):
                    inp["synopsis"] = _norm(movie["description"])
                if not existing.get("director") and movie.get("director"):
                    inp["director"] = _norm(movie["director"])
                date = _norm(movie.get("release_date") or movie.get("date"))
                if not existing.get("date") and date:
                    inp["date"] = date
                if not existing.get("front_image_path") and (movie.get("image")
                                                             or movie.get("front_image")):
                    inp["front_image"] = movie.get("image") or movie.get("front_image")
                if not existing.get("back_image_path") and movie.get("back_image"):
                    inp["back_image"] = movie["back_image"]
                if len(inp) > 1:
                    await stash.query(GROUP_UPDATE, {"input": inp})
                    stats["updated"] += 1
        else:
            inp = await _group_input(stash, movie, url=url)
            data = await stash.query(GROUP_CREATE, {"input": inp})
            gid = str(((data or {}).get("groupCreate") or {}).get("id") or "")
            if not gid:
                log.warning("[scrape] %s 合集 %s 创建失败", label, name)
                continue
            stats["created"] += 1
            log.info("[scrape] %s 新建合集 %s（id %s）", label, name, gid)
        index = index_of(movie) if index_of else None
        if gid not in seen_ids:
            seen_ids.add(gid)
            linked.append({"group_id": gid, "scene_index": index})
            stats["linked"] += 1
    if not linked:
        return stats
    payload = list(current) + linked
    await stash.query(SCENE_UPDATE, {"input": {"id": str(scene.get("id")), "groups": payload}})
    return stats


def tt_movies_for_scene(tt_scene: Dict[str, Any]) -> List[Dict[str, Any]]:
    """tt movies 里挑出「本场景属于」的那些（其他集数不建）。"""
    tt_id = str(tt_scene.get("scene_id") or "")
    out = []
    for movie in tt_scene.get("movies") or []:
        if not isinstance(movie, dict) or not movie.get("title"):
            continue
        for row in movie.get("scenes") or []:
            if str(row.get("scene_id") or "") == tt_id:
                item = dict(movie)
                item["_scene_index"] = row.get("scene_index")
                out.append(item)
                break
    return out


# ── 编排入口 ────────────────────────────────────────────────


async def sync_scene(stash, settings, scene_id: str, *, progress=None) -> Dict[str, Any]:
    """刮削写库后调用：补章节（标记）+ 合集 + 章节图预览。返回摘要供事件流水。"""
    def note(message: str) -> None:
        if progress:
            progress(message)

    data = await stash.query(SCENE_FOR_EXTRAS, {"id": str(scene_id)})
    scene = (data or {}).get("findScene")
    if not scene:
        return {"error": "scene not found"}
    summary: Dict[str, Any] = {"tt": None, "tpdb": None, "groups": 0, "job": ""}
    changed = False
    http = _Http(settings)
    try:
        tt_scene = None
        tt_wrote = False        # tt 这一轮是否写过库（标记或合集）
        _ep, stashdb_id = _endpoint_of(scene, "stashdb.org")
        if stashdb_id:
            tt_scene = await fetch_tt_scene(http, stashdb_id)
        if tt_scene:
            tt_tag_name = setting_text(settings, "SCRAPE_MARKER_TT_TAG_NAME", "[Timestamp]")
            tt_title_prefix = setting_text(settings, "SCRAPE_MARKER_TT_TITLE_PREFIX",
                                           "[TsTrade] ", strip=False)
            stats = await sync_markers(
                stash, scene, tt_scene.get("markers") or [], label="[tt]",
                add_tag=bool(settings.get("SCRAPE_MARKER_TT_TAG")),
                add_title=bool(settings.get("SCRAPE_MARKER_TT_TITLE")),
                source_tag=tt_tag_name or "[Timestamp]",
                title_prefix=tt_title_prefix or "[TsTrade] ")
            changed = changed or bool(stats["created"] or stats["updated"])
            tt_wrote = bool(stats["created"] or stats["updated"])
            summary["tt"] = stats
            movies = tt_movies_for_scene(tt_scene)
            if movies:
                gstats = await apply_movies(
                    stash, scene, movies, label="[tt]",
                    url_of=lambda m: TT_MOVIE_URL % m.get("id"),
                    index_of=lambda m: m.get("_scene_index"))
                summary["groups"] += gstats["created"] + gstats["linked"]
                tt_wrote = tt_wrote or bool(gstats["created"] or gstats["linked"])
                note(f"合集：tt {len(movies)} 个（新建 {gstats['created']} / 关联 {gstats['linked']}）")
        else:
            note("章节：未命中 timestamp.trade（或场景没有 stashdb id）")

        # tt 刚写进去的标记/合集不在旧快照里。不重读的话：① TPDB 补缺的 skip_existing
        # 把这些秒点当成「本地没有」再建一遍（同一秒两条 → 章节翻倍）；② apply_movies
        # 按旧快照拼 groups 整表替换，会把 tt 刚关联的合集成掉。
        # 口径同 stash-webhook-scanner 的 marker_sync.py（tt 跑完先重拉场景）。
        if tt_wrote:
            fresh = await stash.query(SCENE_FOR_EXTRAS, {"id": str(scene_id)})
            scene = (fresh or {}).get("findScene") or scene

        # TPDB 补缺（skip_existing：tt 已建的秒级标记不覆盖）
        _ep2, tpdb_id = _endpoint_of(scene, "theporndb.net")
        tpdb_scene = None
        if tpdb_id:
            endpoint, key = await tpdb_api_key(stash)
            tpdb_scene = await fetch_tpdb_scene(http, endpoint, key, tpdb_id)
        if tpdb_scene:
            tpdb_tag_name = setting_text(settings, "SCRAPE_MARKER_TPDB_TAG_NAME", "[TPDBMarker]")
            tpdb_title_prefix = setting_text(settings, "SCRAPE_MARKER_TPDB_TITLE_PREFIX",
                                             "[TPDBMarker] ", strip=False)
            stats = await sync_markers(
                stash, scene, tpdb_scene.get("markers") or [], label="[TPDB]",
                add_tag=bool(settings.get("SCRAPE_MARKER_TPDB_TAG")),
                add_title=bool(settings.get("SCRAPE_MARKER_TPDB_TITLE")),
                source_tag=tpdb_tag_name or "[TPDBMarker]",
                title_prefix=tpdb_title_prefix or "[TPDBMarker] ",
                skip_existing=True)
            changed = changed or bool(stats["created"])
            summary["tpdb"] = stats
            movies = [m for m in (tpdb_scene.get("movies") or []) if isinstance(m, dict)]
            if movies:
                gstats = await apply_movies(
                    stash, scene, movies, label="[TPDB]", url_of=lambda m: m.get("url") or "",
                    skip_existing=True)
                summary["groups"] += gstats["created"] + gstats["linked"]
        else:
            note("章节：未命中 ThePornDB API（或场景没有 theporndb id）")

        if settings.get("SCRAPE_MARKER_GENERATE"):
            missing = 0
            if not changed:
                missing = await marker_previews_missing(stash, scene)
                if missing:
                    note(f"章节图预览：{missing} 个标记缺预览，补提交生成")
            if changed or missing:
                summary["job"] = await generate_marker_assets(stash, scene_id, enabled=True)
                note(f"章节图预览：已提交生成任务 {summary['job'] or '（无 id）'}")
        return summary
    finally:
        await http.aclose()
