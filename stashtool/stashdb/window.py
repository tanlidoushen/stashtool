"""StashDB 窗口服务：按 (scope, sort, from, count) 抓一段场景，后端做过滤/排序/分页。

移植来源：Go 侧 `main.go` 的 `crawlRange` / `loadRangeCached` / `winEntry` /
`buildWinEntries` / `windowHandler`（docs/90 §7.3 是权威形状）。

三层结构（顺序即命中顺序）：

1. 内存 LRU（`WIN_STORE_MAX` 个已解析窗口，避免每次请求重复解析 5 万条派生字段）；
2. 磁盘缓存 `cache/windows/<md5>.json`（跨重启复用，TTL 见 `STASHDB_WINDOW_TTL_HOURS`）；
3. 上游分页抓取（`BATCH=250` 条/页，`Semaphore(4)` 并发；单页失败只记日志）。

`apply_view` / `sort_indices` / `window_meta` 是 B6（快捷标签本地面板）复用的模块级函数，
签名不能改——两处筛选/排序必须是同一份实现，否则上下两套面板结果会对不上。
"""
from __future__ import annotations

import asyncio
import logging
import os
import time
from collections import OrderedDict
from dataclasses import dataclass
from typing import Any, Dict, Iterable, List, Optional, Sequence, Set

from .client import StashDBError
from .queries import (
    DEFAULT_SORT,
    build_prefetch_query,
    build_scene_filter,
    filter_cache_key,
    normalize_scope,
    normalize_sort,
    scope_id,
)
from .store import Store

log = logging.getLogger("stashtool.stashdb.window")

# 与 Go 侧常量逐条一致（docs/90 §7.3）
BATCH = 250            # 每页抓取条数；窗口 from 也对齐到它
MAX_ALL = 50000        # 单次窗口绝对上限
ALL_FALLBACK = 20000   # 「全爬」遇到超大结果集时的回落上限（防呆）
WIN_STORE_MAX = 4      # 内存窗口 LRU 上限（大窗可达百 MB，故取小值）
PER_PAGE_MAX = 1000    # 单页条数上限
DEFAULT_PER_PAGE = 40
CRAWL_CONCURRENCY = 4

BREAST_NATURAL = "natural"
BREAST_FAKE = "fake"

# 发现流预热（docs/90 §35）：与前端空条件 /window 同一组窗口参数
FEED_WARM_SORTS = ("TRENDING", "CREATED_AT")
FEED_WARM_COUNT = 250


# ---------------------------------------------------------------- 日期口径

def parse_date_parts(value: Any) -> tuple[int, int, int, bool]:
    """解析 JS `new Date()` 能接受的前缀：`1996` / `1996-05` / `1996-05-12` / ISO 带时间。

    缺省月日按 1 处理（`new Date("1996")` → 1996-01-01）。这是 Go 侧专门修过的坑：
    只写年份的生日如果当非法值丢掉，会让这些场景永远漏过年龄筛选。
    """
    if not isinstance(value, str):
        return 0, 0, 0, False
    text = value.strip()
    if len(text) < 4:
        return 0, 0, 0, False
    if len(text) > 10:
        text = text[:10]  # ISO 带时间 → 只取日期前缀
    head = text[:4]
    if not head.isdigit():
        return 0, 0, 0, False
    year = int(head)
    if year < 1:
        return 0, 0, 0, False
    month, day = 1, 1
    if len(text) >= 7 and text[4] == "-":
        part = text[5:7]
        if part.isdigit() and 1 <= int(part) <= 12:
            month = int(part)
    if len(text) >= 10 and text[7] == "-":
        part = text[8:10]
        if part.isdigit() and 1 <= int(part) <= 31:
            day = int(part)
    return year, month, day, True


def date_sort_key(value: Any) -> int:
    """日期 → 可数值比较的 YYYYMMDD；解析不出返回 0（与前端 `_dateKey` 同口径）。"""
    year, month, day, ok = parse_date_parts(value)
    if not ok:
        return 0
    return year * 10000 + month * 100 + day


def age_at_scene(birth: Any, scene: Any) -> int:
    """拍摄时的年龄（复刻前端 `calculateAgeAtScene`）；算不出返回 -1。"""
    by, bm, bd, ok1 = parse_date_parts(birth)
    sy, sm, sd, ok2 = parse_date_parts(scene)
    if not ok1 or not ok2:
        return -1
    age = sy - by
    if sm < bm or (sm == bm and sd < bd):
        age -= 1
    return age


# ---------------------------------------------------------------- 派生条目

# 「女演员」= 性别记为女 + 跨性别女：卡片上跨性别女也按女显示，若这里只算 FEMALE，
# 用户会看到「必须有女演员」把带 ⚧ 女的场景整条藏掉（实测示例标签A语料 10,758 场）。
# 「男演员」保持原版口径只算 MALE（跨性别男不计，见 DESIGN.md 附录 K）。
FEMALE_GENDERS = ("FEMALE", "TRANSGENDER_FEMALE")

# 场景构成（互斥分类，由 has_female/has_male 派生；用来替代原来「必须有女/必须有男」
# 两个互相纠缠的布尔开关：用户直接挑要哪几类场景，而不是在脑子里组合两个维度）。
COMPOSE_BOTH = "both"                # 有女有男
COMPOSE_FEMALE_ONLY = "female_only"  # 有女无男（女女 / 单人女）
COMPOSE_MALE_ONLY = "male_only"      # 无女有男（男同为主）
COMPOSE_OTHER = "other"              # 无女无男（无性别记录、只有非二元/跨性别男等）
COMPOSITIONS = (COMPOSE_BOTH, COMPOSE_FEMALE_ONLY, COMPOSE_MALE_ONLY, COMPOSE_OTHER)

# 「演员条件」：按性别数人数做规则（比「互斥分类」细，形状照 Stash 的 criterion：
# 字段 + 比较符 + 数值，多条 AND 叠加）。gender 取值见 GENDER_RULE_KEYS。
GENDER_RULE_KEYS = (
    "female_all",    # 女演员：FEMALE + 跨性别女
    "male_all",      # 男演员：MALE + 跨性别男
    "female",        # 仅 FEMALE
    "male",          # 仅 MALE
    "trans_female",  # 跨性别女
    "trans_male",    # 跨性别男
    "other_gender",  # 其它明确性别：非二元 / 间性 / UNKNOWN 枚举
    "unknown",       # 完全没有性别记录
    "any",           # 演员总数（含没有性别记录）
)
GENDER_RULE_OPS = ("gte", "eq", "lte")   # 至少 / 正好 / 至多
MAX_GENDER_RULES = 6


@dataclass
class WinEntry:
    """窗口内单条场景：原始 JSON + 排序/过滤所需的派生字段。"""

    raw: Dict[str, Any]
    id: str = ""
    has_female: bool = False
    has_male: bool = False          # 有 MALE 演员（不含跨性别男）
    has_natural: bool = False       # 有「天然胸」的非男演员
    has_fake: bool = False          # 有「增强/假体」的非男演员
    no_age_female: bool = False     # 有女演员，但至少一位缺生日/生日解析不出
    youngest_age: int = -1          # 最小女演员年龄；-1 = 无
    submissions: int = 0            # 指纹提交数合计
    date_key: int = 0               # 发行日期 YYYYMMDD；0 = 解析不出
    composition: str = COMPOSE_OTHER  # 场景构成（见 COMPOSITIONS）
    # 演员性别计数（「演员条件」用；female_all = FEMALE + 跨性别女）
    n_female: int = 0
    n_trans_female: int = 0
    n_male: int = 0
    n_trans_male: int = 0
    n_other_gender: int = 0   # 非二元 / 间性 / UNKNOWN 枚举
    n_no_gender: int = 0      # 上游没有性别记录
    n_performers: int = 0     # 演员条目总数


def _breast_mark(value: Any) -> str:
    """stash-box `BreastTypeEnum` → 内部标记；NA/空/其它一律算未知（空串）。"""
    if value == "NATURAL":
        return BREAST_NATURAL
    if value == "FAKE":
        return BREAST_FAKE
    return ""


def gender_count(entry: Any, key: str) -> int:
    """按规则键取该场景对应性别的人数；未知键返回 0。"""
    if key == "female_all":
        return entry.n_female + entry.n_trans_female
    if key == "male_all":
        return entry.n_male + entry.n_trans_male
    if key == "female":
        return entry.n_female
    if key == "male":
        return entry.n_male
    if key == "trans_female":
        return entry.n_trans_female
    if key == "trans_male":
        return entry.n_trans_male
    if key == "other_gender":
        return entry.n_other_gender
    if key == "unknown":
        return entry.n_no_gender
    if key == "any":
        return entry.n_performers
    return 0


def gender_rules_match(entry: Any, rules: Sequence[Dict[str, Any]]) -> bool:
    """多条规则全部满足（AND）才算命中。"""
    for rule in rules or ():
        if not isinstance(rule, dict):
            continue
        count = gender_count(entry, str(rule.get("gender") or ""))
        value = _as_int(rule.get("value"))
        op = str(rule.get("op") or "gte")
        if op == "gte" and count < value:
            return False
        if op == "lte" and count > value:
            return False
        if op == "eq" and count != value:
            return False
    return True


def build_entries(scenes: Iterable[Any]) -> List[WinEntry]:
    """原始场景 → WinEntry 列表（口径逐条照 Go `buildWinEntries`）。"""
    entries: List[WinEntry] = []
    for raw in scenes or []:
        if not isinstance(raw, dict):
            continue  # 结构不对的条目跳过（前端也渲染不了）
        entry = WinEntry(raw=raw, id=str(raw.get("id") or ""),
                         date_key=date_sort_key(raw.get("date")))
        for fp in raw.get("fingerprints") or []:
            if isinstance(fp, dict):
                try:
                    entry.submissions += int(fp.get("submissions") or 0)
                except (TypeError, ValueError):
                    continue
        for item in raw.get("performers") or []:
            performer = item.get("performer") if isinstance(item, dict) else None
            if not isinstance(performer, dict):
                continue
            gender = performer.get("gender")
            entry.n_performers += 1
            if gender == "FEMALE":
                entry.n_female += 1
            elif gender == "MALE":
                entry.n_male += 1
            elif gender == "TRANSGENDER_FEMALE":
                entry.n_trans_female += 1
            elif gender == "TRANSGENDER_MALE":
                entry.n_trans_male += 1
            elif gender:
                entry.n_other_gender += 1
            else:
                entry.n_no_gender += 1
            if gender == "MALE":
                entry.has_male = True
                continue
            # 胸型只统计非男演员（与卡片胸型图标的显示范围一致）
            mark = _breast_mark(performer.get("breast_type"))
            if mark == BREAST_NATURAL:
                entry.has_natural = True
            elif mark == BREAST_FAKE:
                entry.has_fake = True
            if gender not in FEMALE_GENDERS:
                continue
            entry.has_female = True
            birth = performer.get("birth_date")
            if not birth:
                entry.no_age_female = True
                continue
            age = age_at_scene(birth, raw.get("date"))
            if age < 0:
                entry.no_age_female = True  # 生日/拍摄日期解析不出 → 同样算不出年龄
                continue
            if entry.youngest_age < 0 or age < entry.youngest_age:
                entry.youngest_age = age
        if entry.has_female and entry.has_male:
            entry.composition = COMPOSE_BOTH
        elif entry.has_female:
            entry.composition = COMPOSE_FEMALE_ONLY
        elif entry.has_male:
            entry.composition = COMPOSE_MALE_ONLY
        else:
            entry.composition = COMPOSE_OTHER
        entries.append(entry)
    return entries


# ---------------------------------------------------------------- 过滤/排序

_VIEW_DEFAULTS: Dict[str, Any] = {
    "method": "default",
    "direction": "desc",
    "compositions": [],       # 场景构成白名单；空 = 不限制（旧前端只发 hideNoFemale/Male）
    "genderRules": [],        # 演员条件：按性别人数过滤，多条 AND
    "hideNoFemale": False,
    "hideNoMale": False,
    "breast": "none",
    "hideYoungFemaleAge": 0,
    "femaleAgeMin": 0,
    "femaleAgeMax": 0,
    "noAgeFemale": "none",
    "releaseFrom": 0,
    "releaseTo": 0,
    "localFilter": "none",
}

_INT_VIEW_KEYS = ("hideYoungFemaleAge", "femaleAgeMin", "femaleAgeMax", "releaseFrom", "releaseTo")
_STR_VIEW_KEYS = ("method", "direction", "breast", "noAgeFemale", "localFilter")
_BOOL_VIEW_KEYS = ("hideNoFemale", "hideNoMale")


def composition_filter(view: Dict[str, Any]) -> set:
    """取「要保留哪几类场景」的集合；空集 = 不限制。

    新字段 `compositions` 优先；没给时按旧的两个布尔开关换算：
      只发 hideNoFemale → {both, female_only}；只发 hideNoMale → {both, male_only}；两个都发 → {both}。
    """
    raw = (view or {}).get("compositions")
    if isinstance(raw, (list, tuple, set)):
        picked = {str(item).strip().lower() for item in raw}
        return picked & set(COMPOSITIONS)
    hide_female = bool((view or {}).get("hideNoFemale"))
    hide_male = bool((view or {}).get("hideNoMale"))
    if hide_female and hide_male:
        return {COMPOSE_BOTH}
    if hide_female:
        return {COMPOSE_BOTH, COMPOSE_FEMALE_ONLY}
    if hide_male:
        return {COMPOSE_BOTH, COMPOSE_MALE_ONLY}
    return set()


def _as_int(value: Any) -> int:
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


def normalize_gender_rules(raw: Any) -> List[Dict[str, Any]]:
    """演员条件归一：只留合法 gender/op，数值夹到 0~50，最多 MAX_GENDER_RULES 条。"""
    rules: List[Dict[str, Any]] = []
    if not isinstance(raw, (list, tuple)):
        return rules
    for item in list(raw)[:MAX_GENDER_RULES]:
        if not isinstance(item, dict):
            continue
        gender = str(item.get("gender") or "").strip().lower()
        op = str(item.get("op") or "").strip().lower()
        if gender not in GENDER_RULE_KEYS or op not in GENDER_RULE_OPS:
            continue
        value = _as_int(item.get("value"))
        rules.append({"gender": gender, "op": op, "value": max(0, min(50, value))})
    return rules


def normalize_view(view: Any) -> Dict[str, Any]:
    """视图参数归一：缺省补默认值、数值转 int、字符串小写。

    `maxFemaleAge` 是 Go 侧请求字段名，`femaleAgeMax` 是 docs/90 §6.1 的字段名，
    两个都收（前端/旧代理迁移期都可能发）。
    """
    if not isinstance(view, dict):
        view = {}
    out: Dict[str, Any] = dict(_VIEW_DEFAULTS)
    for key in _INT_VIEW_KEYS:
        if key in view:
            out[key] = _as_int(view.get(key))
    if "femaleAgeMax" not in view and "maxFemaleAge" in view:
        out["femaleAgeMax"] = _as_int(view.get("maxFemaleAge"))
    for key in _STR_VIEW_KEYS:
        value = view.get(key)
        if value is not None:
            out[key] = str(value).strip().lower()
    for key in _BOOL_VIEW_KEYS:
        if key in view:
            out[key] = bool(view.get(key))
    out["compositions"] = sorted(composition_filter(view))
    out["genderRules"] = normalize_gender_rules(view.get("genderRules"))
    if out["direction"] not in ("asc", "desc"):
        out["direction"] = "desc"
    if out["method"] not in ("default", "age", "submissions", "date", "popularity"):
        out["method"] = "default"
    # 排序字段的「自然方向」：年龄默认最年轻在前（asc）、提交数默认最多在前（desc）。
    # 只有调用方**明确**给了 direction 才用它的值；没给就走自然方向，
    # 否则「选年龄」会继承上一次的 desc 变成最年长在前（用户看就是「方向不对」）。
    if "direction" not in view:
        if out["method"] == "age":
            out["direction"] = "asc"
        elif out["method"] == "submissions":
            out["direction"] = "desc"
    return out


def apply_view(entries: Sequence[WinEntry], view: Dict[str, Any]) -> List[int]:
    """过滤：返回命中的下标（顺序沿用窗口序）。

    过滤顺序与 Go `windowHandler` 一致：hideNoFemale → hideNoMale → breast →
    release 区间 → 年龄区间 → noAgeFemale → localFilter。

    localFilter 需要「哪些 id 在本地库」的判断结果，由调用方通过
    `view["localIds"]`（id 集合）传入；未传时视为**没有**任何本地匹配
    （`hide` 保留全部、`only` 命中空集），与本地索引缺失时的降级一致。
    """
    v = view or {}
    compositions = composition_filter(v)      # 空集 = 不限制
    gender_rules = normalize_gender_rules(v.get("genderRules"))
    breast = v.get("breast") or "none"
    hide_young = _as_int(v.get("hideYoungFemaleAge"))
    age_min = _as_int(v.get("femaleAgeMin"))
    age_max = _as_int(v.get("femaleAgeMax", v.get("maxFemaleAge")))
    no_age_mode = (v.get("noAgeFemale") or "none")
    release_from = _as_int(v.get("releaseFrom"))
    release_to = _as_int(v.get("releaseTo"))
    local_mode = (v.get("localFilter") or "none")
    local_ids = v.get("localIds")

    out: List[int] = []
    for index, entry in enumerate(entries):
        if compositions and entry.composition not in compositions:
            continue
        if gender_rules and not gender_rules_match(entry, gender_rules):
            continue
        if breast == BREAST_NATURAL and not entry.has_natural:
            continue
        if breast == BREAST_FAKE and not entry.has_fake:
            continue
        # 发行日期区间：解析不出的日期（date_key=0）一并隐藏（与前端同口径）
        if release_from > 0 or release_to > 0:
            if entry.date_key == 0:
                continue
            if release_from > 0 and entry.date_key < release_from:
                continue
            if release_to > 0 and entry.date_key > release_to:
                continue
        if entry.has_female:
            if hide_young > 0 and entry.youngest_age >= 0 and entry.youngest_age <= hide_young:
                continue
            # 年龄区间按「场景里最年轻的女演员」判定；算不出年龄的交给 noAgeFemale
            if age_min > 0 and entry.youngest_age >= 0 and entry.youngest_age < age_min:
                continue
            if age_max > 0 and entry.youngest_age >= 0 and entry.youngest_age > age_max:
                continue
        if no_age_mode == "hide" and entry.no_age_female:
            continue
        if no_age_mode == "only" and not entry.no_age_female:
            continue
        if local_mode in ("hide", "only"):
            has_local = bool(local_ids) and entry.id in local_ids
            if local_mode == "hide" and has_local:
                continue
            if local_mode == "only" and not has_local:
                continue
        out.append(index)
    return out


def sort_indices(indices: Sequence[int], entries: Sequence[WinEntry],
                 method: str, direction: str) -> List[int]:
    """排序：稳定排序，返回新列表（不改入参）。

    - `age`：女演员年龄 asc（最年轻在前，默认）/ desc（最年长在前），无年龄恒末尾；
    - `submissions`：指纹提交数 desc（默认）/ asc；
    - `date`：发行日期 desc（新→旧，默认）/ asc（旧→新），无日期恒末尾；
    - 其它（`default` / `popularity`）：保持窗口序（上游已经按 UPDATED_AT / POPULARITY 排好），不排。

    方向为空串的老调用按「默认」处理（age 升序、submissions 降序），不看大小写。
    """
    idx = list(indices)
    text = str(direction or "").strip().lower()
    ascending = text == "asc"
    if method == "age":
        def age_key(i):
            age = entries[i].youngest_age
            if age < 0:
                return (1, 0)                  # 无年龄恒末尾（两个方向都一样）
            return (0, age if ascending else -age)
        idx.sort(key=age_key)
    elif method == "submissions":
        idx.sort(key=lambda i: entries[i].submissions if ascending else -entries[i].submissions)
    elif method == "date":
        if ascending:
            idx.sort(key=lambda i: (entries[i].date_key == 0, entries[i].date_key))
        else:
            idx.sort(key=lambda i: (entries[i].date_key == 0, -entries[i].date_key))
    return idx


def window_meta(from_: int, count: int, total: int) -> Dict[str, int]:
    """窗口元信息（Go 同款）：N=窗口条数，K=窗口总数，k=当前窗口序号（1 起）。"""
    n = _as_int(count)
    frm = max(0, _as_int(from_))
    tot = max(0, _as_int(total))
    if n <= 0:
        return {"N": n, "K": 1, "k": 1}
    k = tot // n + (1 if tot % n else 0)
    return {"N": n, "K": max(1, k), "k": frm // n + 1}


def effective_count(total: int, all_flag: bool) -> int:
    """「全爬」自适应：装得下就整集抓，超大结果集回落到防呆上限。"""
    if not all_flag:
        return 0
    return total if total <= MAX_ALL else ALL_FALLBACK


# ---------------------------------------------------------------- 服务

@dataclass
class _WinData:
    key: str
    scope: str
    from_: int
    count: int
    total: int
    entries: List[WinEntry]
    synced_at: int
    cached: bool = False
    all_flag: bool = False


def _clamp_range(req: Dict[str, Any]) -> tuple[int, int]:
    """from 对齐 BATCH 边界；count 落在 [1, MAX_ALL]。"""
    from_ = max(0, _as_int(req.get("from")))
    from_ = (from_ // BATCH) * BATCH
    count = _as_int(req.get("count"))
    if count <= 0:
        count = BATCH
    if count > MAX_ALL:
        count = MAX_ALL
    return from_, count


def _clamp_page(req: Dict[str, Any]) -> tuple[int, int]:
    page = _as_int(req.get("page"))
    if page < 1:
        page = 1
    per_page = _as_int(req.get("perPage"))
    if per_page < 1:
        per_page = DEFAULT_PER_PAGE
    if per_page > PER_PAGE_MAX:
        per_page = PER_PAGE_MAX
    return page, per_page


class WindowService:
    """窗口服务单例（由 `Runtime.window()` 懒加载）。"""

    def __init__(self, runtime):
        self.rt = runtime
        self.store: Store = runtime.store
        self._mem: "OrderedDict[str, _WinData]" = OrderedDict()
        self._sem: Optional[asyncio.Semaphore] = None
        self._loop_id: Optional[int] = None
        self._locks: Dict[str, asyncio.Lock] = {}
        self._locks_loop: Optional[int] = None

    # -- 并发原语（按事件循环重建：测试里会多次 asyncio.run）
    def _primitives(self) -> None:
        loop_id = id(asyncio.get_running_loop())
        if self._loop_id != loop_id:
            self._sem = asyncio.Semaphore(CRAWL_CONCURRENCY)
            self._locks = {}
            self._locks_loop = loop_id
            self._loop_id = loop_id

    def _lock_for(self, key: str) -> asyncio.Lock:
        loop_id = id(asyncio.get_running_loop())
        if self._locks_loop != loop_id:
            self._locks = {}
            self._locks_loop = loop_id
        return self._locks.setdefault(key, asyncio.Lock())

    # -- 配置
    @property
    def _ttl_seconds(self) -> int:
        hours = _as_int(self.rt.settings.get("STASHDB_WINDOW_TTL_HOURS"))
        if hours <= 0:
            hours = 24
        return hours * 3600

    @property
    def _cache_max_bytes(self) -> int:
        mb = _as_int(self.rt.settings.get("STASHDB_WINDOW_CACHE_MB"))
        if mb <= 0:
            mb = 2000
        return mb * 1024 * 1024

    # ---------------------------------------------------------------- 入口
    async def query(self, req: Any) -> Dict[str, Any]:
        """`POST /window` 全流程。ValueError = 请求参数非法（API 层回 400）。"""
        self._primitives()
        req = req if isinstance(req, dict) else {}

        local_key = str(req.get("localKey") or "").strip()
        if local_key:
            return await self._local_window(req, local_key)

        # 筛选面板「标签组」条件（top-level `tagGroup` = 语料组 key）：
        # 展开成该组的 tagIds + tag_modifier（OR→INCLUDES / AND→INCLUDES_ALL）再走原有管线。
        raw_scope = req.get("scope")
        group_key = str(req.get("tagGroup", req.get("tag_group")) or "").strip()
        if group_key:
            try:
                quick = self.rt.quick()
                quick.reload()
                cond = quick.group_condition(group_key)
            except Exception as exc:  # noqa: BLE001 —— 语料服务不可用时按无条件处理（下面 normalize 照旧）
                log.info("[window] 标签组 %s 解析失败（忽略该条件）：%s", group_key, exc)
                cond = None
            if cond is not None:
                group_ids, group_match = cond
                base = dict(raw_scope) if isinstance(raw_scope, dict) else {}
                base["tags"] = list(group_ids)
                base["tag_modifier"] = "AND" if group_match == "AND" else "OR"
                raw_scope = base
                req = dict(req)
                req["scope"] = base
            else:
                log.info("[window] 标签组 key 不存在（忽略条件）：%s", group_key)

        scope = normalize_scope(raw_scope)
        sig = scope_id(scope)
        view = normalize_view(req.get("view"))

        # 标签（或标签组）条件恰好等于某个已有本地全量语料 → 走本地语料
        # （全后端：过滤/排序/分页都在整份语料上做）。不这么做时，「共 N 条」只有已抓窗口内命中数。
        auto_key = self._corpus_key_for_scope(scope)
        if auto_key:
            auto_req = dict(req)
            auto_req["localKey"] = auto_key
            auto_req["extraTags"] = []
            auto_req["tagModifier"] = "ALL"
            # 语料本身就等于这个标签/标签组条件 → 把 scope 里的标签条件剥掉，避免本地窗口再按额外标签过滤
            auto_req["scope"] = {**scope, "tags": [], "tag_modifier": "ALL"}
            auto_out = await self._local_window(auto_req, auto_key)
            if isinstance(auto_out, dict) and not auto_out.get("error"):
                auto_out["autoLocal"] = True
                return auto_out
            log.info("[window] 本地语料 %s 不可用，回落上游窗口", auto_key)

        # 发行日期区间下推上游（`date` 条件）：窗口本身就是按日期抓回来的，
        # 否则「2019 年」这类条件只能在新抓的最新 250/1000 条里筛，永远像没生效。
        date_from = _as_int(view.get("releaseFrom"))
        date_to = _as_int(view.get("releaseTo"))
        filter_str = build_scene_filter(scope, date_from, date_to)
        from_, count = _clamp_range(req)
        all_flag = bool(req.get("all"))
        refresh = bool(req.get("refresh"))
        # 上游排序：空/未知一律回落 UPDATED_AT（老行为）。前端「发现流」用 TRENDING / CREATED_AT，
        # 与 stashdb.org 首页的「热门场景 / 最新添加」同口径（已用线上 schema 实测可用）。
        # 带日期条件时改按 DATE 降序抓：窗口从区间结束端往回覆盖，本地还会按用户选的排序重排。
        sort_field = normalize_sort(req.get("sort"))
        # `人气`：上游真有这个排序（SceneSortEnum.POPULARITY），窗口直接按它抓，
        # 方向（↑升序 / ↓降序）也透传给上游；其它 method 仍然只影响本地排序，上游保持老行为。
        direction = "DESC"
        if view["method"] == "popularity":
            sort_field = "POPULARITY"
            direction = "ASC" if view["direction"] == "asc" else "DESC"
        if date_from > 0 or date_to > 0:
            # 带日期条件时窗口必须按 DATE 从区间尾往回抓（另一端是本地过滤），人气排序跟它冲突
            sort_field = "DATE"
            direction = "DESC"
            if view["method"] == "popularity":
                view["method"] = "date"     # 回显与本地排序也跟着改，别报「人气」却给日期序

        data = await self._ensure_window(sig, filter_str, from_, count, all_flag, refresh,
                                         sort_field, direction)

        local_ids = await self._local_ids(data.entries, view)
        if local_ids is not None:
            view["localIds"] = local_ids

        idx = apply_view(data.entries, view)
        idx = sort_indices(idx, data.entries, view["method"], view["direction"])

        page, per_page = _clamp_page(req)
        filtered_total = len(idx)
        start = (page - 1) * per_page
        end = start + per_page
        if start > filtered_total:
            start = filtered_total
        if end > filtered_total:
            end = filtered_total
        scenes = [data.entries[i].raw for i in idx[start:end]]

        to = data.from_ + len(data.entries)
        return {
            "scope": sig,
            "from": data.from_,
            "to": to,
            "count": data.count,
            "total": data.total,
            "fetched": len(data.entries),
            "truncated": data.total > to,
            "cached": data.cached,
            "syncedAt": data.synced_at,
            "window": window_meta(data.from_, data.count, data.total),
            "page": page,
            "perPage": per_page,
            "filteredTotal": filtered_total,
            "sort": view["method"],
            "sortField": sort_field,
            "scenes": scenes,
        }

    async def prefetch(self, req: Any) -> Dict[str, Any]:
        """`POST /prefetch`：只抓窗口并落盘，不做视图过滤/分页（供前端预读）。"""
        self._primitives()
        req = req if isinstance(req, dict) else {}
        scope = normalize_scope(req.get("scope"))
        sig = scope_id(scope)
        view = normalize_view(req.get("view"))
        date_from = _as_int(view.get("releaseFrom"))
        date_to = _as_int(view.get("releaseTo"))
        filter_str = build_scene_filter(scope, date_from, date_to)
        sort_field = normalize_sort(req.get("sort"))
        direction = "DESC"
        if view["method"] == "popularity":
            sort_field = "POPULARITY"
            direction = "ASC" if view["direction"] == "asc" else "DESC"
        if date_from > 0 or date_to > 0:
            sort_field = "DATE"
            direction = "DESC"
        from_, count = _clamp_range(req)
        all_flag = bool(req.get("all"))
        refresh = bool(req.get("refresh"))

        data = await self._ensure_window(sig, filter_str, from_, count, all_flag,
                                         refresh, sort_field, direction)
        to = data.from_ + len(data.entries)
        return {
            "scope": sig,
            "from": data.from_,
            "count": data.count,
            "total": data.total,
            "fetched": len(data.entries),
            "truncated": data.total > to,
            "scenes": [entry.raw for entry in data.entries],
            "syncedAt": data.synced_at,
            "cached": data.cached,
        }

    def invalidate(self, scope: Optional[str] = None) -> None:
        """丢内存窗口（`/cache/clear?kind=windows` 与刷新路径用）。"""
        if not scope:
            self._mem.clear()
            return
        for key in [k for k, v in self._mem.items() if v.scope == scope]:
            self._mem.pop(key, None)

    async def warm_feed(self, sort_field: str) -> bool:
        """预热「发现流」窗口（TRENDING / CREATED_AT）到磁盘缓存（docs/90 §35）。

        参数与前端空条件 /window 完全相同（scope 空、all=False、count=250）——
        这样用户打开浏览页时直接命中磁盘缓存。缓存仍在 TTL 内时只是一次读盘。
        未知排序直接返回 False（不触发回源）。
        """
        self._primitives()
        name = str(sort_field or "").strip().upper()
        if name not in FEED_WARM_SORTS:
            return False
        scope = normalize_scope({})
        sig = scope_id(scope)
        filter_str = build_scene_filter(scope, 0, 0)
        data = await self._ensure_window(sig, filter_str, 0, FEED_WARM_COUNT,
                                         False, False, name, "DESC")
        return data is not None

    # ---------------------------------------------------------------- 窗口获取
    async def _ensure_window(self, sig: str, filter_str: str, from_: int, count: int,
                             all_flag: bool, refresh: bool,
                             sort_field: str = DEFAULT_SORT,
                             direction: str = "DESC") -> _WinData:
        key = filter_cache_key(sig, filter_str, sort_field, from_, count, direction)
        dir_name = "ASC" if str(direction or "").strip().upper() == "ASC" else "DESC"

        if not refresh:
            hit = self._mem_get(key)
            if hit is not None and hit.all_flag == bool(all_flag):
                return hit
            if hit is not None:
                self._mem.pop(key, None)

        if not refresh:
            cached = await self._read_disk(key, sig, from_, count, all_flag)
            if cached is not None:
                self._mem_put(cached)
                return cached

        lock = self._lock_for(key)
        async with lock:
            # 等锁期间别的请求可能已经抓完：非 refresh 才复用（refresh 必须重新抓上游）
            if not refresh:
                hit = self._mem_get(key)
                if hit is not None:
                    if hit.all_flag == bool(all_flag):
                        return hit
                    self._mem.pop(key, None)
                cached = await self._read_disk(key, sig, from_, count, all_flag)
                if cached is not None:
                    self._mem_put(cached)
                    return cached
            scenes, total, used = await self._crawl(filter_str, sort_field, from_, count,
                                                    all_flag, dir_name)
            entries = build_entries(scenes)
            data = _WinData(key=key, scope=sig, from_=from_, count=used, total=total,
                            entries=entries, synced_at=int(time.time()), cached=False,
                            all_flag=bool(all_flag))

            payload = {
                "scope": sig,
                "from": from_,
                "count": used,
                "total": total,
                "all": bool(all_flag),
                "scenes": scenes,
                "syncedAt": data.synced_at,
            }
            await self._write_disk(key, payload)
            self._mem_put(data)
            return data

    # -- 内存 LRU
    def _mem_get(self, key: str) -> Optional[_WinData]:
        data = self._mem.get(key)
        if data is None:
            return None
        self._mem.move_to_end(key)
        data.cached = True
        return data

    def _mem_put(self, data: _WinData) -> None:
        self._mem[data.key] = data
        self._mem.move_to_end(data.key)
        while len(self._mem) > WIN_STORE_MAX:
            self._mem.popitem(last=False)

    # -- 磁盘缓存
    def _cache_path(self, key: str):
        return self.store.window_dir / (key + ".json")

    async def _read_disk(self, key: str, sig: str, from_: int, count: int,
                         all_flag: bool = False) -> Optional[_WinData]:
        path = self._cache_path(key)
        payload = await asyncio.to_thread(Store.read_json, path, None)
        if not isinstance(payload, dict):
            return None
        if bool(payload.get("all", False)) != bool(all_flag):
            return None  # 「全爬窗口」与普通窗口不能互相顶替（同一 key 的两种语义）
        synced_at = _as_int(payload.get("syncedAt"))
        if synced_at <= 0 or int(time.time()) - synced_at >= self._ttl_seconds:
            return None
        scenes = payload.get("scenes")
        if not isinstance(scenes, list):
            return None
        try:  # 命中续期（容量按 mtime 淘汰，不续期会把常用窗口挤掉）
            await asyncio.to_thread(os.utime, path, None)
        except OSError:
            pass
        return _WinData(
            key=key,
            scope=str(payload.get("scope") or sig),
            from_=_as_int(payload.get("from")) if payload.get("from") is not None else from_,
            count=_as_int(payload.get("count")) or count,
            total=_as_int(payload.get("total")),
            entries=build_entries(scenes),
            synced_at=synced_at,
            cached=True,
            all_flag=bool(all_flag),
        )

    async def _write_disk(self, key: str, payload: Dict[str, Any]) -> None:
        path = self._cache_path(key)
        try:
            await asyncio.to_thread(Store.write_json, path, payload)
        except OSError as exc:
            log.warning("[window] 窗口缓存写入失败 %s：%s", path, exc)
            return
        try:
            await asyncio.to_thread(self.store.enforce_capacity,
                                    self.store.window_dir, self._cache_max_bytes)
        except OSError as exc:
            log.warning("[window] 窗口缓存清理失败：%s", exc)

    # ---------------------------------------------------------------- 抓取
    async def _fetch_page(self, query: str, page: int) -> tuple[int, List[Any]]:
        data = await self.rt.session.graphql(query, {"page": page, "per_page": BATCH})
        block = data.get("queryScenes") if isinstance(data, dict) else None
        if not isinstance(block, dict):
            # 上游形状不对是「上游失败」（502），不能当成请求参数非法（400）
            raise StashDBError("upstream_failed", "响应缺少 queryScenes")
        scenes = block.get("scenes") or []
        if not isinstance(scenes, list):
            scenes = []
        return _as_int(block.get("count")), scenes

    async def _crawl(self, filter_str: str, sort_field: str, from_: int, count: int,
                     all_flag: bool, direction: str = "DESC") -> tuple[List[Any], int, int]:
        """抓 from_ 起的一段；返回 (scenes, total, 实际窗口条数)。

        首页串行（拿 total 才能自适应），其余页 `Semaphore(4)` 并发；
        单页失败只记日志（容忍部分页缺失），首页失败才整体失败。
        """
        query = build_prefetch_query(filter_str, sort_field, direction)
        start_page = from_ // BATCH + 1
        total, first = await self._fetch_page(query, start_page)

        if all_flag and from_ == 0:
            count = effective_count(total, True)

        scenes: List[Any] = list(first)
        if scenes and len(scenes) < count and from_ + len(scenes) < total:
            last_page = (from_ + count + BATCH - 1) // BATCH
            pages = list(range(start_page + 1, last_page + 1))
            if pages:
                scenes.extend(await self._fetch_pages(query, pages))
        if len(scenes) > count:
            scenes = scenes[:count]
        return scenes, total, count

    async def _fetch_pages(self, query: str, pages: Sequence[int]) -> List[Any]:
        sem = self._sem
        if sem is None:  # 正常路径由 _primitives() 建好；这里兜底（-O 下 assert 不生效）
            sem = asyncio.Semaphore(CRAWL_CONCURRENCY)
            self._sem = sem
        order = {page: i for i, page in enumerate(pages)}
        results: List[Optional[List[Any]]] = [None] * len(pages)

        async def one(page: int) -> None:
            async with sem:
                try:
                    _total, chunk = await self._fetch_page(query, page)
                except Exception as exc:  # noqa: BLE001 —— 单页失败不拖垮整窗
                    log.warning("[window] 分页抓取失败 (page=%d)：%s", page, exc)
                    chunk = []
                results[order[page]] = chunk

        await asyncio.gather(*(one(page) for page in pages))
        merged: List[Any] = []
        for chunk in results:
            if chunk:
                merged.extend(chunk)
        return merged

    # ---------------------------------------------------------------- 本地库
    async def _local_ids(self, entries: Sequence[WinEntry],
                         view: Dict[str, Any]) -> Optional[Set[str]]:
        """解析窗口内哪些 id 在本地库；返回 None = 不需要本地筛选。

        本地索引模块（B5）未就绪时按「无本地匹配」处理：`hide` 保留全部、
        `only` 命中空集——不静默改成「不过滤」（那会让「只看在库」显示全库）。
        """
        mode = view.get("localFilter") or "none"
        if mode not in ("hide", "only"):
            return None
        if not self.rt.settings.get("STASHDB_LOCAL_MATCH"):
            return None
        try:
            index = self.rt.local()
        except Exception as exc:  # noqa: BLE001 —— 模块缺失（ImportError）等
            log.warning("[window] 本地索引不可用，localFilter 按无匹配处理：%s", exc)
            return set()
        try:
            await index.ensure_fresh()
        except Exception as exc:  # noqa: BLE001
            log.warning("[window] 本地索引刷新失败（用旧索引继续）：%s", exc)
        found: Set[str] = set()
        for entry in entries:
            try:
                if index.resolve(entry.id):
                    found.add(entry.id)
            except Exception:  # noqa: BLE001 —— 单条解析失败不影响整窗
                continue
        return found

    # ---------------------------------------------------------------- 快捷标签
    def _corpus_key_for_scope(self, scope: Dict[str, Any]) -> str:
        """scope 的标签条件恰好等于某个已有本地语料（单标签或标签组）时返回语料 key，否则空串。

        白名单式判定（语料只包含该标签/标签组的场景，别的条件本地表达不了）：
        无关键词 / 演员 / 工作室 / 收藏，且不是「排除」态。
        """
        if scope.get("text") or scope.get("performers") or scope.get("studios"):
            return ""
        if scope.get("favorites") is not None:
            return ""
        modifier = str(scope.get("tag_modifier") or "").upper()
        if modifier == "EXCLUDE":
            return ""
        tags = scope.get("tags") or []
        if not tags:
            return ""
        try:
            quick = self.rt.quick()
        except Exception as exc:  # noqa: BLE001 —— 快捷标签模块不可用 = 没有语料
            log.info("[window] 快捷标签服务不可用：%s", exc)
            return ""
        try:
            quick.reload()                     # 配置改了立即生效（幂等，签名没变就返回）
            if len(tags) == 1:
                tag = quick.by_tag_id(tags[0])
                if tag is not None and tag.snap.ready and tag.enabled:
                    return tag.key
            return quick.corpus_key_for_tags(tags, modifier) or ""
        except Exception as exc:  # noqa: BLE001
            log.info("[window] 语料查找失败：%s", exc)
            return ""

    async def _local_window(self, req: Dict[str, Any], local_key: str) -> Dict[str, Any]:
        """`localKey` 非空 → 本地面板（B6）。未就绪时回 `quick_not_ready` 让前端回落上游。"""
        try:
            quick = self.rt.quick()
        except Exception as exc:  # noqa: BLE001 —— ImportError 等
            log.warning("[window] 快捷标签服务不可用 (key=%s)：%s", local_key, exc)
            return {"local": True, "localKey": local_key, "error": "quick_not_ready"}
        try:
            out = await quick.local_window(req)
        except Exception as exc:  # noqa: BLE001
            log.warning("[window] 本地面板响应失败 (key=%s)：%s", local_key, exc)
            return {"local": True, "localKey": local_key, "error": "quick_not_ready"}
        if not isinstance(out, dict):
            return {"local": True, "localKey": local_key, "error": "quick_not_ready"}
        return out


__all__ = [
    "BATCH",
    "MAX_ALL",
    "ALL_FALLBACK",
    "WIN_STORE_MAX",
    "PER_PAGE_MAX",
    "WinEntry",
    "build_entries",
    "apply_view",
    "sort_indices",
    "window_meta",
    "effective_count",
    "normalize_view",
    "parse_date_parts",
    "date_sort_key",
    "age_at_scene",
    "WindowService",
]
