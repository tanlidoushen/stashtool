"""快捷标签本地面板：把一组标签（如「示例标签A」组）的场景抓到服务端本地落盘。

移植来源：Go 侧 `quicktags.go` 全文件（docs/90 §7.8 是权威形状，冲突时以文档为准）。
2026-12 升级为**标签组**：一个语料 = 多个 StashDB 标签 + 匹配方式 OR（任一出现）/
AND（全部出现）；上游 `queryScenes.tags.modifier` 分别是 `INCLUDES` / `INCLUDES_ALL`。

为什么要有这一层：上游每次排序/过滤都要回源且翻全量要爬几百页；
某个标签组下几十万条时，浏览器端的「全量视图」只能分页慢慢爬。这里把语料一次性抓到本地，
之后该标签组下的排序/过滤/分页全在本进程内做完，前端只渲染当前页。

三层同步（与 Go 一致）：

1. **首次全量**：`UPDATED_AT DESC` 按页抓，边写 `.tmp` 边建索引，完成后原子替换；
2. **周期增量**：从头部逐页比对 `updated`，新增/改动的行**追写**到文件尾部，
   连续 `QUICK_INC_STALE_STOP` 页没有动静就停（正常情况只扫 1~2 页）；
3. **周期对账**：全量重抓重写（压实追写的冗余行，清掉已被移出该标签组的场景）。

磁盘布局（`{config}/stashdb/quick-tags/`）：

```
<key>.jsonl      每行一条场景 JSON（SCENE_FIELDS + tags{id}），按 updated 倒序
<key>.meta.json  {tagIds, tagMatch, total, syncedAt, reconciledAt, capped}
```

三条不可退让的纪律：

- **整份 JSON 不驻留内存**：索引只存 `(偏移, 长度, 16 字节 id, updated, 派生字段,
  interned tags)`；出一页时按偏移 `seek+read` 回读（16 万条原文约 600MB，索引约 100MB）。
- **读方永远拿旧快照**：同步期间只构造新快照，最后一次性替换；并发请求不受影响。
- **过滤/排序只有一份实现**：复用 `window.apply_view` / `sort_indices`，本模块不写第二份，
  否则同一个筛选在「上游窗口」和「本地面板」下会给出不同结果。
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import time
from dataclasses import dataclass, field
from hashlib import md5
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

from .. import cron as cron_util
from .client import StashDBError
from .config_fields import DEFAULT_QUICK_TAG_RECONCILE_CRON, DEFAULT_QUICK_TAG_SYNC_CRON
from .queries import SCENE_FIELDS, build_search_tag_query
from .store import safe_key
from .window import (
    BATCH,
    PER_PAGE_MAX,
    apply_view,
    build_entries,
    normalize_view,
    sort_indices,
)

log = logging.getLogger("stashtool.stashdb.quick")

# ---------------------------------------------------------------- 常量
# 与 Go 侧常量逐条对齐（docs/90 §7.8）；QUICK_INC_STALE_STOP 按本仓口径取 3。
QUICK_DEFAULT_MAX = 300000       # 标签组条目安全上限（超出截断并在 meta 标注 capped）
# 标签组单组最大标签数（与 config_fields.QUICK_TAG_IDS_MAX 一致）
QUICK_TAG_IDS_MAX = 500
TAG_MATCH_MODIFIERS = {"OR": "INCLUDES", "AND": "INCLUDES_ALL"}
QUICK_INC_MAX_PAGES = 400        # 单次增量最多扫多少页（防呆）
QUICK_INC_STALE_STOP = 3         # 连续多少页无新/无改动即停
QUICK_TICK_SECONDS = 300.0       # 调度器轮询粒度（5 分钟）
QUICK_FAIL_RETRY_SECONDS = 60.0  # 单次同步失败后的重试间隔
QUICK_LOGIN_WAIT_SECONDS = 120.0 # 启动时等自动登录拿到会话的上限
QUICK_CONCURRENCY = 4            # 抓取并发（与窗口服务一致）
DEFAULT_SYNC_CRON = DEFAULT_QUICK_TAG_SYNC_CRON
DEFAULT_RECONCILE_CRON = DEFAULT_QUICK_TAG_RECONCILE_CRON
DEFAULT_PER_PAGE = 40

# 语料每行多带一个 tags{id}：本地面板要用它做「额外标签」交集
QUICK_SCENE_FIELDS = SCENE_FIELDS + "\n                    tags { id }"

def _cron_of(cfg: Dict[str, Any], field: str, legacy: str, default: str) -> str:
    """读一条 cron（`field`）：空串=该档不自动；旧 `legacy` 小时键自动换算；缺省用默认值。"""
    if field in cfg:
        raw = str(cfg.get(field) or "").strip()
        if not raw:
            return ""
        try:
            return cron_util.validate(raw)
        except ValueError:
            log.warning("[quick-tag] %s 不是合法 cron，按不自动处理：%r", field, raw)
            return ""
    legacy_value = cfg.get(legacy)
    if legacy_value not in (None, ""):
        try:
            return cron_util.hours_to_cron(legacy_value)
        except (TypeError, ValueError):
            pass
    return default


# stashdb tag id 是 uuid；只做形态校验，防止拼接逃逸（值最终进 GraphQL 过滤串）
_TAG_ID_RE = re.compile(r"^[0-9a-fA-F][0-9a-fA-F-]{7,63}$")


# ---------------------------------------------------------------- 小工具

def _as_int(value: Any, default: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _str_list(value: Any) -> List[str]:
    """字符串或列表 → 去空字符串列表（保持原顺序）。"""
    if isinstance(value, str):
        value = [value]
    if not isinstance(value, (list, tuple, set)):
        return []
    out: List[str] = []
    for item in value:
        text = str(item or "").strip()
        if text:
            out.append(text)
    return out


def _tag_ids_of(cfg: Dict[str, Any]) -> List[str]:
    """配置项里的标签 id 数组（兼容旧 `tagId` 单值）：去重保序。"""
    raw = cfg.get("tagIds")
    if isinstance(raw, (list, tuple)):
        values = _str_list(raw)
    else:
        single = str(cfg.get("tagId") or "").strip()
        values = [single] if single else []
    return list(dict.fromkeys(values))


def _tag_match_of(raw: Any) -> str:
    """匹配方式：只认 OR / AND，其余回落 OR（校验器会先拦非法值）。"""
    return "AND" if str(raw or "").strip().upper() == "AND" else "OR"


def _hash_key(name: str) -> str:
    """未配 key 时按名字派生（与 Go 一致：md5 前 10 位）。"""
    return md5(name.encode("utf-8")).hexdigest()[:10]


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


def check_tag_id(value: Any) -> str:
    """校验 stashdb tag id 形态；非法时明确报错（不静默用空 tag 抓全库）。"""
    text = str(value or "").strip()
    if not _TAG_ID_RE.match(text):
        raise StashDBError("upstream_failed", "非法标签 id：%r" % (text[:64],))
    return text


def _not_ready(key: str) -> Dict[str, Any]:
    """本地面板不可用时的固定回落形状（前端据此回落上游窗口）。"""
    return {"local": True, "localKey": key, "error": "quick_not_ready"}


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


def build_quick_scene_query(tag_ids: Any, match: str = "OR") -> str:
    """全量/增量抓取查询：预读字段集 + 每场景的标签 id（本地交集用）。

    标签组：`tag_ids` 可以是单个 id 字符串或 id 数组；`match` = OR（任一，`INCLUDES`）
    或 AND（全部，`INCLUDES_ALL`）。排序固定 `UPDATED_AT DESC`。
    """
    if isinstance(tag_ids, str):
        ids = [tag_ids]
    else:
        ids = _str_list(tag_ids)
    if not ids:
        raise ValueError("标签组为空（至少需要一个 StashDB 标签 id）")
    if len(ids) > QUICK_TAG_IDS_MAX:
        raise ValueError("标签组最多 %d 个标签" % QUICK_TAG_IDS_MAX)
    ids = [check_tag_id(item) for item in ids]
    key = str(match or "OR").strip().upper()
    modifier = TAG_MATCH_MODIFIERS.get(key)
    if modifier is None:
        raise ValueError("标签组匹配方式只能是 OR / AND：%r" % (match,))
    body = (",\n                tags: { value: %s, modifier: %s }"
            % (json.dumps(ids), modifier))
    return (
        "query QuickScenes($page: Int!, $per_page: Int!) {\n"
        "    queryScenes(input: {\n"
        "        page: $page,\n"
        "        per_page: $per_page,\n"
        "        sort: UPDATED_AT,\n"
        "        direction: DESC%s\n"
        "    }) {\n"
        "        count\n"
        "        scenes {%s\n"
        "        }\n"
        "    }\n"
        "}" % (body, QUICK_SCENE_FIELDS)
    )


def _match_tags(tags: Sequence[int], wanted: Sequence[int], mode: str) -> bool:
    """额外标签交集：ALL（同时包含）/ OR（任一）/ EXCLUDE（排除）。"""
    if not wanted:
        return True
    if mode == "OR":
        return any(want in tags for want in wanted)
    if mode == "EXCLUDE":
        return not any(want in tags for want in wanted)
    return all(want in tags for want in wanted)


# ---------------------------------------------------------------- 单标签运行时

class _QuickTag:
    """一个快捷标签的配置 + 运行时状态（快照、错误、调度任务）。"""

    __slots__ = ("cfg", "key", "name", "label", "tag_ids", "tag_match", "sync_cron",
                 "reconcile_cron", "max_items", "schedule", "enabled", "over_limit",
                 "dir", "path", "meta_path",
                 "snap", "syncing", "error", "task", "run_task", "progress",
                 "_lock", "_lock_loop")

    def __init__(self, cfg: Dict[str, Any], key: str, directory: Path):
        self.cfg = cfg
        self.key = key
        self.name = str(cfg.get("name") or "").strip()
        self.label = str(cfg.get("label") or "").strip() or self.name
        self.tag_ids = _tag_ids_of(cfg)
        self.tag_match = _tag_match_of(cfg.get("tagMatch"))
        self.sync_cron = _cron_of(cfg, "syncCron", "syncHours", DEFAULT_SYNC_CRON)
        self.reconcile_cron = _cron_of(cfg, "reconcileCron", "reconcileHours",
                                        DEFAULT_RECONCILE_CRON)
        self.max_items = max(1, _as_int(cfg.get("maxItems"), QUICK_DEFAULT_MAX))
        # schedule=false = 一次性语料：抓完保留、不排定时（仍可手动同步）
        self.schedule = bool(cfg.get("schedule", True))
        # enabled=false = 整条停用（保留语料与配置，只在面板里可见，浏览页不出页签）
        self.enabled = bool(cfg.get("enabled", True))
        # 磁盘超限被清理过：别立刻又重抓，等用户调大上限 / 删别的语料
        self.over_limit = False
        self.dir = directory
        self.path = directory / (key + ".jsonl")
        self.meta_path = directory / (key + ".meta.json")
        self.snap = QtSnapshot()
        self.syncing = False
        self.error = ""
        self.task: Optional[asyncio.Task] = None     # 调度循环
        self.run_task: Optional[asyncio.Task] = None  # 正在跑的同步（供取消）
        self.progress: Dict[str, Any] = {}            # 抓取进度（只在 syncing 时有意义）
        self._lock: Optional[asyncio.Lock] = None
        self._lock_loop: Optional[int] = None

    def lock(self) -> asyncio.Lock:
        """同步锁绑当前事件循环（测试/热重载会换 loop）。"""
        loop_id = id(asyncio.get_running_loop())
        if self._lock is None or self._lock_loop != loop_id:
            self._lock = asyncio.Lock()
            self._lock_loop = loop_id
        return self._lock


# ---------------------------------------------------------------- 服务

class QuickTagStore:
    """快捷标签语料服务（`Runtime.quick()` 给出单例）。"""

    def __init__(self, runtime):
        self.rt = runtime
        self.settings = runtime.settings
        self.store = runtime.store
        self._tags: List[_QuickTag] = []
        self._by_key: Dict[str, _QuickTag] = {}
        self._by_tag_id: Dict[str, _QuickTag] = {}
        self._tasks: List[asyncio.Task] = []
        self._bg: set = set()
        self._stopping = False
        self._started = False
        self._cfg_sig = self._cfg_signature()
        self._build()

    # ------------------------------------------------------------ 配置
    def _raw_cfg(self) -> List[Any]:
        raw = self.settings.get("STASHDB_QUICK_TAGS") or []
        if isinstance(raw, str):
            try:
                raw = json.loads(raw)
            except ValueError:
                log.warning("[quick-tag] STASHDB_QUICK_TAGS 不是合法 JSON，按空配置处理")
                raw = []
        return raw if isinstance(raw, list) else []

    def global_schedule(self) -> bool:
        """定时抓取总开关（关掉 = 只保留语料，不再自动增量/对账；手动同步仍可用）。"""
        return bool(self.settings.get("STASHDB_QUICK_SCHEDULE"))

    def defaults(self) -> Dict[str, Any]:
        """新增语料的默认定时（cron；可在面板里改）。"""
        sync_cron = str(self.settings.get("STASHDB_QUICK_SYNC_CRON") or "").strip()
        reconcile_cron = str(self.settings.get("STASHDB_QUICK_RECONCILE_CRON") or "").strip()
        return {
            "syncCron": sync_cron or DEFAULT_SYNC_CRON,
            "reconcileCron": reconcile_cron or DEFAULT_RECONCILE_CRON,
            "maxItems": QUICK_DEFAULT_MAX,
        }

    def disk_bytes(self) -> int:
        """语料目录占用（30 秒缓存：面板每秒轮询状态，不该每次都扫盘）。"""
        now = time.time()
        cached = getattr(self, "_disk_cache", None)
        if cached and now - cached[0] < 30:
            return cached[1]
        total = 0
        directory = self.store.quick_dir
        try:
            for entry in directory.iterdir():
                if entry.is_file():
                    try:
                        total += entry.stat().st_size
                    except OSError:
                        continue
        except OSError:
            total = 0
        self._disk_cache = (now, total)
        return total

    def disk_limit_mb(self) -> int:
        mb = _as_int(self.settings.get("STASHDB_QUICK_DISK_MB"), 5120)
        return max(0, mb)

    def _enforce_disk(self) -> None:
        """超上限：按「最久没同步」整份淘汰（跳过正在抓的），并标记不再自动重抓。"""
        limit = self.disk_limit_mb() * 1024 * 1024
        if limit <= 0:
            return
        usage = self.disk_bytes()
        if usage <= limit:
            return
        victims = sorted(
            ((tag.snap.synced_at, tag) for tag in self._tags
             if tag.snap.ready and not tag.syncing),
            key=lambda item: item[0],
        )
        for _synced, tag in victims:
            if usage <= limit:
                break
            freed = 0
            for path in (tag.path, tag.meta_path):
                try:
                    if path.exists():
                        freed += path.stat().st_size
                        path.unlink()
                except OSError as exc:
                    log.warning("[quick-tag] 淘汰 %s 失败：%s", path, exc)
            usage = max(0, usage - freed)
            tag.snap = QtSnapshot()
            tag.over_limit = True
            tag.error = "磁盘超限：本地语料已清理（调大上限或删掉别的语料后再抓）"
            self._disk_cache = None
            log.warning("[quick-tag] 磁盘超限，淘汰语料 %s（释放 %.0fMB）", tag.key, freed / 1e6)

    def _cfg_signature(self) -> str:
        try:
            return json.dumps(self._raw_cfg(), sort_keys=True, ensure_ascii=False, default=str)
        except (TypeError, ValueError):
            return repr(self._raw_cfg())

    def reload(self) -> bool:
        """设置页/API 改了 STASHDB_QUICK_TAGS 后立即生效（不用重启）。

        语料与索引都在磁盘上，重建只是按新配置重新建对象并按 meta 决定该抓哪一档；
        被删掉的标签，其调度循环会在下一轮 `get()` 查不到自己时退出。
        """
        sig = self._cfg_signature()
        if sig == self._cfg_sig:
            return False
        self._cfg_sig = sig
        for task in self._tasks:
            if task is not None:
                task.cancel()
        self._tasks = []
        self._tags = []
        self._by_key = {}
        self._by_tag_id = {}
        self._build()
        if self._started and self._tags:
            for tag in self._tags:
                tag.task = asyncio.create_task(self._loop(tag), name="quick-tag:" + tag.key)
                self._tasks.append(tag.task)
        log.info("[quick-tag] 配置已变更：%s", ", ".join(self._by_key) or "（无）")
        return True

    def _build(self) -> None:
        raw = self._raw_cfg()
        if isinstance(raw, str):
            try:
                raw = json.loads(raw)
            except ValueError:
                log.warning("[quick-tag] STASHDB_QUICK_TAGS 不是合法 JSON，按空配置处理")
                raw = []
        if not isinstance(raw, list):
            raw = []
        directory = self.store.quick_dir
        for item in raw:
            if not isinstance(item, dict):
                continue
            name = str(item.get("name") or "").strip()
            if not name:
                continue  # 没有 name 就无从解析标签
            key = safe_key(str(item.get("key") or "").strip() or _hash_key(name))
            if key in self._by_key:
                log.warning("[quick-tag] key 重复，忽略后一项：%s", key)
                continue
            tag = _QuickTag(item, key, directory)
            self._tags.append(tag)
            self._by_key[key] = tag
            # 只有单标签语料才按 tag id 绑定「该标签 = 整份语料」：
            # 多标签组的语料是并集/交集，不能拿单个组员标签当整份语料回本地面板
            if len(tag.tag_ids) == 1 and tag.enabled:
                self._by_tag_id[tag.tag_ids[0]] = tag

    def get(self, key: Any) -> Optional[_QuickTag]:
        text = str(key or "").strip()
        if not text:
            return None
        return self._by_key.get(text) or self._by_key.get(safe_key(text))

    def by_tag_id(self, tag_id: Any) -> Optional[_QuickTag]:
        """按 stashdb tag id 找快捷标签（前端判断当前筛选能否走本地面板）。"""
        text = str(tag_id or "").strip()
        return self._by_tag_id.get(text) if text else None

    def group_condition(self, key: Any) -> Optional[Tuple[List[str], str]]:
        """筛选用的标签组 key → `(tagIds, tagMatch)`；未知/没配标签返回 None。"""
        tag = self.get(key)
        if tag is None or not tag.tag_ids:
            return None
        return list(tag.tag_ids), tag.tag_match

    def corpus_key_for_tags(self, tags: Sequence[str], tag_modifier: str) -> str:
        """scope 的标签条件恰好等于某个已就绪语料的标签组时返回其 key（自动走本地全量）。"""
        wanted = set(_str_list(tags))
        if not wanted:
            return ""
        modifier = str(tag_modifier or "ALL").strip().upper()
        for tag in self._tags:
            if not tag.enabled or not tag.snap.ready or not tag.tag_ids:
                continue
            if len(tag.tag_ids) != len(wanted) or set(tag.tag_ids) != wanted:
                continue
            if tag.tag_match == "AND":
                if modifier != "ALL":
                    continue
            elif len(wanted) > 1 and modifier != "OR":
                # 单标签时 OR / ALL 等价（INCLUDES 与 INCLUDES_ALL 对单 id 同义）
                continue
            return tag.key
        return ""

    def keys(self) -> List[str]:
        return [tag.key for tag in self._tags]

    def status(self) -> Dict[str, Any]:
        """供前端渲染面板（不含数据本体）：含定时、下次时间、进度、磁盘占用。"""
        self.reload()
        schedule_on = self.global_schedule()
        now = int(time.time())
        tags: List[Dict[str, Any]] = []
        for tag in self._tags:
            snap = tag.snap
            scheduled = bool(tag.enabled and tag.schedule and schedule_on)
            next_sync = 0
            next_reconcile = 0
            if scheduled and snap.ready:
                if tag.sync_cron:
                    base = float(snap.synced_at) if snap.synced_at > 0 else float(now)
                    fire = cron_util.next_fire(tag.sync_cron, base)
                    if fire:
                        next_sync = int(fire)
                if tag.reconcile_cron:
                    base = float(snap.reconciled_at) if snap.reconciled_at > 0 else float(now)
                    fire = cron_util.next_fire(tag.reconcile_cron, base)
                    if fire:
                        next_reconcile = int(fire)
                if next_sync and next_sync < now:
                    next_sync = now        # 已到期：调度器 5 分钟内会抓
                if next_reconcile and next_reconcile < now:
                    next_reconcile = now
            tags.append({
                "key": tag.key,
                "name": tag.name,
                "label": tag.label,
                "ready": bool(snap.ready),
                "total": int(snap.total),
                "loaded": len(snap.entries),
                "capped": bool(snap.capped),
                "syncedAt": int(snap.synced_at),
                "reconciledAt": int(snap.reconciled_at),
                "error": tag.error,
                # 标签组：tagIds + tagMatch；tagId 只为旧前端/旧脚本保留（仅单标签时给值）
                "tagId": tag.tag_ids[0] if len(tag.tag_ids) == 1 else "",
                "tagIds": list(tag.tag_ids),
                "tagMatch": tag.tag_match,
                "syncing": bool(tag.syncing),
                "schedule": bool(tag.schedule),
                "enabled": bool(tag.enabled),
                "syncCron": tag.sync_cron,
                "reconcileCron": tag.reconcile_cron,
                "maxItems": int(tag.max_items),
                "nextSyncAt": next_sync,
                "nextReconcileAt": next_reconcile,
                "progress": dict(tag.progress) if tag.progress else {},
            })
        return {
            "enabled": bool(self._tags),
            "schedule": schedule_on,
            "defaults": self.defaults(),
            "disk": {"bytes": self.disk_bytes(),
                     "limitBytes": self.disk_limit_mb() * 1024 * 1024},
            "tags": tags,
        }

    def plan(self, key: Any) -> Optional[str]:
        """该标签这一轮该抓哪一档：`full`（首次/对账）/ `inc`（增量）/ None（都还新）。"""
        self.reload()
        tag = self.get(key)
        if tag is None:
            raise ValueError("未知的快捷标签：%s" % (key or ""))
        return self._plan(tag)

    # ------------------------------------------------------------ 配置编辑（面板）
    @staticmethod
    def _entry_of(tag: _QuickTag) -> Dict[str, Any]:
        """运行时对象 → 落盘用的配置项（白名单：不把运行态写回配置）。"""
        entry: Dict[str, Any] = {
            "key": tag.key,
            "name": tag.name,
            "label": tag.label,
            "syncCron": tag.sync_cron,
            "reconcileCron": tag.reconcile_cron,
            "schedule": bool(tag.schedule),
            "enabled": bool(tag.enabled),
        }
        if tag.max_items != QUICK_DEFAULT_MAX:
            entry["maxItems"] = int(tag.max_items)
        if tag.tag_ids:
            entry["tagIds"] = list(tag.tag_ids)
            entry["tagMatch"] = tag.tag_match
        return entry

    def _write_entries(self, entries: List[Dict[str, Any]]) -> None:
        """写回 `STASHDB_QUICK_TAGS` 并立即重建（reload 会按新配置起/停调度循环）。"""
        from .config_fields import validate_quick_tags
        clean = validate_quick_tags(entries)
        self.settings.update({"STASHDB_QUICK_TAGS": clean})
        self.reload()

    def add_tag(self, payload: Any) -> Dict[str, Any]:
        """新增一条语料（标签组；「加入定时抓取」或「只抓这一次」）。

        `tagIds` = StashDB 标签 id 数组（兼容旧 `tagId` 单值），`tagMatch` = OR / AND。
        """
        payload = payload if isinstance(payload, dict) else {}
        name = str(payload.get("name") or "").strip()
        raw_ids = (payload.get("tagIds") if payload.get("tagIds") is not None
                   else ([payload.get("tagId")] if payload.get("tagId") else []))
        tag_ids = list(dict.fromkeys(_str_list(raw_ids)))
        if not tag_ids:
            raise ValueError("缺少 tagIds（先在面板里搜标签）")
        for tag_id in tag_ids:
            if not re.match(r"^[0-9a-fA-F][0-9a-fA-F-]{7,63}$", tag_id):
                raise ValueError("tagIds 含非法标签 id：%r" % (tag_id[:64],))
        if payload.get("tagMatch") is not None:
            raw_match = str(payload.get("tagMatch") or "").strip().upper() or "OR"
            if raw_match not in TAG_MATCH_MODIFIERS:
                raise ValueError("tagMatch 只能是 OR / AND")
            tag_match = raw_match
        else:
            tag_match = "OR"
        if not name:
            raise ValueError("缺少组名（name）")
        key = safe_key(str(payload.get("key") or "").strip() or _hash_key(name))
        entries = [self._entry_of(tag) for tag in self._tags]
        if any(item["key"] == key for item in entries):
            raise ValueError("key 已存在：%s" % key)
        wanted = set(tag_ids)
        for item in entries:
            if set(item.get("tagIds") or []) == wanted:
                raise ValueError("同样的标签组已经有语料了：%s" % item["key"])
        defaults = self.defaults()
        schedule = bool(payload.get("schedule", True))
        def _cron_payload(field: str, legacy: str, default: str) -> str:
            if field in payload:
                return str(payload.get(field) or "").strip()
            if payload.get(legacy) not in (None, ""):
                return cron_util.hours_to_cron(payload.get(legacy))
            return default
        entries.append({
            "key": key,
            "name": name,
            "label": str(payload.get("label") or "").strip() or name,
            "tagIds": tag_ids,
            "tagMatch": tag_match,
            "syncCron": _cron_payload("syncCron", "syncHours", defaults["syncCron"]),
            "reconcileCron": _cron_payload("reconcileCron", "reconcileHours",
                                            defaults["reconcileCron"]),
            "schedule": schedule,
            "enabled": True,
        })
        self._write_entries(entries)
        log.info("[quick-tag] 新增语料 %s（%s，schedule=%s）", key, name, schedule)
        return {"ok": True, "key": key, "schedule": schedule}

    def patch_tag(self, key: Any, payload: Any) -> Dict[str, Any]:
        """改周期 / 暂停恢复 / 一次性⇄定时。"""
        payload = payload if isinstance(payload, dict) else {}
        key_text = safe_key(str(key or "").strip())
        entries = [self._entry_of(tag) for tag in self._tags]
        target = next((item for item in entries if item["key"] == key_text), None)
        if target is None:
            raise ValueError("未知的快捷标签：%s" % (key or ""))
        for field in ("syncCron", "reconcileCron"):
            if field in payload:
                target[field] = str(payload.get(field) or "").strip()
        for field, legacy in (("syncCron", "syncHours"), ("reconcileCron", "reconcileHours")):
            if field not in payload and payload.get(legacy) not in (None, ""):
                target[field] = cron_util.hours_to_cron(payload.get(legacy))
        if "maxItems" in payload:
            value = _as_int(payload.get("maxItems"), 0)
            if value > 0:
                target["maxItems"] = max(1000, value)
        if "schedule" in payload:
            target["schedule"] = bool(payload.get("schedule"))
        if "enabled" in payload:
            target["enabled"] = bool(payload.get("enabled"))
        if "label" in payload:
            label = str(payload.get("label") or "").strip()
            if label:
                target["label"] = label
        if "tagIds" in payload or "tagId" in payload:
            raw_ids = payload.get("tagIds") if payload.get("tagIds") is not None else [payload.get("tagId")]
            new_ids = list(dict.fromkeys(_str_list(raw_ids)))
            if not new_ids:
                raise ValueError("tagIds 不能为空")
            for item in new_ids:
                if not re.match(r"^[0-9a-fA-F][0-9a-fA-F-]{7,63}$", item):
                    raise ValueError("tagIds 含非法标签 id：%r" % (item[:64],))
            target["tagIds"] = new_ids
            target.setdefault("tagMatch", "OR")
        if "tagMatch" in payload:
            match = str(payload.get("tagMatch") or "").strip().upper() or "OR"
            if match not in TAG_MATCH_MODIFIERS:
                raise ValueError("tagMatch 只能是 OR / AND")
            target["tagMatch"] = match
        changed_tags = any(target.get("tagIds") != before.get("tagIds")
                           or target.get("tagMatch", "OR") != before.get("tagMatch", "OR")
                           for before in entries if before.get("key") == key_text)
        self._write_entries(entries)
        if changed_tags:
            log.info("[quick-tag] %s 标签组已改（%d 个标签 / %s），旧语料标记过期等重抓",
                     key_text, len(target.get("tagIds") or []), target.get("tagMatch", "OR"))
        return {"ok": True, "key": key_text}

    async def delete_tag(self, key: Any, purge: bool = False) -> Dict[str, Any]:
        """移除一条语料：`purge=True` 连 jsonl/meta 一起删。"""
        key_text = safe_key(str(key or "").strip())
        entries = [self._entry_of(tag) for tag in self._tags]
        target = next((item for item in entries if item["key"] == key_text), None)
        if target is None:
            raise ValueError("未知的快捷标签：%s" % (key or ""))
        tag = self.get(key_text)
        if tag is not None and tag.syncing:
            await self.cancel(tag.key)          # 正在抓：先停掉，别删一半
        self._write_entries([item for item in entries if item["key"] != key_text])
        freed = 0
        if purge:
            for path in (self.store.quick_dir / (key_text + ".jsonl"),
                         self.store.quick_dir / (key_text + ".meta.json")):
                try:
                    if path.exists():
                        freed += path.stat().st_size
                        path.unlink()
                except OSError as exc:
                    log.warning("[quick-tag] 删除 %s 失败：%s", path, exc)
            self._disk_cache = None
        log.info("[quick-tag] 删除语料 %s（purge=%s，释放 %.1fMB）", key_text, purge, freed / 1e6)
        return {"ok": True, "key": key_text, "purged": bool(purge), "freedBytes": int(freed)}

    def patch_settings(self, payload: Any) -> Dict[str, Any]:
        """全局定时开关 + 默认 cron + 磁盘上限。"""
        payload = payload if isinstance(payload, dict) else {}
        patch: Dict[str, Any] = {}
        if "schedule" in payload:
            patch["STASHDB_QUICK_SCHEDULE"] = bool(payload.get("schedule"))
        if "syncCron" in payload:
            patch["STASHDB_QUICK_SYNC_CRON"] = str(payload.get("syncCron") or "").strip()
        if "reconcileCron" in payload:
            patch["STASHDB_QUICK_RECONCILE_CRON"] = str(payload.get("reconcileCron") or "").strip()
        if "diskMB" in payload:
            patch["STASHDB_QUICK_DISK_MB"] = max(0, _as_int(payload.get("diskMB"), 5120))
        if patch:
            self.settings.update(patch)
        return {"ok": True, "schedule": self.global_schedule(), **self.defaults(),
                "diskMB": self.disk_limit_mb()}

    # ------------------------------------------------------------ 生命周期
    async def start(self) -> None:
        """启动：清理残留 tmp → 每标签一个调度任务（索引在任务里读，别拖住 app 启动）。"""
        if self._started:
            return
        self._started = True
        self._stopping = False
        if not self._tags:
            log.info("[quick-tag] 未配置快捷标签，本地面板不启动")
            return
        try:
            await asyncio.to_thread(self._prepare_disk)
        except OSError as exc:
            log.warning("[quick-tag] 语料目录准备失败：%s", exc)
        for tag in self._tags:
            tag.task = asyncio.create_task(self._loop(tag), name="quick-tag:" + tag.key)
            self._tasks.append(tag.task)

    async def stop(self) -> None:
        """停调度并取消在跑的同步任务（取消点都在 await 上，不会留下半个文件）。"""
        self._stopping = True
        tasks = [task for task in self._tasks if task is not None]
        self._tasks = []
        for task in tasks:
            task.cancel()
        for task in tasks:
            try:
                await task
            except asyncio.CancelledError:
                pass
            except Exception as exc:  # noqa: BLE001
                log.warning("[quick-tag] 调度任务退出异常：%s", exc)
        for pending in list(self._bg):
            pending.cancel()
        self._bg.clear()
        for tag in self._tags:
            tag.task = None
        self._started = False

    # ------------------------------------------------------------ 调度
    async def _loop(self, tag: _QuickTag) -> None:
        """每标签一条：读回磁盘索引 → 等会话 → 反复「看该抓哪档 → 抓 → 睡一觉」。"""
        try:
            try:
                # 索引读盘可能几十秒（GB 级语料），放线程里且不挡住 app 启动
                await asyncio.to_thread(self._load_from_disk, tag)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 —— 索引坏掉就按「无数据」重抓
                log.warning("[quick-tag] %s 索引加载失败（将重抓）：%s", tag.key, exc)
            await self._wait_login()
            while not self._stopping:
                if self.get(tag.key) is not tag:
                    return  # 配置已删掉/替换成新对象：本循环退出（数据留在磁盘上）
                try:
                    tier = self._plan(tag)
                    if tier is not None:
                        log.info("[quick-tag] %s 开始%s同步", tag.key,
                                 "全量" if tier == "full" else "增量")
                        await self._run_detached(tag, tier == "full")
                except asyncio.CancelledError:
                    raise
                except Exception as exc:  # noqa: BLE001 —— 失败多为会话未就绪/上游抖动
                    log.warning("[quick-tag] %s 同步失败：%s（%d 秒后重试）",
                                tag.key, exc, int(QUICK_FAIL_RETRY_SECONDS))
                    await asyncio.sleep(QUICK_FAIL_RETRY_SECONDS)
                    continue
                await asyncio.sleep(QUICK_TICK_SECONDS)
        except asyncio.CancelledError:
            raise

    async def _wait_login(self) -> None:
        """等 API Key 就绪（启动瞬间配置可能还没写全）。"""
        session = self.rt.session
        waited = 0.0
        while waited < QUICK_LOGIN_WAIT_SECONDS:
            try:
                if session.enabled():
                    return
            except Exception:  # noqa: BLE001
                return
            await asyncio.sleep(2.0)
            waited += 2.0

    def _plan(self, tag: _QuickTag) -> Optional[str]:
        """本轮该抓哪一档：首次 → 全量；对账 cron 到点 → 全量；增量 cron 到点 → 增量；否则不抓。

        `schedule=false`（一次性语料）与「全局定时开关关掉」都只影响**周期抓取**：
        首次那份语料仍然要抓（否则新建的一次性项永远是空面板），手动同步也照常。

        两档各自一条标准 5 字段 cron（占位部分按调度器 5 分钟 tick 取整）：
        - `reconcileCron`：上次对账之后触发过 → 全量（优先）；
        - `syncCron`：上次同步之后触发过 → 增量；
        - cron 留空串 = 该档不自动（只有手动能跑）。
        """
        snap = tag.snap
        now = int(time.time())
        if not tag.enabled or tag.over_limit:
            return None
        if not snap.ready or snap.synced_at <= 0:
            return "full"
        if not tag.schedule or not self.global_schedule():
            return None
        if tag.reconcile_cron and cron_util.fired_between(
                tag.reconcile_cron, float(snap.reconciled_at), float(now)):
            return "full"
        if tag.sync_cron and cron_util.fired_between(
                tag.sync_cron, float(snap.synced_at), float(now)):
            return "inc"
        return None

    # ------------------------------------------------------------ 同步入口
    async def sync(self, key: Any, full: bool = False, background: bool = False) -> Dict[str, Any]:
        """触发一次同步。

        - `background=False`（默认）：等这轮跑完再返回（门禁脚本与调度器用）；
        - `background=True`：立刻返回 `started/syncing`，HTTP 端点用（全量可能跑几分钟）。
        """
        self.reload()
        tag = self.get(key)
        if tag is None:
            raise ValueError("未知的快捷标签：%s" % (key or ""))
        if background:
            started = False
            if not tag.syncing and not tag.lock().locked():
                task = asyncio.create_task(self._background_sync(tag, bool(full)),
                                           name="quick-tag-sync:" + tag.key)
                self._bg.add(task)
                task.add_done_callback(self._bg.discard)
                started = True
            return {"ok": True, "key": tag.key, "full": bool(full),
                    "total": int(tag.snap.total), "started": started,
                    "syncing": bool(tag.syncing) or started}
        await self._run_sync(tag, bool(full))
        return {"ok": True, "key": tag.key, "full": bool(full),
                "total": int(tag.snap.total)}

    async def _background_sync(self, tag: _QuickTag, full: bool) -> None:
        try:
            await self._run_sync(tag, full)
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 —— 已记进 tag.error，HTTP 侧已返回
            pass

    async def _run_sync(self, tag: _QuickTag, full: bool) -> None:
        """一次同步（同一标签不允许并发；正在跑时直接返回，读方继续用旧快照）。"""
        lock = tag.lock()
        if lock.locked():
            log.info("[quick-tag] %s 同步进行中，跳过本次触发", tag.key)
            return
        async with lock:
            tag.syncing = True
            tag.error = ""
            started = time.time()
            tag.run_task = asyncio.current_task()
            tag.progress = {"phase": "full" if full else "inc", "fetched": 0, "total": 0,
                            "startedAt": int(started), "rate": 0, "pages": 0}
            try:
                tag_ids = await self._resolve_tag_ids(tag)
                if tag_ids != tag.tag_ids:
                    tag.tag_ids = tag_ids
                self._register_tag_ids(tag, tag_ids)
                if full:
                    await self._crawl_full(tag)
                else:
                    await self._crawl_incremental(tag)
                log.info("[quick-tag] %s(%s) %s同步完成：%d 条（%.1fs）",
                         tag.label, tag.name, "全量" if full else "增量",
                         int(tag.snap.total), time.time() - started)
                self._disk_cache = None
                try:
                    self._enforce_disk()
                except OSError as exc:  # noqa: BLE001 —— 清理失败不影响本次同步
                    log.warning("[quick-tag] 磁盘检查失败：%s", exc)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                tag.error = str(exc)[:300]
                raise
            finally:
                tag.syncing = False
                tag.run_task = None
                tag.progress = {}

    async def _run_detached(self, tag: _QuickTag, full: bool) -> None:
        """调度器里跑同步：放子任务里，「取消抓取」只打断这一次、不会杀掉调度循环。"""
        me = asyncio.current_task()
        task = asyncio.create_task(self._run_sync(tag, full), name="quick-tag-sync:" + tag.key)
        tag.run_task = task
        try:
            await task
        except asyncio.CancelledError:
            if getattr(me, "cancelling", lambda: 0)():
                raise                 # 整个调度循环被取消（停机/改配置）
            log.info("[quick-tag] %s 本次抓取已取消，调度循环继续", tag.key)
        finally:
            tag.run_task = None

    async def cancel(self, key: Any) -> Dict[str, Any]:
        """取消进行中的抓取：中断任务 → 清 `.tmp` → 保留上一份可用语料。"""
        self.reload()
        tag = self.get(key)
        if tag is None:
            raise ValueError("未知的快捷标签：%s" % (key or ""))
        task = tag.run_task
        me = asyncio.current_task()
        if task is None or task.done() or task is me:
            return {"ok": True, "key": tag.key, "cancelled": False,
                    "syncedAt": int(tag.snap.synced_at)}
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
        except Exception:  # noqa: BLE001 —— 取消瞬间抛出的业务错误无所谓
            pass
        # 兜底清半成品（_crawl_full 自己的 except 也会清）
        try:
            tmp = Path(str(tag.path) + ".tmp")
            if tmp.exists():
                tmp.unlink()
        except OSError:
            pass
        log.info("[quick-tag] %s 抓取已取消（保留上一份语料）", tag.key)
        return {"ok": True, "key": tag.key, "cancelled": True,
                "syncedAt": int(tag.snap.synced_at)}

    async def clear_corpus(self) -> Dict[str, int]:
        """清空全部本地语料（`/cache/clear?kind=quick`）：先停在跑的同步、清内存快照，再删文件。

        只删文件不重置内存会让 `local_window` 按旧偏移读缺失文件、增量同步 stat 失败；
        重置后调度循环 `_plan` 看到 `ready=False` 会自动重抓全量。
        """
        for task in list(self._bg):
            task.cancel()
        if self._bg:
            await asyncio.gather(*list(self._bg), return_exceptions=True)
        self._bg.clear()
        me = asyncio.current_task()
        for tag in self._tags:
            run = tag.run_task
            if run is not None and not run.done() and run is not me:
                run.cancel()
                try:
                    await run
                except (asyncio.CancelledError, Exception):  # noqa: BLE001
                    pass
            tag.run_task = None
            tag.syncing = False
            tag.progress = {}
            tag.error = ""
            tag.snap = QtSnapshot()
        cleared = await asyncio.to_thread(self.store.clear, "quick")
        log.info("[quick-tag] 本地语料已清空（%s），调度器将重新全量抓取", cleared)
        return cleared

    def _register_tag_ids(self, tag: _QuickTag, tag_ids: Sequence[str]) -> None:
        """单标签语料才登记 tag id → 语料（多标签组不能把单个组员当整份语料）。"""
        for key, other in list(self._by_tag_id.items()):
            if other is tag:
                del self._by_tag_id[key]
        if len(tag_ids) != 1 or not tag_ids[0]:
            return
        value = tag_ids[0]
        for other in self._tags:
            if other is not tag and self._by_tag_id.get(value) is other:
                del self._by_tag_id[value]
        self._by_tag_id[value] = tag

    async def _resolve_tag_ids(self, tag: _QuickTag) -> List[str]:
        """解析标签组 id：配置显式指定（逐条校验）> 按 name 解析单标签（旧配置）。"""
        if tag.tag_ids:
            return [check_tag_id(item) for item in tag.tag_ids]
        return [await self._resolve_tag_by_name(tag.name)]

    async def _resolve_tag_by_name(self, term: str) -> str:
        """按标签名解析 stashdb tag id：本地标签索引 > 云端 searchTag 精确匹配。"""
        index = None
        try:
            index = self.rt.tags()
        except Exception as exc:  # noqa: BLE001 —— 标签模块不可用时退到云端
            log.warning("[quick-tag] 本地标签索引不可用：%s", exc)
        if index is not None:
            try:
                await index.ensure_fresh()   # 可能尚未刷新；失败内部吞掉
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001
                log.warning("[quick-tag] 本地标签索引刷新失败（继续尝试云端）：%s", exc)
            try:
                entry = index.lookup(term)
            except Exception:  # noqa: BLE001
                entry = None
            value = _entry_stashdb_id(entry)
            if value:
                return check_tag_id(value)
        try:
            data = await self.rt.session.graphql(build_search_tag_query(), {"term": term})
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            raise StashDBError(
                "upstream_failed",
                "解析标签 %r 失败（本地无映射且云端不可达）：%s" % (term, exc)) from exc
        rows = [row for row in (data or {}).get("searchTag") or [] if isinstance(row, dict)]
        for row in rows:  # 云端精确同名优先
            if str(row.get("name") or "").strip().lower() == term.strip().lower():
                return check_tag_id(row.get("id"))
        if rows:
            return check_tag_id(rows[0].get("id"))
        raise StashDBError("upstream_failed", "解析标签 %r 失败（云端无结果）" % term)

    # ------------------------------------------------------------ 磁盘
    def _prepare_disk(self) -> None:
        """建目录 + 清理上次中断残留的 `.tmp`（全量抓取写一半被杀就会留下）。"""
        directory = self.store.quick_dir
        directory.mkdir(parents=True, exist_ok=True)
        for old in directory.glob("*.tmp"):
            try:
                old.unlink()
            except OSError:
                continue

    def _load_from_disk(self, tag: _QuickTag) -> None:
        """读索引文件重建内存索引（同一 id 以最后一行为准；整份 JSON 不驻留）。"""
        meta = self.store.read_json(tag.meta_path, None)
        meta = meta if isinstance(meta, dict) else {}
        if not tag.path.exists():
            return  # 首次：等调度器全量抓取
        meta_ids = _str_list(meta.get("tagIds"))
        if not meta_ids:
            legacy = str(meta.get("tagId") or "").strip()
            meta_ids = [legacy] if legacy else []
        meta_match = _tag_match_of(meta.get("tagMatch"))
        if tag.tag_ids:
            if set(meta_ids) != set(tag.tag_ids) or meta_match != tag.tag_match:
                log.info("[quick-tag] %s 磁盘语料与当前标签组不一致（%d 个/%s vs %d 个/%s），等重抓",
                         tag.key, len(meta_ids), meta_match, len(tag.tag_ids), tag.tag_match)
                return
        elif meta_ids:
            # 配置没写标签组（旧的按 name 解析）：沿用磁盘 meta 里的
            tag.tag_ids = list(meta_ids)
            tag.tag_match = meta_match
            self._register_tag_ids(tag, tag.tag_ids)
        else:
            log.info("[quick-tag] %s 磁盘 meta 缺标签组信息，等重抓", tag.key)
            return
        started = time.time()
        entries: List[QtEntry] = []
        pos: Dict[bytes, int] = {}
        tag_ids: Dict[str, int] = {}
        tag_list: List[str] = []
        offset = 0
        lines = 0
        with open(tag.path, "rb") as handle:
            for line in handle:               # 按行读，保留原始字节（偏移要对上）
                size = len(line)
                body = line.rstrip(b"\r\n")
                if body:
                    lines += 1
                    entry = build_qt_entry(body, offset, tag_ids, tag_list)
                    if entry is not None:
                        index = pos.get(entry.id16)
                        if index is None:
                            pos[entry.id16] = len(entries)
                            entries.append(entry)
                        else:
                            entries[index] = entry      # 增量追写：后者胜
                offset += size
        entries.sort(key=lambda item: item.updated_at, reverse=True)
        if tag.syncing:
            # 读盘期间已经有同步在跑（HTTP 手动触发）：别用磁盘旧状态盖掉它
            log.info("[quick-tag] %s 读盘完成但同步进行中，保留同步结果", tag.key)
            return
        total = _as_int(meta.get("total")) or len(entries)
        tag.snap = QtSnapshot(
            entries=entries,
            tag_ids=tag_ids,
            tag_list=tag_list,
            total=total,
            synced_at=_as_int(meta.get("syncedAt")),
            reconciled_at=_as_int(meta.get("reconciledAt")),
            ready=True,
            capped=bool(meta.get("capped")),
        )
        log.info("[quick-tag] %s 索引加载完成：%d 条 / 文件 %d 行 / tags %d 种（%.1fs）",
                 tag.key, len(entries), lines, len(tag_list), time.time() - started)

    async def _save_meta(self, tag: _QuickTag) -> None:
        """落盘 meta（失败只记日志：数据文件仍是可用的事实来源）。"""
        snap = tag.snap
        payload = {
            "tagIds": list(tag.tag_ids),
            "tagMatch": tag.tag_match,
            "total": len(snap.entries),
            "syncedAt": int(snap.synced_at),
            "reconciledAt": int(snap.reconciled_at),
            "capped": bool(snap.capped),
        }
        try:
            await asyncio.to_thread(self.store.write_json, tag.meta_path, payload)
        except OSError as exc:
            log.warning("[quick-tag] %s meta 写入失败：%s", tag.key, exc)

    # ------------------------------------------------------------ 抓取
    async def _fetch_page(self, query: str, page: int) -> Tuple[int, List[Any]]:
        data = await self.rt.session.graphql(query, {"page": int(page), "per_page": BATCH})
        block = data.get("queryScenes") if isinstance(data, dict) else None
        if not isinstance(block, dict):
            # 上游形状不对是「上游失败」（502），不能当成本地数据问题
            raise StashDBError("upstream_failed", "响应缺少 queryScenes")
        scenes = block.get("scenes") or []
        if not isinstance(scenes, list):
            scenes = []
        return _as_int(block.get("count")), scenes

    async def _crawl_ordered(self, query: str, start_page: int, last_page: int,
                             on_page) -> None:
        """按页顺序取回 [start_page, last_page]：4 路并发、内存只留 4 页、按序回调。

        单页失败只记日志并跳过——整份语料缺一页仍可用，不该让全量同步整体失败。
        """
        pages = list(range(start_page, last_page + 1))
        sem = asyncio.Semaphore(QUICK_CONCURRENCY)

        async def one(page: int):
            async with sem:
                try:
                    return await self._fetch_page(query, page)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:  # noqa: BLE001
                    log.warning("[quick-tag] 分页抓取失败 (page=%d)：%s", page, exc)
                    return None

        for index in range(0, len(pages), QUICK_CONCURRENCY):
            group = pages[index:index + QUICK_CONCURRENCY]
            results = await asyncio.gather(*(one(page) for page in group))
            for result in results:          # gather 保持入参顺序 → 落盘顺序仍是 DESC
                if result is None:
                    continue
                await asyncio.to_thread(on_page, result[1])

    @staticmethod
    def _make_line(raw: Any, offset: int, tag_ids: Dict[str, int],
                   tag_list: List[str]) -> Tuple[Optional[bytes], Optional[QtEntry]]:
        """上游场景对象 → 压缩单行 JSON + 索引条目（JSONL 一行一条）。"""
        if not isinstance(raw, dict):
            return None, None
        try:
            line = json.dumps(raw, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        except (TypeError, ValueError):
            return None, None
        entry = build_qt_entry(line, offset, tag_ids, tag_list)
        if entry is None:
            return None, None
        return line, entry

    async def _crawl_full(self, tag: _QuickTag) -> None:
        """全量抓取：写 `.tmp`（同时建索引）→ 原子替换（对账也走这条）。"""
        query = build_quick_scene_query(tag.tag_ids, tag.tag_match)
        started = time.time()
        total, first = await self._fetch_page(query, 1)
        limit = tag.max_items
        capped = total > limit
        if capped:
            total = limit
        last_page = max(1, (total + BATCH - 1) // BATCH)

        tmp = Path(str(tag.path) + ".tmp")
        try:
            handle = await asyncio.to_thread(open, tmp, "wb")
        except OSError as exc:
            raise StashDBError("upstream_failed", "本地语料写入失败：%s" % exc) from exc

        entries: List[QtEntry] = []
        pos: Dict[bytes, int] = {}
        tag_ids: Dict[str, int] = {}
        tag_list: List[str] = []
        state = {"off": 0, "written": 0}
        tag.progress = {"phase": "full", "fetched": 0, "total": total,
                        "startedAt": int(started), "rate": 0, "pages": last_page}

        def write_page(scenes: Any) -> None:
            for raw in scenes or []:
                if len(entries) >= limit:
                    return
                line, entry = self._make_line(raw, state["off"], tag_ids, tag_list)
                if line is None or entry is None:
                    continue
                if entry.id16 in pos:
                    # 分页期间上游数据变动导致的重复：跳过（若改写成新偏移会错位）
                    continue
                handle.write(line)
                handle.write(b"\n")
                state["off"] += len(line) + 1
                state["written"] += 1
                pos[entry.id16] = len(entries)
                entries.append(entry)

        def page_written(scenes: Any) -> None:
            write_page(scenes)
            elapsed = max(0.001, time.time() - started)
            tag.progress.update(fetched=state["written"], total=total,
                                rate=int(state["written"] / elapsed),
                                elapsed=int(elapsed))

        try:
            await asyncio.to_thread(page_written, first)
            if last_page > 1:
                await self._crawl_ordered(query, 2, last_page, page_written)
            await asyncio.to_thread(handle.flush)
            await asyncio.to_thread(handle.close)
            await asyncio.to_thread(os.replace, str(tmp), str(tag.path))
        except BaseException:
            tag.progress = {}
            # 取消/失败：尽力清掉半成品（线程里可能还有一次写，close 失败直接忽略）
            try:
                await asyncio.to_thread(handle.close)
            except Exception:  # noqa: BLE001
                pass
            try:
                await asyncio.to_thread(os.remove, str(tmp))
            except OSError:
                pass
            raise

        await asyncio.to_thread(entries.sort, key=lambda item: item.updated_at, reverse=True)
        now = int(time.time())
        tag.snap = QtSnapshot(
            entries=entries, tag_ids=tag_ids, tag_list=tag_list,
            total=len(entries), synced_at=now, reconciled_at=now,
            ready=True, capped=capped,
        )
        await self._save_meta(tag)
        log.info("[quick-tag] %s 全量抓取完成：%d 条 / %d 页 / %.1fMB / %.0fs (组=%d/%s)",
                 tag.key, len(entries), last_page, state["off"] / 1e6,
                 time.time() - started, len(tag.tag_ids), tag.tag_match)

    async def _crawl_incremental(self, tag: _QuickTag) -> None:
        """头部增量：`UPDATED_AT DESC` 逐页比对，新增/改动的行追写文件尾部。"""
        snap = tag.snap
        if not snap.ready:
            await self._crawl_full(tag)   # 还没语料：增量退化为全量
            return
        query = build_quick_scene_query(tag.tag_ids, tag.tag_match)
        started = time.time()
        entries = list(snap.entries)
        pos: Dict[bytes, int] = {entry.id16: index for index, entry in enumerate(entries)}
        tag_ids = dict(snap.tag_ids)
        tag_list = list(snap.tag_list)
        limit = tag.max_items

        try:
            offset = await asyncio.to_thread(lambda: tag.path.stat().st_size)
            handle = await asyncio.to_thread(open, tag.path, "ab")
        except OSError as exc:
            raise StashDBError("upstream_failed", "本地语料不可写：%s" % exc) from exc

        state = {"off": offset, "changed": 0, "new": 0, "at_limit": False}
        tag.progress = {"phase": "inc", "pages": 0, "fetched": 0, "changed": 0,
                        "startedAt": int(started), "rate": 0, "total": 0}

        def process(scenes: Any) -> int:
            written = 0
            for raw in scenes or []:
                if len(entries) >= limit:      # 已达条目上限（截断数据集）：停止扩张
                    state["at_limit"] = True
                    return written
                line, entry = self._make_line(raw, state["off"], tag_ids, tag_list)
                if line is None or entry is None:
                    continue
                index = pos.get(entry.id16)
                if index is not None and entries[index].updated == entry.updated:
                    continue                    # 未变化：不追写
                handle.write(line)
                handle.write(b"\n")
                state["off"] += len(line) + 1
                if index is not None:
                    entries[index] = entry
                else:
                    pos[entry.id16] = len(entries)
                    entries.append(entry)
                    state["new"] += 1
                state["changed"] += 1
                written += 1
            return written

        total, first = await self._fetch_page(query, 1)
        stale = 0
        scanned = 1
        try:
            count = await asyncio.to_thread(process, first)
            if count == 0:
                stale += 1
            page = 2
            while stale < QUICK_INC_STALE_STOP and page <= QUICK_INC_MAX_PAGES \
                    and not state["at_limit"]:
                last_page = max(1, (total + BATCH - 1) // BATCH)
                if page > last_page:
                    break
                try:
                    _count, scenes = await self._fetch_page(query, page)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:  # noqa: BLE001 —— 单页失败只记日志，保住已追写的
                    log.warning("[quick-tag] %s 增量第 %d 页失败，提前收尾：%s",
                                tag.key, page, exc)
                    break
                scanned += 1
                count = await asyncio.to_thread(process, scenes)
                stale = 0 if count else stale + 1
                elapsed = max(0.001, time.time() - started)
                tag.progress.update(pages=scanned, changed=state["changed"],
                                    fetched=state["changed"],
                                    rate=int(state["changed"] / elapsed))
                page += 1
            await asyncio.to_thread(handle.flush)
            await asyncio.to_thread(handle.close)
        except BaseException:
            tag.progress = {}
            try:
                await asyncio.to_thread(handle.close)
            except Exception:  # noqa: BLE001 —— 线程里可能还在写，close 失败无妨
                pass
            raise

        now = int(time.time())
        if state["changed"] == 0:
            # 没有变化：只刷新时间戳，不重排索引
            tag.snap = QtSnapshot(
                entries=snap.entries, tag_ids=snap.tag_ids, tag_list=snap.tag_list,
                total=snap.total, synced_at=now, reconciled_at=snap.reconciled_at,
                ready=True, capped=snap.capped,
            )
            await self._save_meta(tag)
            log.info("[quick-tag] %s 增量同步：无变化（扫 %d 页，%.1fs）",
                     tag.key, scanned, time.time() - started)
            return

        await asyncio.to_thread(entries.sort, key=lambda item: item.updated_at, reverse=True)
        tag.snap = QtSnapshot(
            entries=entries, tag_ids=tag_ids, tag_list=tag_list,
            total=len(entries), synced_at=now, reconciled_at=snap.reconciled_at,
            ready=True, capped=snap.capped,
        )
        await self._save_meta(tag)
        log.info("[quick-tag] %s 增量同步完成：+%d 条新增 / %d 条写入（扫 %d 页，%.1fs）",
                 tag.key, state["new"], state["changed"], scanned, time.time() - started)

    # ------------------------------------------------------------ 本地窗口
    async def local_window(self, req: Any) -> Dict[str, Any]:
        """用本地全量数据集回应当前页请求（语义逐条照 Go `localWindow`）。

        顺序：额外标签交集 → 视图过滤（`window.apply_view`）→ 排序
        （`window.sort_indices`）→ 分页 → 按偏移回读当前页 → 剥掉 `tags` 字段。
        """
        req = req if isinstance(req, dict) else {}
        self.reload()
        key = str(req.get("localKey") or req.get("local_key") or "").strip()
        tag = self.get(key)
        if tag is None:
            return _not_ready(key)
        snap = tag.snap
        if not snap.ready:
            return _not_ready(tag.key)
        entries = snap.entries

        # 额外标签 → interned id（本数据集没见过的标签给一个永不命中的占位 id）
        #
        # 显式 `extraTags` 优先；没给但 `scope.tags` 里带了条件时按 scope 兜一层——本地面板
        # 不读 scope，客户端（或旧版前端）只把条件放 scope 里时会被静默忽略，现象就是
        # 「在语料页签里加标签筛选，条数一点没变」。
        own_ids = set(tag.tag_ids)
        # 单标签语料：语料本身 = 「带这个标签的全部场景」，所以该标签不再当额外条件；
        # 标签组语料：组员标签不是每个场景都带（OR 组）或不是天然结论，照常当额外标签交集。
        single_own = next(iter(own_ids)) if len(own_ids) == 1 else ""
        # 筛选面板的「标签组」条件（top-level `tagGroup` = 语料 key）：组内按 OR / AND 匹配；
        # 与当前语料是同一个组时语料本身已含该条件，不再重复过滤。
        group_key = str(req.get("tagGroup", req.get("tag_group")) or "").strip()
        group_extra: List[int] = []
        group_mode = "ALL"
        if group_key and group_key != tag.key:
            group_tag = self.get(group_key)
            if group_tag is not None and group_tag.tag_ids:
                for gid in group_tag.tag_ids:
                    index = snap.tag_ids.get(gid)
                    group_extra.append(index if index is not None else len(snap.tag_list))
                group_mode = "OR" if group_tag.tag_match == "OR" else "ALL"
        raw_extra = _str_list(req.get("extraTags", req.get("extra_tags")))
        mode = str(req.get("tagModifier", req.get("tag_modifier")) or "").strip().upper()
        scope = req.get("scope") if isinstance(req.get("scope"), dict) else {}
        scope_tags = _str_list(scope.get("tags")) if scope else []
        if not raw_extra and scope:
            raw_extra = [tid for tid in scope_tags if not single_own or tid != single_own]
        if not mode and scope:      # 只有 scope 带条件时，标签关系也从 scope 取
            mode = str(scope.get("tag_modifier") or "").strip().upper()
        if mode not in ("OR", "EXCLUDE"):
            mode = "ALL"
        # 语料索引里只有标签 id：关键词 / 演员 / 工作室 / 收藏在本地无从判定；
        # 「任一（OR）」的范围比语料大（并集 ⊃ 语料）—— 都回 not_ready 让前端回落上游窗口，
        # 不能拿本地结果硬答（那会给出「看起来生效了」的错误条数）。
        # EXCLUDE 带上单标签语料自身标签：语料全是带该标签的场景，排除后必为空集 → 回落上游；
        # 标签组语料可以本地减掉额外标签（组内成员也一样，只减「带该标签的场景」）。
        if (mode == "OR" and raw_extra) or (mode == "EXCLUDE" and single_own
                                            and single_own in (raw_extra + scope_tags)):
            log.info("[quick-tag] %s 本地语料表达不了标签关系（OR/自身标签 EXCLUDE），回落上游",
                     tag.key)
            return _not_ready(tag.key)
        if scope:
            inexpressible = (str(scope.get("text") or "").strip()
                             or _str_list(scope.get("performers"))
                             or _str_list(scope.get("studios"))
                             or scope.get("favorites") is not None)
            if inexpressible:
                log.info("[quick-tag] %s 本地语料表达不了当前 scope（关键词/演员/工作室/收藏），回落上游",
                         tag.key)
                return _not_ready(tag.key)

        extra: List[int] = []
        for tag_id in raw_extra:
            index = snap.tag_ids.get(tag_id)
            extra.append(index if index is not None else len(snap.tag_list))

        view = normalize_view(req.get("view"))
        if view["localFilter"] in ("hide", "only") and self.settings.get("STASHDB_LOCAL_MATCH"):
            view["localIds"] = await self._local_ids(entries)

        # 过滤与排序复用窗口服务那一份实现（不写第二份）
        indices = apply_view(entries, view)
        if extra:
            indices = [index for index in indices
                       if _match_tags(entries[index].tags, extra, mode)]
        if group_extra:
            indices = [index for index in indices
                       if _match_tags(entries[index].tags, group_extra, group_mode)]
        indices = sort_indices(indices, entries, view["method"], view["direction"])

        page = _as_int(req.get("page"), 1) or 1
        if page < 1:
            page = 1
        per_page = _as_int(req.get("perPage", req.get("per_page")))
        if per_page < 1:
            per_page = DEFAULT_PER_PAGE
        if per_page > PER_PAGE_MAX:
            per_page = PER_PAGE_MAX
        filtered_total = len(indices)
        start = (page - 1) * per_page
        if start > filtered_total:
            start = filtered_total
        end = min(start + per_page, filtered_total)
        picked = indices[start:end]
        scenes = await asyncio.to_thread(self._read_scenes, tag.path, entries, picked)

        return {
            "scope": "quick:" + tag.key,
            "from": 0,
            "to": filtered_total,
            "count": filtered_total,
            "total": filtered_total,
            "fetched": filtered_total,
            "truncated": False,
            "cached": True,
            "local": True,
            "localKey": tag.key,
            "syncedAt": int(snap.synced_at),
            "reconciledAt": int(snap.reconciled_at),
            "quick": {
                "key": tag.key,
                "name": tag.name,
                "label": tag.label,
                "tagId": tag.tag_ids[0] if len(tag.tag_ids) == 1 else "",
                "tagIds": list(tag.tag_ids),
                "tagMatch": tag.tag_match,
                "total": int(snap.total),
                "loaded": len(entries),
                "capped": bool(snap.capped),
            },
            "window": {"N": filtered_total, "K": 1, "k": 1},
            "page": page,
            "perPage": per_page,
            "filteredTotal": filtered_total,
            "sort": view["method"],
            "scenes": scenes,
        }

    async def _local_ids(self, entries: Sequence[QtEntry]) -> set:
        """语料里哪些 id 在本地库（只在 localFilter=hide/only 时才算）。"""
        try:
            index = self.rt.local()
            await index.ensure_fresh()
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 —— 索引缺失时按「无匹配」处理
            log.warning("[quick-tag] 本地场景索引不可用（在库筛选按无匹配处理）：%s", exc)
            return set()
        found = set()
        for entry in entries:
            try:
                if index.resolve(entry.id):
                    found.add(entry.id)
            except Exception:  # noqa: BLE001
                continue
        return found

    @staticmethod
    def _read_scenes(path: Path, entries: Sequence[QtEntry],
                     picked: Sequence[int]) -> List[Dict[str, Any]]:
        """按偏移从语料文件回读指定条目，字节级去掉仅索引用的 `tags` 字段。"""
        if not picked:
            return []
        out: List[Dict[str, Any]] = []
        try:
            handle = open(path, "rb")
        except OSError as exc:
            raise RuntimeError("本地语料不可读：%s" % exc) from exc
        with handle:
            for index in picked:
                entry = entries[index]
                handle.seek(entry.off)
                chunk = handle.read(entry.size)
                if len(chunk) != entry.size:
                    raise RuntimeError("读取本地场景数据不完整 (off=%d)" % entry.off)
                try:
                    scene = json.loads(strip_json_field(chunk, "tags"))
                except ValueError as exc:
                    raise RuntimeError("本地语料损坏 (off=%d)：%s" % (entry.off, exc)) from exc
                if isinstance(scene, dict):
                    out.append(scene)
        return out


def _entry_stashdb_id(entry: Any) -> str:
    """本地标签条目里的 stashdb 映射（`TagEntry` 是 dataclass，测试里也允许 dict）。"""
    if entry is None:
        return ""
    if isinstance(entry, dict):
        return str(entry.get("stashdb_id") or entry.get("stashdbId") or "").strip()
    return str(getattr(entry, "stashdb_id", "") or "").strip()


__all__ = [
    "QuickTagStore",
    "QtEntry",
    "QtSnapshot",
    "build_qt_entry",
    "build_quick_scene_query",
    "strip_json_field",
    "uuid_bytes",
    "uuid_text",
    "parse_ts",
    "check_tag_id",
    "QUICK_DEFAULT_MAX",
    "QUICK_INC_MAX_PAGES",
    "QUICK_INC_STALE_STOP",
    "QUICK_TICK_SECONDS",
]
