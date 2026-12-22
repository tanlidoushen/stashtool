"""自定义媒体库的筛选条件 —— 与 Stash「已保存筛选器（Saved Filters）」同一口径。

设计要点（2026-12 重构）：

1. **配置里存的就是 Stash 自己的 `object_filter` 形状**，不做二次发明：

       {"tags": {"modifier": "INCLUDES_ALL",
                 "value": {"items": [{"id": "189", "label": "180°视角"}],
                           "depth": 0, "excluded": []}},
        "is_missing": {"modifier": "EQUALS", "value": "cover"},
        "path": {"modifier": "EXCLUDES", "value": "/path/to/library"}}

   所以「一键导入已保存筛选器」= 原样搬过来，能力上限就是 Stash 筛选面板
   的上限（标签/演员/工作室/合集/评分/日期/时长/分辨率/码率/缺失标记/路径/
   AND-OR-NOT 组合…），以后 Stash 加字段也不用改配置结构。

2. **只在查询时翻译成 GraphQL 输入**（`to_graphql`）：Stash 的存储格式与
   GraphQL 输入格式并不一致 ——
   - 层级条件（tags/studios/groups/performer_tags）存 `value:{items,depth,excluded}`，
     GraphQL 要 `{value:[id], modifier, depth, excludes}`；
   - `is_missing`/`has_markers` 是 String 字段，不是 criterion；
   - `gender` 是 GenderCriterionInput（`value_list` + 大写枚举）；
   - 布尔条件是 Boolean 字段（`{modifier, value:"true"}` → `true`）；
   - 区间条件要 `value2`。
   这些差异集中在这一个模块里，修一处就全对。

3. **旧配置（tags/logic/paths）在 `Settings.load()` 里迁移成 filter**：
   标签只带 label 不带 id（配置里不该硬编码 Stash 内部 id），
   查询时由 `resolve` 回调按名字换 id；路径由 `library_paths` 生成前缀正则。

4. 自定义库支持 4 种实体（= Emby 侧的媒体库类型）：
   `scenes` / `performers` / `studios` / `movies`（合集）。
   Stash 的 FilterMode 另有 GROUPS/TAGS/IMAGES/GALLERIES/SCENE_MARKERS，
   这些没有对应的 Emby 库形态，导入时跳过并回报原因。
"""
from __future__ import annotations

import logging
import re
from typing import Any, Awaitable, Callable, Dict, List, Optional

from . import library_paths

log = logging.getLogger("stashtool.library_filters")

# 自定义库允许的实体类型 → Stash 侧 FilterMode / 查询入口 / 过滤变量名
MODES: Dict[str, Dict[str, str]] = {
    "scenes": {"stash_mode": "SCENES", "finder": "findScenes", "plural": "scenes",
               "filter_var": "SceneFilterType", "filter_arg": "scene_filter"},
    "performers": {"stash_mode": "PERFORMERS", "finder": "findPerformers", "plural": "performers",
                   "filter_var": "PerformerFilterType", "filter_arg": "performer_filter"},
    "studios": {"stash_mode": "STUDIOS", "finder": "findStudios", "plural": "studios",
                "filter_var": "StudioFilterType", "filter_arg": "studio_filter"},
    "movies": {"stash_mode": "MOVIES", "finder": "findMovies", "plural": "movies",
               "filter_var": "MovieFilterType", "filter_arg": "movie_filter"},
}

MODE_LABELS = {"scenes": "场景", "performers": "演员",
               "studios": "工作室", "movies": "合集"}

# Stash FilterMode → 我们的库类型（导入已保存筛选器时用）
STASH_MODE_TO_MODE = {spec["stash_mode"]: mode for mode, spec in MODES.items()}

# 顶层不是筛选条件的键（属于 find_filter）
_FIND_KEYS = {"q", "page", "per_page", "sort", "direction"}

MODIFIERS = {
    "EQUALS", "NOT_EQUALS", "GREATER_THAN", "LESS_THAN", "IS_NULL", "NOT_NULL",
    "INCLUDES_ALL", "INCLUDES", "EXCLUDES", "MATCHES_REGEX",
    "NOT_MATCHES_REGEX", "BETWEEN", "NOT_BETWEEN",
}

# 嵌套实体过滤器：键 → 该子过滤器对应的模式
NESTED_FILTERS = {
    "scenes_filter": "scenes",
    "performers_filter": "performers",
    "studios_filter": "studios",
    "movies_filter": "movies",
    "groups_filter": "movies",
    "galleries_filter": "movies",
    "tags_filter": "scenes",
    "markers_filter": "scenes",
}

# 层级条件（value 是 {items, depth, excluded}）
_HIERARCHICAL = {
    "scenes": {"tags", "studios", "groups", "performer_tags"},
    "performers": {"tags", "studios", "groups"},
    "studios": {"tags"},
    "movies": {"studios", "tags", "containing_groups", "sub_groups"},
}

# 多值 id 条件（value 是 id 列表）
_MULTI = {
    "scenes": {"performers", "movies", "galleries"},
    "performers": {"performers"},
    "studios": {"parents"},
    "movies": {"performers"},
}

# 整数条件（IntCriterionInput / FloatCriterionInput）
_INT = {
    "scenes": {"id", "file_count", "rating100", "o_counter", "framerate", "bitrate",
               "duration", "tag_count", "performer_count", "performer_age",
               "stash_id_count", "interactive_speed", "resume_time", "play_count",
               "play_duration"},
    "performers": {"birth_year", "age", "height_cm", "penis_length", "tag_count",
                   "scene_count", "marker_count", "image_count", "gallery_count",
                   "play_count", "o_counter", "rating100", "weight", "death_year"},
    "studios": {"rating100", "scene_count", "image_count", "gallery_count",
                "group_count", "tag_count", "child_count"},
    "movies": {"duration", "rating100", "tag_count", "o_counter", "scene_count",
               "containing_group_count", "sub_group_count"},
}

# 日期（DateCriterionInput）与时间戳（TimestampCriterionInput）——两者都是
# {value, value2, modifier}，只是字面量格式不同，翻译时不用区分。
_DATE = {
    "scenes": {"date", "production_date", "last_played_at", "created_at", "updated_at"},
    "performers": {"career_start", "career_end", "birthdate", "death_date",
                   "created_at", "updated_at"},
    "studios": {"created_at", "updated_at"},
    "movies": {"date", "created_at", "updated_at"},
}

# 纯布尔字段（Boolean，不是 criterion）
_BOOL = {
    "scenes": {"organized", "interactive", "performer_favorite"},
    "performers": {"filter_favorites", "ignore_auto_tag"},
    "studios": {"favorite", "ignore_auto_tag", "organized"},
    "movies": set(),
}

# 纯字符串字段（不是 criterion，直接是值）—— is_missing / has_markers：
# Stash 的 GraphQL 定义就是 `String`，存盘格式却是 {modifier, value}。
_PLAIN = {
    "scenes": {"is_missing", "has_markers"},
    "performers": {"is_missing"},
    "studios": {"is_missing"},
    "movies": {"is_missing"},
}

# 单枚举字段（value 是枚举，大小写敏感）
_ENUM = {
    "scenes": {"resolution", "orientation"},
    "performers": {"gender", "circumcised"},
    "studios": set(),
    "movies": set(),
}

# 单枚举字段：Stash 的筛选面板存的是**显示串**（"1080p"/"Landscape"），
# GraphQL 要的是枚举（FULL_HD/LANDSCAPE）；`gender` 的特殊之处是 value_list。
_ENUM_VALUES = {
    "resolution": {"144p": "VERY_LOW", "240p": "LOW", "360p": "R360P",
                   "480p": "STANDARD", "540p": "WEB_HD", "720p": "STANDARD_HD",
                   "1080p": "FULL_HD", "1440p": "QUAD_HD", "4k": "FOUR_K",
                   "5k": "FIVE_K", "6k": "SIX_K", "7k": "SEVEN_K", "8k": "EIGHT_K",
                   "huge": "HUGE"},
    "orientation": {"landscape": "LANDSCAPE", "portrait": "PORTRAIT",
                    "square": "SQUARE"},
}


def _enum_value(field: str, raw: Any) -> Optional[str]:
    """显示串/枚举名 → GraphQL 枚举名（两者都认，大小写不敏感）。"""
    if raw in (None, ""):
        return None
    text = str(raw).strip()
    known = _ENUM_VALUES.get(field)
    if known:
        mapped = known.get(text.lower())
        if mapped:
            return mapped
    return text.upper()


# 每个实体可用的排序字段（`find.sort` 校验用）。清单逐字照 Stash 源码的
# `sceneSortOptions` / `performerSortOptions` / `studioSortOptions` /
# `groupSortOptions`（pkg/sqlite/*.go）——传错 Stash 直接 400，不能放行。
SORT_FIELDS = {
    "scenes": {"bitrate", "created_at", "code", "date", "file_count", "filesize",
               "duration", "file_mod_time", "framerate", "group_scene_number", "id",
               "interactive", "interactive_speed", "last_o_at", "last_played_at",
               "movie_scene_number", "o_counter", "organized", "performer_count",
               "play_count", "play_duration", "resume_time", "path",
               "perceptual_similarity", "random", "rating", "resolution", "studio",
               "tag_count", "title", "updated_at", "performer_age"},
    "performers": {"birthdate", "career_start", "career_end", "created_at",
                   "galleries_count", "height", "id", "images_count", "last_o_at",
                   "last_played_at", "latest_scene", "measurements", "name",
                   "o_counter", "penis_length", "play_count", "random", "rating",
                   "scenes_count", "scenes_duration", "scenes_size", "tag_count",
                   "updated_at", "weight"},
    "studios": {"child_count", "created_at", "galleries_count", "id", "images_count",
                "latest_scene", "name", "o_counter", "o_counter_all", "performer_count",
                "performer_count_all", "scenes_count", "scenes_duration", "scenes_size",
                "scene_markers_count", "random", "rating", "tag_count", "updated_at"},
    "movies": {"created_at", "date", "duration", "id", "name", "random", "rating",
               "scenes_count", "o_counter", "sub_group_description", "sub_group_order",
               "tag_count", "updated_at"},
}

Resolve = Callable[[str, str], Awaitable[Optional[str]]]

# 层级/多值字段 → Stash 实体类型（按名字解析 id 时的查表依据）
_ENTITY = {
    "tags": "tag", "performer_tags": "tag",
    "performers": "performer", "studios": "studio",
    "movies": "movie", "groups": "movie", "containing_groups": "movie",
    "sub_groups": "movie", "galleries": "gallery", "parents": "studio",
}


# --------------------------------------------------------------- 读配置

def mode_of(lib: Optional[Dict[str, Any]]) -> str:
    """自定义库的实体类型；未知/缺省按场景库处理（旧配置）。"""
    if not isinstance(lib, dict):
        return "scenes"
    mode = str(lib.get("mode") or "scenes").strip().lower()
    return mode if mode in MODES else "scenes"


def find_of(lib: Optional[Dict[str, Any]]) -> Dict[str, str]:
    """默认排序（客户端没发 SortBy 时用）：{sort, direction}，没配就是空字典。"""
    if not isinstance(lib, dict):
        return {}
    raw = lib.get("find")
    if not isinstance(raw, dict):
        return {}
    out: Dict[str, str] = {}
    sort = str(raw.get("sort") or "").strip().lower()
    mode = mode_of(lib)
    if sort and (sort in SORT_FIELDS.get(mode, set()) or sort.startswith("random_")):
        out["sort"] = sort
    direction = str(raw.get("direction") or "").strip().upper()
    if direction in {"ASC", "DESC"}:
        out["direction"] = direction
    return out


def is_container(lib: Optional[Dict[str, Any]]) -> bool:
    """演员/工作室/合集型库（Emby 侧是磁贴库，不是场景列表）。"""
    return mode_of(lib) != "scenes"


# --------------------------------------------------------------- 旧配置迁移

def legacy_filter(lib: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """旧配置（tags/logic/paths）→ 保存筛选器形状的 filter。

    标签只写 label（配置里不放 Stash 内部 id），查询时按名字解析；
    路径沿用 `library_paths` 的前缀锚定正则（`/目录01` 不会命中 `/目录010`）。
    """
    if not isinstance(lib, dict):
        return {}
    raw_tags = lib.get("tags") or []
    if isinstance(raw_tags, str):
        raw_tags = [t.strip() for t in raw_tags.replace("，", ",").split(",")]
    items = [{"label": str(t).strip()}
             for t in raw_tags if str(t).strip()]
    out: Dict[str, Any] = {}
    if items:
        logic = str(lib.get("logic") or "any").lower()
        out["tags"] = {
            "modifier": "INCLUDES_ALL" if logic == "all" else "INCLUDES",
            "value": {"items": items, "depth": 0, "excluded": []},
        }
    path_scope = library_paths.criterion(library_paths.library_paths(lib))
    if path_scope:
        out.update(path_scope)
    return out


def filter_of(lib: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """自定义库 → 保存筛选器形状的 filter（新配置直读，旧配置现场转换）。"""
    if not isinstance(lib, dict):
        return {}
    raw = lib.get("filter")
    if isinstance(raw, dict):
        return raw
    return legacy_filter(lib)


# --------------------------------------------------------------- 校验/规范化

def normalise(raw: Any) -> Dict[str, Any]:
    """写入口径：校验并规范化 filter（保存筛选器形状）。抛 ValueError 带字段名。"""
    if raw in (None, "", {}):
        return {}
    if not isinstance(raw, dict):
        raise ValueError("filter 必须是对象")
    return _normalise_object(raw, path="")


def _normalise_object(raw: Dict[str, Any], path: str) -> Dict[str, Any]:
    out: Dict[str, Any] = {}
    for key, value in raw.items():
        name = str(key or "").strip()
        if not name:
            continue
        if name in _FIND_KEYS:
            continue  # find_filter 的东西不该混进 object_filter
        where = f"{path}{name}"
        if name in {"AND", "OR", "NOT"}:
            if isinstance(value, dict):
                out[name] = _normalise_object(value, path=f"{where}.")
            elif isinstance(value, list):
                groups = [_normalise_object(v, path=f"{where}.")
                          for v in value if isinstance(v, dict)]
                groups = [g for g in groups if g]
                if groups:
                    out[name] = groups
            continue
        if isinstance(value, dict):
            if "modifier" not in value:
                # 没有 modifier 的对象只可能是嵌套结构（如自定义字段），
                # 原样保留：查询时的 GraphQL 校验会给出准确报错。
                out[name] = _jsonable(value)
                continue
            modifier = str(value.get("modifier") or "").strip().upper()
            if modifier not in MODIFIERS:
                raise ValueError(f"{where}: 未知比较符 {modifier or '(空)'}")
            cleaned: Dict[str, Any] = {"modifier": modifier}
            for extra in ("value", "value2", "depth", "value_list"):
                if extra in value:
                    cleaned[extra] = _jsonable(value[extra])
            out[name] = cleaned
            continue
        if isinstance(value, (str, bool, int, float, list)):
            out[name] = _jsonable(value)
    return out


def _jsonable(value: Any) -> Any:
    if isinstance(value, dict):
        return {str(k): _jsonable(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_jsonable(v) for v in value]
    return value


# --------------------------------------------------------------- 翻译成 GraphQL

def _as_ids(value: Any) -> List[str]:
    """items / id 列表 → id 列表；没有 id 的项写成 `?名字` 占位，交给 resolve。"""
    out: List[str] = []
    if isinstance(value, dict):
        value = value.get("items") or value.get("value") or []
    if not isinstance(value, list):
        value = [value]
    for item in value:
        if isinstance(item, dict):
            ident = item.get("id")
            if ident not in (None, ""):
                out.append(str(ident))
                continue
            label = item.get("label") or item.get("name")
            if label:
                out.append(f"?{label}")
        elif item not in (None, ""):
            out.append(str(item))
    return out


def _to_int(value: Any) -> Optional[int]:
    """宽松转 int（保存筛选器里数字可能是字符串或浮点）；转不了回 None。"""
    if isinstance(value, bool):
        return int(value)
    if isinstance(value, (int, float)):
        return int(value)
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return None


async def _resolve_ids(values: List[str], kind: Optional[str],
                       resolve: Optional[Resolve]) -> List[str]:
    """把 `?名字` 占位换成 Stash id；解析不出的项直接丢掉（不会放大范围）。"""
    out: List[str] = []
    for value in values:
        if value.startswith("?"):
            label = value[1:]
            tid = await resolve(kind, label) if (resolve and kind) else None
            if tid and tid not in out:
                out.append(str(tid))
            elif not tid:
                log.debug("library filter: 解析不到 %s「%s」，已跳过", kind, label)
            continue
        if value not in out:
            out.append(value)
    return out


async def to_graphql(raw: Any, mode: str = "scenes",
                     resolve: Optional[Resolve] = None) -> Dict[str, Any]:
    """保存筛选器形状 → Stash GraphQL 输入（SceneFilterType 等）。

    `resolve(kind, label)` 只在 filter 里的标签/演员…没有 id 时才被调用
    （旧配置迁移过来的库，以及用户手写的 label）。
    """
    mode = mode if mode in MODES else "scenes"
    if not isinstance(raw, dict):
        return {}
    return await _translate_object(raw, mode, resolve)


async def _translate_object(raw: Dict[str, Any], mode: str,
                            resolve: Optional[Resolve]) -> Dict[str, Any]:
    out: Dict[str, Any] = {}
    for key, value in raw.items():
        name = str(key or "").strip()
        if not name or name in _FIND_KEYS:
            continue
        if name in {"AND", "OR", "NOT"}:
            # Stash 的 schema 里这三个都是**单个** SceneFilterType（不是列表）。
            # 手写 JSON 里出现列表时：AND/NOT 可以合并成一个对象（语义等价），
            # OR 列表没法表达（合并会变成 AND），直接报错而不是悄悄改语义。
            if isinstance(value, dict):
                nested = await _translate_object(value, mode, resolve)
                if nested:
                    out[name] = nested
            elif isinstance(value, list):
                parts = []
                for item in value:
                    if isinstance(item, dict):
                        nested = await _translate_object(item, mode, resolve)
                        if nested:
                            parts.append(nested)
                if name == "OR" and len(parts) > 1:
                    raise ValueError("OR 只能是一个对象（Stash 的 OR 不接受列表）")
                merged = {}
                for part in parts:
                    merged.update(part)
                if merged:
                    out[name] = merged
            continue
        if name in NESTED_FILTERS and isinstance(value, dict):
            nested = await _translate_object(value, NESTED_FILTERS[name], resolve)
            if nested:
                out[name] = nested
            continue
        if isinstance(value, dict) and "modifier" in value:
            translated, skip = await _translate_criterion(name, value, mode, resolve)
            if translated is not None and not skip:
                out[name] = translated
            continue
        if isinstance(value, (str, bool, int, float, list)):
            out[name] = _coerce_plain(name, mode, value)
    return out


def _coerce_plain(name: str, mode: str, value: Any) -> Any:
    """布尔字段的值可能是字符串 "true"/"false"（Stash 存盘格式）。"""
    if name in _BOOL.get(mode, set()) and isinstance(value, str):
        return value.strip().lower() == "true"
    if name in _INT.get(mode, set()) and isinstance(value, str) and value.strip().isdigit():
        return int(value)
    return value


async def _translate_criterion(name: str, raw: Dict[str, Any], mode: str,
                               resolve: Optional[Resolve]):
    """单个条件 → (GraphQL 值, 是否丢弃)。"""
    modifier = str(raw.get("modifier") or "EQUALS").strip().upper()
    value = raw.get("value")
    value2 = raw.get("value2")
    kind = _ENTITY.get(name)

    if name in _PLAIN.get(mode, set()):
        # is_missing / has_markers：GraphQL 是 String，只有 EQUALS 有意义
        if modifier == "EQUALS" and isinstance(value, str):
            return value, False
        log.debug("library filter: %s 只支持 EQUALS（收到 %s），已跳过", name, modifier)
        return None, True

    if name in _BOOL.get(mode, set()):
        flag = value if isinstance(value, bool) else str(value or "").strip().lower() == "true"
        if modifier == "NOT_EQUALS":
            flag = not flag
        return flag, False

    if name in _ENUM.get(mode, set()):
        if name == "gender":
            values = value if isinstance(value, list) else [value]
            values = [str(v).strip().upper() for v in values if str(v or "").strip()]
            if modifier == "EQUALS" and len(values) == 1:
                return {"value": values[0], "modifier": "EQUALS"}, False
            return {"value_list": values, "modifier": modifier}, False
        if name == "circumcised":
            return {"value": value, "modifier": modifier}, False
        single = value[0] if isinstance(value, list) and value else value
        mapped = _enum_value(name, single)
        if not mapped:
            return None, True
        return {"value": mapped, "modifier": modifier}, False

    if name in _HIERARCHICAL.get(mode, set()) or name in _MULTI.get(mode, set()):
        # IS_NULL/NOT_NULL 作用于整体 ids 不成立，Stash 面板也不提供
        if modifier in {"IS_NULL", "NOT_NULL"}:
            return None, True
        ids = await _resolve_ids(_as_ids(value), kind, resolve)
        excludes = []
        source = value if isinstance(value, dict) else {}
        for key in ("excluded", "excludes"):
            if source.get(key):
                excludes = await _resolve_ids(_as_ids(source.get(key)), kind, resolve)
                break
        out: Dict[str, Any] = {"value": ids, "modifier": modifier}
        if name in _HIERARCHICAL.get(mode, set()):
            try:
                out["depth"] = int(source.get("depth", 0))
            except (TypeError, ValueError):
                out["depth"] = 0
            if excludes:
                out["excludes"] = excludes
        elif excludes:
            out["excludes"] = excludes
        return out, False

    if name in _INT.get(mode, set()):
        if modifier in {"IS_NULL", "NOT_NULL"}:
            # IntCriterionInput.value 是 Int!，表达不了空值
            return None, True
        first = _to_int(value)
        if first is None:
            return None, True
        out = {"value": first, "modifier": modifier}
        if modifier in {"BETWEEN", "NOT_BETWEEN"}:
            second = _to_int(value2)
            if second is None:
                return None, True
            out["value2"] = second
        return out, False

    if name in _DATE.get(mode, set()):
        if modifier in {"IS_NULL", "NOT_NULL"}:
            return {"value": "", "modifier": modifier}, False
        out = {"value": str(value or ""), "modifier": modifier}
        if modifier in {"BETWEEN", "NOT_BETWEEN"}:
            out["value2"] = str(value2 or "")
        return out, False

    # 其余一律按 StringCriterionInput 处理（title/path/details/url…）
    if isinstance(value, list):
        value = value[0] if value else ""
    if modifier in {"IS_NULL", "NOT_NULL"}:
        return {"value": "", "modifier": modifier}, False
    if value is None:
        return None, True
    out = {"value": _coerce_plain(name, mode, value), "modifier": modifier}
    if modifier in {"BETWEEN", "NOT_BETWEEN"} and value2 is not None:
        out["value2"] = _coerce_plain(name, mode, value2)
    return out, False


# --------------------------------------------------------------- 展示/摘要

def label_lines(raw: Any, mode: str = "scenes", limit: int = 6) -> List[str]:
    """filter → 人类可读摘要（管理界面卡片与导入预览用，不做精确语义）。"""
    lines: List[str] = []
    if not isinstance(raw, dict):
        return lines
    for key, value in raw.items():
        if key in _FIND_KEYS or key in {"AND", "OR", "NOT"}:
            continue
        if not isinstance(value, dict):
            lines.append(f"{key}：{value}")
            continue
        modifier = str(value.get("modifier") or "").upper()
        value = value.get("value")
        if isinstance(value, dict):
            items = value.get("items") or []
            names = [str(i.get("label") or i.get("id") or "") for i in items
                     if isinstance(i, dict)]
            text = "、".join([n for n in names if n])
        elif isinstance(value, list):
            text = "、".join(str(v) for v in value)
        else:
            text = "" if value is None else str(value)
        lines.append(f"{key} {_MODIFIER_ZH.get(modifier, modifier)} {text}".strip())
        if len(lines) >= limit:
            break
    return lines


_MODIFIER_ZH = {
    "EQUALS": "=", "NOT_EQUALS": "≠", "GREATER_THAN": ">", "LESS_THAN": "<",
    "INCLUDES": "包含", "INCLUDES_ALL": "同时包含", "EXCLUDES": "排除",
    "MATCHES_REGEX": "匹配", "NOT_MATCHES_REGEX": "不匹配",
    "BETWEEN": "介于", "NOT_BETWEEN": "不在区间", "IS_NULL": "为空",
    "NOT_NULL": "不为空",
}


# --------------------------------------------------------------- 库身份 / 创建

def next_library_id(existing) -> str:
    """分配未占用的 clib-N（取最小空闲整数；迁移与导入共用同一口径）。"""
    used = {str(lib.get("id") or "") for lib in (existing or []) if isinstance(lib, dict)}
    index = 1
    while f"clib-{index}" in used:
        index += 1
    return f"clib-{index}"


def unique_library_name(name: str, existing) -> str:
    """重名自动加 (2)/(3)…（与已有序号不冲突）；空名返回空串交给调用方报错。"""
    wanted = str(name or "").strip()
    if not wanted:
        return ""
    used = {str(lib.get("name") or "").casefold() for lib in (existing or [])
            if isinstance(lib, dict)}
    if wanted.casefold() not in used:
        return wanted
    seq = 2
    while f"{wanted} ({seq})".casefold() in used:
        seq += 1
    return f"{wanted} ({seq})"


def create_library(spec: Dict[str, Any], existing=()) -> Dict[str, Any]:
    """给一条自定义媒体库分配身份并规范化（迁移与导入共用；不合法抛 ValueError）。

    - id：给了且未被占用就沿用；缺省/占用/格式不合法时分配最小空闲 clib-N；
    - name：必填，重名自动加 (2)/(3)…；
    - mode：缺省按旧配置推断（默认场景库）；显式给了非法值抛错；
    - filter：新配置过 `normalise`；旧配置（tags/logic/paths）现场换算；
    - find：只留合法 sort/direction，非法排序值抛错（与 settings 写入口径一致）。
    """
    if not isinstance(spec, dict):
        raise ValueError("第 1 项必须是对象")
    existing = [lib for lib in (existing or []) if isinstance(lib, dict)]
    raw_mode = str(spec.get("mode") or "").strip().lower()
    if raw_mode and raw_mode not in MODES:
        raise ValueError("库类型必须是 " + " / ".join(MODES))
    mode = raw_mode or mode_of(spec)
    raw_filter = spec.get("filter")
    if isinstance(raw_filter, dict) and raw_filter:
        library_filter = normalise(raw_filter)
    else:
        library_filter = normalise(legacy_filter({**spec, "mode": mode}))
    name = unique_library_name(str(spec.get("name") or "").strip(), existing)
    if not name:
        raise ValueError("缺少媒体库名称")
    lib_id = str(spec.get("id") or "").strip()
    used_ids = {str(lib.get("id") or "") for lib in existing}
    if not re.fullmatch(r"clib-[a-z0-9][a-z0-9_-]*", lib_id) or lib_id in used_ids:
        lib_id = next_library_id(existing)
    find: Dict[str, str] = {}
    raw_find = spec.get("find")
    if isinstance(raw_find, dict):
        sort = str(raw_find.get("sort") or "").strip().lower()
        direction = str(raw_find.get("direction") or "").strip().upper()
        if sort:
            if sort not in SORT_FIELDS.get(mode, set()) and not re.fullmatch(r"random_\d+", sort):
                raise ValueError(f"{name}: {mode} 不支持按 {sort} 排序")
            find["sort"] = sort
        if direction in {"ASC", "DESC"}:
            find["direction"] = direction
        elif direction:
            raise ValueError(f"{name}: 排序方向必须是 ASC 或 DESC")
    entry: Dict[str, Any] = {"id": lib_id, "name": name, "mode": mode, "filter": library_filter}
    if find:
        entry["find"] = find
    source = str(spec.get("source") or "").strip()
    if source:
        entry["source"] = source
    return entry

def find_library(settings, lib_id: str) -> Optional[Dict[str, Any]]:
    """按 id 在 settings.CUSTOM_LIBRARIES 里找自定义库配置（没有返回 None）。"""
    for lib in (settings.get("CUSTOM_LIBRARIES") if hasattr(settings, "get") else None) or []:
        if isinstance(lib, dict) and lib.get("id") == lib_id:
            return lib
    return None
