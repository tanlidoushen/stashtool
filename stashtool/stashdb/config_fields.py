"""stashdb 配置字段（`stashdb` 分组）。

整页由管理界面「StashDB 浏览」管理（`SECTION_OF['stashdb'] = 'page'`，
全部键都在前端 `PAGE_MANAGED_KEYS` 里），设置页不重复渲染。
"""
from __future__ import annotations

import re
from typing import Any, Dict, List
from urllib.parse import urlparse

from ..cron import hours_to_cron, validate as validate_cron

DEFAULT_QUICK_TAG_SYNC_CRON = "0 */8 * * *"
DEFAULT_QUICK_TAG_RECONCILE_CRON = "0 3 * * *"
_QUICK_KEY_RE = re.compile(r"^[a-z0-9_-]{1,32}$")
_QUICK_TAG_ID_RE = re.compile(r"^[0-9a-fA-F][0-9a-fA-F-]{7,63}$")
QUICK_TAG_MATCHES = ("OR", "AND")
QUICK_TAG_IDS_MAX = 500


def _text(value: Any) -> str:
    return value.strip() if isinstance(value, str) else ""


def validate_url(raw: Any, *, allow_empty: bool = False) -> str:
    """站点/播放地址：http(s)、必须有主机、不带查询串；站点地址不吃 `/graphql` 后缀。"""
    value = _text(raw)
    if not value:
        if allow_empty:
            return ""
        raise ValueError("不能为空")
    if not re.match(r"^https?://", value, re.IGNORECASE):
        raise ValueError("必须以 http:// 或 https:// 开头")
    parsed = urlparse(value)
    if not parsed.netloc:
        raise ValueError("缺少主机名")
    if parsed.query:
        raise ValueError("不要带查询串")
    if not allow_empty and value.rstrip("/").endswith("/graphql"):
        raise ValueError("填站点根地址即可，不要带 /graphql")
    return value.rstrip("/")


def validate_proxy(raw: Any) -> str:
    """回源代理：留空=直连；填写时必须是 http(s) 代理地址。"""
    value = _text(raw)
    if not value:
        return ""
    if not re.match(r"^https?://", value, re.IGNORECASE):
        raise ValueError("代理地址必须以 http:// 或 https:// 开头")
    return value.rstrip("/")


def validate_tag_search(raw: Any) -> Dict[str, Any]:
    """`{"cloudFallback": bool, "limit": int>=0}`。"""
    if raw in (None, ""):
        return {"cloudFallback": False, "limit": 0}
    if not isinstance(raw, dict):
        raise ValueError("需要对象：{cloudFallback, limit}")
    unknown = set(raw) - {"cloudFallback", "limit"}
    if unknown:
        raise ValueError(f"未知键：{sorted(unknown)}")
    fallback = bool(raw.get("cloudFallback", False))
    try:
        limit = int(raw.get("limit", 0) or 0)
    except (TypeError, ValueError) as exc:
        raise ValueError("limit 必须是整数") from exc
    if limit < 0:
        raise ValueError("limit 不能为负（0 = 不限制）")
    return {"cloudFallback": fallback, "limit": limit}


def validate_search_links(raw: Any) -> Dict[str, str]:
    """`{"magnetUrl": "", "globalSearchUrl": ""}`，两项都可留空。"""
    if raw in (None, ""):
        return {"magnetUrl": "", "globalSearchUrl": ""}
    if not isinstance(raw, dict):
        raise ValueError("需要对象：{magnetUrl, globalSearchUrl}")
    unknown = set(raw) - {"magnetUrl", "globalSearchUrl"}
    if unknown:
        raise ValueError(f"未知键：{sorted(unknown)}")
    out: Dict[str, str] = {}
    for key in ("magnetUrl", "globalSearchUrl"):
        value = _text(raw.get(key))
        if value and not re.match(r"^https?://", value, re.IGNORECASE):
            raise ValueError(f"{key} 必须是 http(s) 地址")
        out[key] = value
    return out


def validate_quick_tags(raw: Any) -> List[Dict[str, Any]]:
    """快捷标签配置（标签组）：[{key,name,label,syncCron,reconcileCron,schedule,enabled,tagIds?,tagMatch?,maxItems?}]。

    时间控制是标准 5 字段 cron（分 时 日 月 周）：`syncCron` 增量、`reconcileCron` 全量对账；
    留空串 = 该档不自动跑（只手动触发）。旧配置的 `syncHours`/`reconcileHours` 仍收，
    换算成近似 cron 后只写回 cron 键。
    `tagIds` 是 StashDB 标签 id 数组（组内多标签）；`tagMatch` = OR（任一命中）/ AND（全部命中）。
    单个标签的旧写法 `tagId` 仍收，归一成 `tagIds:[tagId]` 写回。
    `tagId` 不手填：后端解析出本地标签的 stashdb 映射后写回（前端只读展示）。
    `schedule=false` = 一次性语料（抓完保留、不排定时；仍可手动同步）；
    `enabled=false` = 整条停用（不调度、不出现在浏览页页签）。
    """
    if raw in (None, ""):
        return []
    if not isinstance(raw, list):
        raise ValueError("需要数组")
    out: List[Dict[str, Any]] = []
    seen: set[str] = set()
    allowed = {"key", "name", "label", "syncCron", "reconcileCron",
               "syncHours", "reconcileHours", "enabled",
               "tagId", "tagIds", "tagMatch", "schedule", "maxItems"}
    for index, item in enumerate(raw):
        if not isinstance(item, dict):
            raise ValueError(f"第 {index + 1} 项不是对象")
        unknown = set(item) - allowed
        if unknown:
            raise ValueError(f"第 {index + 1} 项有未知键：{sorted(unknown)}")
        key = _text(item.get("key")).lower()
        if not _QUICK_KEY_RE.match(key):
            raise ValueError(f"第 {index + 1} 项 key 非法（只允许小写字母/数字/-/_，最长 32）")
        if key in seen:
            raise ValueError(f"key 重复：{key}")
        seen.add(key)
        name = _text(item.get("name"))
        if not name:
            raise ValueError(f"第 {index + 1} 项缺少 name（本地 Stash 标签名）")

        def _cron_of(field: str, legacy: str, default: str) -> str:
            if field in item:
                text = str(item.get(field) or "").strip()
                if not text:
                    return ""
                try:
                    return validate_cron(text)
                except ValueError as exc:
                    raise ValueError(f"第 {index + 1} 项 {field} 非法：{exc}") from exc
            raw_hours = item.get(legacy)
            if raw_hours not in (None, ""):
                try:
                    hours = int(raw_hours)
                except (TypeError, ValueError) as exc:
                    raise ValueError(f"第 {index + 1} 项 {legacy} 必须是整数") from exc
                if hours < 1:
                    raise ValueError(f"第 {index + 1} 项 {legacy} 必须 ≥1")
                return hours_to_cron(hours)
            return default

        sync_cron = _cron_of("syncCron", "syncHours", DEFAULT_QUICK_TAG_SYNC_CRON)
        reconcile_cron = _cron_of("reconcileCron", "reconcileHours",
                                  DEFAULT_QUICK_TAG_RECONCILE_CRON)
        max_items = 0
        if item.get("maxItems") is not None:
            try:
                max_items = int(item.get("maxItems") or 0)
            except (TypeError, ValueError) as exc:
                raise ValueError(f"第 {index + 1} 项 maxItems 必须是整数") from exc
            if max_items < 1000:
                raise ValueError(f"第 {index + 1} 项 maxItems 至少 1000（防呆值别设太小）")
        row: Dict[str, Any] = {
            "key": key,
            "name": name,
            "label": _text(item.get("label")) or name,
            "syncCron": sync_cron,
            "reconcileCron": reconcile_cron,
            "schedule": bool(item.get("schedule", True)),
            "enabled": bool(item.get("enabled", True)),
        }
        if max_items:
            row["maxItems"] = max_items
        tag_ids = _quick_tag_ids(item, index)
        tag_match = _text(item.get("tagMatch")).upper() or "OR"
        if tag_match not in QUICK_TAG_MATCHES:
            raise ValueError(f"第 {index + 1} 项 tagMatch 只能是 OR / AND")
        if tag_ids:
            row["tagIds"] = tag_ids
            row["tagMatch"] = tag_match
        out.append(row)
    return out


def _quick_tag_ids(item: Dict[str, Any], index: int) -> List[str]:
    """标签组 id 数组（兼容旧 `tagId` 单值）：校验形态、去重保序。"""
    raw_ids = item.get("tagIds")
    legacy = _text(item.get("tagId"))
    values: List[Any]
    if raw_ids not in (None, ""):
        if not isinstance(raw_ids, list):
            raise ValueError(f"第 {index + 1} 项 tagIds 需要数组")
        values = list(raw_ids)
    elif legacy:
        values = [legacy]
    else:
        return []
    out: List[str] = []
    seen: set[str] = set()
    for value in values:
        tag_id = _text(value)
        if not tag_id or not _QUICK_TAG_ID_RE.match(tag_id):
            raise ValueError(f"第 {index + 1} 项 tagIds 含非法标签 id：{value!r}")
        if tag_id in seen:
            continue
        seen.add(tag_id)
        out.append(tag_id)
    if len(out) > QUICK_TAG_IDS_MAX:
        raise ValueError(f"第 {index + 1} 项标签组最多 {QUICK_TAG_IDS_MAX} 个标签")
    return out
