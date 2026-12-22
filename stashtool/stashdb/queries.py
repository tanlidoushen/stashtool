"""stashdb GraphQL 查询的唯一真相源。

移植来源：Go 侧 `main.go` 的 `prefetchSceneFields` / `buildPrefetchQuery` /
`validPrefetchFilter`。与 Go 的差别只有一处（docs/90 §7.2）：

- Go 由前端拼好整段 filter 串，后端只能做「花括号深度 + 关键字」的黑名单校验；
- 这里改为**结构化 scope → 白名单字段拼串**，用户值一律走 `json.dumps` 转义，
  非法输入在拼串前就报错（`ValueError`），不给「拼串逃逸」留空间。

字段集只在这里定义：上游 schema 演进时改这一个常量，前端 `card.js` 同步。
"""
from __future__ import annotations

import datetime
import hashlib
import json
from typing import Any, Dict, Iterable, List, Optional, Tuple

# 与 Go `prefetchSceneFields` / 前端 `_sceneFields()` 逐字段一致。
SCENE_FIELDS = """
                    id
                    updated
                    code
                    title
                    date
                    duration
                    studio { id name }
                    images { id }
                    fingerprints {
                        hash
                        algorithm
                        submissions
                        reports
                    }
                    urls {
                        url
                    }
                    performers {
                        performer {
                            id
                            name
                            gender
                            country
                            is_favorite
                            birth_date
                            age
                            breast_type
                            images { id }
                        }
                    }"""

# 合法排序枚举（与 Go `prefetchSortWhitelist` 一致）；其余回落 UPDATED_AT。
SORT_WHITELIST = {
    "DATE", "TITLE", "TRENDING", "POPULARITY",
    "CREATED_AT", "UPDATED_AT", "DURATION",
}
DEFAULT_SORT = "UPDATED_AT"

# scope 白名单键（docs/90 §6.1）；别的键一律丢弃，避免脏输入进入缓存 key。
SCOPE_KEYS = ("text", "tags", "tag_modifier", "performers", "studios", "favorites")

# UI 的 modifier → stash-box GraphQL 枚举。
TAG_MODIFIERS = {"ALL": "INCLUDES_ALL", "OR": "INCLUDES", "EXCLUDE": "EXCLUDES"}
DEFAULT_TAG_MODIFIER = "ALL"
# 旧前端/旧深链把「任一」写成 ANY；后端两种都收，统一成 OR（不能因为别名就 400）。
TAG_MODIFIER_ALIASES = {"ANY": "OR"}


def normalize_tag_modifier(value: Any) -> str:
    """标签组合方式 → 白名单键（ANY 是 OR 的旧别名）；非法值直接抛 ValueError。"""
    text = str(value or DEFAULT_TAG_MODIFIER).strip().upper()
    text = TAG_MODIFIER_ALIASES.get(text, text)
    if text not in TAG_MODIFIERS:
        raise ValueError("tag_modifier 非法：%r" % (value,))
    return text


# 演员详情页「出演场景」的排序白名单。值 = 上游 SceneSortEnum；空串 = 纯本地排序（不下推）。
# 界面只露出四项，且四项都能由同一份全量数据本地算出等价序（见 docs/90 §22.7）：
# `default` = `updated`、`date` = `date`、`age` = 最年轻女演员、`submissions` = 指纹提交合计。
# `created_at` / `duration` 留在白名单里只为兼容旧深链（`Scene` 上没有 `created` 字段，不能本地算）。
# 「人气」已移除：上游 `SceneSortEnum.POPULARITY` 是服务端内部算的，`Scene` 不暴露任何热度数值，
# 拿不到原始字段就排不出等价序。
PERFORMER_SCENE_SORTS = {
    "default": "UPDATED_AT",
    "date": "DATE",
    "age": "",
    "submissions": "",
    "created_at": "CREATED_AT",
    "duration": "DURATION",
}
LOCAL_SCENE_SORTS = ("age", "submissions")
DEFAULT_PERFORMER_SCENE_SORT = "date"


def normalize_performer_scene_sort(value: Any) -> str:
    """演员页排序键 → 白名单键；未知回落默认（永不把脏值拼进 GraphQL）。"""
    text = str(value or "").strip().lower()
    return text if text in PERFORMER_SCENE_SORTS else DEFAULT_PERFORMER_SCENE_SORT


# 收藏筛选：stash-box 的 `favorites` 是枚举（不是布尔），与 Go 前端的
# `favorites: PERFORMER|STUDIO|ALL` 一致。
FAVORITE_ENUM = ("PERFORMER", "STUDIO", "ALL")

# 拼串前的黑名单：花括号会闭合 input 对象，mutation/__ 是注入/内省的入口。
_BAD_SUBSTRINGS = ("{", "}", "__")
# 只拦真正的注入关键字：`query` 可能是正常片名/标签名的一部分，不能一刀切。
_BAD_KEYWORDS = ("mutation", "subscription")

_MAX_TEXT = 400
_MAX_IDS = 200
_SEP = ",\n                "


# ---------------------------------------------------------------- 校验

def _check_value(value: Any, field: str) -> str:
    """校验单个用户值：必须是字符串，且不含花括号/注入关键字。"""
    if not isinstance(value, str):
        raise ValueError(f"{field} 必须是字符串")
    text = value.strip()
    lowered = text.lower()
    for bad in _BAD_SUBSTRINGS:
        if bad in text:
            raise ValueError(f"{field} 含非法字符 {bad!r}")
    for bad in _BAD_KEYWORDS:
        if bad in lowered:
            raise ValueError(f"{field} 含非法关键字 {bad!r}")
    return text


def _id_list(value: Any, field: str) -> List[str]:
    """id 列表：字符串或字符串列表 → 去空、去重、排序后的列表。"""
    if value is None:
        return []
    if isinstance(value, str):
        raw: Iterable[Any] = [value]
    elif isinstance(value, (list, tuple, set)):
        raw = value
    else:
        raise ValueError(f"{field} 必须是字符串或字符串列表")
    out = {_check_value(item, field) for item in raw}
    out.discard("")
    items = sorted(out)
    if len(items) > _MAX_IDS:
        raise ValueError(f"{field} 数量超过上限 {_MAX_IDS}")
    return items


def _json_list(items: List[str]) -> str:
    """JSON 数组字面量（值已被校验，这里再转义一次保证引号/反斜杠正确）。"""
    return "[" + ",".join(json.dumps(item, ensure_ascii=False) for item in items) + "]"


# ---------------------------------------------------------------- scope

def normalize_scope(scope: Any) -> Dict[str, Any]:
    """规范化 scope：只留白名单键、id 去重排序、modifier 大写、favorites 归一为枚举。

    输出稳定（同一语义的 scope 得到同一个 dict），供 `scope_id` 做缓存 key。
    ValueError：类型不对 / modifier 非法 / 值含非法字符。
    """
    if scope is None:
        scope = {}
    if not isinstance(scope, dict):
        raise ValueError("scope 必须是对象")

    text = scope.get("text")
    if text is None or text == "":
        text = ""
    elif not isinstance(text, str):
        raise ValueError("text 必须是字符串")
    else:
        text = text.strip()
        if len(text) > _MAX_TEXT:
            raise ValueError(f"text 长度超过上限 {_MAX_TEXT}")
        if text:
            text = _check_value(text, "text")

    modifier = normalize_tag_modifier(scope.get("tag_modifier") or DEFAULT_TAG_MODIFIER)

    favorites = scope.get("favorites")
    if favorites is None or favorites == "":
        favorites = None
    elif isinstance(favorites, bool):
        favorites = "ALL" if favorites else None
    elif isinstance(favorites, str):
        value = favorites.strip().upper()
        if value in ("", "NONE", "FALSE"):
            favorites = None
        elif value in FAVORITE_ENUM:
            favorites = value
        else:
            raise ValueError(f"favorites 非法：{favorites!r}")
    else:
        raise ValueError("favorites 必须是枚举字符串或 null")

    return {
        "text": text,
        "tags": _id_list(scope.get("tags"), "tags"),
        "tag_modifier": modifier,
        "performers": _id_list(scope.get("performers"), "performers"),
        "studios": _id_list(scope.get("studios"), "studios"),
        "favorites": favorites,
    }


def canonical_scope(scope: Any) -> str:
    """规范化 scope 的规范 JSON 串（键有序、无多余空白）——md5 的输入。"""
    return json.dumps(normalize_scope(scope), sort_keys=True,
                      ensure_ascii=False, separators=(",", ":"))


def scope_id(scope: Any) -> str:
    """scope 的缓存 key 段：md5(规范 JSON)。语义相同 → 同一个 id。"""
    return hashlib.md5(canonical_scope(scope).encode("utf-8")).hexdigest()


def filter_cache_key(scope_sig: str, filter_str: str, sort_field: str,
                     from_: int, count: int, direction: str = "DESC") -> str:
    """窗口磁盘缓存 key：md5(scope|filter|sort|dir|from|count)。

    方向必须进 key：`人气 ASC` 与 `人气 DESC` 是两段完全不同的窗口（2026-12 加）。
    """
    dir_name = "ASC" if str(direction or "").strip().upper() == "ASC" else "DESC"
    raw = "%s|%s|%s|%s|%d|%d" % (scope_sig, filter_str, sort_field, dir_name,
                                  int(from_), int(count))
    return hashlib.md5(raw.encode("utf-8")).hexdigest()


# ---------------------------------------------------------------- 过滤串

def _ymd_text(value: int) -> str:
    """YYYYMMDD 整数 → 上游 Date 标量要的 `YYYY-MM-DD`。"""
    return "%04d-%02d-%02d" % (value // 10000, (value // 100) % 100, value % 100)


def _shift_days(value: int, days: int) -> Optional[int]:
    """YYYYMMDD ± N 天；非法日期返回 None。"""
    try:
        day = datetime.date(value // 10000, (value // 100) % 100, value % 100)
    except ValueError:
        return None
    day += datetime.timedelta(days=days)
    return day.year * 10000 + day.month * 100 + day.day


def date_bound(date_from: Any = 0, date_to: Any = 0) -> Optional[Tuple[str, str]]:
    """发行日期区间 → 上游 `date` 条件（value, modifier）；没有条件返回 None。

    上游 `SceneFilterType.date` 是 `DateCriterionInput`，`CriterionModifier` 里**没有 BETWEEN**，
    一个 input 只能带一个边界。所以只推**一个**边界：区间有结束端就推结束端（结果集从结束端
    往回数，正好落在区间里），只有起点就推起点；另一端由本地 `apply_view` 兜底。

    modifier 语义是「严格大于/小于某个日期」，所以两端各偏移一天，让边界日整天都留在区间内。

    上游的日期比较是**字符串**语义（实测 2026-12）：只填年份的日期（`"2020"`）是完整日期的前缀，
    比 `"2020-01-01"` 小，所以 `date < "2020-01-01"` 会把「2020 年」的年份日期一起带进来
    （实测 250 条窗口里 177 条是这种脏数据，本地再过滤就只剩 73 条可用）。
    结束端正好是 12-31 时把边界写成裸年份 `"2020"`：`"2020" < "2020"` 不成立 → 2020 年的
    年份日期被挡在外面，而 2019 年的完整日期 / 年份日期都还在区间内。
    """
    try:
        end = int(date_to or 0)
    except (TypeError, ValueError):
        end = 0
    try:
        start = int(date_from or 0)
    except (TypeError, ValueError):
        start = 0
    if end > 0:
        shifted = _shift_days(end, 1)
        if shifted:
            month = (shifted // 100) % 100
            day = shifted % 100
            if month == 1 and day == 1:
                return (str(shifted // 10000), "LESS_THAN")
            return (_ymd_text(shifted), "LESS_THAN")
    if start > 0:
        shifted = _shift_days(start, -1)
        if shifted:
            return (_ymd_text(shifted), "GREATER_THAN")
    return None


def build_scene_filter(scope: Any, date_from: Any = 0, date_to: Any = 0) -> str:
    """结构化 scope → `queryScenes(input:{…})` 里的过滤串（不含首尾逗号）。

    空 tags 不加条件（等于不过滤）；但 EXCLUDE + 空 tags 报 ValueError——
    否则「排除空集」会被上游当成「不过滤」，语义静默反转。

    `date_from` / `date_to`（YYYYMMDD，0 = 不限）把发行日期区间**下推给上游**：
    只在前端窗口里过滤时，114 万条全站数据里「2019 年」这种条件永远命中的是窗口那一小段，
    看起来就像「年份筛选被固定住了」。下推后 `total` 也是上游真实命中数。
    """
    norm = normalize_scope(scope)
    cond: List[str] = []

    if norm["text"]:
        cond.append("text: " + json.dumps(norm["text"], ensure_ascii=False))

    tags = norm["tags"]
    if tags:
        cond.append("tags: { value: %s, modifier: %s }"
                    % (_json_list(tags), TAG_MODIFIERS[norm["tag_modifier"]]))
    elif norm["tag_modifier"] == "EXCLUDE":
        raise ValueError("tag_modifier=EXCLUDE 但 tags 为空：会静默变成「不过滤」")

    if norm["performers"]:
        cond.append("performers: { value: %s, modifier: INCLUDES }"
                    % _json_list(norm["performers"]))
    if norm["studios"]:
        cond.append("studios: { value: %s, modifier: INCLUDES }"
                    % _json_list(norm["studios"]))
    if norm["favorites"] is not None:
        cond.append("favorites: " + norm["favorites"])

    bound = date_bound(date_from, date_to)
    if bound is not None:
        cond.append('date: { value: "%s", modifier: %s }' % bound)

    return _SEP.join(cond)


# ---------------------------------------------------------------- 查询

def normalize_sort(sort_field: Any) -> str:
    """排序枚举归一：非白名单回落 UPDATED_AT（与 Go 一致）。"""
    value = str(sort_field or "").strip().upper()
    return value if value in SORT_WHITELIST else DEFAULT_SORT


def build_prefetch_query(filter_str: str, sort_field: str, direction: str = "DESC") -> str:
    """预读窗口查询：`$page` / `$per_page` 变量；方向默认 DESC（窗口轴 UPDATED_AT DESC），
    `人气` 排序可切 ASC（`window.query()` 在 method=popularity 时把方向透传进来）。

    `filter_str` 必须是 `build_scene_filter` 的产物；这里仍做一次形态校验
    （花括号深度归零 + 无内省/operation 关键字），防止调用方绕过白名单直接塞串。
    """
    sort_name = normalize_sort(sort_field)
    dir_name = "ASC" if str(direction or "").strip().upper() == "ASC" else "DESC"
    body = (filter_str or "").strip()
    if body:
        _validate_filter_fragment(body)
        body = _SEP + body
    return (
        "query PrefetchScenes($page: Int!, $per_page: Int!) {\n"
        "    queryScenes(input: {\n"
        "        page: $page,\n"
        "        per_page: $per_page,\n"
        "        sort: %s,\n"
        "        direction: %s%s\n"
        "    }) {\n"
        "        count\n"
        "        scenes {%s\n"
        "        }\n"
        "    }\n"
        "}" % (sort_name, dir_name, body, SCENE_FIELDS)
    )


def _validate_filter_fragment(fragment: str) -> None:
    """过滤串形态校验（等价 Go `validPrefetchFilter`，更严：禁止反引号/注释）。"""
    # 标签组筛选会把 150+ 个 tag id 展进 tags 条件（_MAX_IDS=200，约 9KB）——上限放宽到 16KB
    if len(fragment) > 16384:
        raise ValueError("过滤串过长")
    lowered = fragment.lower()
    for bad in ("mutation", "subscription", "__schema", "__type", "```"):
        if bad in lowered:
            raise ValueError(f"过滤串含非法关键字 {bad!r}")
    depth = 0
    for ch in fragment:
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth < 0:
                raise ValueError("过滤串花括号不配对")
    if depth != 0:
        raise ValueError("过滤串花括号不配对")


# ---------------------------------------------------------------- 其它查询
# 前端 scope 联想用（同样集中在这里，不散落）。B4（tags.py）直接 import。

_SEARCH_TAG_QUERY = """
query SearchTag($term: String!) {
    searchTag(term: $term) {
        id
        name
    }
}"""

_SEARCH_PERFORMERS_QUERY = """
query SearchPerformers($term: String!, $limit: Int!) {
    searchPerformers(term: $term, limit: $limit) {
        count
        performers {
            id
            name
            gender
            scene_count
            images { id }
        }
    }
}"""

_SEARCH_STUDIOS_QUERY = """
query SearchStudios($term: String!, $limit: Int!) {
    searchStudio(term: $term, limit: $limit) {
        id
        name
        aliases
        parent { id name }
    }
}"""

_FIND_PERFORMER_BY_ID_QUERY = """
query FindPerformer($id: ID!) {
    findPerformer(id: $id) {
        id
        name
        gender
        scene_count
        images { id }
    }
}"""

_FIND_STUDIO_BY_ID_QUERY = """
query FindStudio($id: ID!) {
    findStudio(id: $id) {
        id
        name
        aliases
        parent { id name }
    }
}"""


def build_search_tag_query() -> str:
    return _SEARCH_TAG_QUERY


def build_search_performers_query() -> str:
    """演员名搜索（筛选面板的「演员」选择器）：返回 id/名字/性别/作品数/首图。"""
    return _SEARCH_PERFORMERS_QUERY


def build_search_studios_query() -> str:
    """工作室名搜索（「工作室」选择器）：带 parent，用来在结果里显示归属网络。"""
    return _SEARCH_STUDIOS_QUERY


def build_find_performer_by_id_query() -> str:
    """按 UUID 反查演员（用户直接粘贴 ID / 详情页链接时）。"""
    return _FIND_PERFORMER_BY_ID_QUERY


def build_find_studio_by_id_query() -> str:
    """按 UUID 反查工作室（同上）。"""
    return _FIND_STUDIO_BY_ID_QUERY


# ---------------------------------------------------------------- 演员详情页
# docs/90 §13：字段集与排序白名单只在这里定义（上游 schema 演进时改这一处）。
#
# ⚠️ 部署版 stashdb.org 的 `PerformerSortEnum` **没有** `SHARED_SCENE_COUNT`
# （开源 develop 分支有，实测线上 422），也**没有** `Performer.queryScenes` 字段。
# 所以「场景搭档」只能按上游支持的枚举排序，共同作品数逐行用 count 查询现算。

PERFORMER_FIELDS = """
                    id
                    name
                    disambiguation
                    deleted
                    merged_into_id
                    aliases
                    gender
                    birth_date
                    death_date
                    age
                    height
                    hair_color
                    eye_color
                    ethnicity
                    country
                    career_start_year
                    career_end_year
                    breast_type
                    band_size
                    cup_size
                    waist_size
                    hip_size
                    tattoos { location description }
                    piercings { location description }
                    urls { url site { id name } }
                    images { id url width height }
                    is_favorite
                    scene_count
                    studios {
                        scene_count
                        studio { id name parent { id name } }
                    }"""

# 小写 UI 键 → 上游枚举（顺序即前端下拉顺序）。
# 部署版 `PerformerSortEnum` 的可用值见 docs/90 §13.1；**没有** SHARED_SCENE_COUNT。
PAIRING_SORTS = {
    "scene_count": "SCENE_COUNT",
    "name": "NAME",
    "birthdate": "BIRTHDATE",
    "career_start_year": "CAREER_START_YEAR",
    "debut": "DEBUT",
    "last_scene": "LAST_SCENE",
    "created_at": "CREATED_AT",
}
DEFAULT_PAIRING_SORT = "scene_count"

# GenderFilterEnum（含 UNKNOWN = 上游「未标注」）。
PAIRING_GENDERS = ("UNKNOWN", "FEMALE", "MALE", "TRANSGENDER_FEMALE",
                   "TRANSGENDER_MALE", "INTERSEX", "NON_BINARY")


def normalize_pairing_sort(value: Any) -> str:
    """UI 排序键 → 白名单键；未知回落默认（永不把脏值拼进 GraphQL）。"""
    text = str(value or "").strip().lower()
    return text if text in PAIRING_SORTS else DEFAULT_PAIRING_SORT


def normalize_pairing_gender(value: Any) -> str:
    """性别筛选：合法枚举原样（大写）返回，其它给空串（= 不筛选）。"""
    text = str(value or "").strip().upper()
    return text if text in PAIRING_GENDERS else ""


def build_performer_query() -> str:
    """详情：一次 `findPerformer` 取全（含 studios 分组与全部图片/外链）。"""
    return (
        "query PerformerDetail($id: ID!) {\n"
        "    findPerformer(id: $id) {%s\n"
        "    }\n"
        "}" % PERFORMER_FIELDS
    )


def build_favorite_performer_mutation() -> str:
    """收藏/取消收藏演员（stash-box 的 `favoritePerformer`，收藏状态跟着 API Key 的账号走）。

    实测（2026-12，stashdb.org）：`favoritePerformer(id: ID!, favorite: Boolean!): Boolean!`；
    `PerformerUpdateInput` 里**没有** favorite 字段，别走 `performerUpdate`。
    """
    return (
        "mutation FavoritePerformer($id: ID!, $favorite: Boolean!) {\n"
        "    favoritePerformer(id: $id, favorite: $favorite)\n"
        "}\n"
    )


SCENE_DETAIL_FIELDS = """
                    id
                    title
                    details
                    release_date
                    production_date
                    duration
                    director
                    code
                    deleted
                    created
                    updated
                    urls {
                        url
                        site { id name }
                    }
                    studio {
                        id
                        name
                        images { id }
                    }
                    performers {
                        as
                        performer {
                            id
                            name
                            gender
                            country
                            birth_date
                            age
                            breast_type
                            is_favorite
                            images { id }
                        }
                    }
                    tags { id name aliases }
                    images { id width height }
                    fingerprints {
                        hash
                        algorithm
                        duration
                        submissions
                        reports
                    }
"""


def build_scene_detail_query() -> str:
    """单个场景详情（docs/90 §19.1）：`findScene` 一次取全，字段 = `SCENE_DETAIL_FIELDS`。"""
    return (
        "query SceneDetail($id: ID!) {\n"
        "    findScene(id: $id) {%s\n"
        "    }\n"
        "}\n" % SCENE_DETAIL_FIELDS
    )


def build_performer_scenes_query(tags: Optional[List[str]] = None,
                                 tag_modifier: str = DEFAULT_TAG_MODIFIER,
                                 date_from: Any = 0, date_to: Any = 0,
                                 parent_studio: str = "") -> str:
    """出演场景：演员条件 + 可选工作室条件（`$studios` 为 null/空 = 不筛选，实测等价）
    + 可选标签条件（演员页的「标签筛选」，口径与浏览页一致：全部包含 / 任一 / 排除）
    + 可选的发行日期区间（下推上游 `SceneQueryInput.date`，见 `date_bound()`）
    + 可选的父工作室/网络（`parentStudio`，上游按 UUID 收，含其全部子站）。

    排序由 `$sort` / `$dir` 变量给（默认 DATE DESC，与上游演员页同口径）。
    """
    tag_clause = ""
    ids = _id_list(tags, "tags")
    if ids:
        modifier = normalize_tag_modifier(tag_modifier)
        tag_clause = ",\n        tags: { value: %s, modifier: %s }" % (
            _json_list(ids), TAG_MODIFIERS[modifier])
    date_clause = ""
    bound = date_bound(date_from, date_to)
    if bound:
        date_clause = ",\n        date: { value: %s, modifier: %s }" % (
            json.dumps(bound[0]), bound[1])
    parent_clause = ""
    parent_id = str(parent_studio or "").strip()
    if parent_id:
        parent_clause = ",\n        parentStudio: %s" % json.dumps(_check_value(parent_id, "parentStudio"))
    return (
        "query PerformerScenes($id: ID!, $page: Int!, $per: Int!, $studios: [ID!],\n"
        "    $sort: SceneSortEnum!, $dir: SortDirectionEnum!) {\n"
        "    queryScenes(input: {\n"
        "        page: $page,\n"
        "        per_page: $per,\n"
        "        sort: $sort,\n"
        "        direction: $dir,\n"
        "        performers: { value: [$id], modifier: INCLUDES },\n"
        "        studios: { value: $studios, modifier: INCLUDES }%s%s%s\n"
        "    }) {\n"
        "        count\n"
        "        scenes {%s\n"
        "        }\n"
        "    }\n"
        "}\n" % (date_clause, parent_clause, tag_clause, SCENE_FIELDS)
    )


def build_pairings_query() -> str:
    """场景搭档：`queryPerformers(performed_with:)`，row 内不带共同作品数（见上注）。"""
    return (
        "query PerformerPairings(\n"
        "    $id: ID!, $names: String, $gender: GenderFilterEnum,\n"
        "    $page: Int!, $per: Int!, $sort: PerformerSortEnum!, $dir: SortDirectionEnum!\n"
        ") {\n"
        "    queryPerformers(input: {\n"
        "        performed_with: $id,\n"
        "        names: $names,\n"
        "        gender: $gender,\n"
        "        page: $page,\n"
        "        per_page: $per,\n"
        "        sort: $sort,\n"
        "        direction: $dir\n"
        "    }) {\n"
        "        count\n"
        "        performers {\n"
        "            id\n"
        "            name\n"
        "            gender\n"
        "            is_favorite\n"
        "            deleted\n"
        "            scene_count\n"
        "            images { id }\n"
        "        }\n"
        "    }\n"
        "}"
    )


def build_shared_count_query() -> str:
    """两人同片数：`INCLUDES_ALL` + 只取 count（实测 0.35s/条，需缓存）。"""
    return (
        "query SharedScenes($a: ID!, $b: ID!) {\n"
        "    queryScenes(input: {\n"
        "        per_page: 1,\n"
        "        performers: { value: [$a, $b], modifier: INCLUDES_ALL }\n"
        "    }) { count }\n"
        "}"
    )


# ---------------------------------------------------------------- 工作室详情页
# docs/90 §14：部署版 `Studio` 上**没有** `scene_count`、`StudioSortEnum` 只有
# NAME/CREATED_AT/UPDATED_AT（实测 422），所以作品数一律用 queryScenes 的 count 现算；
# 子工作室列表走 `sub_studios(input: StudioQueryInput)`，演员走 `queryPerformers(studio_id:)`。

STUDIO_FIELDS = """
                    id
                    name
                    aliases
                    deleted
                    is_favorite
                    parent { id name }
                    urls { url site { name } }
                    images { id width height }"""


def build_studio_detail_query() -> str:
    """详情：基础字段 + 子工作室数 + 演员数（各取 count，条目留给各自的列表端点）。"""
    return (
        "query StudioDetail($id: ID!) {\n"
        "    findStudio(id: $id) {%s\n"
        "        sub_studios(input: { per_page: 1 }) { count }\n"
        "        performers(input: { per_page: 1 }) { count }\n"
        "    }\n"
        "}" % STUDIO_FIELDS
    )


def build_studio_scenes_query(scope: str = "all", tags: Optional[List[str]] = None,
                              tag_modifier: str = DEFAULT_TAG_MODIFIER,
                              date_from: Any = 0, date_to: Any = 0) -> str:
    """工作室场景：`all` = 含子工作室（`parentStudio`），`self` = 只算本工作室。

    ⚠️ `SceneQueryInput.parentStudio` 是 **String**（不是 IDCriterionInput），
    实测父工作室有 4652 条、自身 0 条，说明它确实含后代。

    可选条件（docs/90 §25，与演员页/浏览页同口径）：

    - `tags` + `tag_modifier`：全部包含 / 任一 / 排除（见 `TAG_MODIFIERS`）；
    - 发行日期：只推**一个**边界（上游 `date` 没有 BETWEEN，见 `date_bound()`），
      两端都填时另一端由 `StudioService` 在本地过滤（走本地排序那条路）。

    排序/方向走变量 `$sort` / `$dir`；本地排序的两项（年龄/提交数）传 `DATE DESC`
    先拉窗口，再在本地重排。
    """
    tag_clause = ""
    ids = _id_list(tags, "tags")
    if ids:
        modifier = normalize_tag_modifier(tag_modifier)
        tag_clause = ",\n        tags: { value: %s, modifier: %s }" % (
            _json_list(ids), TAG_MODIFIERS[modifier])
    date_clause = ""
    bound = date_bound(date_from, date_to)
    if bound:
        date_clause = ",\n        date: { value: %s, modifier: %s }" % (
            json.dumps(bound[0]), bound[1])
    if str(scope).strip().lower() == "self":
        signature = "($id: ID!, $page: Int!, $per: Int!, $sort: SceneSortEnum!, $dir: SortDirectionEnum!)"
        condition = "studios: { value: [$id], modifier: INCLUDES }"
    else:
        # `$id` 在 all 分支里用不到，别声明：GraphQL 对「声明未使用」的变量直接报错。
        signature = "($parent: String!, $page: Int!, $per: Int!, $sort: SceneSortEnum!, $dir: SortDirectionEnum!)"
        condition = "parentStudio: $parent"
    return (
        "query StudioScenes%s {\n"
        "    queryScenes(input: {\n"
        "        page: $page,\n"
        "        per_page: $per,\n"
        "        sort: $sort,\n"
        "        direction: $dir,\n"
        "        %s%s%s\n"
        "    }) {\n"
        "        count\n"
        "        scenes {%s\n"
        "        }\n"
        "    }\n"
        "}\n" % (signature, condition, date_clause, tag_clause, SCENE_FIELDS)
    )


def build_studio_performers_query() -> str:
    """工作室演员：`queryPerformers(studio_id:)`（父工作室通常为 0，演员挂在子工作室上）。"""
    return (
        "query StudioPerformers(\n"
        "    $id: ID!, $names: String, $gender: GenderFilterEnum,\n"
        "    $page: Int!, $per: Int!, $sort: PerformerSortEnum!, $dir: SortDirectionEnum!\n"
        ") {\n"
        "    queryPerformers(input: {\n"
        "        studio_id: $id,\n"
        "        names: $names,\n"
        "        gender: $gender,\n"
        "        page: $page,\n"
        "        per_page: $per,\n"
        "        sort: $sort,\n"
        "        direction: $dir\n"
        "    }) {\n"
        "        count\n"
        "        performers {\n"
        "            id\n"
        "            name\n"
        "            gender\n"
        "            age\n"
        "            country\n"
        "            breast_type\n"
        "            is_favorite\n"
        "            deleted\n"
        "            scene_count\n"
        "            images { id }\n"
        "        }\n"
        "    }\n"
        "}"
    )


def build_sub_studios_query() -> str:
    """子工作室列表：`findStudio(id).sub_studios(input:)`（分页/名字/排序都走 StudioQueryInput）。"""
    return (
        "query SubStudios(\n"
        "    $id: ID!, $names: String, $page: Int!, $per: Int!,\n"
        "    $sort: StudioSortEnum!, $dir: SortDirectionEnum!\n"
        ") {\n"
        "    findStudio(id: $id) {\n"
        "        sub_studios(input: {\n"
        "            names: $names,\n"
        "            page: $page,\n"
        "            per_page: $per,\n"
        "            sort: $sort,\n"
        "            direction: $dir\n"
        "        }) {\n"
        "            count\n"
        "            studios {\n"
        "                id\n"
        "                name\n"
        "                deleted\n"
        "                is_favorite\n"
        "                images { id }\n"
        "            }\n"
        "        }\n"
        "    }\n"
        "}"
    )


__all__ = [
    "SCENE_FIELDS",
    "SORT_WHITELIST",
    "DEFAULT_SORT",
    "SCOPE_KEYS",
    "TAG_MODIFIERS",
    "TAG_MODIFIER_ALIASES",
    "normalize_tag_modifier",
    "PERFORMER_SCENE_SORTS",
    "LOCAL_SCENE_SORTS",
    "DEFAULT_PERFORMER_SCENE_SORT",
    "normalize_performer_scene_sort",
    "FAVORITE_ENUM",
    "PERFORMER_FIELDS",
    "PAIRING_SORTS",
    "DEFAULT_PAIRING_SORT",
    "PAIRING_GENDERS",
    "normalize_pairing_sort",
    "normalize_pairing_gender",
    "build_performer_query",
    "build_favorite_performer_mutation",
    "SCENE_DETAIL_FIELDS",
    "build_scene_detail_query",
    "build_performer_scenes_query",
    "build_pairings_query",
    "build_shared_count_query",
    "STUDIO_FIELDS",
    "build_studio_detail_query",
    "build_studio_scenes_query",
    "build_studio_performers_query",
    "build_sub_studios_query",
    "normalize_scope",
    "canonical_scope",
    "scope_id",
    "filter_cache_key",
    "build_scene_filter",
    "build_prefetch_query",
    "normalize_sort",
    "build_search_tag_query",
    "build_search_performers_query",
    "build_search_studios_query",
    "build_find_performer_by_id_query",
    "build_find_studio_by_id_query",
]