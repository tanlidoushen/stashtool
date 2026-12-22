"""快捷标签语料的字节级编解码与索引条目（零 store / 网络依赖）。

从 `quicktags.py` 抽出（架构评审第二轮候选 1）：
- 字节级 JSON 扫描：`_is_json_space` / `_json_string_end` / `_json_delimited_end` /
  `_json_value_end` / `strip_json_field`（GB 级语料每页回读不能整份反序列化）；
- `QtEntry` / `QtSnapshot` / `build_qt_entry`（派生字段复用 `window.build_entries`，
  不另写一套）；
- `uuid_bytes` / `uuid_text` / `parse_ts` 小工具。

只依赖标准库 + `.window.build_entries`；`quicktags.py` 保留同名 re-export 兼容旧导入。
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple

from .window import build_entries


def uuid_bytes(value: Any) -> Optional[bytes]:
    """场景 id → 16 字节（解析不出返回 None）。"""
    text = str(value or "").replace("-", "")
    if len(text) != 32:
        return None
    try:
        return bytes.fromhex(text)
    except ValueError:
        return None


def uuid_text(raw: bytes) -> str:
    """16 字节 → 标准 36 位 uuid 文本。"""
    text = raw.hex()
    return "-".join((text[0:8], text[8:12], text[12:16], text[16:20], text[20:32]))


def parse_ts(value: Any) -> int:
    """ISO 时间戳 → epoch 秒（解析不出返回 0）。"""
    if not isinstance(value, str):
        return 0
    text = value.strip()
    if not text:
        return 0
    try:
        from datetime import datetime
        if text.endswith("Z") or text.endswith("z"):
            text = text[:-1] + "+00:00"
        return int(datetime.fromisoformat(text).timestamp())
    except (TypeError, ValueError):
        return 0


# ---------------------------------------------------------------- JSON 字节级工具

def _is_json_space(ch: int) -> bool:
    return ch in (0x20, 0x0A, 0x09, 0x0D)


def _json_string_end(raw: bytes, start: int) -> Tuple[int, bool]:
    """从 `"` 开始找字符串值的结束偏移（不含尾随内容）。"""
    index = start + 1
    size = len(raw)
    while index < size:
        ch = raw[index]
        if ch == 0x5C:          # 反斜杠：跳过一个转义字符
            index += 2
            continue
        if ch == 0x22:          # 收尾双引号
            return index + 1, True
        index += 1
    return 0, False


def _json_delimited_end(raw: bytes, start: int, opener: int, closer: int) -> Tuple[int, bool]:
    """对象/数组值的结束偏移（跳过字符串里的括号）。"""
    depth = 0
    index = start
    size = len(raw)
    while index < size:
        ch = raw[index]
        if ch == 0x22:
            end, ok = _json_string_end(raw, index)
            if not ok:
                return 0, False
            index = end
            continue
        if ch == opener:
            depth += 1
        elif ch == closer:
            depth -= 1
            if depth == 0:
                return index + 1, True
        index += 1
    return 0, False


def _json_value_end(raw: bytes, start: int) -> Tuple[int, bool]:
    """从 start 开始的 JSON 值结束偏移（不含尾随空白）。"""
    if start >= len(raw):
        return 0, False
    ch = raw[start]
    if ch == 0x7B:                                  # {
        return _json_delimited_end(raw, start, 0x7B, 0x7D)
    if ch == 0x5B:                                  # [
        return _json_delimited_end(raw, start, 0x5B, 0x5D)
    if ch == 0x22:                                  # "
        return _json_string_end(raw, start)
    index = start
    size = len(raw)
    while index < size and raw[index] not in (0x2C, 0x7D, 0x5D):   # , } ]
        index += 1
    while index > start and _is_json_space(raw[index - 1]):
        index -= 1
    return index, index > start


def strip_json_field(raw: bytes, name: str) -> bytes:
    """字节级剥掉顶层字段（GB 级语料的每页回读都走这里，不能整份反序列化）。

    与 Go `stripJSONField` 逐行对齐：向前吞掉分隔逗号（字段在中间）或向后吞掉
    分隔逗号（字段在最前），保证剩下的仍是合法 JSON 且其它字段字节不变。
    """
    key = b'"' + name.encode("utf-8") + b'":'
    start = raw.find(key)
    if start < 0:
        return raw
    index = start + len(key)
    size = len(raw)
    while index < size and _is_json_space(raw[index]):
        index += 1
    end, ok = _json_value_end(raw, index)
    if not ok:
        return raw
    cut_from, cut_to = start, end
    prev = start - 1
    while prev >= 1 and _is_json_space(raw[prev]):
        prev -= 1
    if raw[prev] == 0x2C:               # 前面有逗号 → 连逗号一起删
        cut_from = prev
    else:
        forward = end
        while forward < size and _is_json_space(raw[forward]):
            forward += 1
        if forward < size and raw[forward] == 0x2C:   # 首个字段 → 连后面的逗号一起删
            cut_to = forward + 1
    return raw[:cut_from] + raw[cut_to:]


# ---------------------------------------------------------------- 索引条目

@dataclass(slots=True)
class QtEntry:
    """单条索引（不含场景 JSON 本身）。字段名与 `window.WinEntry` 对齐，供复用之需。"""

    off: int                 # 该行在 jsonl 里的字节偏移
    size: int                # 该行字节数（不含换行）
    id16: bytes              # 场景 uuid 的 16 字节形式
    updated: str             # 上游 updated 原文（增量比对用）
    updated_at: int          # updated 的 epoch 秒（排序键）
    has_female: bool = False
    has_male: bool = False
    has_natural: bool = False
    has_fake: bool = False
    no_age_female: bool = False
    youngest_age: int = -1
    submissions: int = 0
    date_key: int = 0
    composition: str = "other"   # 场景构成（window.COMPOSITIONS 之一），供 apply_view 过滤
    # 演员性别计数（「演员条件」用，口径同 window.WinEntry）
    n_female: int = 0
    n_trans_female: int = 0
    n_male: int = 0
    n_trans_male: int = 0
    n_other_gender: int = 0
    n_no_gender: int = 0
    n_performers: int = 0
    tags: Tuple[int, ...] = ()

    @property
    def id(self) -> str:
        return uuid_text(self.id16)


@dataclass(slots=True)
class QtSnapshot:
    """只读快照：同步时整体替换，读方持旧快照安全。"""

    entries: List[QtEntry] = field(default_factory=list)
    tag_ids: Dict[str, int] = field(default_factory=dict)
    tag_list: List[str] = field(default_factory=list)
    total: int = 0
    synced_at: int = 0
    reconciled_at: int = 0
    ready: bool = False
    capped: bool = False


def build_qt_entry(line: bytes, off: int, tag_ids: Dict[str, int],
                   tag_list: List[str]) -> Optional[QtEntry]:
    """一行场景 JSON → 索引条目（tags 做 intern；派生字段复用 window.build_entries）。

    派生规则**不在这里重写**：直接借道 `window.build_entries`，保证「上游窗口」与
    「本地面板」对同一条场景算出的女/男演员、胸型、年龄、日期键完全一致。
    """
    try:
        raw = json.loads(line)
    except (TypeError, ValueError):
        return None
    if not isinstance(raw, dict):
        return None
    built = build_entries([raw])
    if not built:
        return None
    win = built[0]
    if not win.id:
        return None
    id16 = uuid_bytes(win.id)
    if id16 is None:
        return None

    tags: List[int] = []
    for item in raw.get("tags") or []:
        if not isinstance(item, dict):
            continue
        tag_id = str(item.get("id") or "").strip()
        if not tag_id:
            continue
        index = tag_ids.get(tag_id)
        if index is None:
            index = len(tag_list)
            tag_ids[tag_id] = index
            tag_list.append(tag_id)
        tags.append(index)

    updated = raw.get("updated")
    return QtEntry(
        off=off,
        size=len(line),
        id16=id16,
        updated=updated if isinstance(updated, str) else str(updated or ""),
        updated_at=parse_ts(updated),
        has_female=win.has_female,
        has_male=win.has_male,
        has_natural=win.has_natural,
        has_fake=win.has_fake,
        no_age_female=win.no_age_female,
        youngest_age=win.youngest_age,
        submissions=win.submissions,
        date_key=win.date_key,
        composition=win.composition,
        n_female=win.n_female,
        n_trans_female=win.n_trans_female,
        n_male=win.n_male,
        n_trans_male=win.n_trans_male,
        n_other_gender=win.n_other_gender,
        n_no_gender=win.n_no_gender,
        n_performers=win.n_performers,
        tags=tuple(tags),
    )
