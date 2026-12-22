"""下载 / 文件刮削共用的媒体规则读取与解析（docs/95 §6、docs/96 §5）。

规则不再写死在各个 worker / classify / dedupe 里：
- 视频扩展名、临时/待整理目录段、复制副本命名等都在设置页可见可改；
- 这里只负责「从 settings 读值 + 容错默认 + 正则/扩展名归一」；
- 现有调用方不传 settings 时一律回落到与改造前一致的默认值（离线门禁照旧）；
- 共用默认值/枚举（视频扩展名、个人关键词、归类类型、下载网盘/搬运方式）也在这里
  定义一次：schema 的 Field.default / choices、flow_rules 校验、classify 判定都从这里取。

读取口径与 `stashtool.settings.Settings.get` 兼容：单个 `get(key)` 调用，
缺键 / None / 空串都回默认（假 settings 替身只需要实现 `get(key)`）。
"""
from __future__ import annotations

import re
from functools import lru_cache
from typing import Any, Iterable, List, Optional, Sequence, Tuple

DEFAULT_VIDEO_EXTS: Tuple[str, ...] = (
    "mp4", "mkv", "avi", "wmv", "mov", "ts", "m2ts", "flv",
    "webm", "rmvb", "mpg", "mpeg", "m4v", "iso", "strm",
)

# 下载流程规则取值（schema 的 choices、flow_rules 校验、classify 判定、前端选项同源）
CLASSIFY_CONTENT_TYPES: Tuple[str, ...] = ("auto", "western", "jav")
DEFAULT_CLASSIFY_KEYWORDS: Tuple[str, ...] = (
    "onlyfans", "only fans", "fansly", "manyvids", "justforfans",
)
DOWNLOAD_BACKENDS: Tuple[str, ...] = ("cd2", "pikpak")
DOWNLOAD_SOURCE_KINDS: Tuple[str, ...] = ("cd2", "pikpak")
MOVE_ACTIONS: Tuple[str, ...] = ("move", "copy")

_EXT_SPLIT_RE = re.compile(r"[,;，、\s]+")
_TAGS_SPLIT_RE = re.compile(r"[,;，、]+")


def _get(settings: Any, key: str) -> Any:
    if settings is None:
        return None
    try:
        return settings.get(key)
    except Exception:  # noqa: BLE001 —— 配置读不到就按默认规则走
        return None


def setting_bool(settings: Any, key: str, default: bool) -> bool:
    """布尔设置：真 bool / 字符串 0/false/no/off 都认；缺键回默认。"""
    value = _get(settings, key)
    if value is None:
        return bool(default)
    if isinstance(value, bool):
        return value
    text = str(value).strip().lower()
    if not text:
        return bool(default)
    return text not in ("0", "false", "no", "off")


def setting_int(settings: Any, key: str, default: int,
                minimum: Optional[int] = None, maximum: Optional[int] = None) -> int:
    value = _get(settings, key)
    try:
        number = int(float(value)) if value not in (None, "") else int(default)
    except (TypeError, ValueError):
        number = int(default)
    if minimum is not None:
        number = max(int(minimum), number)
    if maximum is not None:
        number = min(int(maximum), number)
    return number


def setting_text(settings: Any, key: str, default: str = "", *, strip: bool = True) -> str:
    value = _get(settings, key)
    if value is None or (isinstance(value, str) and not value.strip()):
        return default
    text = str(value)
    return text.strip() if strip else text


def setting_tags(settings: Any, key: str, default: Iterable[str]) -> List[str]:
    """标签/关键词清单：列表或逗号/分号/顿号串都吃；**不按空格切**（`only fans` 是词组）。

    明确保存成空列表（[ ]）表示「用户清空了这条规则」，原样回空列表；
    只有缺键 / None / 假 settings 才回默认清单。
    """
    fallback = [str(item).strip() for item in (default or []) if str(item or "").strip()]
    value = _get(settings, key)
    if value is None:
        return list(fallback)
    if isinstance(value, str):
        raw: Iterable[Any] = _TAGS_SPLIT_RE.split(value)
    elif isinstance(value, (list, tuple, set)):
        raw = value
    else:
        return list(fallback)
    out: List[str] = []
    seen: set[str] = set()
    for item in raw:
        text = str(item or "").strip()
        if not text:
            continue
        key_text = text.casefold()
        if key_text in seen:
            continue
        seen.add(key_text)
        out.append(text)
    return out


def parse_exts(raw: Any, default: Sequence[str] = DEFAULT_VIDEO_EXTS) -> Tuple[str, ...]:
    """扩展名清单归一：去点、小写、去空、去重；空值回默认。"""
    fallback = tuple(str(x).strip().lower().lstrip(".") for x in default if str(x).strip())
    if raw is None:
        return fallback
    if isinstance(raw, str):
        items: Iterable[Any] = _EXT_SPLIT_RE.split(raw)
    elif isinstance(raw, (list, tuple, set)):
        items = raw
    else:
        return fallback
    out: List[str] = []
    for item in items:
        text = str(item or "").strip().lower().lstrip(".")
        if text and text not in out:
            out.append(text)
    return tuple(out) or fallback


def video_exts(settings: Any = None) -> Tuple[str, ...]:
    raw = _get(settings, "VIDEO_EXTS") if settings is not None else None
    return parse_exts(raw)


def is_video_name(name: str, exts: Optional[Sequence[str]] = None) -> bool:
    text = str(name or "").strip().lower()
    if not text:
        return False
    suffixes = tuple(exts) if exts else DEFAULT_VIDEO_EXTS
    return text.endswith(tuple("." + ext.lstrip(".") for ext in suffixes))


def video_regex(exts: Optional[Sequence[str]] = None) -> str:
    """给 Stash `path MATCHES_REGEX` 用的后缀正则（与原 `VIDEO_PATH_REGEX` 同形）。"""
    suffixes = [ext for ext in (exts or DEFAULT_VIDEO_EXTS) if str(ext).strip()]
    body = "|".join(re.escape(str(ext).strip().lower().lstrip(".")) for ext in suffixes)
    return r"\.(" + body + r")$"


def compile_pattern(pattern: Optional[str], default: str = "", *,
                    flags: int = 0) -> re.Pattern:
    """编译正则；空值回默认，非法正则也回默认（保存时 settings 层会先拦一道）。"""
    text = str(pattern or "").strip() or str(default or "").strip()
    for candidate in (text, str(default or "").strip()):
        if not candidate:
            continue
        try:
            return re.compile(candidate, flags)
        except re.error:
            continue
    return re.compile(r"(?!)", flags)          # 永不匹配的兜底


@lru_cache(maxsize=64)
def exts_regex_cached(exts: Tuple[str, ...]) -> str:
    return video_regex(exts)
