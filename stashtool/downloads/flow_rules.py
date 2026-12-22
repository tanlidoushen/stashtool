"""下载流程规则：后端链路、投递路由、完成后移动/复制规则（设置页可编辑）。

三块规则（都在「设置 → 下载」里改，保存后调度器每轮现读）：

1. 链路：`DOWNLOAD_PRIMARY_BACKEND` / `DOWNLOAD_FALLBACK_ENABLED`
   —— 新任务先投哪个网盘（cd2=115 离线 / pikpak），超时或报错是否改投另一个。
2. 路由：`DOWNLOAD_ROUTE_RULES` —— 按任务名（关键词/正则）覆盖主后端与离线目录。
3. 移动：`DOWNLOAD_CLASSIFY_RULES` —— 下载完成后按「来源网盘 + 名称」决定
   移动到哪个目录（relative = 挂在 `DOWNLOAD_CLASSIFY_ROOT` 下，`/` 开头 = 绝对路径），
   以及 `action=move|copy`（移走删源 / 复制保留源）。
"""
from __future__ import annotations

import json
import re
from typing import Any, Dict, Iterable, List, Optional, Sequence

from ..media_rules import (
    DOWNLOAD_BACKENDS as BACKENDS,
    DOWNLOAD_SOURCE_KINDS as SOURCE_KINDS,
    MOVE_ACTIONS as ACTIONS,
)

BACKEND_LABELS = {"cd2": "115(CD2)", "pikpak": "PikPak"}
_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}$")
_KW_SPLIT_RE = re.compile(r"[,;，、]+")


def _text(value: Any) -> str:
    return "" if value is None else str(value).strip()


def _iter_raw(raw: Any) -> Any:
    if isinstance(raw, str):
        text = raw.strip()
        if not text:
            return []
        try:
            return json.loads(text)
        except ValueError as exc:
            raise ValueError(f"不是合法 JSON：{exc}") from exc
    return raw


def _keyword_list(raw: Any) -> List[str]:
    if raw in (None, ""):
        return []
    if isinstance(raw, str):
        items: Iterable[Any] = _KW_SPLIT_RE.split(raw)
    elif isinstance(raw, (list, tuple, set)):
        items = raw
    else:
        raise ValueError("keywords 需要数组或逗号分隔字符串")
    out: List[str] = []
    seen: set[str] = set()
    for item in items:
        word = str(item or "").strip()
        if not word:
            continue
        key = word.casefold()
        if key in seen:
            continue
        seen.add(key)
        out.append(word)
    return out


def _regex_text(raw: Any) -> str:
    text = str(raw or "").strip()
    if not text:
        return ""
    try:
        re.compile(text)
    except re.error as exc:
        raise ValueError(f"不是合法正则：{exc}") from exc
    return text


def _source_list(raw: Any) -> List[str]:
    if raw in (None, ""):
        return []
    if isinstance(raw, str):
        items: Iterable[Any] = _KW_SPLIT_RE.split(raw)
    elif isinstance(raw, (list, tuple, set)):
        items = raw
    else:
        raise ValueError("from 需要数组或逗号分隔字符串")
    out: List[str] = []
    for item in items:
        value = str(item or "").strip().lower()
        if not value:
            continue
        if value not in SOURCE_KINDS:
            raise ValueError(f"from 只允许 {'/'.join(SOURCE_KINDS)}：{item}")
        if value not in out:
            out.append(value)
    return out


def _dir_text(raw: Any, *, required: bool = False) -> str:
    text = str(raw or "").strip().rstrip("/")
    if not text:
        if required:
            raise ValueError("dir 不能为空")
        return ""
    if ".." in text.split("/"):
        raise ValueError(f"dir 不能包含 ..：{raw}")
    return text


def normalize_backend(value: Any, default: str = "cd2") -> str:
    mode = str(value or "").strip().lower()
    return mode if mode in BACKENDS else default


def normalize_route_rules(raw: Any) -> List[Dict[str, Any]]:
    """`DOWNLOAD_ROUTE_RULES` 归一校验；每条：{label, keywords, regex, backend, dir, enabled}。"""
    raw = _iter_raw(raw)
    if raw in (None, ""):
        return []
    if not isinstance(raw, list):
        raise ValueError("下载路由规则需要数组")
    out: List[Dict[str, Any]] = []
    for index, item in enumerate(raw, 1):
        if not isinstance(item, dict):
            raise ValueError(f"第 {index} 条路由规则不是对象")
        keywords = _keyword_list(item.get("keywords"))
        regex = _regex_text(item.get("regex"))
        backend = str(item.get("backend") or "").strip().lower()
        if backend and backend not in BACKENDS:
            raise ValueError(f"第 {index} 条 backend 只允许 {'/'.join(BACKENDS)}（留空=沿用全局主后端）")
        target_dir = _dir_text(item.get("dir"))
        if target_dir and not target_dir.startswith("/"):
            raise ValueError(f"第 {index} 条 dir 必须是绝对路径（离线下载目录）")
        if not backend and not target_dir:
            raise ValueError(f"第 {index} 条至少填 backend 或 dir 一项")
        out.append({
            "label": str(item.get("label") or "").strip(),
            "keywords": keywords,
            "regex": regex,
            "backend": backend,
            "dir": target_dir,
            "enabled": bool(item.get("enabled", True)),
        })
    return out


def normalize_move_rules(raw: Any, *, legacy: Optional[List[Dict[str, Any]]] = None
                         ) -> List[Dict[str, Any]]:
    """`DOWNLOAD_CLASSIFY_RULES` 归一校验；空列表时用 legacy（旧关键词/两个子目录）。

    每条：{id, label, from, keywords, regex, dir, action, enabled}
    """
    raw = _iter_raw(raw)
    if raw in (None, "") or raw == []:
        if legacy is not None:
            return [dict(rule) for rule in legacy]
        return []
    if not isinstance(raw, list):
        raise ValueError("归类移动规则需要数组")
    out: List[Dict[str, Any]] = []
    seen_ids: set[str] = set()
    for index, item in enumerate(raw, 1):
        if not isinstance(item, dict):
            raise ValueError(f"第 {index} 条移动规则不是对象")
        rule_id = str(item.get("id") or "").strip().lower()
        if not rule_id:
            rule_id = f"rule-{index}"
        if not _ID_RE.match(rule_id):
            raise ValueError(f"第 {index} 条 id 非法（小写字母/数字/-/_，最长 32）：{rule_id}")
        if rule_id in seen_ids:
            raise ValueError(f"移动规则 id 重复：{rule_id}")
        seen_ids.add(rule_id)
        label = str(item.get("label") or "").strip() or rule_id
        action = str(item.get("action") or "move").strip().lower()
        if action not in ACTIONS:
            raise ValueError(f"{rule_id}: action 只允许 move / copy")
        out.append({
            "id": rule_id,
            "label": label,
            "from": _source_list(item.get("from")),
            "keywords": _keyword_list(item.get("keywords")),
            "regex": _regex_text(item.get("regex")),
            "dir": _dir_text(item.get("dir"), required=True),
            "action": action,
            "enabled": bool(item.get("enabled", True)),
        })
    return out


def match_names(names: Sequence[Any], keywords: Sequence[str], regex: str = "") -> bool:
    """任务名/条目名是否命中规则：关键词（子串不区分大小写）或正则任一命中；
    两者都空 = 兜底规则（匹配所有）。"""
    candidates = [str(name or "") for name in (names or []) if str(name or "").strip()]
    if not keywords and not regex:
        return True
    if not candidates:
        return False
    if keywords:
        for candidate in candidates:
            lowered = candidate.casefold()
            if any(str(word).casefold() in lowered for word in keywords if str(word).strip()):
                return True
    if regex:
        pattern = re.compile(regex, re.IGNORECASE)
        if any(pattern.search(candidate) for candidate in candidates):
            return True
    return False


def pick_route(names: Sequence[Any], rules: Sequence[Dict[str, Any]]) -> Dict[str, Any]:
    for rule in rules or []:
        if not rule.get("enabled", True):
            continue
        if match_names(names, rule.get("keywords") or [], str(rule.get("regex") or "")):
            return rule
    return {}


def pick_move_rule(names: Sequence[Any], rules: Sequence[Dict[str, Any]], source_kind: str,
                   fallback: Dict[str, Any]) -> Dict[str, Any]:
    kind = str(source_kind or "").strip().lower()
    for rule in rules or []:
        if not rule.get("enabled", True):
            continue
        allowed = rule.get("from") or []
        if allowed and kind not in allowed:
            continue
        if match_names(names, rule.get("keywords") or [], str(rule.get("regex") or "")):
            return rule
    return fallback


def find_move_rule(rule_id: str, rules: Sequence[Dict[str, Any]],
                   fallback: Dict[str, Any]) -> Dict[str, Any]:
    wanted = str(rule_id or "").strip().lower()
    for rule in rules or []:
        if str(rule.get("id") or "").lower() == wanted:
            return rule
    return fallback
