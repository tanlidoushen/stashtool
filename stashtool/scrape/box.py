"""刮削链的取数层：场景快照、指纹查库、`scrapeSingleScene` 拉全量、时长校验。

Stash v0.32 实测口径（docs/96 §1.4）：
- source 入参类型是 `ScraperSourceInput`（v0.31 是 `ScrapeSourceInput`）；
- `ScrapedScene.urls` 是 `[String]`（v0.31 是 `[{url}]`）。
两条都在 `QUERY_SHAPES` 里，门禁会拿着它跟真实 schema 对一遍。
"""
from __future__ import annotations

import asyncio
import logging
from typing import Any, Dict, Dict as TDict, List, Optional, Tuple

import httpx

from ..media_rules import setting_int
from .sources import ScrapeSource

log = logging.getLogger("stashtool.scrape.box")

# 判「已刮」的元数据字段（设置 `SCRAPE_SKIP_SCRAPED_FIELDS`；默认与原判据一致）
DEFAULT_SKIP_FIELDS = ("title", "studio", "performers")
# 时长校验容差（设置 `SCRAPE_DURATION_TOLERANCE_PERCENT` / `SCRAPE_DURATION_MIN_DIFF_SEC`）
DEFAULT_DURATION_TOLERANCE = 0.15
DEFAULT_DURATION_MIN_SEC = 120.0

QUERY_SHAPES = {
    "fetch_full": "ScraperSourceInput",
    "urls_scalar": True,
}

SCENE_SNAPSHOT = """
query($id: ID!) {
  findScene(id: $id) {
    id title code date details organized
    studio { id name }
    stash_ids { endpoint stash_id }
    tags { id name aliases }
    performers { id name }
    files { path size duration fingerprints { type value } }
  }
}
"""

SCENE_BY_PATH = """
query($path: String!) {
  findScenes(scene_filter: {path: {value: $path, modifier: EQUALS}}, filter: {per_page: 5}) {
    count
    scenes {
      id title code date details organized
      studio { id name }
      stash_ids { endpoint stash_id }
      tags { id name aliases }
      performers { id name }
      files { path size duration fingerprints { type value } }
    }
  }
}
"""

FETCH_FULL = """
query($source: ScraperSourceInput!, $input: ScrapeSingleSceneInput!) {
  scrapeSingleScene(source: $source, input: $input) {
    title code date details director image
    urls remote_site_id
    studio {
      name remote_site_id urls aliases details
      parent { name remote_site_id }
    }
    performers {
      name gender urls aliases images image
      birthdate death_date country ethnicity eye_color hair_color height
      measurements fake_tits tattoos piercings details remote_site_id
    }
    tags { name alias_list remote_site_id }
  }
}
"""

FINGERPRINT_SEARCH = """
query($fp: [[FingerprintQueryInput!]!]!) {
  findScenesBySceneFingerprints(fingerprints: $fp) { id title duration }
}
"""

SOURCE_DURATION = "query($id: ID!) { findScene(id: $id) { id duration } }"


# ── 场景快照 ─────────────────────────────────────────────


def _scene_row(row: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    if not row:
        return None
    files = row.get("files") or []
    durations = [float(f.get("duration") or 0) for f in files if f.get("duration")]
    fingerprints: Dict[str, str] = {}
    for f in files:
        for fp in (f.get("fingerprints") or []):
            kind = str(fp.get("type") or "").lower()
            value = str(fp.get("value") or "")
            if kind and value and kind not in fingerprints:
                fingerprints[kind] = value
    return {
        "id": str(row.get("id")),
        "title": row.get("title") or "",
        "code": row.get("code") or "",
        "date": row.get("date") or "",
        "details": row.get("details") or "",
        "organized": bool(row.get("organized")),
        "studio": row.get("studio"),
        "stash_ids": row.get("stash_ids") or [],
        "tags": row.get("tags") or [],
        "performers": row.get("performers") or [],
        "files": files,
        "path": (files[0].get("path") if files else ""),
        "size": max([int(f.get("size") or 0) for f in files] or [0]),
        "duration": max(durations) if durations else None,
        "fingerprints": fingerprints,
    }


def looks_scraped(scene: Optional[Dict[str, Any]], fields: Optional[List[str]] = None) -> bool:
    """`有 stash_id` 是否真的等于「已刮干净」。

    实测存在「有 stash_id 但标题/工作室/演员全空」的残条（别的链路写过 stash_id、或上次
    写库前半途中断），这类条如果按 `already_scraped` 跳过就永远停在空壳状态。
    判定用**元数据**而不是 stash_id：配置的字段（默认 title / studio / performers）全空
    → 当作未刮，继续走完整刮削。字段清单在 `SCRAPE_SKIP_SCRAPED_FIELDS`。
    """
    if not scene:
        return False
    wanted = [str(f).strip().lower() for f in (fields or DEFAULT_SKIP_FIELDS) if str(f).strip()]
    if not wanted:
        wanted = list(DEFAULT_SKIP_FIELDS)
    for field in wanted:
        if field == "title":
            if str(scene.get("title") or "").strip():
                return True
        elif field == "studio":
            studio = scene.get("studio") or {}
            if studio.get("id") or studio.get("name"):
                return True
        elif field == "performers":
            if scene.get("performers"):
                return True
        elif field == "tags":
            if scene.get("tags"):
                return True
        elif str(scene.get(field) or "").strip():
            return True
    return False


async def scene_snapshot(stash, scene_id: str) -> Optional[Dict[str, Any]]:
    data = await stash.query(SCENE_SNAPSHOT, {"id": str(scene_id)})
    return _scene_row((data or {}).get("findScene"))


async def find_scene_by_path(stash, path: str) -> Optional[Dict[str, Any]]:
    data = await stash.query(SCENE_BY_PATH, {"path": path})
    rows = (((data or {}).get("findScenes") or {}).get("scenes") or [])
    return _scene_row(rows[0]) if rows else None


async def scenes_by_path_prefix(stash, prefix: str, *, only_unscraped: bool = True,
                                limit: int = 200, page: int = 1) -> Tuple[int, List[Dict[str, Any]]]:
    """目录下场景（补刮预览/入队用）。只取 id/title/path，不做全量快照。"""
    flt: Dict[str, Any] = {"path": {"value": prefix, "modifier": "INCLUDES"}}
    if only_unscraped:
        flt["stash_id_endpoint"] = {"modifier": "IS_NULL"}
    query = """
    query($f: SceneFilterType, $p: Int, $n: Int) {
      findScenes(scene_filter: $f, filter: {per_page: $n, page: $p, sort: "created_at", direction: DESC}) {
        count
        scenes { id title files { path } }
      }
    }
    """
    data = await stash.query(query, {"f": flt, "p": max(1, int(page)), "n": max(1, int(limit))})
    payload = (data or {}).get("findScenes") or {}
    rows = [{"id": str(s.get("id")), "title": s.get("title") or "",
             "path": ((s.get("files") or [{}])[0] or {}).get("path") or ""}
            for s in (payload.get("scenes") or [])]
    return int(payload.get("count") or 0), rows


# ── 指纹 ─────────────────────────────────────────────


def fingerprint_groups(fingerprints: Dict[str, str]) -> List[List[Dict[str, str]]]:
    groups = []
    for algo in ("OSHASH", "PHASH"):
        value = fingerprints.get(algo.lower())
        if value:
            groups.append([{"algorithm": algo, "hash": value}])
    return groups


class SourceQueryError(RuntimeError):
    """指纹/时长等外网查询本身失败（网络、超时）——区别于「查到了但没有命中」。"""


async def fingerprint_candidates(http: httpx.AsyncClient, source: ScrapeSource, key: str,
                                 fingerprints: Dict[str, str],
                                 limit: int = 3) -> List[Dict[str, Any]]:
    """指纹查询的**全部候选**（顺序即站点的相似度排序，带 title/duration）。

    同一部片在 stash-box 上常有多个「指纹相近」的邻居（同系列、同构图），
    `findScenesBySceneFingerprints` 一次就给一串 —— 只取第一个会挑错片。
    """
    groups = fingerprint_groups(fingerprints)
    if not groups or not key:
        return []
    try:
        resp = await http.post(source.endpoint,
                               json={"query": FINGERPRINT_SEARCH,
                                     "variables": {"fp": groups}},
                               headers={"ApiKey": key})
    except Exception as exc:  # noqa: BLE001 —— 抛给 fingerprint_hits 汇总：全源失败不能当「未命中」
        log.warning("[scrape] %s 指纹查询失败：%s", source.name, exc)
        raise SourceQueryError(f"{source.name}: {type(exc).__name__} {str(exc)[:80]}") from exc
    status = int(getattr(resp, "status_code", 200) or 200)
    if status >= 400:
        log.warning("[scrape] %s 指纹查询 HTTP %s", source.name, status)
        raise SourceQueryError(f"{source.name}: HTTP {status}")
    try:
        payload = resp.json()
    except ValueError as exc:
        raise SourceQueryError(f"{source.name}: 响应不是 JSON") from exc
    if isinstance(payload, dict) and payload.get("errors"):
        # 鉴权失效/限流/查询报错：代码上曾经当「未命中」返回 []，任务会落永久 skipped
        log.warning("[scrape] %s 指纹查询报错：%s", source.name, str(payload["errors"])[:200])
        raise SourceQueryError(f"{source.name}: {str(payload['errors'])[:160]}")
    if not isinstance(payload, dict):
        raise SourceQueryError(f"{source.name}: 响应格式不对")
    rows = (payload.get("data") or {}).get("findScenesBySceneFingerprints") or []
    out: List[Dict[str, Any]] = []
    for group in rows:
        for row in group or []:
            if not isinstance(row, dict) or not row.get("id"):
                continue
            rid = str(row["id"])
            if any(c["id"] == rid for c in out):
                continue
            duration = row.get("duration")
            out.append({"id": rid, "title": str(row.get("title") or ""),
                        "duration": float(duration) if duration else None})
            if len(out) >= max(1, int(limit)):
                return out
    return out


async def fingerprint_search(http: httpx.AsyncClient, source: ScrapeSource, key: str,
                             fingerprints: Dict[str, str], *,
                             local_duration: Optional[float] = None,
                             duration_check: bool = True,
                             tolerance: float = DEFAULT_DURATION_TOLERANCE,
                             min_sec: float = DEFAULT_DURATION_MIN_SEC) -> Optional[str]:
    """指纹 → 远端场景 id。

    多候选时**按时长挑真身**：实测同一文件在 stashdb 命中两片
    （`287e4da9` Wild Girls Night 3079s / `37028ff9` Girls Night 3929s，
    本地 3929s），取第一个就把元数据写成了另一部片。时长全不符时仍回落到
    第一个，交给后面的 `prune_by_duration` 照旧剔除。
    """
    candidates = await fingerprint_candidates(http, source, key, fingerprints)
    if not candidates:
        return None
    first = candidates[0]["id"]
    if duration_check and local_duration and len(candidates) > 1:
        for cand in candidates:
            if cand["duration"] is None:
                continue
            if not duration_mismatch(local_duration, cand["duration"],
                                     tolerance=tolerance, min_sec=min_sec):
                if cand["id"] != first:
                    log.info("[scrape] %s 指纹 %d 个候选 → 按时长选中 %s（%s）",
                             source.name, len(candidates), cand["id"], cand["title"])
                return cand["id"]
        log.info("[scrape] %s 指纹 %d 个候选时长都不符，回落第一个", source.name, len(candidates))
    return first


async def fingerprint_hits(http: httpx.AsyncClient, sources: List[ScrapeSource],
                           boxes: Dict[str, str], fingerprints: Dict[str, str],
                           concurrency: int = 3, *,
                           local_duration: Optional[float] = None,
                           duration_check: bool = True,
                           tolerance: float = DEFAULT_DURATION_TOLERANCE,
                           min_sec: float = DEFAULT_DURATION_MIN_SEC) -> Dict[str, str]:
    """各源并发查指纹，返回 {源 id: stash_id}（只保留命中）。"""
    if not fingerprints:
        return {}
    sem = asyncio.Semaphore(max(1, int(concurrency or 3)))

    async def one(src: ScrapeSource):
        key = boxes.get(src.normalized, "")
        if not src.fingerprint or not key:
            return src.id, None
        async with sem:
            sid = await fingerprint_search(http, src, key, fingerprints,
                                           local_duration=local_duration,
                                           duration_check=duration_check,
                                           tolerance=tolerance, min_sec=min_sec)
        return src.id, sid

    results = await asyncio.gather(*(one(s) for s in sources), return_exceptions=True)
    hits: Dict[str, str] = {}
    errors: List[str] = []
    attempted = 0
    for src, item in zip(sources, results):
        if boxes.get(src.normalized, "") and src.fingerprint:
            attempted += 1
        if isinstance(item, BaseException):
            # 单源网络失败不拖死别的源；但如果**所有源都失败**，那不是「未命中」，
            # 必须抛出（让任务 retry，而不是落一个永久 skipped 的假结论）
            errors.append(str(item)[:100])
            log.warning("[scrape] 指纹任务异常：%s", item)
            continue
        sid, value = item
        if value:
            hits[sid] = value
    if attempted and len(errors) == attempted:
        raise SourceQueryError("所有源指纹查询失败：" + "；".join(errors))
    return hits


# ── 拉全量 ─────────────────────────────────────────────


def normalized_urls(value: Any) -> List[str]:
    """兼容 `[String]` 与 `[{url}]`（两个 Stash 版本都见过）。"""
    out: List[str] = []
    for item in value or []:
        if isinstance(item, str):
            url = item
        elif isinstance(item, dict):
            url = str(item.get("url") or "")
        else:
            url = ""
        url = url.strip()
        if url and url not in out:
            out.append(url)
    return out


def _split_aliases(value: Any) -> List[str]:
    if isinstance(value, list):
        return [str(v).strip() for v in value if str(v).strip()]
    text = str(value or "")
    return [part.strip() for part in text.replace(";", ",").split(",") if part.strip()]


def _performer(row: Dict[str, Any]) -> Dict[str, Any]:
    out = {
        "name": row.get("name") or "",
        "gender": row.get("gender"),
        "urls": normalized_urls(row.get("urls")),
        "aliases": _split_aliases(row.get("aliases")),
        "images": normalized_urls(row.get("images")),
        "image": row.get("image") or "",
        "remote_site_id": row.get("remote_site_id") or "",
    }
    for key in ("birthdate", "death_date", "country", "ethnicity", "eye_color",
                "height", "measurements", "fake_tits", "tattoos", "piercings", "details"):
        if row.get(key):
            out[key] = row[key]
    return out


def _studio(row: Dict[str, Any]) -> Dict[str, Any]:
    parent = row.get("parent") or {}
    return {
        "name": row.get("name") or "",
        "urls": normalized_urls(row.get("urls")),
        "aliases": _split_aliases(row.get("aliases")),
        "details": row.get("details") or "",
        "remote_site_id": row.get("remote_site_id") or "",
        "parent": ({"name": parent.get("name") or "",
                    "remote_site_id": parent.get("remote_site_id") or ""}
                   if parent.get("name") else None),
    }


def normalize_scraped(row: Dict[str, Any], source: ScrapeSource) -> Dict[str, Any]:
    tags = []
    for tag in row.get("tags") or []:
        name = str(tag.get("name") if isinstance(tag, dict) else tag).strip()
        if name and name not in tags:
            tags.append(name)
    return {
        "title": row.get("title") or "",
        "code": row.get("code") or "",
        "date": row.get("date") or "",
        "details": row.get("details") or "",
        "director": row.get("director") or "",
        "image": row.get("image") or "",
        "urls": normalized_urls(row.get("urls")),
        "remote_site_id": row.get("remote_site_id") or "",
        "stash_ids": [{"endpoint": source.endpoint, "stash_id": row.get("remote_site_id")}]
        if row.get("remote_site_id") else [],
        "studio": _studio(row.get("studio") or {}) if row.get("studio") else None,
        "performers": [_performer(p) for p in (row.get("performers") or []) if p.get("name")],
        "tags": tags,
        "source": source.id,
        "source_name": source.name,
    }


async def fetch_full(stash, source: ScrapeSource, remote_id: str,
                     scene_id: str) -> Optional[Dict[str, Any]]:
    """用 stash_id 从 Stash 的 `scrapeSingleScene` 拉全量（统一 ScrapedScene 形状）。"""
    variables = {
        "source": {"stash_box_endpoint": source.endpoint},
        "input": {"scene_id": str(scene_id), "scene_input": {"remote_site_id": remote_id}},
    }
    try:
        # scrapeSingleScene 要 Stash 出外网拉全量（含封面 base64），实测可到 60s+；
        # 默认 30s 会把慢源判成「拉不到任何全量数据」（2026-12-15 实测 29951/29920 连败三次）
        data = await stash.query(FETCH_FULL, variables, timeout=120)
    except Exception as exc:  # noqa: BLE001
        log.warning("[scrape] %s 全量拉取失败：%s", source.name, exc)
        return None
    rows = (data or {}).get("scrapeSingleScene")
    if not rows:
        return None
    rows = rows if isinstance(rows, list) else [rows]
    # Stash 会把这个场景「指纹相近」的场景一起返回，顺序不保证指定的那条在前
    # （实测请求 37028ff9 返回 [287e4da9, 37028ff9]）——必须按 remote_site_id 认，
    # 否则整条元数据写成了另一部片。
    row = next((r for r in rows
                if isinstance(r, dict) and str(r.get("remote_site_id") or "") == str(remote_id)),
               None)
    if row is None:
        row = rows[0] if isinstance(rows[0], dict) else None
    if not isinstance(row, dict):
        return None
    return normalize_scraped(row, source)


async def fetch_all(stash, sources: List[ScrapeSource], hits: Dict[str, str],
                    scene_id: str, concurrency: int = 3) -> Dict[str, Dict[str, Any]]:
    sem = asyncio.Semaphore(max(1, int(concurrency or 3)))

    async def one(src: ScrapeSource):
        remote_id = hits.get(src.id)
        if not remote_id:
            return src.id, None
        async with sem:
            return src.id, await fetch_full(stash, src, remote_id, scene_id)

    out: Dict[str, Dict[str, Any]] = {}
    for src_id, data in await asyncio.gather(*(one(s) for s in sources)):
        if data:
            out[src_id] = data
    return out


# ── 时长校验 ─────────────────────────────────────────────


async def source_duration(http: httpx.AsyncClient, source: ScrapeSource, key: str,
                          remote_id: str) -> Optional[float]:
    if not key:
        return None
    try:
        resp = await http.post(source.endpoint,
                               json={"query": SOURCE_DURATION, "variables": {"id": remote_id}},
                               headers={"ApiKey": key})
        row = ((resp.json().get("data") or {}).get("findScene") or {})
        value = row.get("duration")
        return float(value) if value else None
    except Exception as exc:  # noqa: BLE001
        log.warning("[scrape] %s 时长查询失败：%s", source.name, exc)
        return None


def duration_rule(settings=None) -> Tuple[float, float]:
    """时长校验容差：`(百分比容差, 最小绝对偏差秒)`，缺省与原口径一致。"""
    percent = setting_int(settings, "SCRAPE_DURATION_TOLERANCE_PERCENT", 15, 0, 100)
    min_sec = setting_int(settings, "SCRAPE_DURATION_MIN_DIFF_SEC", 120, 0, 86400)
    return percent / 100.0, float(min_sec)


def duration_mismatch(local: Optional[float], candidate: Optional[float],
                      tolerance: float = DEFAULT_DURATION_TOLERANCE,
                      min_sec: float = DEFAULT_DURATION_MIN_SEC) -> bool:
    if not local or not candidate:
        return False
    return abs(candidate - local) > max(float(min_sec), float(tolerance) * local)


async def prune_by_duration(http: httpx.AsyncClient, sources: List[ScrapeSource],
                            boxes: Dict[str, str], local: Optional[float],
                            hits: Dict[str, str], scraped: TDict[str, Dict[str, Any]],
                            *, enabled: bool = True,
                            tolerance: float = DEFAULT_DURATION_TOLERANCE,
                            min_sec: float = DEFAULT_DURATION_MIN_SEC,
                            concurrency: int = 3) -> Tuple[TDict[str, str], TDict[str, Dict[str, Any]], str]:
    """多源命中时按本地时长剔除明显不符的源；返回 (hits, scraped, 事件文案)。"""
    if not enabled or len(hits) <= 1 or not local:
        return hits, scraped, ""
    sem = asyncio.Semaphore(max(1, int(concurrency or 3)))

    async def one(src: ScrapeSource):
        async with sem:
            return src.id, await source_duration(http, src, boxes.get(src.normalized, ""),
                                                 hits.get(src.id, ""))

    durations = dict(await asyncio.gather(*(one(s) for s in sources)))
    kept_hits: Dict[str, str] = {}
    kept_data: Dict[str, Dict[str, Any]] = {}
    parts: List[str] = []
    dropped: List[str] = []
    for src in sources:
        sid = hits.get(src.id)
        if not sid or src.id not in scraped:
            # 命中但全量拉取失败（慢源/临时错误）的源不进时长校验：它没有数据可留，
            # 硬取 scraped[src.id] 会 KeyError 把整条任务判失败（2026-12-15 实测 29951）
            continue
        candidate = durations.get(src.id)
        if candidate is None:
            kept_hits[src.id] = sid
            kept_data[src.id] = scraped[src.id]
            parts.append(f"{src.name}=?跳过")
            continue
        if duration_mismatch(local, candidate, tolerance=tolerance, min_sec=min_sec):
            dropped.append(src.id)
            parts.append(f"{src.name}={candidate:.0f}s✗")
            continue
        kept_hits[src.id] = sid
        kept_data[src.id] = scraped[src.id]
        parts.append(f"{src.name}={candidate:.0f}s✓")
    detail = f"本地={local:.0f}s｜" + " ".join(parts)
    if not dropped:
        detail += "（无剔除）"
    return kept_hits, kept_data, detail
