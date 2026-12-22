"""一体化数据桥：`{config_dir}/bridges.json`。

内置 AVDB（演员写真索引）与 JavDB（评论/相关清单），也允许在管理界面
新增自定义条目。地址、密钥与启停只以本文件为准，功能代码按条目 id 直接
读取，不需要为每个数据源登记环境变量。

旧版本兼容：`ensure()` 只在数据桥文件尚不存在时，从旧 config.json 键或
同名环境变量导入一次。文件存在后不再回退到旧配置，因此清空字段和停用条目
都会严格按页面保存的结果生效。

写入走「临时文件 + os.replace」，不会在盘上留半个文件。
"""
from __future__ import annotations

import os
from typing import Any, Dict, List, Optional

from ..config_io import MASK, atomic_write, load_json

STORE_NAME = "bridges.json"

# 内置条目：id → 默认行 + 旧配置键（仅用于首次导入）
BUILTIN: Dict[str, Dict[str, Any]] = {
    "avdb": {
        "name": "AVDB",
        "base": "",
        "note": "演员写真索引（jalbum/photos）",
        "env_base": "AVDB_API_URL",
        "env_key": "AVDB_API_KEY",
    },
}


def store_path(config_dir: str) -> str:
    return os.path.join(config_dir, STORE_NAME)


def _default_entry(bridge_id: str) -> Dict[str, Any]:
    meta = BUILTIN.get(bridge_id, {})
    return {
        "id": bridge_id,
        "name": str(meta.get("name") or bridge_id),
        "base": str(meta.get("base") or ""),
        "key": "",
        "enabled": True,
        "note": str(meta.get("note") or ""),
    }


def ensure(settings) -> None:
    """首次使用时把旧连接参数导入统一存储；已有文件时绝不用旧值补空。"""
    path = store_path(settings.config_dir)
    if os.path.exists(path):
        return
    rows = []
    for bridge_id in BUILTIN:
        entry = _default_entry(bridge_id)
        meta = BUILTIN[bridge_id]
        for field in ("base", "key"):
            legacy_name = meta.get(f"env_{field}")
            legacy = settings.get(legacy_name) if legacy_name else ""
            if legacy not in (None, ""):
                entry[field] = str(legacy).strip()
        rows.append(entry)
    save(settings.config_dir, {"bridges": rows})


def masked(rows: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """管理接口视图：已有密钥只回掩码，不在 PUT 响应里回传真值。"""
    return [{**entry, "key": MASK if entry.get("key") else ""} for entry in rows]


def load(config_dir: str, mask: bool = False) -> List[Dict[str, Any]]:
    """读取条目；文件不存在时给内置默认行（不落盘，用户改过才写）。

    `mask=True` 时把已有的密钥替换成 `MASK`（给管理界面看的视图）。
    """
    path = store_path(config_dir)
    rows: List[Any] = []
    data = load_json(path, dict)
    if isinstance(data, dict):
        rows = data.get("bridges") or []
    elif isinstance(data, list):
        rows = data
    cleaned = [_clean(r) for r in rows if isinstance(r, dict)]
    if not cleaned:
        cleaned = [_default_entry(bid) for bid in BUILTIN]
    known = {r["id"] for r in cleaned}
    for bid in BUILTIN:            # 内置项缺了就补回去（用户删掉也能恢复默认）
        if bid not in known:
            cleaned.append(_default_entry(bid))
    return masked(cleaned) if mask else cleaned


def save(config_dir: str, payload: Any) -> List[Dict[str, Any]]:
    """整体替换保存；缺 id 的行丢弃，重复 id 取第一条。"""
    rows = payload.get("bridges") if isinstance(payload, dict) else payload
    existing = {e["id"]: e for e in load(config_dir)}
    cleaned: List[Dict[str, Any]] = []
    seen: set[str] = set()
    for row in rows or []:
        if not isinstance(row, dict):
            continue
        entry = _clean(row)
        if entry.get("key") == MASK:      # 前端没改过密钥：沿用盘上的真值
            entry["key"] = str(existing.get(entry["id"], {}).get("key") or "")
        if not entry["id"] or entry["id"] in seen:
            continue
        seen.add(entry["id"])
        cleaned.append(entry)
    if not cleaned:
        cleaned = [_default_entry(bid) for bid in BUILTIN]
    for bid in BUILTIN:
        if bid not in seen:
            cleaned.append(_default_entry(bid))
    path = store_path(config_dir)
    atomic_write(path, {"bridges": cleaned}, indent=1)
    return cleaned


def get(config_dir: str, bridge_id: str) -> Optional[Dict[str, Any]]:
    for entry in load(config_dir):
        if entry.get("id") == bridge_id:
            return entry
    return None


def value(settings, bridge_id: str, field: str, *, default: str = "") -> str:
    """从统一存储取值；停用或字段留空时返回 default，不再回退环境变量。"""
    ensure(settings)
    entry = get(settings.config_dir, bridge_id)
    if entry is None or not entry.get("enabled", True):
        return default
    return str(entry.get(field) or "").strip() or default


def _clean(row: Dict[str, Any]) -> Dict[str, Any]:
    bridge_id = str(row.get("id") or "").strip().lower()
    bridge_id = "".join(ch for ch in bridge_id if ch.isalnum() or ch in "-_")
    meta = BUILTIN.get(bridge_id, {})
    enabled = row.get("enabled")
    if isinstance(enabled, str):
        enabled = enabled.strip().lower() not in {"", "0", "false", "off", "no"}
    return {
        "id": bridge_id,
        "name": str(row.get("name") or meta.get("name") or bridge_id).strip() or bridge_id,
        "base": str(row.get("base") or "").strip(),
        "key": str(row.get("key") or "").strip(),
        "enabled": True if enabled is None else bool(enabled),
        "note": str(row.get("note") or meta.get("note") or "").strip(),
    }
