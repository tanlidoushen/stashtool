"""自定义 CSS/JS 存储（M3 注入脚本 + AVDB 客户端的共同数据源）。

形状照 上游 sjp 的 `/Plugins/{id}/Configuration`：`{"customjs": [...], "customcss": [...]}`，
每条 `{name, description, state("on"|"off"), content, date}`。

落盘位置：`{config_dir}/customcssjs.json`（与 sjp 的 /config/customcssjs.json 对齐）。
写入走「临时文件 + os.replace」，半个文件不会留在盘上。
"""
from __future__ import annotations

import os
import time
from typing import Any, Dict, List, Optional

from ..config_io import atomic_write, load_json

STORE_NAME = "customcssjs.json"


def store_path(config_dir: str) -> str:
    return os.path.join(config_dir, STORE_NAME)


def load(config_dir: str) -> Dict[str, List[Dict[str, Any]]]:
    """读取存储；文件缺失/损坏都返回空结构（不让页面 500）。"""
    path = store_path(config_dir)
    data = load_json(path, dict)
    if not isinstance(data, dict):
        data = {}
    return {
        "customjs": [e for e in (data.get("customjs") or []) if isinstance(e, dict)],
        "customcss": [e for e in (data.get("customcss") or []) if isinstance(e, dict)],
    }


def save(config_dir: str, data: Any) -> Dict[str, List[Dict[str, Any]]]:
    """规范化后落盘（只保留已知键，避免把客户端的脏字段写进去）。"""
    js = [e for e in ((data or {}).get("customjs") or []) if isinstance(e, dict)]
    css = [e for e in ((data or {}).get("customcss") or []) if isinstance(e, dict)]
    cleaned = {"customjs": [_clean(e) for e in js], "customcss": [_clean(e) for e in css]}
    path = store_path(config_dir)
    atomic_write(path, cleaned, indent=1)
    return cleaned


# 客户端（Emby.CustomCssJS）认三种状态：on / off / forced_on（强制对所有用户生效）
_VALID_STATES = {"on", "off", "forced_on"}


def _clean(entry: Dict[str, Any]) -> Dict[str, Any]:
    state = str(entry.get("state") or "on").strip().lower()
    if state not in _VALID_STATES:
        state = "on"
    return {
        "name": str(entry.get("name") or "untitled").strip() or "untitled",
        "description": str(entry.get("description") or "").strip(),
        "state": state,
        "content": entry.get("content") or "",
        "date": str(entry.get("date") or time.strftime("%Y-%m-%d %H:%M:%S")),
    }


def enabled(config_dir: str, kind: str = "customjs") -> List[Dict[str, Any]]:
    """按顺序返回启用（state != off）且内容非空的条目。"""
    return [e for e in load(config_dir).get(kind) or []
            if str(e.get("state", "on")).strip().lower() in {"on", "forced_on"}
            and (e.get("content") or "").strip()]


def add(config_dir: str, kind: str, name: str, content: str = "",
        description: str = "", state: str = "on") -> Dict[str, Any]:
    data = load(config_dir)
    entry = _clean({"name": name, "content": content,
                    "description": description, "state": state})
    data.setdefault(kind, []).append(entry)
    save(config_dir, data)
    return entry


def upsert(config_dir: str, kind: str, name: str, patch: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    data = load(config_dir)
    for idx, entry in enumerate(data.get(kind) or []):
        if str(entry.get("name") or "") == name:
            merged = {**entry, **{k: v for k, v in patch.items() if v is not None}}
            data[kind][idx] = _clean(merged)
            save(config_dir, data)
            return data[kind][idx]
    return None


def remove(config_dir: str, kind: str, name: str) -> bool:
    data = load(config_dir)
    before = len(data.get(kind) or [])
    data[kind] = [e for e in data.get(kind) or [] if str(e.get("name") or "") != name]
    if len(data[kind]) == before:
        return False
    save(config_dir, data)
    return True
