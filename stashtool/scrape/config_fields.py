"""文件刮削的配置校验（docs/96-文件刮削.md）。

后端只声明「有哪些键、什么形状、怎么校验」，源与路由的顺序/启停由「文件刮削」页编辑
（PAGE_MANAGED_KEYS，设置页不重复渲染）。

两份数据：
- `SCRAPE_ROUTES`：内容类型 → 有序源 id（资格真值；空列表 = 该类型不刮）
- `SCRAPE_SOURCES`：源定义（id 是持久化 key，不做重命名）

API Key **不在这里**：运行时从 Stash `configuration.general.stashBoxes` 按 endpoint 匹配。
"""
from __future__ import annotations

import copy
import re
from typing import Any, Dict, List
from urllib.parse import urlparse

CONTENT_TYPES: Dict[str, str] = {"western": "欧美", "jav": "JAV"}
KNOWN_KINDS = {"stash_box", "plugin"}
_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}$")

DEFAULT_ROUTES: Dict[str, List[str]] = {
    "western": ["stashdb", "theporndb", "fansdb"],
    "jav": [],
}

DEFAULT_SOURCES: List[Dict[str, Any]] = [
    {"id": "stashdb", "name": "StashDB", "endpoint": "https://stashdb.org/graphql",
     "kind": "stash_box", "fingerprint": True, "domain": "stashdb.org", "enabled": True},
    {"id": "theporndb", "name": "ThePornDB", "endpoint": "https://theporndb.net/graphql",
     "kind": "stash_box", "fingerprint": True, "domain": "theporndb.net", "enabled": True},
    {"id": "fansdb", "name": "FansDB", "endpoint": "https://fansdb.cc/graphql",
     "kind": "stash_box", "fingerprint": True, "domain": "fansdb.cc", "enabled": True},
    # JAV 槽位（v1 不实现刮削；只在类型判定与路由里占位）
    {"id": "javstash", "name": "JAVStash", "endpoint": "https://javstash.org/graphql",
     "kind": "stash_box", "fingerprint": True, "domain": "javstash.org", "enabled": True},
]


def defaults_routes() -> Dict[str, List[str]]:
    return copy.deepcopy(DEFAULT_ROUTES)


def defaults_sources() -> List[Dict[str, Any]]:
    return copy.deepcopy(DEFAULT_SOURCES)


def _text(value: Any) -> str:
    return str(value).strip() if value is not None else ""


def validate_endpoint(raw: Any) -> str:
    """stash-box 端点：http(s) + 主机，**必须**带 /graphql（与站点根地址不同口径）。"""
    value = _text(raw).rstrip("/")
    if not value:
        raise ValueError("不能为空")
    if not re.match(r"^https?://", value, re.IGNORECASE):
        raise ValueError("必须以 http:// 或 https:// 开头")
    parsed = urlparse(value)
    if not parsed.netloc:
        raise ValueError("缺少主机名")
    if not parsed.path.rstrip("/").lower().endswith("/graphql"):
        raise ValueError("端点路径必须以 /graphql 结尾（例：https://stashdb.org/graphql）")
    return value


def validate_routes(raw: Any) -> Dict[str, List[str]]:
    if raw in (None, ""):
        return defaults_routes()
    if not isinstance(raw, dict):
        raise ValueError("需要对象：{内容类型: [源 id]}")
    unknown = set(raw) - set(CONTENT_TYPES)
    if unknown:
        raise ValueError(f"未知内容类型：{sorted(unknown)}")
    out: Dict[str, List[str]] = defaults_routes()
    for ctype, value in raw.items():
        if value in (None, ""):
            out[ctype] = []
            continue
        if not isinstance(value, list):
            raise ValueError(f"{ctype} 需要数组")
        seen: set[str] = set()
        rows: List[str] = []
        for item in value:
            sid = _text(item).lower()
            if not sid:
                raise ValueError(f"{ctype} 里有空源 id")
            if not _ID_RE.match(sid):
                raise ValueError(f"{ctype} 的源 id 非法：{sid}")
            if sid in seen:
                raise ValueError(f"{ctype} 的源 id 重复：{sid}")
            seen.add(sid)
            rows.append(sid)
        out[ctype] = rows
    return out


def validate_sources(raw: Any) -> List[Dict[str, Any]]:
    if raw in (None, ""):
        return defaults_sources()
    if not isinstance(raw, list):
        raise ValueError("需要数组")
    out: List[Dict[str, Any]] = []
    seen: set[str] = set()
    for index, item in enumerate(raw):
        if not isinstance(item, dict):
            raise ValueError(f"第 {index + 1} 项不是对象")
        sid = _text(item.get("id")).lower()
        if not _ID_RE.match(sid):
            raise ValueError(f"第 {index + 1} 项 id 非法（小写字母/数字/-/_，最长 32）")
        if sid in seen:
            raise ValueError(f"源 id 重复：{sid}")
        seen.add(sid)
        kind = _text(item.get("kind")) or "stash_box"
        if kind not in KNOWN_KINDS:
            raise ValueError(f"{sid}: 未知 kind（只允许 {sorted(KNOWN_KINDS)}）")
        out.append({
            "id": sid,
            "name": _text(item.get("name")) or sid,
            "endpoint": validate_endpoint(item.get("endpoint")),
            "kind": kind,
            "fingerprint": bool(item.get("fingerprint", True)),
            "domain": _text(item.get("domain")),
            "enabled": bool(item.get("enabled", True)),
        })
    if not out:
        raise ValueError("至少保留一个源")
    return out


def validate_watch_dirs(raw: Any) -> List[Dict[str, Any]]:
    """监控目录：[{path, content_type, enabled}]，path 是 CD2 视角路径。"""
    if raw in (None, ""):
        return []
    if not isinstance(raw, list):
        raise ValueError("需要数组")
    out: List[Dict[str, Any]] = []
    seen: set[str] = set()
    for index, item in enumerate(raw):
        if not isinstance(item, dict):
            raise ValueError(f"第 {index + 1} 项不是对象")
        path = _text(item.get("path")).rstrip("/")
        if not path.startswith("/"):
            raise ValueError(f"第 {index + 1} 项 path 必须是绝对路径（CD2 视角）")
        if ".." in path.split("/"):
            raise ValueError(f"第 {index + 1} 项 path 不能包含 ..")
        if path in seen:
            raise ValueError(f"监控目录重复：{path}")
        seen.add(path)
        ctype = _text(item.get("content_type")) or "western"
        if ctype not in CONTENT_TYPES:
            raise ValueError(f"第 {index + 1} 项 content_type 非法：{ctype}")
        out.append({"path": path, "content_type": ctype,
                    "enabled": bool(item.get("enabled", True))})
    return out


def cross_check(routes: Dict[str, List[str]], sources: List[Dict[str, Any]]) -> None:
    """路由里的 id 必须在源表里（停用可以，缺失不行——否则静默不刮）。"""
    known = {s["id"] for s in sources}
    for ctype, ids in routes.items():
        missing = [sid for sid in ids if sid not in known]
        if missing:
            raise ValueError(f"{ctype} 路由引用了不存在的源：{missing}")
