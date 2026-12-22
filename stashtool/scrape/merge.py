"""多源合并：字段政策表 + 工作室 / 演员 / 标签 / URL / 封面。

输入是 `box.normalize_scraped()` 产出的统一 dict，列表顺序 = 路由顺序（高优先在前）。
单值字段取首个非空；多值字段并集去重。四条特殊政策：
1. 工作室：名称归一归组；场景挂优先级最高源，其余独立落库（`_other_studios`）。
2. 演员：先 URL 交叉引用再名称/别名；同一人合并多值、补两端 stash_ids。
3. 标签：归一后并集（大小写不敏感），顺序按首次出现。
4. 封面：候选全部下载、按真实分辨率取最大（位图优先于 SVG）。
"""
from __future__ import annotations

import asyncio
import base64
import re
import struct
from functools import lru_cache
from typing import Any, Dict, List, Optional, Sequence, Tuple

import httpx

from ..media_rules import setting_tags
from .sources import ScrapeSource

DEFAULT_STUDIO_PRIORITY = ["fansdb", "stashdb", "theporndb"]
STUDIO_PRIORITY = list(DEFAULT_STUDIO_PRIORITY)      # 兼容旧引用；实际读设置
DEFAULT_STUDIO_NAME_PREFIXES = ("fansdb", "theporndb", "stashdb", "javstash")
SINGLE_FIELDS = ("title", "date", "details", "director")
PERFORMER_SCALARS = ("gender", "birthdate", "death_date", "country", "ethnicity",
                     "eye_color", "hair_color", "height", "measurements", "fake_tits",
                     "tattoos", "piercings", "details", "image")

_STUDIO_PREFIX_RE = re.compile(
    r"^(fansdb|theporndb|stashdb|javstash)\s*:\s*", re.I)
# 演员页地址里的 id（stashbox 的 id 是 UUID，javstash 之类可能是短串，所以放宽到 4 位以上）
_PERFORMER_PAGE_RE = re.compile(r"/performers?/([0-9A-Za-z][0-9A-Za-z_-]+)", re.I)


def studio_priority(settings=None) -> List[str]:
    """工作室归属优先级（`SCRAPE_STUDIO_PRIORITY`）；缺省与原顺序一致。"""
    rows = setting_tags(settings, "SCRAPE_STUDIO_PRIORITY", DEFAULT_STUDIO_PRIORITY)
    return [str(row).strip().lower() for row in rows if str(row).strip()]


def studio_prefixes(settings=None) -> Tuple[str, ...]:
    """要剥掉的工作室名前缀：设置项 + 已配置源的 id/名称/域名首段。"""
    rows = setting_tags(settings, "SCRAPE_STUDIO_NAME_PREFIXES",
                        DEFAULT_STUDIO_NAME_PREFIXES)
    out: List[str] = [str(row).strip().lower() for row in rows if str(row).strip()]
    if settings is not None:
        try:
            from .sources import load_sources
            for src in load_sources(settings):
                extra = [src.id, src.name, (src.domain or "").split(".")[0]]
                for value in extra:
                    text = str(value or "").strip().lower()
                    if len(text) >= 2 and text not in out:
                        out.append(text)
        except Exception:  # noqa: BLE001 —— 读源配置失败仍用默认前缀
            pass
    return tuple(out)


@lru_cache(maxsize=64)
def _prefix_re(prefixes: Tuple[str, ...]) -> re.Pattern:
    body = "|".join(re.escape(p) for p in prefixes if p)
    if not body:
        return _STUDIO_PREFIX_RE
    return re.compile(rf"^(?:{body})\s*:\s*", re.I)


def norm_studio_name(name: str, prefixes: Optional[Sequence[str]] = None) -> str:
    value = re.sub(r"\s+", " ", (name or "").strip().lower())
    if prefixes is None:
        return _STUDIO_PREFIX_RE.sub("", value)
    keys = tuple(str(p).strip().lower() for p in prefixes if str(p).strip())
    if not keys:
        return value
    return _prefix_re(keys).sub("", value)


def _studio_rank(source: ScrapeSource, route_index: int,
                 priority: Optional[Sequence[str]] = None) -> Tuple[int, int]:
    order = list(priority) if priority is not None else list(DEFAULT_STUDIO_PRIORITY)
    try:
        return order.index(source.id), route_index
    except ValueError:
        return len(order), route_index


def _merge_urls(*groups: Sequence[str]) -> List[str]:
    out: List[str] = []
    for group in groups:
        for url in group or []:
            url = str(url or "").strip()
            if url and url not in out:
                out.append(url)
    return out


def _merge_aliases(*groups: Sequence[str]) -> List[str]:
    out: List[str] = []
    seen: set[str] = set()
    for group in groups:
        for alias in group or []:
            alias = str(alias or "").strip()
            key = alias.lower()
            if alias and key not in seen:
                seen.add(key)
                out.append(alias)
    return out


def _performer_names(performer: Dict[str, Any]) -> set:
    """名称 + 别名（小写），用于「同一人」的最后一级判定。"""
    names = {(performer.get("name") or "").strip().lower()}
    names |= {a.strip().lower() for a in (performer.get("aliases") or [])}
    names.discard("")
    return names


def _performer_page_ids(performer: Dict[str, Any]) -> set:
    """演员 urls 里出现的「演员页 id」（`/performers/<id>`，任意域名）。

    scanner 的教训（`box.py::_performer_ids_from_urls`）：不能只看域名出现——stashdb 的
    演员 urls 常混着 theporndb 的任意链接，按域名判会把不相干的人配到一起。
    """
    ids = set()
    for url in (performer.get("urls") or []):
        match = _PERFORMER_PAGE_RE.search(str(url))
        if match:
            ids.add(match.group(1).strip().lower())
    return ids


def _same_performer(a: Dict[str, Any], b: Dict[str, Any]) -> bool:
    """判同一个演员：演员页 id ↔ remote_site_id 精确比对 → 演员页 id 交集 → 名称/别名交集。

    早先是「两侧 urls 集合有交集就算同一人」，同一个经纪公司 twitter、同一个 OnlyFans
    落地页会把两个演员并成一条（合并后两人的 stash_ids/图片/别名全挂到同一人身上）。
    """
    ids_a, ids_b = _performer_page_ids(a), _performer_page_ids(b)
    site_a = str(a.get("remote_site_id") or "").strip().lower()
    site_b = str(b.get("remote_site_id") or "").strip().lower()
    if site_a and site_a in ids_b:
        return True
    if site_b and site_b in ids_a:
        return True
    if ids_a & ids_b:
        return True
    names_a = _performer_names(a)
    names_b = _performer_names(b)
    return bool(names_a & names_b)


def _merge_performer(main: Dict[str, Any], extra: Dict[str, Any],
                     main_src: ScrapeSource, extra_src: ScrapeSource) -> Dict[str, Any]:
    out = dict(main)
    out["urls"] = _merge_urls(main.get("urls") or [], extra.get("urls") or [])
    out["aliases"] = _merge_aliases(main.get("aliases") or [], extra.get("aliases") or [])
    out["images"] = _merge_urls(main.get("images") or [], extra.get("images") or [])
    for key in PERFORMER_SCALARS:
        if not out.get(key) and extra.get(key):
            out[key] = extra[key]
    stash_ids = list(main.get("_stash_ids") or [])
    known = {(row.get("endpoint"), row.get("stash_id")) for row in stash_ids}
    endpoints = {row.get("endpoint") for row in stash_ids}
    for row in (extra.get("_stash_ids") or []):
        key = (row.get("endpoint"), row.get("stash_id"))
        # 同一端点只保留一个 id（同一源不会给出同一演员的两条记录）
        if key not in known and row.get("endpoint") not in endpoints:
            known.add(key)
            endpoints.add(row.get("endpoint"))
            stash_ids.append(row)
    out["_stash_ids"] = stash_ids
    out["_sources"] = _merge_urls(main.get("_sources") or [], extra.get("_sources") or [])
    return out


def _merge_performers(items: List[Tuple[ScrapeSource, Dict[str, Any]]]) -> List[Dict[str, Any]]:
    merged: List[Dict[str, Any]] = []
    owners: List[ScrapeSource] = []
    for src, data in items:
        for performer in data.get("performers") or []:
            candidate = dict(performer)
            candidate["_stash_ids"] = [
                {"endpoint": src.endpoint, "stash_id": candidate.get("remote_site_id")}
            ] if candidate.get("remote_site_id") else []
            candidate["_sources"] = [src.id]
            hit = next((i for i, row in enumerate(merged) if _same_performer(row, candidate)), None)
            if hit is None:
                merged.append(candidate)
                owners.append(src)
            else:
                merged[hit] = _merge_performer(merged[hit], candidate, owners[hit], src)
    return merged


def _merge_studio_group(rows: List[Dict[str, Any]], srcs: List[ScrapeSource]) -> Dict[str, Any]:
    main = rows[0]
    out = {
        "name": main.get("name") or "",
        "urls": _merge_urls(*(r.get("urls") or [] for r in rows)),
        "aliases": _merge_aliases(*(r.get("aliases") or [] for r in rows)),
        "details": main.get("details") or "",
        "remote_site_id": main.get("remote_site_id") or "",
        "parent": main.get("parent"),
        "stash_ids": [{"endpoint": src.endpoint, "stash_id": r.get("remote_site_id")}
                      for src, r in zip(srcs, rows) if r.get("remote_site_id")],
        "sources": [s.id for s in srcs],
    }
    return out


def merge_studios(items: List[Tuple[ScrapeSource, Dict[str, Any]]], settings=None
                  ) -> Tuple[Optional[Dict[str, Any]], List[Dict[str, Any]]]:
    groups: Dict[str, Dict[str, Any]] = {}
    priority = studio_priority(settings) if settings is not None else list(DEFAULT_STUDIO_PRIORITY)
    prefixes = studio_prefixes(settings) if settings is not None else None
    for route_index, (src, data) in enumerate(items):
        studio = data.get("studio")
        if not studio or not studio.get("name"):
            continue
        key = norm_studio_name(studio["name"], prefixes)
        bucket = groups.setdefault(key, {"rows": [], "srcs": [], "rank": None})
        bucket["rows"].append(studio)
        bucket["srcs"].append(src)
        rank = _studio_rank(src, route_index, priority)
        if bucket["rank"] is None or rank < bucket["rank"]:
            bucket["rank"] = rank
    if not groups:
        return None, []
    ordered = sorted(groups.values(), key=lambda b: b["rank"])
    main = _merge_studio_group(ordered[0]["rows"], ordered[0]["srcs"])
    others = [_merge_studio_group(b["rows"], b["srcs"]) for b in ordered[1:]]
    return main, others


def merge_tags(items: List[Tuple[ScrapeSource, Dict[str, Any]]]) -> List[str]:
    out: List[str] = []
    seen: set[str] = set()
    for _src, data in items:
        for name in data.get("tags") or []:
            label = str(name or "").strip()
            key = label.lower()
            if label and key not in seen:
                seen.add(key)
                out.append(label)
    return out


def merge_all(items: List[Tuple[ScrapeSource, Dict[str, Any]]], settings=None
              ) -> Dict[str, Any]:
    """按路由顺序合并；返回可直接交给 `write.write_scene` 的 dict。"""
    if not items:
        raise ValueError("没有可合并的源数据")
    merged: Dict[str, Any] = {}
    for field in SINGLE_FIELDS:
        merged[field] = next((data.get(field) for _src, data in items if data.get(field)), "")
    merged["urls"] = _merge_urls(*(data.get("urls") or [] for _src, data in items))
    stash_ids: List[Dict[str, str]] = []
    known: set[Tuple[str, str]] = set()
    for _src, data in items:
        for row in (data.get("stash_ids") or []):
            key = (row.get("endpoint"), row.get("stash_id"))
            if all(key) and key not in known:
                known.add(key)
                stash_ids.append({"endpoint": key[0], "stash_id": key[1]})
    merged["stash_ids"] = stash_ids
    studio, others = merge_studios(items, settings=settings)
    merged["studio"] = studio
    merged["_other_studios"] = others
    merged["performers"] = _merge_performers(items)
    merged["tags"] = merge_tags(items)
    # 封面候选：按路由顺序（高优先在前），去重
    images: List[str] = []
    for _src, data in items:
        if data.get("image") and data["image"] not in images:
            images.append(data["image"])
    merged["image_candidates"] = images
    merged["sources_used"] = [src.id for src, _data in items]
    merged["source_names"] = [src.name for src, _data in items]
    # 欧美场景不写 code（stash-box 的 code 是 UUID）
    merged.pop("code", None)
    return merged


# ── 封面：取分辨率最大的位图 ────────────────────────────────


def image_size(data: bytes, content_type: str = "") -> Tuple[int, int, str]:
    """解析图片宽高；返回 (w, h, kind)。SVG 无固有分辨率（记 0×0，排在位图之后）。"""
    ct = (content_type or "").lower()
    if data[:4] == b"\x89PNG" and len(data) >= 24:
        width, height = struct.unpack(">II", data[16:24])
        return int(width), int(height), "png"
    if data[:6] in (b"GIF87a", b"GIF89a") and len(data) >= 10:
        width, height = struct.unpack("<HH", data[6:10])
        return int(width), int(height), "gif"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP" and len(data) >= 30:
        chunk = data[12:16]
        if chunk == b"VP8X" and len(data) >= 30:
            width = 1 + int.from_bytes(data[24:27], "little")
            height = 1 + int.from_bytes(data[27:30], "little")
            return width, height, "webp"
        if chunk == b"VP8 " and len(data) >= 30:
            width = struct.unpack("<H", data[26:28])[0] & 0x3FFF
            height = struct.unpack("<H", data[28:30])[0] & 0x3FFF
            return width, height, "webp"
    if data[:2] == b"\xff\xd8":
        i = 2
        while i + 9 < len(data):
            if data[i] != 0xFF:
                i += 1
                continue
            marker = data[i + 1]
            if marker in (0xD8, 0xD9):
                i += 2
                continue
            length = struct.unpack(">H", data[i + 2:i + 4])[0]
            if marker in (0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7, 0xC9, 0xCA, 0xCB):
                height = struct.unpack(">H", data[i + 5:i + 7])[0]
                width = struct.unpack(">H", data[i + 7:i + 9])[0]
                return int(width), int(height), "jpeg"
            i += 2 + max(2, length)
    if b"<svg" in data[:400].lower():
        return 0, 0, "svg"
    return 0, 0, ct.split("/")[-1] or "unknown"


def _decode_data_uri(url: str) -> Optional[Dict[str, Any]]:
    """`data:image/jpeg;base64,…`：Stash 的 scrapeSingleScene 返回的 image 就是这种形态。"""
    if not url.startswith("data:"):
        return None
    try:
        header, _, payload = url[5:].partition(",")
        content_type = header.split(";")[0] or "application/octet-stream"
        if ";base64" not in header:
            return None
        body = base64.b64decode(payload)
        width, height, kind = image_size(body, content_type)
        return {"url": url, "body": body, "content_type": content_type,
                "width": width, "height": height, "kind": kind}
    except Exception:  # noqa: BLE001
        return None


async def download(http: httpx.AsyncClient, url: str, *, limit: int = 12 * 1024 * 1024) -> Optional[Dict[str, Any]]:
    inline = _decode_data_uri(url)
    if inline is not None:
        return inline
    try:
        resp = await http.get(url)
        if resp.status_code >= 400:
            return None
        body = resp.content[:limit]
        width, height, kind = image_size(body, resp.headers.get("content-type", ""))
        return {"url": url, "body": body, "content_type": resp.headers.get("content-type", ""),
                "width": width, "height": height, "kind": kind}
    except Exception:  # noqa: BLE001
        return None


async def pick_best_image(http: httpx.AsyncClient, urls: Sequence[str]) -> Optional[Dict[str, Any]]:
    """并发下载全部候选，位图优先、面积最大者胜；SVG 只在没有位图时兜底。"""
    candidates = [u for u in urls if u]
    if not candidates:
        return None
    rows = [r for r in await asyncio.gather(*(download(http, u) for u in candidates)) if r]
    if not rows:
        return None
    bitmaps = [r for r in rows if r["kind"] != "svg"]
    pool = bitmaps or rows
    return max(pool, key=lambda r: (r["width"] * r["height"], len(r["body"])))
