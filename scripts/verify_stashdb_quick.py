#!/usr/bin/env python3
"""StashDB 快捷标签本地面板门禁（纯逻辑，不联网）。

用假会话（monkeypatch `runtime.session.graphql` 返回构造好的 `queryScenes` 分页与
`updated_at`）驱动**真实**的 `QuickTagStore` + `api_quick` 路由，断言 docs/90 §5/§6/§7.8：

1. 首次全量：JSONL 落盘 + 内存索引（偏移/派生字段/interned tags）+ meta.json；
2. `local_window` 语义：ALL / OR / EXCLUDE、未知标签不命中、视图过滤、排序、分页；
3. 场景对象与上游逐字段一致：字节级剥掉 `tags` 字段，其它字段不动；
4. 增量：只追写新增/改动的行，未变化的行不重复写；连续 N 页无变化即停；
5. 对账（full=True）：重写压实，清掉已被移出标签的场景；
6. 未就绪/未知 key：`quick_not_ready` 回落与「未知 key 报错」；
7. 状态字段（GET /quick-tags）与 POST /quick-tags/sync（未知 key → 400）；
8. 调度器：启动即按「无 meta → 全量」抓取，抓完 plan 归 None。

用法：
    python3 scripts/verify_stashdb_quick.py

退出码 0 = 全部通过；1 = 有断言失败（逐条打印 FAIL）。
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import sys
import tempfile
import time
from dataclasses import replace
from pathlib import Path
from typing import Any, Dict, List, Optional

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import httpx  # noqa: E402
from fastapi import FastAPI  # noqa: E402

from stashtool.settings import Settings  # noqa: E402
from stashtool.stashdb.api import build_stashdb_router  # noqa: E402
from stashtool.stashdb.client import StashDBError  # noqa: E402
from stashtool.stashdb.quicktags import (  # noqa: E402
    QUICK_INC_STALE_STOP,
    QuickTagStore,
    build_quick_scene_query,
    parse_ts,
    strip_json_field,
    uuid_bytes,
    uuid_text,
)
from stashtool.stashdb.runtime import Runtime  # noqa: E402
from stashtool.stashdb.window import BATCH  # noqa: E402

BASE = "/admin/api/stashdb"

# 三个标签 uuid：OWN = 面板自身的标签（语料里每条都带），T2/T3 = 额外交集用
TAG_OWN = "11111111-1111-1111-1111-111111111111"
TAG_2 = "22222222-2222-2222-2222-222222222222"
TAG_3 = "33333333-3333-3333-3333-333333333333"

_ENV_KEYS = (
    "STASHDB_URL", "STASHDB_API_KEY",
    "STASHDB_PROXY", "STASHDB_PREFER_PROXY", "STASHDB_VERIFY_TLS",
    "STASHDB_LOCAL_MATCH", "STASHDB_QUICK_TAGS", "ADMIN_AUTH_ENABLED",
)

_RESULTS: List[tuple[str, bool, str]] = []


# ---------------------------------------------------------------- 断言

def check(name: str, cond: Any, detail: Any = "") -> None:
    _RESULTS.append((name, bool(cond), str(detail) if detail else ""))


def eq(name: str, got: Any, want: Any) -> None:
    check(name, got == want, f"got={got!r} want={want!r}")


def raises(name: str, fn, *args, **kwargs) -> None:
    try:
        fn(*args, **kwargs)
    except ValueError:
        check(name, True)
        return
    except Exception as exc:  # noqa: BLE001
        check(name, False, f"抛了非 ValueError：{exc!r}")
        return
    check(name, False, "没有抛错")


async def araises(name: str, coro) -> None:
    try:
        await coro
    except ValueError:
        check(name, True)
        return
    except Exception as exc:  # noqa: BLE001
        check(name, False, f"抛了非 ValueError：{exc!r}")
        return
    check(name, False, "没有抛错")


async def wait_until(predicate, timeout: float = 8.0, interval: float = 0.01) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        await asyncio.sleep(interval)
    return False


# ---------------------------------------------------------------- 语料构造

def performer(name: str, gender: str = "FEMALE", birth: str = "1990-01-01",
              breast: Optional[str] = None) -> Dict[str, Any]:
    return {"performer": {
        "id": "p-" + name, "name": name, "gender": gender, "country": "US",
        "is_favorite": False, "birth_date": birth, "age": None,
        "breast_type": breast, "images": [{"id": "img-" + name}],
    }}


def scene(num: int, updated: str, date: str = "2020-06-01",
          tags: List[str] = (), performers: Optional[List[Any]] = None,
          submissions: int = 0, title: str = "") -> Dict[str, Any]:
    """与 `queries.SCENE_FIELDS` + `tags{id}` 同形状的一条场景。"""
    sid = "00000000-0000-0000-0000-%012x" % num
    return {
        "id": sid,
        "updated": updated,
        "code": "",
        "title": title or ("T " + sid),
        "date": date,
        "duration": 600,
        "studio": {"id": "st-1", "name": "Studio"},
        "images": [{"id": "img-" + sid}],
        "fingerprints": [{"hash": "h-" + sid, "algorithm": "MD5",
                          "submissions": submissions, "reports": 0}],
        "urls": [{"url": "https://example.invalid/" + sid}],
        "performers": performers or [],
        "tags": [{"id": tag} for tag in tags],
    }


def scene_id(num: int) -> str:
    return "00000000-0000-0000-0000-%012x" % num


def base_scenes() -> List[Dict[str, Any]]:
    """6 条场景（每条都带 OWN 标签），属性刻意各不相同以覆盖过滤/排序分支。"""
    return [
        scene(1, "2024-06-06T00:00:00Z", "2020-01-01", [TAG_OWN],
              [performer("f1", "FEMALE", "1996-01-01")], 5),
        scene(2, "2024-06-05T00:00:00Z", "2019-01-01", [TAG_OWN, TAG_2],
              [performer("f2", "FEMALE", "1980-01-01"),
               performer("m2", "MALE", "1990-01-01")], 2),
        scene(3, "2024-06-04T00:00:00Z", "2018-01-01", [TAG_OWN, TAG_2],
              [performer("m3", "MALE", "1990-01-01")], 1),
        scene(4, "2024-06-03T00:00:00Z", "2017-01-01", [TAG_OWN, TAG_2, TAG_3],
              [performer("f4", "FEMALE", "")], 9),
        scene(5, "2024-06-02T00:00:00Z", "", [TAG_OWN],
              [performer("f5", "FEMALE", "2000-01-01", breast="FAKE")], 0),
        scene(6, "2024-06-01T00:00:00Z", "2016-01-01", [TAG_OWN, TAG_3],
              [performer("f6", "FEMALE", "1990-01-01", breast="NATURAL")], 3),
    ]


# ---------------------------------------------------------------- 假上游

class FakeUpstream:
    """`queryScenes` / `searchTag` 假上游：记录调用次数与收到的页码。"""

    def __init__(self, scenes: List[Dict[str, Any]]):
        self.scenes = list(scenes)
        self.calls = 0
        self.pages: List[int] = []
        self.queries: List[str] = []

    def ordered(self) -> List[Dict[str, Any]]:
        # 上游口径：UPDATED_AT DESC（稳定的 sorted 保序）
        return sorted(self.scenes, key=lambda row: str(row.get("updated") or ""), reverse=True)

    def by_id(self, scene_id: str) -> Dict[str, Any]:
        for row in self.scenes:
            if row["id"] == scene_id:
                return row
        raise KeyError(scene_id)

    def remove(self, scene_id: str) -> None:
        self.scenes = [row for row in self.scenes if row["id"] != scene_id]

    def upsert(self, row: Dict[str, Any]) -> None:
        self.scenes = [item for item in self.scenes if item["id"] != row["id"]] + [row]

    async def graphql(self, query: str, variables: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        self.calls += 1
        self.queries.append(query)
        variables = variables or {}
        if "searchTag" in query:
            term = str(variables.get("term") or "")
            rows = [{"id": TAG_OWN, "name": "Anal"}] if term.lower() == "anal" else []
            return {"searchTag": rows}
        page = int(variables.get("page") or 1)
        per_page = int(variables.get("per_page") or BATCH)
        self.pages.append(page)
        rows = self.ordered()
        start = (page - 1) * per_page
        chunk = [json.loads(json.dumps(row)) for row in rows[start:start + per_page]]
        return {"queryScenes": {"count": len(rows), "scenes": chunk}}


class FilterUpstream(FakeUpstream):
    """按 queryScenes 里的 tags 过滤串（INCLUDES / INCLUDES_ALL）真的筛场景。"""

    def __init__(self, scenes: List[Dict[str, Any]]):
        super().__init__(scenes)
        self.filters: List[Any] = []

    async def graphql(self, query: str, variables: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        import re as _re
        self.calls += 1
        self.queries.append(query)
        m = _re.search(r"tags: \{ value: (\[[^\]]*\]), modifier: (\w+) \}", query)
        ids = json.loads(m.group(1)) if m else []
        modifier = m.group(2) if m else ""
        self.filters.append((ids, modifier))
        rows = [r for r in self.ordered() if self._match(r, ids, modifier)]
        variables = variables or {}
        page = int(variables.get("page") or 1)
        per_page = int(variables.get("per_page") or BATCH)
        start = (page - 1) * per_page
        chunk = [json.loads(json.dumps(r)) for r in rows[start:start + per_page]]
        return {"queryScenes": {"count": len(rows), "scenes": chunk}}

    @staticmethod
    def _match(row: Dict[str, Any], ids: List[str], modifier: str) -> bool:
        have = {t.get("id") for t in (row.get("tags") or []) if isinstance(t, dict)}
        if modifier == "INCLUDES":
            return any(item in have for item in ids)
        if modifier == "INCLUDES_ALL":
            return all(item in have for item in ids)
        return True


class FakeTags:
    """本地标签索引替身：`lookup` 返回 dict 形态（也要兼容 dataclass 形态）。"""

    def __init__(self, mapping: Dict[str, str], as_dict: bool = True):
        self.mapping = mapping
        self.as_dict = as_dict
        self.refreshed = 0

    async def ensure_fresh(self) -> bool:
        self.refreshed += 1
        return True

    def lookup(self, name: str) -> Any:
        value = self.mapping.get(name)
        if value is None:
            return None
        if self.as_dict:
            return {"id": "local-tag-1", "name": name, "stashdb_id": value}
        return _Obj(id="local-tag-1", name=name, stashdb_id=value)


class _Obj:
    def __init__(self, **kwargs):
        self.__dict__.update(kwargs)


class FakeLocal:
    """在库索引替身：只认给定的一组 stashdb 场景 id。"""

    def __init__(self, ids: List[str]):
        self.ids = set(ids)
        self.refreshed = 0

    async def ensure_fresh(self) -> bool:
        self.refreshed += 1
        return True

    def resolve(self, scene_id: Any) -> Optional[str]:
        text = str(scene_id or "")
        return ("local-" + text) if text in self.ids else None


class Env:
    def __init__(self, settings: Settings, runtime: Runtime, store: QuickTagStore,
                 upstream: FakeUpstream, client: Optional[httpx.AsyncClient] = None):
        self.settings = settings
        self.rt = runtime
        self.store = store
        self.up = upstream
        self.client = client

    def jsonl(self, key: str = "anal") -> Path:
        return self.rt.store.quick_dir / (key + ".jsonl")

    def meta(self, key: str = "anal") -> Path:
        return self.rt.store.quick_dir / (key + ".meta.json")

    def lines(self, key: str = "anal") -> List[bytes]:
        data = self.jsonl(key).read_bytes()
        return [line for line in data.split(b"\n") if line]

    def rows(self, key: str = "anal") -> List[Dict[str, Any]]:
        return [json.loads(line) for line in self.lines(key)]

    async def aclose(self) -> None:
        if self.client is not None:
            await self.client.aclose()


def make_env(scenes: List[Dict[str, Any]], quick_tags: Optional[List[Dict[str, Any]]] = None,
             tag_map: Optional[Dict[str, str]] = None,
             local_ids: Optional[List[str]] = None,
             with_http: bool = False, as_dict: bool = True) -> Env:
    tmp = tempfile.mkdtemp(prefix="stashdb-quick-")
    settings = Settings(config_dir=tmp)
    settings._data.update({
        "STASHDB_URL": "https://stashdb.test",
        "STASHDB_PROXY": "",
        "STASHDB_PREFER_PROXY": False,
        "STASHDB_VERIFY_TLS": False,
        "STASHDB_API_KEY": "fake-api-key",
        "STASHDB_LOCAL_MATCH": True,
        "ADMIN_AUTH_ENABLED": False,
        "STASHDB_QUICK_TAGS": quick_tags if quick_tags is not None else [
            {"key": "anal", "name": "Anal", "label": "示例标签A", "syncHours": 8,
             "reconcileHours": 24, "enabled": True},
            {"key": "empty", "name": "Rimjob", "label": "舔肛", "tagId": TAG_3,
             "enabled": True},
        ],
    })
    settings.save()

    runtime = Runtime(settings)
    upstream = FakeUpstream(scenes)
    # 只换传输层：登录/重登/错误翻译仍走真实 StashDBSession 的调用方语义
    runtime.session.graphql = upstream.graphql  # type: ignore[method-assign]
    runtime.tags = lambda: FakeTags(tag_map if tag_map is not None else {"Anal": TAG_OWN},  # type: ignore[method-assign]
                                    as_dict=as_dict)
    runtime.local = lambda: FakeLocal(local_ids or [])  # type: ignore[method-assign]

    store = QuickTagStore(runtime)
    runtime._quick = store          # 让 rt.quick() 复用同一实例（HTTP 端点走它）
    client = None
    if with_http:
        app = FastAPI()
        app.state.settings = settings
        app.state.stashdb = runtime
        app.include_router(build_stashdb_router())
        client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                   base_url="http://127.0.0.1")
    return Env(settings, runtime, store, upstream, client)


# ---------------------------------------------------------------- 1. 字节级工具

def test_strip_and_ids() -> None:
    raw = b'{"id":"a","tags":[{"id":"t1"},{"id":"t2"}],"title":"x"}'
    eq("剥字段：中间字段连前逗号一起删", strip_json_field(raw, "tags"),
       b'{"id":"a","title":"x"}')
    eq("剥字段：首个字段连后逗号一起删", strip_json_field(b'{"tags":[1],"id":"a"}', "tags"),
       b'{"id":"a"}')
    eq("剥字段：末字段连前逗号一起删", strip_json_field(b'{"id":"a","tags":[]}', "tags"),
       b'{"id":"a"}')
    eq("剥字段：只有该字段 → 空对象", strip_json_field(b'{"tags":[1]}', "tags"), b"{}")
    eq("剥字段：字段不存在原样返回", strip_json_field(b'{"id":"a"}', "tags"), b'{"id":"a"}')
    eq("剥字段：冒号后有空白的写法", strip_json_field(b'{"id":"a","tags": [1] }', "tags"),
       b'{"id":"a" }')
    eq("剥字段：格式化过的上游原文（键后无空白）",
       strip_json_field(b'{\n  "id": "a",\n  "tags": [1]\n}', "tags"),
       b'{\n  "id": "a"\n}')
    eq("剥字段：字符串里的 } 不干扰", strip_json_field(b'{"id":"a}","tags":[{"x":"]"}]}', "tags"),
       b'{"id":"a}"}')
    eq("剥字段：转义引号", strip_json_field(b'{"tags":[{"n":"a\\"}"}],"id":"b"}', "tags"),
       b'{"id":"b"}')

    check("uuid：16 字节往返", uuid_text(uuid_bytes(scene_id(7))) == scene_id(7))
    check("uuid：非法 id 返回 None", uuid_bytes("nope") is None)
    eq("时间戳：ISO Z", parse_ts("2024-06-06T00:00:00Z"), 1717632000)
    eq("时间戳：解析不出给 0", parse_ts(""), 0)

    query = build_quick_scene_query(TAG_OWN)
    check("查询：带 tags{id}", "tags { id }" in query, query[-120:])
    check("查询：固定 UPDATED_AT DESC", "sort: UPDATED_AT" in query and "direction: DESC" in query)
    check("查询：过滤用 INCLUDES", 'modifier: INCLUDES' in query and TAG_OWN in query)
    try:                                   # 非法 tag id 是「上游参数非法」，不是请求参数非法
        build_quick_scene_query('x"}]}mutation{')
    except StashDBError as exc:
        eq("查询：非法 tag id 被拒", exc.code, "upstream_failed")
    except Exception as exc:  # noqa: BLE001
        check("查询：非法 tag id 被拒", False, f"抛了别的异常：{exc!r}")
    else:
        check("查询：非法 tag id 被拒", False, "没有抛错")


def test_qt_codec_boundary() -> None:
    """候选 1：字节级 JSON 编解码收口到 qt_codec（可独立 import，不带 QuickTagStore）。"""
    from stashtool.stashdb import qt_codec
    eq("codec：剥 tags 字段", qt_codec.strip_json_field(b'{"id":"a","tags":[]}', "tags"),
       b'{"id":"a"}')
    eq("codec：uuid 往返", qt_codec.uuid_text(qt_codec.uuid_bytes(scene_id(8))), scene_id(8))
    eq("codec：时间戳", qt_codec.parse_ts("2024-06-06T00:00:00Z"), 1717632000)
    check("codec：导出 QtEntry/QtSnapshot/build_qt_entry",
          all(hasattr(qt_codec, name) for name in ("QtEntry", "QtSnapshot", "build_qt_entry")))
    check("codec：不含 store/runtime", "QuickTagStore" not in dir(qt_codec))
    check("quicktags：重导出同一实现",
          strip_json_field is qt_codec.strip_json_field
          and uuid_bytes is qt_codec.uuid_bytes
          and parse_ts is qt_codec.parse_ts)


def test_group_query() -> None:
    q_or = build_quick_scene_query([TAG_2, TAG_3], "OR")
    check("组查询：OR → INCLUDES", "modifier: INCLUDES }" in q_or and "INCLUDES_ALL" not in q_or)
    check("组查询：两个 id 都进 value", TAG_2 in q_or and TAG_3 in q_or, q_or)
    q_and = build_quick_scene_query([TAG_2, TAG_3], "AND")
    check("组查询：AND → INCLUDES_ALL", "modifier: INCLUDES_ALL }" in q_and, q_and)
    q_single = build_quick_scene_query(TAG_OWN)
    check("组查询：兼容单个字符串 id", "modifier: INCLUDES }" in q_single and TAG_OWN in q_single)
    for name, call in (
        ("空标签组", lambda: build_quick_scene_query([])),
        ("非法匹配方式", lambda: build_quick_scene_query([TAG_2], "XOR")),
        ("超过 500 个标签", lambda: build_quick_scene_query([TAG_2] * 500 + [TAG_3])),
    ):
        raised = False
        try:
            call()
        except ValueError:
            raised = True
        check("组查询：%s 被拒" % name, raised)
    bad_id = False
    try:
        build_quick_scene_query([TAG_2, 'x"}]}mutation{'], "OR")
    except StashDBError as exc:
        bad_id = exc.code == "upstream_failed"
    check("组查询：组内非法 id 被拒（upstream_failed）", bad_id)


# ---------------------------------------------------------------- 2. 全量抓取

async def test_full_sync() -> Env:
    env = make_env(base_scenes())
    eq("全量前：plan 决策为 full", env.store.plan("anal"), "full")
    eq("全量前：未就绪", env.store.status()["tags"][0]["ready"], False)

    result = await env.store.sync("anal", full=True)
    eq("全量：sync 返回形状", sorted(result), ["full", "key", "ok", "total"])
    eq("全量：sync 返回 total", result["total"], 6)
    check("全量：语料文件已落盘", env.jsonl().exists(), str(env.jsonl()))
    check("全量：没有残留 tmp", not list(env.rt.store.quick_dir.glob("*.tmp")))
    eq("全量：文件行数", len(env.lines()), 6)

    status = env.store.status()
    eq("状态：enabled", status["enabled"], True)
    tag_status = status["tags"][0]
    for key in ("key", "name", "label", "ready", "total", "loaded", "capped",
                "syncedAt", "reconciledAt", "error", "tagId", "syncing"):
        check(f"状态：字段 {key} 存在", key in tag_status, sorted(tag_status))
    eq("状态：ready", tag_status["ready"], True)
    eq("状态：loaded/total", (tag_status["loaded"], tag_status["total"]), (6, 6))
    eq("状态：capped", tag_status["capped"], False)
    eq("状态：tagId 已解析", tag_status["tagId"], TAG_OWN)
    eq("状态：tagIds", tag_status["tagIds"], [TAG_OWN])
    eq("状态：tagMatch", tag_status["tagMatch"], "OR")
    check("状态：syncedAt 是秒级时间戳", tag_status["syncedAt"] > 1_600_000_000,
          tag_status["syncedAt"])
    eq("状态：reconciledAt = syncedAt（全量即对账）",
       tag_status["reconciledAt"], tag_status["syncedAt"])
    eq("状态：error 为空", tag_status["error"], "")

    meta = json.loads(env.meta().read_text("utf-8"))
    eq("meta：字段集合", sorted(meta),
       ["capped", "reconciledAt", "syncedAt", "tagIds", "tagMatch", "total"])
    eq("meta：tagIds", meta["tagIds"], [TAG_OWN])
    eq("meta：tagMatch", meta["tagMatch"], "OR")
    eq("meta：total", meta["total"], 6)

    rows = env.rows()
    eq("语料：按 updated 倒序", [row["id"] for row in rows], [scene_id(i) for i in range(1, 7)])
    check("语料：每行都带 tags（供本地交集）", all(row.get("tags") for row in rows))
    updates = [row["updated"] for row in rows]
    eq("语料：updated 单调不增", updates, sorted(updates, reverse=True))

    # 索引里的派生字段与条数（不驻留 JSON，只留偏移 + 派生值）
    snap = env.store.get("anal").snap
    eq("索引：条数", len(snap.entries), 6)
    eq("索引：interned 标签种类", len(snap.tag_list), 3)
    first = snap.entries[0]
    check("索引：id 是 16 字节", len(first.id16) == 16)
    eq("索引：最年轻年龄", first.youngest_age, 24)
    eq("索引：提交数", first.submissions, 5)
    eq("索引：日期键", first.date_key, 20200101)
    check("索引：tags 是 interned int", all(isinstance(v, int) for v in first.tags))
    eq("索引：条目里有偏移与长度",
       (env.lines()[0] == env.jsonl().read_bytes()[first.off:first.off + first.size]), True)
    return env


# ---------------------------------------------------------------- 3. 本地窗口

def _ids(payload: Dict[str, Any]) -> List[str]:
    return [row["id"] for row in payload.get("scenes") or []]


async def test_local_window(env: Env) -> None:
    data = await env.store.local_window({"localKey": "anal", "page": 1, "perPage": 40})
    for key in ("scope", "from", "to", "count", "total", "fetched", "truncated", "cached",
                "local", "localKey", "syncedAt", "reconciledAt", "quick", "window",
                "page", "perPage", "filteredTotal", "sort", "scenes"):
        check(f"窗口：字段 {key} 存在", key in data, sorted(data))
    eq("窗口：scope", data["scope"], "quick:anal")
    eq("窗口：local/localKey", (data["local"], data["localKey"]), (True, "anal"))
    eq("窗口：默认序 = updated 倒序", _ids(data), [scene_id(i) for i in range(1, 7)])
    eq("窗口：filteredTotal/total", (data["filteredTotal"], data["total"]), (6, 6))
    eq("窗口：cached=True（本地数据）", data["cached"], True)
    eq("窗口：truncated=False", data["truncated"], False)
    eq("窗口：quick 体", sorted(data["quick"]),
       ["capped", "key", "label", "loaded", "name", "tagId", "tagIds", "tagMatch", "total"])
    eq("窗口：quick.loaded", data["quick"]["loaded"], 6)
    eq("窗口：sort 缺省 default", data["sort"], "default")
    eq("窗口：window 元信息", data["window"], {"N": 6, "K": 1, "k": 1})

    # 剥掉 tags 字段（与上游逐字段一致）
    first = data["scenes"][0]
    check("窗口：场景不带 tags", "tags" not in first, sorted(first))
    expected = json.loads(json.dumps(env.up.by_id(scene_id(1))))
    expected.pop("tags")
    eq("窗口：去掉 tags 后与上游完全一致", first, expected)
    check("窗口：其余字段都在",
          all(key in first for key in ("fingerprints", "performers", "studio", "urls")))

    # 额外标签：ALL / OR / EXCLUDE
    all_mode = await env.store.local_window(
        {"localKey": "anal", "extraTags": [TAG_2], "tagModifier": "ALL"})
    eq("ALL：同时包含 T2", _ids(all_mode), [scene_id(i) for i in (2, 3, 4)])
    or_mode = await env.store.local_window(
        {"localKey": "anal", "extraTags": [TAG_2, TAG_3], "tagModifier": "OR"})
    # 语料只有「anal」自己的场景；OR 的范围超出语料（遗漏只带 T2/T3 的场景）→ 回落上游
    eq("OR：本地语料表达不了 → not_ready", or_mode.get("error"), "quick_not_ready")
    ex_mode = await env.store.local_window(
        {"localKey": "anal", "extraTags": [TAG_2], "tagModifier": "EXCLUDE"})
    eq("EXCLUDE：排除含 T2", _ids(ex_mode), [scene_id(i) for i in (1, 5, 6)])
    unknown = await env.store.local_window(
        {"localKey": "anal", "extraTags": ["99999999-9999-9999-9999-999999999999"],
         "tagModifier": "ALL"})
    eq("ALL：数据集里没有的标签 → 永不命中", _ids(unknown), [])
    empty_extra = await env.store.local_window(
        {"localKey": "anal", "extraTags": [], "tagModifier": "ALL"})
    eq("空 extraTags：不过滤", len(empty_extra["scenes"]), 6)
    bad_mode = await env.store.local_window(
        {"localKey": "anal", "extraTags": [TAG_2], "tagModifier": "NOPE"})
    eq("非法 modifier 回落 ALL", _ids(bad_mode), [scene_id(i) for i in (2, 3, 4)])

    # scope 兜底：客户端只把条件放在 scope.tags 里（前端漏填 extraTags）时也得生效，
    # 否则「语料页签里加标签筛选」会被静默忽略（条数不变）。
    scoped = await env.store.local_window(
        {"localKey": "anal",
         "scope": {"text": "", "tags": [TAG_2], "tag_modifier": "ALL", "performers": [],
                   "studios": [], "favorites": None}})
    eq("scope 兜底：只用 scope.tags 也相交", _ids(scoped), [scene_id(i) for i in (2, 3, 4)])
    scoped_own = await env.store.local_window(
        {"localKey": "anal", "scope": {"tags": [TAG_OWN], "tag_modifier": "ALL"}})
    eq("scope 兜底：语料标签自身不算额外标签", len(scoped_own["scenes"]), 6)
    scoped_ex = await env.store.local_window(
        {"localKey": "anal", "scope": {"tags": [TAG_2], "tag_modifier": "EXCLUDE"}})
    eq("scope 兜底：排除态", _ids(scoped_ex), [scene_id(i) for i in (1, 5, 6)])
    scoped_own_ex = await env.store.local_window(
        {"localKey": "anal", "scope": {"tags": [TAG_OWN], "tag_modifier": "EXCLUDE"}})
    eq("scope 兜底：EXCLUDE 自身标签 → not_ready",
       scoped_own_ex.get("error"), "quick_not_ready")

    # 本地表达不了的 scope（关键词 / 演员 / 工作室 / 收藏 / 并集）→ not_ready，前端回落上游
    for label, scope in (
        ("关键词", {"text": "school", "tags": []}),
        ("演员", {"text": "", "tags": [], "performers": ["p1"]}),
        ("工作室", {"text": "", "tags": [], "studios": ["s1"]}),
        ("收藏", {"text": "", "tags": [], "favorites": True}),
        ("并集", {"text": "", "tags": [TAG_2, TAG_3], "tag_modifier": "OR"}),
    ):
        out = await env.store.local_window({"localKey": "anal", "scope": scope})
        eq("scope 不可本地表达（%s）→ not_ready" % label, out.get("error"), "quick_not_ready")

    # 视图过滤与排序（复用 window 的同一份实现）
    # 视图过滤：hideNoFemale/hideNoMale 是「只看有该性别演员的场景」（与 windowHandler 同款）
    eq("过滤：hideNoFemale（只看有女演员）", _ids(await env.store.local_window(
        {"localKey": "anal", "view": {"hideNoFemale": True}})),
       [scene_id(i) for i in (1, 2, 4, 5, 6)])
    eq("过滤：hideNoMale（只看有男演员）", _ids(await env.store.local_window(
        {"localKey": "anal", "view": {"hideNoMale": True}})),
       [scene_id(i) for i in (2, 3)])
    eq("过滤：breast=fake", _ids(await env.store.local_window(
        {"localKey": "anal", "view": {"breast": "fake"}})), [scene_id(5)])
    eq("过滤：breast=natural", _ids(await env.store.local_window(
        {"localKey": "anal", "view": {"breast": "natural"}})), [scene_id(6)])
    eq("过滤：noAgeFemale=only", _ids(await env.store.local_window(
        {"localKey": "anal", "view": {"noAgeFemale": "only"}})),
       [scene_id(4), scene_id(5)])
    eq("过滤：release 区间", _ids(await env.store.local_window(
        {"localKey": "anal", "view": {"releaseFrom": 20180101}})),
       [scene_id(i) for i in (1, 2, 3)])
    eq("过滤：femaleAgeMax=25（按最年轻女演员）", _ids(await env.store.local_window(
        {"localKey": "anal", "view": {"femaleAgeMax": 25}})),
       [scene_id(i) for i in (1, 3, 4, 5)])
    eq("排序：age 升序、无年龄末尾", _ids(await env.store.local_window(
        {"localKey": "anal", "view": {"method": "age"}})),
       [scene_id(1), scene_id(6), scene_id(2), scene_id(3), scene_id(4), scene_id(5)])
    eq("排序：submissions 降序", _ids(await env.store.local_window(
        {"localKey": "anal", "view": {"method": "submissions"}})),
       [scene_id(i) for i in (4, 1, 6, 2, 3, 5)])
    eq("排序：date desc", _ids(await env.store.local_window(
        {"localKey": "anal", "view": {"method": "date", "direction": "desc"}})),
       [scene_id(i) for i in (1, 2, 3, 4, 6, 5)])
    eq("排序：date asc", _ids(await env.store.local_window(
        {"localKey": "anal", "view": {"method": "date", "direction": "asc"}})),
       [scene_id(i) for i in (6, 4, 3, 2, 1, 5)])
    eq("过滤：组合（hideNoFemale + breast=natural）", _ids(await env.store.local_window(
        {"localKey": "anal", "view": {"hideNoFemale": True, "breast": "natural"}})),
       [scene_id(6)])
    eq("过滤：组合（只看有男演员 + 天然胸 → 无命中）", _ids(await env.store.local_window(
        {"localKey": "anal", "view": {"hideNoMale": True, "breast": "natural"}})), [])

    # 在库筛选（本地索引替身只报 a1/a6）
    env.rt.local = lambda: FakeLocal([scene_id(1), scene_id(6)])  # type: ignore[method-assign]
    eq("在库：only", _ids(await env.store.local_window(
        {"localKey": "anal", "view": {"localFilter": "only"}})),
       [scene_id(1), scene_id(6)])
    eq("在库：hide", _ids(await env.store.local_window(
        {"localKey": "anal", "view": {"localFilter": "hide"}})),
       [scene_id(i) for i in (2, 3, 4, 5)])

    # 分页
    page1 = await env.store.local_window({"localKey": "anal", "page": 1, "perPage": 2})
    page2 = await env.store.local_window({"localKey": "anal", "page": 2, "perPage": 2})
    page3 = await env.store.local_window({"localKey": "anal", "page": 3, "perPage": 2})
    page4 = await env.store.local_window({"localKey": "anal", "page": 4, "perPage": 2})
    eq("分页：第 1 页", _ids(page1), [scene_id(1), scene_id(2)])
    eq("分页：第 2 页", _ids(page2), [scene_id(3), scene_id(4)])
    eq("分页：第 3 页", _ids(page3), [scene_id(5), scene_id(6)])
    eq("分页：越界页返回空", _ids(page4), [])
    eq("分页：越界页 filteredTotal 不变", page4["filteredTotal"], 6)
    eq("分页：page 归一", (await env.store.local_window(
        {"localKey": "anal", "page": 0, "perPage": 0}))["page"], 1)
    eq("分页：perPage 缺省 40", (await env.store.local_window(
        {"localKey": "anal"}))["perPage"], 40)
    eq("分页：perPage 上限 1000", (await env.store.local_window(
        {"localKey": "anal", "perPage": 5000}))["perPage"], 1000)


# ---------------------------------------------------------------- 4. 增量

async def test_incremental(env: Env) -> None:
    before = env.store.status()["tags"][0]
    changed = json.loads(json.dumps(env.up.by_id(scene_id(2))))
    changed["updated"] = "2024-07-05T00:00:00Z"
    changed["title"] = "T changed"
    env.up.upsert(changed)
    env.up.upsert(scene(7, "2024-07-06T00:00:00Z", "2021-01-01", [TAG_OWN],
                        [performer("f7", "FEMALE", "1995-01-01")], 4))
    env.up.remove(scene_id(6))      # 增量不负责删除：等对账压实

    env.up.pages.clear()
    env.up.calls = 0
    result = await env.store.sync("anal", full=False)
    eq("增量：返回 full=False", result["full"], False)
    eq("增量：total 增加", result["total"], 7)
    eq("增量：只扫头部（单页足够）", env.up.pages, [1])

    after = env.store.status()["tags"][0]
    eq("增量：loaded=7", after["loaded"], 7)
    check("增量：syncedAt 前进", after["syncedAt"] >= before["syncedAt"], after["syncedAt"])
    eq("增量：reconciledAt 不变", after["reconciledAt"], before["reconciledAt"])
    eq("增量：追写 2 行（1 改动 + 1 新增）", len(env.lines()), 8)

    rows = env.rows()
    eq("增量：新场景已追写", sum(1 for row in rows if row["id"] == scene_id(7)), 1)
    eq("增量：改动的场景出现两次（旧行保留）",
       sum(1 for row in rows if row["id"] == scene_id(2)), 2)
    eq("增量：未变化场景只写一次",
       sum(1 for row in rows if row["id"] == scene_id(1)), 1)
    eq("增量：被移出标签的场景仍在（等对账）",
       sum(1 for row in rows if row["id"] == scene_id(6)), 1)

    snap = env.store.get("anal").snap
    index = {uuid_text(entry.id16): entry for entry in snap.entries}
    eq("增量：索引取最后一行的 updated", index[scene_id(2)].updated, "2024-07-05T00:00:00Z")
    eq("增量：索引已排序（新场景在最前）",
       uuid_text(snap.entries[0].id16), scene_id(7))
    back = await env.store.local_window({"localKey": "anal", "perPage": 40})
    changed_scene = [row for row in back["scenes"] if row["id"] == scene_id(2)]
    eq("增量：回读改动后的场景取新行", [row["title"] for row in changed_scene], ["T changed"])

    # 无变化的增量：只刷时间戳，不追加任何行
    lines_before = len(env.lines())
    env.up.pages.clear()
    await env.store.sync("anal", full=False)
    eq("增量：无变化不追加行", len(env.lines()), lines_before)
    eq("增量：无变化只扫 1 页", env.up.pages, [1])


async def test_incremental_stale_stop() -> None:
    """连续 QUICK_INC_STALE_STOP 页无变化即停（不把整份语料扫一遍）。"""
    scenes = [scene(i, "2024-05-%02dT00:00:00Z" % (1 + i % 28), "2020-01-01", [TAG_OWN])
              for i in range(1, 1201)]
    env = make_env(scenes)
    try:
        await env.store.sync("anal", full=True)
        eq("大语料：全量页数", len(env.up.pages), 5)     # 1200 / 250
        env.up.pages.clear()
        await env.store.sync("anal", full=False)
        eq("增量：连续 %d 页无变化即停" % QUICK_INC_STALE_STOP,
           env.up.pages, list(range(1, QUICK_INC_STALE_STOP + 1)))
        eq("增量：条数不变", env.store.status()["tags"][0]["loaded"], 1200)
    finally:
        await env.aclose()


# ---------------------------------------------------------------- 5. 对账

async def test_reconcile(env: Env) -> None:
    before = env.store.status()["tags"][0]
    result = await env.store.sync("anal", full=True)
    eq("对账：total 回落到 6", result["total"], 6)
    eq("对账：文件被重写（无冗余行）", len(env.lines()), 6)
    eq("对账：每个 id 只出现一次",
       len({row["id"] for row in env.rows()}), len(env.rows()))
    eq("对账：被移出标签的场景已清理",
       sum(1 for row in env.rows() if row["id"] == scene_id(6)), 0)
    snap = env.store.get("anal").snap
    index = {uuid_text(entry.id16): entry for entry in snap.entries}
    check("对账：移出的场景不在索引里", scene_id(6) not in index)
    after = env.store.status()["tags"][0]
    eq("对账：syncedAt 与 reconciledAt 同步前进",
       after["reconciledAt"], after["syncedAt"])
    check("对账：reconciledAt 比之前新", after["reconciledAt"] >= before["reconciledAt"])
    meta = json.loads(env.meta().read_text("utf-8"))
    eq("对账：meta.total 同步", meta["total"], 6)
    eq("对账：offset 与索引一致（重写后仍能按偏移回读）",
       env.jsonl().read_bytes()[snap.entries[0].off:
                                snap.entries[0].off + snap.entries[0].size][:1], b"{")


# ---------------------------------------------------------------- 6. 未就绪 / 未知 key

async def test_not_ready() -> None:
    env = make_env(base_scenes())
    try:
        eq("未就绪：未同步的 key 回 quick_not_ready",
           await env.store.local_window({"localKey": "empty"}),
           {"local": True, "localKey": "empty", "error": "quick_not_ready"})
        eq("未就绪：未知 key 同样回落",
           await env.store.local_window({"localKey": "nope"}),
           {"local": True, "localKey": "nope", "error": "quick_not_ready"})
        eq("未就绪：空 localKey 也回落",
           await env.store.local_window({"localKey": ""}),
           {"local": True, "localKey": "", "error": "quick_not_ready"})
        await araises("未知 key：sync 报错", env.store.sync("nope"))
        raises("未知 key：plan 报错", env.store.plan, "nope")
        eq("未就绪：状态里 ready=False", env.store.status()["tags"][0]["ready"], False)
        eq("未就绪：enabled=True（有配置）", env.store.status()["enabled"], True)
        eq("未就绪：没有打上游", env.up.calls, 0)
    finally:
        await env.aclose()

    # 未配置任何快捷标签：enabled=False 且不建任务
    env = make_env(base_scenes(), quick_tags=[])
    try:
        empty = env.store.status()          # docs/91 起另有 schedule/defaults/disk 三个顶层键
        eq("空配置：enabled=False", empty.get("enabled"), False)
        eq("空配置：tags 为空", empty.get("tags"), [])
        await env.store.start()
        eq("空配置：start 不报错也不建任务", env.store.status()["enabled"], False)
        await env.store.stop()
    finally:
        await env.aclose()


# ---------------------------------------------------------------- 7. HTTP 端点

async def test_endpoints() -> None:
    env = make_env(base_scenes(), with_http=True)
    try:
        resp = await env.client.get(BASE + "/quick-tags")
        eq("接口：GET /quick-tags 状态码", resp.status_code, 200)
        body = resp.json()
        eq("接口：enabled", body["enabled"], True)
        eq("接口：tags 条数", len(body["tags"]), 2)
        eq("接口：第一个标签 key", body["tags"][0]["key"], "anal")
        eq("接口：未同步时 ready=False", body["tags"][0]["ready"], False)

        resp = await env.client.post(BASE + "/quick-tags/sync", json={"key": "nope"})
        eq("接口：未知 key → 400", resp.status_code, 400)
        eq("接口：未知 key 错误码", resp.json().get("error"), "bad_request")

        resp = await env.client.post(BASE + "/quick-tags/sync", json={})
        eq("接口：缺 key → 400", resp.status_code, 400)

        resp = await env.client.post(BASE + "/quick-tags/sync", json={"key": "anal"})
        eq("接口：触发同步 → 200", resp.status_code, 200)
        started = resp.json()
        eq("接口：立即返回（后台跑）", started["started"], True)
        eq("接口：返回 key/full", (started["key"], started["full"]), ("anal", False))
        check("接口：后台同步跑完", await wait_until(
            lambda: env.store.status()["tags"][0]["ready"]), env.store.status())
        eq("接口：同步后 loaded", env.store.status()["tags"][0]["loaded"], 6)

        # /window 的 localKey 分支（window.WindowService 转发到本地窗口）
        resp = await env.client.post(BASE + "/window",
                                     json={"localKey": "anal", "page": 1, "perPage": 2})
        eq("接口：/window localKey 走本地", resp.json().get("local"), True)
        eq("接口：/window localKey 当前页条数", len(resp.json()["scenes"]), 2)
        resp = await env.client.post(BASE + "/window", json={"localKey": "nope"})
        eq("接口：/window 未知 key 回落 quick_not_ready", resp.json(),
           {"local": True, "localKey": "nope", "error": "quick_not_ready"})
    finally:
        await env.store.stop()
        await env.aclose()


# ---------------------------------------------------------------- 7. 重启读盘 / 截断

async def test_reload_from_disk() -> None:
    """新进程（新 store）从磁盘读回索引：去重、排序、偏移、损坏行都要扛住。"""
    env = make_env(base_scenes(), quick_tags=[
        {"key": "anal", "name": "Anal", "label": "示例标签A", "enabled": True},
    ])
    first = QuickTagStore(env.rt)
    env.rt._quick = first
    try:
        await first.sync("anal", full=True)
        changed = json.loads(json.dumps(env.up.by_id(scene_id(2))))
        changed["updated"] = "2024-09-01T00:00:00Z"
        changed["title"] = "T changed"
        env.up.upsert(changed)
        await first.sync("anal", full=False)
        eq("重启：增量后文件 7 行（含重复行）", len(env.lines()), 7)

        calls = env.up.calls
        second = QuickTagStore(env.rt)          # 模拟进程重启：内存索引全丢
        env.rt._quick = second
        await second.start()
        check("重启：索引读回就绪", await wait_until(
            lambda: second.status()["tags"][0]["ready"]), second.status())
        status = second.status()["tags"][0]
        eq("重启：去重后 loaded=6", status["loaded"], 6)
        eq("重启：meta 里的 total 保留", status["total"], 6)
        eq("重启：不重抓（meta 还新）", env.up.calls, calls)

        data = await second.local_window({"localKey": "anal", "perPage": 40})
        eq("重启：窗口顺序 = updated 倒序", _ids(data),
           [scene_id(2)] + [scene_id(i) for i in (1, 3, 4, 5, 6)])
        by_id = {row["id"]: row for row in data["scenes"]}
        eq("重启：重复行取最后一行", by_id[scene_id(2)]["title"], "T changed")
        check("重启：偏移回读正确（首条有 fingerprints）",
              by_id[scene_id(2)]["fingerprints"][0]["submissions"] == 2)
        await second.stop()

        # 末行被截断（进程中途被杀）：坏行跳过，其余仍可读
        with open(env.jsonl(), "ab") as handle:
            handle.write(b'{"id":')
        third = QuickTagStore(env.rt)
        env.rt._quick = third
        await third.start()
        check("重启：坏行不影响就绪", await wait_until(
            lambda: third.status()["tags"][0]["ready"]), third.status())
        eq("重启：坏行被跳过", third.status()["tags"][0]["loaded"], 6)
        eq("重启：坏行后仍能出一页",
           len((await third.local_window({"localKey": "anal", "perPage": 2}))["scenes"]), 2)
        await third.stop()
    finally:
        await env.aclose()


async def test_capped_limit() -> None:
    """条目上限（默认 200000 的安全阀）：超出截断并在状态/窗口里标注 capped。"""
    env = make_env(base_scenes(), quick_tags=[
        {"key": "cap", "name": "Anal", "tagId": TAG_OWN, "enabled": True, "maxItems": 3},
    ])
    try:
        await env.store.sync("cap", full=True)
        eq("截断：只写 maxItems 行", len(env.lines("cap")), 3)
        status = env.store.status()["tags"][0]
        eq("截断：状态 capped=True", status["capped"], True)
        eq("截断：total 按实际条数", status["total"], 3)
        data = await env.store.local_window({"localKey": "cap", "perPage": 40})
        eq("截断：窗口 quick.capped", data["quick"]["capped"], True)
        eq("截断：窗口条数", len(data["scenes"]), 3)

        env.up.upsert(scene(9, "2024-08-09T00:00:00Z", "2022-01-01", [TAG_OWN]))
        await env.store.sync("cap", full=False)
        eq("截断：增量不再扩张", len(env.lines("cap")), 3)
        eq("截断：增量后仍然 3 条", env.store.status()["tags"][0]["loaded"], 3)
    finally:
        await env.aclose()


async def test_empty_corpus() -> None:
    """标签下 0 条也是「已就绪」：不能回落成 quick_not_ready（那会让前端去重抓上游）。"""
    env = make_env([], quick_tags=[
        {"key": "anal", "name": "Anal", "enabled": True, "tagId": TAG_OWN},
    ])
    try:
        result = await env.store.sync("anal", full=True)
        eq("空语料：sync total=0", result["total"], 0)
        eq("空语料：文件是空文件", env.jsonl().read_bytes(), b"")
        status = env.store.status()["tags"][0]
        eq("空语料：ready=True", status["ready"], True)
        eq("空语料：total=0", status["total"], 0)
        data = await env.store.local_window({"localKey": "anal", "page": 1, "perPage": 40})
        eq("空语料：不是 quick_not_ready", data.get("error"), None)
        eq("空语料：scenes=[]", data["scenes"], [])
        eq("空语料：filteredTotal=0", data["filteredTotal"], 0)
        eq("空语料：page 归一为 1", data["page"], 1)
    finally:
        await env.aclose()


# ---------------------------------------------------------------- 8. 调度器

async def test_scheduler() -> None:
    env = make_env(base_scenes(), quick_tags=[
        {"key": "anal", "name": "Anal", "label": "示例标签A", "syncHours": 8,
         "reconcileHours": 24, "enabled": True},
    ])
    try:
        # 上次中断残留的 tmp 要在启动时清掉
        leftover = env.rt.store.quick_dir / "anal.jsonl.tmp"
        leftover.write_bytes(b'torn line')
        eq("调度：启动前 plan=full（无 meta）", env.store.plan("anal"), "full")

        await env.store.start()
        check("调度：启动即全量抓取", await wait_until(
            lambda: env.store.status()["tags"][0]["ready"]), env.store.status())
        check("调度：残留 tmp 已清理", not leftover.exists())
        eq("调度：抓取条数", env.store.status()["tags"][0]["loaded"], 6)
        eq("调度：抓完 plan=None（还新）", env.store.plan("anal"), None)

        # 三档决策：无数据/过期 → 全量；过增量周期 → 增量；都新 → 不抓
        tag = env.store.get("anal")
        now = int(time.time())
        tag.snap = replace(tag.snap, synced_at=now - 9 * 3600, reconciled_at=now)
        eq("调度：过增量周期 → inc", env.store.plan("anal"), "inc")
        tag.snap = replace(tag.snap, synced_at=now - 9 * 3600, reconciled_at=now - 25 * 3600)
        eq("调度：到对账周期 → full", env.store.plan("anal"), "full")
        tag.snap = replace(tag.snap, synced_at=0, reconciled_at=0, ready=False)
        eq("调度：无数据 → full", env.store.plan("anal"), "full")
    finally:
        await env.store.stop()
        eq("调度：stop 后任务清空", env.store._tasks, [])


async def test_group_sync() -> None:
    """标签组（多标签 + OR/AND）：抓取查询、meta、本地窗口、改匹配方式重抓。"""
    scenes = base_scenes()
    env = make_env(scenes, quick_tags=[
        {"key": "ga", "name": "示例标签A+肛门组", "label": "示例标签A组",
         "tagIds": [TAG_2, TAG_3], "tagMatch": "OR", "enabled": True},
        {"key": "g1", "name": "单标签组", "label": "单标签组",
         "tagIds": [TAG_3], "tagMatch": "OR", "enabled": True},
    ])
    up = FilterUpstream(scenes)
    env.up = up
    env.rt.session.graphql = up.graphql  # type: ignore[method-assign]
    try:
        res = await env.store.sync("ga", full=True)
        eq("组OR：全量条数（带 T2 或 T3）", res["total"], 4)
        check("组OR：抓取查询带两 id + INCLUDES",
              any("modifier: INCLUDES }" in q and TAG_2 in q and TAG_3 in q for q in up.queries))
        st = env.store.status()["tags"][0]
        eq("组OR：状态 tagIds", st["tagIds"], [TAG_2, TAG_3])
        eq("组OR：状态 tagMatch", st["tagMatch"], "OR")
        eq("组OR：单标签语义 tagId 给空", st["tagId"], "")
        eq("组OR：多标签不登记 by_tag_id", env.store.by_tag_id(TAG_2), None)
        meta = json.loads(env.meta("ga").read_text("utf-8"))
        eq("组OR：meta.tagIds", meta["tagIds"], [TAG_2, TAG_3])
        eq("组OR：meta.tagMatch", meta["tagMatch"], "OR")
        eq("组OR：落盘按 updated 倒序", [r["id"] for r in env.rows("ga")],
           [scene_id(i) for i in (2, 3, 4, 6)])

        narrow = await env.store.local_window(
            {"localKey": "ga", "scope": {"tags": [TAG_2], "tag_modifier": "ALL"}})
        eq("组本地窗口：scope 组员标签照常交集", [r["id"] for r in narrow["scenes"]],
           [scene_id(i) for i in (2, 3, 4)])
        ex = await env.store.local_window(
            {"localKey": "ga", "extraTags": [TAG_2], "tagModifier": "EXCLUDE"})
        eq("组本地窗口：EXCLUDE 组员可本地算", [r["id"] for r in ex["scenes"]], [scene_id(6)])
        check("组本地窗口：quick 体带组信息",
              narrow["quick"].get("tagIds") == [TAG_2, TAG_3]
              and narrow["quick"].get("tagMatch") == "OR", narrow["quick"])
        # 筛选「标签组」条件（top-level tagGroup）：与语料不同组时按组匹配本地过滤
        by_g1 = await env.store.local_window({"localKey": "ga", "tagGroup": "g1"})
        eq("组本地窗口：tagGroup=g1 交集（带 T3 的场景）", [r["id"] for r in by_g1["scenes"]],
           [scene_id(i) for i in (4, 6)])
        by_same = await env.store.local_window({"localKey": "ga", "tagGroup": "ga"})
        eq("组本地窗口：tagGroup 与语料同组 → 不重复过滤", len(by_same["scenes"]), 4)
        # scope 标签条件恰好等于标签组 → corpus_key_for_tags 自动接管
        eq("组接管：OR + 同标签集合 → ga",
           env.store.corpus_key_for_tags([TAG_2, TAG_3], "OR"), "ga")
        eq("组接管：OR 组 + ALL 关系 → 不接管",
           env.store.corpus_key_for_tags([TAG_2, TAG_3], "ALL"), "")
        eq("组接管：集合不等 → 不接管",
           env.store.corpus_key_for_tags([TAG_2], "OR"), "")
        # 窗口层：scope 标签组条件自动走本地 + tagGroup 顶层参数展开
        from stashtool.stashdb.window import WindowService
        svc = WindowService(env.rt)
        eq("窗口接管：_corpus_key_for_scope(组)", svc._corpus_key_for_scope(
            {"tags": [TAG_2, TAG_3], "tag_modifier": "OR", "text": "",
             "performers": [], "studios": [], "favorites": None}), "ga")
        eq("窗口接管：带关键词不接管", svc._corpus_key_for_scope(
            {"tags": [TAG_2, TAG_3], "tag_modifier": "OR", "text": "x",
             "performers": [], "studios": [], "favorites": None}), "")
        auto = await svc.query({"scope": {"tags": [TAG_2, TAG_3], "tag_modifier": "OR"},
                                "page": 1, "perPage": 5, "view": {}})
        eq("窗口接管：组条件请求走本地语料", auto.get("autoLocal"), True)
        eq("窗口接管：条数", auto.get("filteredTotal"), 4)
        auto2 = await svc.query({"scope": {}, "tagGroup": "ga", "page": 1, "perPage": 5, "view": {}})
        eq("窗口：tagGroup 顶层参数展开 + 自动接管", (auto2.get("autoLocal"), auto2.get("filteredTotal")), (True, 4))
        # 详情页（演员/工作室场景筛选卡）：tag_group 参数 → 服务层展开成 tagIds + OR/AND
        perf_svc = env.rt.performer()
        perf_svc._schedule_prefetch = lambda *args, **kwargs: None
        env.up.queries.clear()
        perf_out = await perf_svc.scenes("00000000-0000-0000-0000-000000000001", tag_group="ga")
        eq("演员场景：tag_group 展开标签集合", perf_out["tags"], sorted([TAG_2, TAG_3]))
        eq("演员场景：tag_group 展开 OR", perf_out["tagModifier"], "OR")
        check("演员场景：上游查询带组内标签 + INCLUDES",
              any("modifier: INCLUDES" in q and TAG_2 in q and TAG_3 in q
                  for q in env.up.queries), env.up.queries[-1:])
        studio_svc = env.rt.studio()
        studio_out = await studio_svc.scenes("00000000-0000-0000-0000-000000000002", tag_group="ga")
        eq("工作室场景：tag_group 展开标签集合", studio_out["tags"], sorted([TAG_2, TAG_3]))
        eq("工作室场景：tag_group 展开 OR", studio_out["tagModifier"], "OR")
        # 未知组 key → 忽略条件（不误当作无条件筛选报错）
        unknown = await perf_svc.scenes("00000000-0000-0000-0000-000000000001", tag_group="nope")
        eq("演员场景：未知标签组忽略", (unknown["tags"], unknown["tagModifier"]), ([], ""))

        env.store.patch_tag("ga", {"tagMatch": "AND"})
        after = next(i for i in env.settings.get("STASHDB_QUICK_TAGS") if i["key"] == "ga")
        eq("组切AND：配置写回", after["tagMatch"], "AND")
        eq("组切AND：旧语料不加载（未就绪等重抓）",
           env.store.status()["tags"][0]["ready"], False)
        env.store._load_from_disk(env.store.get("ga"))
        check("组切AND：磁盘 meta 不一致跳过加载", not env.store.get("ga").snap.ready)

        res2 = await env.store.sync("ga", full=True)
        eq("组AND：全量条数（同时带 T2+T3）", res2["total"], 1)
        eq("组AND：落盘只有场景 4", [r["id"] for r in env.rows("ga")], [scene_id(4)])
        check("组AND：抓取查询用 INCLUDES_ALL",
              any("modifier: INCLUDES_ALL }" in q for q in up.queries))
        meta2 = json.loads(env.meta("ga").read_text("utf-8"))
        eq("组AND：meta.tagMatch", meta2["tagMatch"], "AND")
        eq("组AND：状态 tagMatch", env.store.status()["tags"][0]["tagMatch"], "AND")
        eq("组AND：corpus_key_for_tags(ALL) → ga",
           env.store.corpus_key_for_tags([TAG_2, TAG_3], "ALL"), "ga")
        eq("组AND：corpus_key_for_tags(OR) → ''",
           env.store.corpus_key_for_tags([TAG_2, TAG_3], "OR"), "")
    finally:
        await env.store.stop()
        await env.aclose()


# ---------------------------------------------------------------- 主流程

async def main_async() -> None:
    test_strip_and_ids()
    test_qt_codec_boundary()
    test_group_query()
    await test_group_sync()
    env = await test_full_sync()
    try:
        await test_local_window(env)
        await test_incremental(env)
        await test_reconcile(env)
    finally:
        await env.store.stop()
        await env.aclose()
    await test_incremental_stale_stop()
    await test_not_ready()
    await test_reload_from_disk()
    await test_capped_limit()
    await test_empty_corpus()
    await test_endpoints()
    await test_scheduler()


def main() -> int:
    logging.basicConfig(level=logging.ERROR, format="%(levelname)s %(name)s: %(message)s")
    for key in _ENV_KEYS:
        os.environ.pop(key, None)
    asyncio.run(main_async())

    failed = [(name, detail) for name, ok, detail in _RESULTS if not ok]
    total = len(_RESULTS)
    if failed:
        for name, detail in failed:
            print("FAIL %s  %s" % (name, detail))
        print("FAIL %d/%d" % (len(failed), total))
        return 1
    print("OK %d/%d" % (total, total))
    return 0


if __name__ == "__main__":
    sys.exit(main())
