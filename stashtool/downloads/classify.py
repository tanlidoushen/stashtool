"""下载完成后的归类：中转站 → `20_欧美AV/20-1_个人` 或 `20-2_工作室` 的分卷桶。

规则来自 115 目录档案（`文件夹整理/docs/115-成人影视目录结构.md` §3.2）：

- 只分两类：条目名里含关键词（`onlyfans` / `fansly` / …，不区分大小写）→ **个人**，否则 → **工作室**；
- 桶沿用 `stash-webhook-scanner` 的 mover 做法：`目录NNN`，每桶上限 N 项，先找第一个没满的，满了开下一个；
- **文件名一个字都不改**，只做搬移（MoveFile）。

这里只负责「判定 + 选桶 + 搬」，状态机在 `manager.py`；
CD2 调用全部阻塞，调用方用 `asyncio.to_thread` 包。
"""
from __future__ import annotations

import logging
import re
from typing import Any, Dict, Iterable, List, Optional

from . import flow_rules
from .cd2 import CD2Client, CD2Error
from ..media_rules import (
    DEFAULT_CLASSIFY_KEYWORDS,
    DEFAULT_VIDEO_EXTS,
    is_video_name,
    video_exts,
)

log = logging.getLogger("stashtool.downloads.classify")

PERSONAL = "individual"   # 个人（OnlyFans 等）
STUDIO = "studio"         # 工作室 / 厂牌

# 判定关键词：命中任意一个就进「个人」。与设置页 `DOWNLOAD_CLASSIFY_KEYWORDS` 默认值同源
# （都取 media_rules.DEFAULT_CLASSIFY_KEYWORDS；要多出的关键词到设置页改，别改代码）。
DEFAULT_KEYWORDS = DEFAULT_CLASSIFY_KEYWORDS

# 视频扩展名：只有这些算「作品」；字幕/封面/简介跟着走，不参与判定。
# 实际读取 `VIDEO_EXTS`（设置 → 媒体文件规则），这里保留默认值兼容旧引用。
VIDEO_EXTS = tuple("." + ext for ext in DEFAULT_VIDEO_EXTS)


def normalize_keywords(raw: Any, default: Optional[Iterable[str]] = None) -> List[str]:
    """`"OnlyFans, fansly"` / `["OnlyFans"]` → 小写列表。

    **只按逗号/分号/顿号切**，不按空格：`only fans` 是一个词组，
    按空格切会变成 `only` + `fans`，那几乎任何名字都能命中「个人」。
    """
    fallback = [str(x).strip().lower() for x in (default if default is not None
                                                 else DEFAULT_KEYWORDS) if str(x).strip()]
    fallback = fallback or list(DEFAULT_KEYWORDS)
    if not raw:
        return list(fallback)
    if isinstance(raw, str):
        items = re.split(r"[,;、]+\s*", raw)
    else:
        items = [str(x) for x in raw]
    seen: List[str] = []
    for word in items:
        text = str(word).strip().lower()
        if text and text not in seen:
            seen.append(text)
    return seen or list(fallback)


def pick_class(names: Iterable[str], keywords: Iterable[str]) -> str:
    """条目名里含关键词 → 个人，否则 → 工作室。"""
    words = list(keywords)
    for name in names:
        text = str(name or "").lower()
        if not text:
            continue
        if any(word in text for word in words):
            return PERSONAL
    return STUDIO


def class_dir(class_name: str, *, root: str, personal_dir: str, studio_dir: str) -> str:
    leaf = personal_dir if class_name == PERSONAL else studio_dir
    return f"{root.rstrip('/')}/{leaf.strip('/')}"


def count_items(client: CD2Client, path: str) -> int:
    """桶里的条目数：文件算 1，整包目录也算 1（不拆包）。"""
    try:
        rows = client.sub_files(path, force_refresh=True)
    except CD2Error as exc:
        log.debug("统计桶 %s 失败：%s", path, exc)
        raise
    return len(rows)


_BUCKET_RE = re.compile(r"^(?P<prefix>.+?)(?P<num>\d+)$")


def list_buckets(client: CD2Client, base: str, prefix: str) -> List[Dict[str, Any]]:
    """列出 base 下 `前缀+数字` 的桶，按序号升序。"""
    try:
        rows = client.sub_files(base)
    except CD2Error as exc:
        if "not found" in str(exc).lower():
            return []
        raise
    found: List[Dict[str, Any]] = []
    for row in rows:
        if not row.get("isDirectory"):
            continue
        name = str(row.get("name") or "")
        if not name.startswith(prefix):
            continue
        tail = name[len(prefix):]
        if not tail.isdigit():
            continue
        found.append({"name": name, "num": int(tail), "path": row.get("path") or f"{base}/{name}"})
    found.sort(key=lambda item: item["num"])
    return found


def choose_bucket(client: CD2Client, base: str, *, prefix: str = "目录",
                  limit: int = 2000, need: int = 1, digits: int = 3) -> Dict[str, Any]:
    """找第一个装得下的桶；都满了就建 `前缀(NNN)`。

    `need` 是这一批要搬进去的条目数——只判断「还剩 1 个位」的话，
    一批 200 条的种子会把桶撑到上限之上。

    返回 `{"path": 桶路径, "used": 搬之前桶里的条目数}`：调用方要在搬完后
    用 `used + need` 核对，否则没法判断搬移是否真的落地。
    `digits` 是序号位数（`DOWNLOAD_BUCKET_DIGITS`，默认 3 → `目录001`）。
    """
    digits = max(1, min(6, int(digits or 3)))
    buckets = list_buckets(client, base, prefix)
    for bucket in buckets:
        used = count_items(client, bucket["path"])
        if used + need <= limit:
            return {"path": bucket["path"], "used": used}
    num = (buckets[-1]["num"] + 1) if buckets else 1
    name = f"{prefix}{num:0{digits}d}"
    path = f"{base.rstrip('/')}/{name}"
    client.ensure_folder(path)
    log.info("[classify] 新建桶 %s", path)
    return {"path": path, "used": 0}


def source_items(client: CD2Client, source: str) -> List[str]:
    """要搬的条目：源是文件 → 它自己；源是目录 → 目录下的直接子项（整包算 1 项）。"""
    try:
        rows = client.sub_files(source)
    except CD2Error:
        return [source]
    if not rows:
        return [source]
    return [row.get("path") or f"{source.rstrip('/')}/{row.get('name')}" for row in rows]


def is_video(name: str, settings=None) -> bool:
    """是否视频文件（扩展名清单 `VIDEO_EXTS` 可在设置页改）。"""
    return is_video_name(name, video_exts(settings))


def move_items(client: CD2Client, paths: List[str], bucket: str, *,
               conflict: int = 1) -> Dict[str, Any]:
    """把条目搬进桶；返回 `{ok, message, moved}`。空列表直接算成功。"""
    if not paths:
        return {"ok": True, "message": "", "moved": 0}
    result = client.move_file(paths, bucket, conflict=conflict)
    return {"ok": bool(result.get("ok")),
            "message": str(result.get("message") or ""),
            "moved": len(paths),
            "paths": result.get("paths") or []}


def cleanup_station(client: CD2Client, source: str) -> bool:
    """搬完之后收拾中转站：源是**空目录**就删掉它（115 会给任务建一个同名壳目录）。

    返回是否真的删了。非空/是文件/删失败都返回 False，不影响任务状态。
    """
    try:
        rows = client.sub_files(source, force_refresh=True)
    except CD2Error:
        return False
    if rows:
        return False
    try:
        client.delete_files([source])
    except CD2Error as exc:
        log.debug("删空目录 %s 失败：%s", source, exc)
        return False
    log.info("[classify] 已清理中转站空目录 %s", source)
    return True


def describe(class_name: str, personal_label: str = "个人", studio_label: str = "工作室",
             rules: Optional[Iterable[Dict[str, Any]]] = None) -> str:
    if class_name == PERSONAL:
        return personal_label
    if class_name == STUDIO:
        return studio_label
    for rule in rules or []:
        if str(rule.get("id") or "") == str(class_name):
            return str(rule.get("label") or class_name)
    return str(class_name or studio_label)


# ── 可配置移动规则（DOWNLOAD_CLASSIFY_RULES） ─────────────────────


def legacy_move_rules(keywords: Iterable[str], personal_dir: str, studio_dir: str) -> List[Dict[str, Any]]:
    """未配置规则列表时的兼容默认：关键词命中 → 个人，否则 → 工作室。"""
    return [
        {"id": PERSONAL, "label": "个人", "from": [], "keywords": [str(w) for w in keywords],
         "regex": "", "dir": str(personal_dir).strip("/") or "20-1_个人",
         "action": "move", "enabled": True},
        {"id": STUDIO, "label": "工作室", "from": [], "keywords": [], "regex": "",
         "dir": str(studio_dir).strip("/") or "20-2_工作室",
         "action": "move", "enabled": True},
    ]


def build_move_rules(raw: Any, *, keywords: Iterable[str], personal_dir: str,
                     studio_dir: str) -> List[Dict[str, Any]]:
    legacy = legacy_move_rules(keywords, personal_dir, studio_dir)
    return flow_rules.normalize_move_rules(raw, legacy=legacy)


def fallback_move_rule(studio_dir: str) -> Dict[str, Any]:
    return {"id": STUDIO, "label": "工作室", "from": [],
            "keywords": [], "regex": "", "dir": str(studio_dir).strip("/") or "20-2_工作室",
            "action": "move", "enabled": True}


def pick_move_rule(names: Iterable[str], rules: Iterable[Dict[str, Any]], source_kind: str,
                   fallback: Dict[str, Any]) -> Dict[str, Any]:
    return flow_rules.pick_move_rule(list(names), list(rules), source_kind, fallback)


def find_move_rule(rule_id: str, rules: Iterable[Dict[str, Any]],
                   fallback: Dict[str, Any]) -> Dict[str, Any]:
    return flow_rules.find_move_rule(rule_id, list(rules), fallback)


def rule_dir(rule: Dict[str, Any], base: str) -> str:
    """规则目标目录：相对路径挂 `DOWNLOAD_CLASSIFY_ROOT`，`/` 开头绝对路径直接用。"""
    target = str(rule.get("dir") or "").strip()
    if not target:
        return ""
    if target.startswith("/"):
        return target.rstrip("/") or "/"
    target = target.strip("/")
    base = str(base or "").rstrip("/")
    return f"{base}/{target}"


def copy_items(client: CD2Client, paths: List[str], bucket: str, *,
               conflict: int = 1) -> Dict[str, Any]:
    """复制条目进桶（action=copy，源保留）；返回同 move_items。"""
    if not paths:
        return {"ok": True, "message": "", "moved": 0}
    result = client.copy_file(paths, bucket, conflict=conflict)
    return {"ok": bool(result.get("ok")),
            "message": str(result.get("message") or ""),
            "moved": len(paths),
            "paths": result.get("paths") or []}


def sample_names(rows: Optional[List[Dict[str, Any]]]) -> List[str]:
    return [str(row.get("name") or "") for row in (rows or [])]
