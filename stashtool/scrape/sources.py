"""刮削源注册表 + 内容类型路由 + Stash stash-box 凭据。

源与路由是可配数据（`SCRAPE_SOURCES` / `SCRAPE_ROUTES`，页面编辑）；
API Key 只从 Stash `configuration.general.stashBoxes` 读，不在 stashtool 里存第二份。
"""
from __future__ import annotations

import re
import time
from dataclasses import dataclass
from typing import Any, Dict, List, Optional

from ..media_rules import (compile_pattern, setting_bool, setting_tags,
                           setting_text)
from .config_fields import CONTENT_TYPES, defaults_routes, defaults_sources

# 场景标签里的类型真相（规范名 + 常见别名；库里「欧美制作」的别名含 Non-JAV）。
# 默认值只是兜底，实际读取设置 `SCRAPE_JAV_TAG_NAMES` / `SCRAPE_WESTERN_TAG_NAMES`。
DEFAULT_JAV_TAG_NAMES = ("日本影片", "jav", "日本成人视频", "日本av")
DEFAULT_WESTERN_TAG_NAMES = ("欧美制作", "non-jav", "western production", "欧美进口", "西洋片")
JAV_TAG_NAMES = {n.lower() for n in DEFAULT_JAV_TAG_NAMES}
WESTERN_TAG_NAMES = {n.lower() for n in DEFAULT_WESTERN_TAG_NAMES}

# 文件名判 JAV 用的强信号（宁可漏判交给指纹，也别把欧美片名误判成 JAV）
# 可通过设置 `SCRAPE_JAV_FILENAME_PATTERN` / `SCRAPE_JAV_CJK_DETECT` 调整。
DEFAULT_JAV_FILENAME_PATTERN = (
    r"^(?:\[[^\]]{0,20}\]\s*)?(?:[A-Za-z]{2,6}[-_ ]?\d{2,6}|"
    r"\d{6}[-_]\d{2,3}|FC2[-_ ]?PPV[-_ ]?\d{4,8})\b"
)
_JAV_CODE_RE = re.compile(DEFAULT_JAV_FILENAME_PATTERN, re.IGNORECASE)
_CJK_RE = re.compile(r"[\u3040-\u30ff\u3400-\u9fff\uac00-\ud7af]")

# endpoint -> key 的缓存（Stash 配置改动后最多 5 分钟生效）
_BOX_CACHE: Dict[str, Any] = {"ts": 0.0, "map": {}, "raw": []}
_BOX_TTL = 300.0


@dataclass(frozen=True)
class ScrapeSource:
    id: str
    name: str
    endpoint: str
    kind: str = "stash_box"
    fingerprint: bool = True
    domain: str = ""
    enabled: bool = True

    @property
    def normalized(self) -> str:
        return self.endpoint.rstrip("/")


def load_sources(settings) -> List[ScrapeSource]:
    rows = settings.get("SCRAPE_SOURCES") or defaults_sources()
    out = []
    for row in rows:
        try:
            out.append(ScrapeSource(
                id=str(row.get("id") or "").lower(),
                name=str(row.get("name") or row.get("id") or ""),
                endpoint=str(row.get("endpoint") or "").rstrip("/"),
                kind=str(row.get("kind") or "stash_box"),
                fingerprint=bool(row.get("fingerprint", True)),
                domain=str(row.get("domain") or ""),
                enabled=bool(row.get("enabled", True)),
            ))
        except Exception:  # 配置坏一条不该拖死整页
            continue
    return [s for s in out if s.id and s.endpoint]


def load_routes(settings) -> Dict[str, List[str]]:
    raw = settings.get("SCRAPE_ROUTES") or defaults_routes()
    return {ctype: [str(x).lower() for x in (raw.get(ctype) or [])] for ctype in CONTENT_TYPES}


def route_sources(settings, content_type: str) -> List[ScrapeSource]:
    """该类型实际请求的源（按路由顺序，过滤停用）。"""
    by_id = {s.id: s for s in load_sources(settings)}
    return [by_id[sid] for sid in load_routes(settings).get(content_type, [])
            if sid in by_id and by_id[sid].enabled]


def type_label(content_type: str) -> str:
    return CONTENT_TYPES.get(content_type, content_type)


def to_stash_path(settings, path: str) -> str:
    """CD2 视角路径 → Stash 视角路径（已带前缀则原样返回）。"""
    prefix = str(settings.get("SCRAPE_STASH_PREFIX") or "").rstrip("/")
    value = str(path or "").strip()
    if not value:
        return ""
    if not value.startswith("/"):
        value = "/" + value
    if prefix and (value == prefix or value.startswith(prefix + "/")):
        return value
    return (prefix + value) if prefix else value


def to_cd2_path(settings, path: str) -> str:
    """Stash 视角 → CD2 视角（监控目录用；对已是 CD2 形态的路径空转）。"""
    prefix = str(settings.get("SCRAPE_STASH_PREFIX") or "").rstrip("/")
    value = str(path or "").strip()
    if prefix and value.startswith(prefix + "/"):
        return value[len(prefix):] or "/"
    return value


def looks_like_jav(filename: str, settings=None) -> bool:
    name = (filename or "").strip()
    if not name:
        return False
    if setting_bool(settings, "SCRAPE_JAV_CJK_DETECT", True) and _CJK_RE.search(name):
        return True
    pattern = setting_text(settings, "SCRAPE_JAV_FILENAME_PATTERN",
                           DEFAULT_JAV_FILENAME_PATTERN)
    regex = compile_pattern(pattern, DEFAULT_JAV_FILENAME_PATTERN, flags=re.IGNORECASE)
    return bool(regex.match(name))


def tags_say_type(names: List[str], settings=None) -> Optional[str]:
    """按场景标签判类型；返回 'jav' / 'western' / None（标签清单可设置）。"""
    jav_names = {str(n).strip().casefold()
                 for n in setting_tags(settings, "SCRAPE_JAV_TAG_NAMES", DEFAULT_JAV_TAG_NAMES)}
    western_names = {str(n).strip().casefold()
                     for n in setting_tags(settings, "SCRAPE_WESTERN_TAG_NAMES",
                                           DEFAULT_WESTERN_TAG_NAMES)}
    lowered = {str(n).strip().casefold() for n in names if n}
    if lowered & jav_names:
        return "jav"
    if lowered & western_names:
        return "western"
    return None


async def stash_boxes(stash, *, force: bool = False) -> Dict[str, str]:
    """Stash 里配置的 stash-box：normalized endpoint → api_key（进程内缓存 5 分钟）。"""
    now = time.time()
    if not force and _BOX_CACHE["map"] and now - float(_BOX_CACHE["ts"]) < _BOX_TTL:
        return dict(_BOX_CACHE["map"])
    data = await stash.query(
        "query { configuration { general { stashBoxes { endpoint api_key name } } } }")
    boxes = (((data or {}).get("configuration") or {}).get("general") or {}).get("stashBoxes") or []
    mapping = {}
    for row in boxes:
        endpoint = str(row.get("endpoint") or "").rstrip("/")
        if endpoint:
            mapping[endpoint] = str(row.get("api_key") or "")
    _BOX_CACHE.update({"ts": now, "map": mapping, "raw": boxes})
    return dict(mapping)


def key_for(boxes: Dict[str, str], source: ScrapeSource) -> str:
    return boxes.get(source.normalized, "")


def invalidate_boxes() -> None:
    _BOX_CACHE.update({"ts": 0.0, "map": [], "raw": []})


def proxy_url(settings) -> Optional[str]:
    """外网请求（tt / TPDB REST / stash-box 直连 / 写真下载）用的代理。

    先 `SCRAPE_PROXY`（页面上的「刮削代理」），留空回落 `STASHDB_PROXY`
    （StashDB 浏览页那个）。实测容器直连 theporndb.net 会失败（SSL/被墙），
    所以这条回落不是可选项。
    """
    for key in ("SCRAPE_PROXY", "STASHDB_PROXY"):
        value = str(settings.get(key) or "").strip()
        if value:
            return value
    return None
