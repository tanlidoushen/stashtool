"""场景详情页的数据层（docs/90 §19）。

`detail(sid)`：`findScene` 一次取全 + 枚举/时长本地化，字段够渲染一页只读详情
（标题 / 日期 / 时长 / 工作室 / 演员 / 标签 / 剧照 / 简介 / 外链 / 指纹）。
标签中文名优先取本地 Stash 标签映射主名（`TagIndex.name_for_stashdb_id`），
没有映射才回落上游标签别名里的 CJK 字串。写操作（编辑、投票、合并）一律不做，
页面底部给外链回 StashDB 原站。

缓存：进程内 TTL 10 分钟；`POST /admin/api/stashdb/cache/clear` 会调 `invalidate()`。
"""
from __future__ import annotations

import asyncio
import logging
import re
from typing import Any, Dict, List
from urllib.parse import urlsplit

from . import labels, queries
from .client import StashDBError
from .performer import TTLStore
from .window import age_at_scene as _age_at_scene

log = logging.getLogger("stashtool.stashdb.scene")

DETAIL_TTL = 10 * 60

_CJK_RE = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff]")


def age_at_scene_age(birth: Any, scene: Any) -> int:
    """拍摄时年龄；算不出返回 0（前端据此不显示年龄，与卡片「无年龄」一致）。"""
    age = _age_at_scene(birth, scene)
    return age if age >= 0 else 0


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


def duration_text(seconds: Any) -> str:
    """秒 → `34:31` / `1:02:03`；0/空给空串（0 = 上游没填，不是 0 秒）。"""
    try:
        total = int(seconds)
    except (TypeError, ValueError):
        return ""
    if total <= 0:
        return ""
    hours, rest = divmod(total, 3600)
    minutes, secs = divmod(rest, 60)
    if hours:
        return "%d:%02d:%02d" % (hours, minutes, secs)
    return "%d:%02d" % (minutes, secs)


def _date_text(value: Any) -> str:
    """上游日期标量原样返回（可能是 `2020` / `2020-05` / `2020-05-12`）。"""
    return str(value or "").strip()


def _tag_zh(name: str, aliases: List[str]) -> str:
    """标签的中文显示名兜底：上游别名里的 CJK 字串；没有就返回空串由前端回落英文名。"""
    for alias in aliases:
        if alias and _CJK_RE.search(alias):
            return alias
    return ""


class SceneService:
    def __init__(self, runtime):
        self.rt = runtime
        self._detail = TTLStore(DETAIL_TTL)

    async def _tag_index(self) -> Any:
        """本地 Stash 标签索引（stashdb id → 中文主名）；拿不到返回 None，详情照出。"""
        tags_fn = getattr(self.rt, "tags", None)
        if not callable(tags_fn):
            return None
        try:
            index = tags_fn()
            if index is None:
                return None
            await index.ensure_fresh()
            return index
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 —— 本地映射不可用不能拖垮详情
            log.warning("[stashdb] 场景详情本地标签映射不可用（回落上游别名）：%s", exc)
            return None

    async def detail(self, sid: str, refresh: bool = False) -> Dict[str, Any]:
        if not refresh:
            cached = self._detail.get(sid)
            if cached is not None:
                return cached
        data = await self.rt.session.graphql(queries.build_scene_detail_query(), {"id": sid})
        raw = data.get("findScene")
        if not raw:
            raise StashDBError("not_found", sid)

        # 年龄口径与卡片/窗口筛选一致：用「拍摄日期 - 生日」算（上游 age 字段不是这个口径）
        scene_date = raw.get("release_date") or raw.get("production_date") or ""
        performers: List[Dict[str, Any]] = []
        for item in raw.get("performers") or []:
            pp = (item or {}).get("performer") or {}
            if not pp.get("id"):
                continue
            gender = pp.get("gender") or ""
            age_at_scene = age_at_scene_age(pp.get("birth_date"), scene_date)
            performers.append({
                "id": pp.get("id"),
                "name": pp.get("name") or "",
                "as": (item or {}).get("as") or "",
                "gender": gender,
                "genderLabel": labels.gender_label(gender),
                "genderIcon": labels.gender_icon(gender),
                "age": int(pp.get("age") or 0),
                "ageAtScene": age_at_scene,
                "country": (pp.get("country") or "").upper(),
                "favorite": bool(pp.get("is_favorite")),
                "breastType": (pp.get("breast_type") or "").upper(),
                "birthDate": pp.get("birth_date") or "",
                "images": _images(pp.get("images")),
            })

        tag_index = await self._tag_index()
        tags: List[Dict[str, Any]] = []
        for item in raw.get("tags") or []:
            if not (item or {}).get("id"):
                continue
            aliases = [str(a) for a in (item.get("aliases") or []) if a]
            name = item.get("name") or ""
            tid = item.get("id")
            # 中文显示名：本地 Stash 映射的主名优先（用户自己的译名），没映射才回落上游别名
            zh = ""
            if tag_index is not None:
                zh = tag_index.name_for_stashdb_id(tid)
            tags.append({
                "id": tid,
                "name": name,
                "zh": zh or _tag_zh(name, aliases),
                "aliases": aliases,
            })

        fingerprints: List[Dict[str, Any]] = []
        for item in raw.get("fingerprints") or []:
            if not (item or {}).get("hash"):
                continue
            fingerprints.append({
                "hash": item.get("hash"),
                "algorithm": item.get("algorithm") or "",
                "duration": int(item.get("duration") or 0),
                "durationText": duration_text(item.get("duration")),
                "submissions": int(item.get("submissions") or 0),
                "reports": int(item.get("reports") or 0),
            })

        studio = raw.get("studio") or None
        images = _images(raw.get("images"))
        urls = _urls(raw.get("urls"))

        scene = {
            "id": raw.get("id") or "",
            "title": raw.get("title") or "",
            "details": raw.get("details") or "",
            "releaseDate": _date_text(raw.get("release_date")),
            "productionDate": _date_text(raw.get("production_date")),
            "duration": int(raw.get("duration") or 0),
            "durationText": duration_text(raw.get("duration")),
            "director": raw.get("director") or "",
            "code": raw.get("code") or "",
            "deleted": bool(raw.get("deleted")),
            "created": raw.get("created") or "",
            "updated": raw.get("updated") or "",
            "studio": {
                "id": studio.get("id") or "",
                "name": studio.get("name") or "",
                "images": _images(studio.get("images")),
            } if studio else None,
            "performers": performers,
            "tags": tags,
            "images": images,
            "fingerprints": fingerprints,
            "urls": urls,
            "performerCount": len(performers),
            "tagCount": len(tags),
            "imageCount": len(images),
            "fingerprintCount": len(fingerprints),
        }
        payload = {"siteUrl": self.rt.session.base, "scene": scene}
        self._detail.put(sid, payload)
        return payload

    def invalidate(self) -> None:
        self._detail.clear()


__all__ = ["SceneService", "duration_text"]
