#!/usr/bin/env python3
"""StashDB 窗口服务门禁（纯逻辑，不联网）。

用 `httpx.MockTransport` 伪造上游 `/graphql`，走**真实**的路由 + `WindowService` +
`StashDBSession`（只换传输层），断言 docs/90 §6.1/§6.2/§7.2/§7.3 的口径：

1. scope → GraphQL 过滤串（空/单值/多值/EXCLUDE/转义/非法输入）；
2. 窗口 `from` 对齐到 250、`count`/`page` 的钳制；
3. `all` 自适应（≤50000 整集抓，>50000 回落到 20000）；
4. 派生字段（女/男演员、胸型、无年龄、最年轻年龄、提交数、日期键，含只有年份的生日）；
5. 七类过滤（hideNoFemale / hideNoMale / breast / release 区间 / 年龄区间 /
   hideYoungFemaleAge / noAgeFemale，外加 localFilter 降级）；
6. 四种排序 + date 双向（无日期恒末尾）；
7. 分页与窗口元信息；
8. 磁盘缓存命中（第二次请求 cached=True 且不再打上游）；
9. 0 结果不崩；
10. 错误形状（未配置 / 上游失败 / 参数非法 / 本地未就绪）。

用法：
    python3 scripts/verify_stashdb_window.py

退出码 0 = 全部通过；1 = 有断言失败（逐条打印 FAIL）。
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import sys
import tempfile
from pathlib import Path
from typing import Any, Dict, List, Optional

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import httpx  # noqa: E402
from fastapi import FastAPI  # noqa: E402

from stashtool.settings import Settings  # noqa: E402
from stashtool.stashdb import queries  # noqa: E402
from stashtool.stashdb.api import build_stashdb_router  # noqa: E402
from stashtool.stashdb.client import StashDBError  # noqa: E402
from stashtool.stashdb.guards import error_response  # noqa: E402
from stashtool.stashdb.runtime import Runtime  # noqa: E402
from stashtool.stashdb.window import (  # noqa: E402
    ALL_FALLBACK,
    BATCH,
    MAX_ALL,
    age_at_scene,
    apply_view,
    build_entries,
    date_sort_key,
    effective_count,
    normalize_view,
    parse_date_parts,
    sort_indices,
    window_meta,
)

BASE = "/admin/api/stashdb"

# 环境变量优先级高于 config.json（settings.get），门禁必须自己控制这些值。
_ENV_KEYS = (
    "STASHDB_URL", "STASHDB_API_KEY",
    "STASHDB_PROXY", "STASHDB_PREFER_PROXY", "STASHDB_VERIFY_TLS",
    "STASHDB_WINDOW_TTL_HOURS", "STASHDB_WINDOW_CACHE_MB", "STASHDB_LOCAL_MATCH",
    "ADMIN_AUTH_ENABLED",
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


# ---------------------------------------------------------------- 假上游

def performer(name: str, gender: str = "FEMALE", birth: str = "1990-01-01",
              breast: Optional[str] = None, country: str = "US") -> Dict[str, Any]:
    return {"performer": {
        "id": "p-" + name, "name": name, "gender": gender, "country": country,
        "is_favorite": False, "birth_date": birth, "age": None,
        "breast_type": breast, "images": [{"id": "img-" + name}],
    }}


def scene(sid: str, date: str = "2020-06-01", performers: Optional[List[Any]] = None,
          submissions: int = 0) -> Dict[str, Any]:
    """与 queries.SCENE_FIELDS 同形状的一条场景。"""
    return {
        "id": sid,
        "updated": "2024-01-01T00:00:00Z",
        "code": "",
        "title": "T " + sid,
        "date": date,
        "duration": 600,
        "studio": {"id": "st-1", "name": "Studio"},
        "images": [{"id": "img-" + sid}],
        "fingerprints": [{"hash": "h-" + sid, "algorithm": "MD5",
                          "submissions": submissions, "reports": 0}],
        "urls": [{"url": "https://example.invalid/" + sid}],
        "performers": performers or [],
    }


class FakeUpstream:
    """`queryScenes` 分页假上游；记录调用次数与收到的查询串。"""

    def __init__(self, scenes: List[Dict[str, Any]], status: int = 200):
        self.scenes = list(scenes)
        self.status = status
        self.calls = 0
        self.queries: List[str] = []
        self.requests: List[Dict[str, Any]] = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.calls += 1
        try:
            payload = json.loads(request.content.decode("utf-8") or "{}")
        except ValueError:
            payload = {}
        self.requests.append(payload)
        self.queries.append(str(payload.get("query") or ""))
        if self.status != 200:
            return httpx.Response(self.status, text="upstream boom")
        variables = payload.get("variables") or {}
        page = int(variables.get("page") or 1)
        per_page = int(variables.get("per_page") or BATCH)
        start = (page - 1) * per_page
        chunk = self.scenes[start:start + per_page]
        return httpx.Response(200, json={"data": {"queryScenes": {
            "count": len(self.scenes), "scenes": chunk}}})


class Env:
    def __init__(self, settings: Settings, runtime: Runtime, upstream: FakeUpstream,
                 app: FastAPI, client: httpx.AsyncClient):
        self.settings = settings
        self.rt = runtime
        self.up = upstream
        self.app = app
        self.client = client

    async def post(self, path: str, body: Dict[str, Any]) -> tuple[int, Any]:
        resp = await self.client.post(BASE + path, json=body)
        try:
            data = resp.json()
        except ValueError:
            data = resp.text
        return resp.status_code, data

    async def aclose(self) -> None:
        await self.client.aclose()


def make_env(scenes: List[Dict[str, Any]], status: int = 200,
             api_key: str = "fake-api-key") -> Env:
    tmp = tempfile.mkdtemp(prefix="stashdb-window-")
    settings = Settings(config_dir=tmp)
    settings._data.update({
        "STASHDB_URL": "https://stashdb.test",
        "STASHDB_PROXY": "",
        "STASHDB_PREFER_PROXY": False,
        "STASHDB_VERIFY_TLS": False,
        "STASHDB_WINDOW_TTL_HOURS": 24,
        "STASHDB_WINDOW_CACHE_MB": 64,
        "STASHDB_LOCAL_MATCH": True,
        "ADMIN_AUTH_ENABLED": False,
    })
    if api_key:
        settings._data["STASHDB_API_KEY"] = api_key
    settings.save()

    runtime = Runtime(settings)
    upstream = FakeUpstream(scenes, status=status)
    upstream_client = httpx.AsyncClient(transport=httpx.MockTransport(upstream.handler))
    # 只替换传输层：登录/重试/错误翻译仍然走真实 StashDBSession。
    runtime.session._client = lambda kind: upstream_client  # type: ignore[method-assign]

    app = FastAPI()
    app.state.settings = settings
    app.state.stashdb = runtime
    app.include_router(build_stashdb_router())

    client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                               base_url="http://127.0.0.1")
    return Env(settings, runtime, upstream, app, client)


# ---------------------------------------------------------------- 1. scope → filter

def test_scope_and_filter() -> None:
    eq("空 scope → 空过滤串", queries.build_scene_filter({}), "")
    eq("None scope → 空过滤串", queries.build_scene_filter(None), "")
    many = ["00000000-0000-0000-0000-%012d" % i for i in range(150)]
    grouped = queries.build_scene_filter({"tags": many, "tag_modifier": "OR"})
    check("标签组：150 个标签的 OR 过滤串可拼（>4KB）",
          "modifier: INCLUDES" in grouped and len(grouped) > 4096, len(grouped))

    norm = queries.normalize_scope({"text": "  riley reid ", "tags": ["b", "a", "b", ""],
                                    "junk": 123, "tag_modifier": "or"})
    eq("normalize 只留白名单键", sorted(norm), sorted(queries.SCOPE_KEYS))
    eq("normalize tags 去重排序", norm["tags"], ["a", "b"])
    eq("normalize text 去首尾空白", norm["text"], "riley reid")
    eq("normalize modifier 大写", norm["tag_modifier"], "OR")
    check("normalize 丢弃未知键", "junk" not in norm)
    eq("normalize 缺省 modifier=ALL", queries.normalize_scope({})["tag_modifier"], "ALL")

    eq("单 tag → INCLUDES_ALL",
       queries.build_scene_filter({"tags": ["u1"]}),
       'tags: { value: ["u1"], modifier: INCLUDES_ALL }')
    eq("多 tag OR → INCLUDES",
       queries.build_scene_filter({"tags": ["u2", "u1"], "tag_modifier": "OR"}),
       'tags: { value: ["u1","u2"], modifier: INCLUDES }')
    eq("tag EXCLUDE → EXCLUDES",
       queries.build_scene_filter({"tags": ["u1"], "tag_modifier": "EXCLUDE"}),
       'tags: { value: ["u1"], modifier: EXCLUDES }')
    raises("EXCLUDE + 空 tags 报错", queries.build_scene_filter, {"tag_modifier": "EXCLUDE"})
    raises("非法 tag_modifier 报错", queries.build_scene_filter, {"tag_modifier": "NOPE"})

    eq("空 tags 不加条件（ALL）", queries.build_scene_filter({"tags": []}), "")

    eq("text 用 json.dumps 转义", queries.build_scene_filter({"text": 'a "b" c'}),
       'text: "a \\"b\\" c"')

    combined = queries.build_scene_filter({
        "text": "riley", "tags": ["t1"], "performers": ["p1"],
        "studios": ["s1"], "favorites": True,
    })
    check("组合串含 performers INCLUDES",
          'performers: { value: ["p1"], modifier: INCLUDES }' in combined, combined)
    check("组合串含 studios INCLUDES",
          'studios: { value: ["s1"], modifier: INCLUDES }' in combined, combined)
    check("组合串含 favorites（枚举不是布尔）", combined.endswith("favorites: ALL"), combined)
    eq("favorites 枚举小写归一", queries.build_scene_filter({"favorites": "performer"}),
       "favorites: PERFORMER")
    raises("favorites 非法值被拒", queries.build_scene_filter, {"favorites": "yes"})
    check("组合串顺序 text→tags→performers→studios→favorites",
          combined.index("text:") < combined.index("tags:") < combined.index("performers:")
          < combined.index("studios:") < combined.index("favorites:"), combined)

    for bad in ("a{b", "a}b", "x mutation y", "x subscription y", "x __schema y"):
        raises(f"非法 text 被拒：{bad!r}", queries.build_scene_filter, {"text": bad})
    raises("非法 tag 值（含 }）被拒", queries.build_scene_filter, {"tags": ['u1"}']})
    raises("tags 类型错误被拒", queries.build_scene_filter, {"tags": 123})

    sig_a = queries.scope_id({"tags": ["b", "a"], "text": "x"})
    sig_b = queries.scope_id({"text": "x", "tags": ["a", "b", "a"], "tag_modifier": "ALL"})
    eq("scope_id 语义稳定（顺序/重复不影响）", sig_a, sig_b)
    check("scope_id 是 32 位 md5", len(sig_a) == 32 and all(c in "0123456789abcdef" for c in sig_a))
    check("scope_id 区分不同 scope", sig_a != queries.scope_id({"text": "y"}))

    query = queries.build_prefetch_query(queries.build_scene_filter({"text": "x"}), "DATE")
    check("查询带 $page/$per_page 变量",
          "$page: Int!, $per_page: Int!" in query, query)
    check("查询带 sort 与 DESC", "sort: DATE" in query and "direction: DESC" in query)
    check("查询带结构化过滤条件", 'text: "x"' in query, query)
    check("查询含 SCENE_FIELDS（performers/fingerprints）",
          "breast_type" in query and "fingerprints" in query and "birth_date" in query)
    check("未知 sort 回落 UPDATED_AT",
          "sort: UPDATED_AT" in queries.build_prefetch_query("", "NOPE"))
    eq("sort 白名单归一", queries.normalize_sort(" date "), "DATE")
    check("预读查询方向可传参",
          "direction: ASC" in queries.build_prefetch_query("", "POPULARITY", "ASC"))
    check("缓存 key 含方向",
          queries.filter_cache_key("s", "f", "POPULARITY", 0, 250, "ASC")
          != queries.filter_cache_key("s", "f", "POPULARITY", 0, 250, "DESC"))
    raises("危险过滤片段被拒", queries.build_prefetch_query, "text: \"x\" } mutation {", "DATE")



# ---------------------------------------------------------------- 1b. 发行日期下推上游

def test_date_pushdown() -> None:
    """年份/日期条件必须下推给上游 `date`，否则只在窗口内过滤 = 换哪年都像没生效。"""
    eq("无日期 → 没有 date 条件", queries.build_scene_filter({}, 0, 0), "")
    eq("date_bound：只有起点 → GREATER_THAN 前一天",
       queries.date_bound(20190101, 0), ("2018-12-31", "GREATER_THAN"))
    eq("date_bound：终点在年中 → LESS_THAN 后一天（含结束日整天）",
       queries.date_bound(0, 20240630), ("2024-07-01", "LESS_THAN"))
    # 结束端是 12-31：边界写成裸年份，避免把「下一年」的年份日期（上游按字符串比较，是后一天的前缀）带进来
    eq("date_bound：终点是 12-31 → 裸年份边界",
       queries.date_bound(0, 20241231), ("2025", "LESS_THAN"))
    eq("date_bound：两端都有 → 推终点（结果从区间尾部往回数）",
       queries.date_bound(20190101, 20191231), ("2020", "LESS_THAN"))
    eq("date_bound：非法日期 → 没有条件", queries.date_bound(20191301, 0), None)
    eq("date_bound：零值/垃圾 → 没有条件", queries.date_bound("x", None), None)

    eq("日期条件拼进过滤串",
       queries.build_scene_filter({"text": "x"}, 0, 20241231),
       'text: "x",\n                date: { value: "2025", modifier: LESS_THAN }')
    check("日期条件在过滤串末尾",
          queries.build_scene_filter({"tags": ["u1"]}, 20190101, 0)
          .endswith('date: { value: "2018-12-31", modifier: GREATER_THAN }'))
    check("只给起点也带 date",
          'date: { value: "2018-12-31", modifier: GREATER_THAN }'
          in queries.build_scene_filter({}, 20190101, 0))


async def test_endpoint_date_pushdown() -> None:
    """`/window` 带发行日期时：上游查询要有 date 条件，且排序改成 DATE。"""
    scenes = [scene("d%04d" % i, "2019-06-01",
                    [performer("pf", "FEMALE", "1990-01-01")]) for i in range(600)]
    env = make_env(scenes)
    try:
        status, data = await env.post("/window", {
            "scope": {}, "from": 0, "count": 250, "all": False,
            "sort": "TRENDING", "page": 1, "perPage": 40,
            "view": {"releaseFrom": 20190101, "releaseTo": 20191231},
        })
        eq("日期下推：状态码 200", status, 200)
        eq("日期下推：sortField 改成 DATE", data["sortField"], "DATE")
        query = env.up.queries[-1] if env.up.queries else ""
        check("日期下推：上游查询带裸年份边界 date LESS_THAN 2020",
              'date: { value: "2020", modifier: LESS_THAN }' in query, query)
        check("日期下推：上游按 DATE 排序而不是发现流排序",
              "sort: DATE" in query and "sort: TRENDING" not in query, query)
        eq("日期下推：窗口命中的都在区间内", len(data["scenes"]), 40)

        _, only_from = await env.post("/window", {
            "scope": {}, "from": 0, "count": 250, "all": False,
            "page": 1, "perPage": 40, "view": {"releaseFrom": 20190101},
        })
        check("日期下推：只给起点用 GREATER_THAN",
              'date: { value: "2018-12-31", modifier: GREATER_THAN }'
              in env.up.queries[-1], env.up.queries[-1])
        eq("日期下推：起点条件也按 DATE 取", only_from["sortField"], "DATE")

        # 缓存 key 必须跟着日期条件走：换个年份不能命中旧窗口
        calls = env.up.calls
        await env.post("/window", {
            "scope": {}, "from": 0, "count": 250, "all": False,
            "page": 1, "perPage": 40, "view": {"releaseFrom": 20180101, "releaseTo": 20181231},
        })
        check("日期下推：换年份不共用缓存", env.up.calls > calls)

        # 已经有本地日期过滤兜底：区间内的场景要留下
        eq("日期下推：区间内场景没被本地二次过滤掉", data["filteredTotal"], 250)
    finally:
        await env.aclose()

# ---------------------------------------------------------------- 2. 日期/派生字段

def test_derived_fields() -> None:
    eq("parse 只有年份", parse_date_parts("1996")[:3], (1996, 1, 1))
    eq("parse 年月（缺日=1）", parse_date_parts("1996-05")[:3], (1996, 5, 1))
    eq("parse 完整日期", parse_date_parts("1996-05-12")[:3], (1996, 5, 12))
    eq("parse ISO 带时间", parse_date_parts("1996-05-12T10:00:00Z")[:3], (1996, 5, 12))
    check("parse 非法值", parse_date_parts("nope")[3] is False)
    check("parse 空串", parse_date_parts("")[3] is False)
    eq("date_key 年月", date_sort_key("1996-05"), 19960501)
    eq("date_key 空", date_sort_key(""), 0)
    eq("年龄：只有年份生日", age_at_scene("1996", "2020-06-01"), 24)
    eq("年龄：生日未到减一岁", age_at_scene("1996-12", "2020-06-01"), 23)
    eq("年龄：生日缺失算不出", age_at_scene("", "2020-06-01"), -1)

    scenes = [
        scene("s1", "2020-06-01", [performer("f1", "FEMALE", "1996")], submissions=5),
        scene("s2", "2019-01-01", [performer("f2", "FEMALE", "")], submissions=2),
        scene("s3", "2018-05-05", [performer("m1", "MALE", "1990-01-01")], submissions=1),
        scene("s4", "1996-05", [performer("nb", "NON_BINARY", "", breast="NATURAL")],
              submissions=7),
        scene("s5", "", [performer("f3", "FEMALE", "2000-01-01", breast="FAKE")],
              submissions=3),
    ]
    entries = {entry.id: entry for entry in build_entries(scenes)}
    eq("派生：条目数", len(entries), 5)

    s1 = entries["s1"]
    check("派生：有女演员", s1.has_female is True)
    check("派生：只有年份生日仍算年龄（24）", s1.youngest_age == 24, s1.youngest_age)
    check("派生：有年龄不算 no_age_female", s1.no_age_female is False)
    eq("派生：提交数合计", s1.submissions, 5)
    eq("派生：日期键", s1.date_key, 20200601)

    s2 = entries["s2"]
    check("派生：缺生日 → no_age_female", s2.has_female and s2.no_age_female, s2)
    eq("派生：缺生日 youngest=-1", s2.youngest_age, -1)

    s3 = entries["s3"]
    check("派生：男演员只置 has_male", s3.has_male is True and s3.has_female is False, s3)

    s4 = entries["s4"]
    check("派生：非男演员参与胸型", s4.has_natural is True and s4.has_fake is False, s4)
    check("派生：非 FEMALE 不算 has_female", s4.has_female is False, s4)
    eq("派生：年月日期键", s4.date_key, 19960501)

    s5 = entries["s5"]
    check("派生：无发行日期 → date_key=0", s5.date_key == 0, s5)
    check("派生：有假体标记", s5.has_fake is True)
    check("派生：拍摄日期解析不出 → no_age_female", s5.no_age_female is True, s5)
    eq("派生：拍摄日期解析不出 → youngest=-1", s5.youngest_age, -1)


# ---------------------------------------------------------------- 3. 七类过滤

def _filter_fixture() -> tuple[List[Any], Any]:
    scenes = [
        scene("f-young", "2020-01-01", [performer("a", "FEMALE", "2000-01-01", breast="NATURAL")]),
        scene("f-old", "2020-01-01", [performer("b", "FEMALE", "1980-01-01", breast="FAKE")]),
        scene("m-only", "2020-01-01", [performer("c", "MALE", "1990-01-01")]),
        scene("noage", "2020-01-01", [performer("d", "FEMALE", "")]),
        scene("nodate", "", [performer("e", "FEMALE", "1990-01-01")]),
        scene("both", "2015-05-05", [performer("f", "FEMALE", "1995-05-05", breast="NATURAL"),
                                     performer("g", "MALE", "1990-01-01")]),
    ]
    entries = build_entries(scenes)
    ids = [entry.id for entry in entries]
    return entries, ids


def test_filters() -> None:
    entries, ids = _filter_fixture()

    def picked(view: Dict[str, Any]) -> List[str]:
        return [ids[i] for i in apply_view(entries, view)]

    eq("过滤：hideNoFemale", picked({"hideNoFemale": True}),
       ["f-young", "f-old", "noage", "nodate", "both"])
    eq("过滤：hideNoMale", picked({"hideNoMale": True}), ["m-only", "both"])
    eq("过滤：breast=natural", picked({"breast": "natural"}),
       ["f-young", "both"])
    eq("过滤：breast=fake", picked({"breast": "fake"}), ["f-old"])
    eq("过滤：release 区间（无日期一并隐藏）",
       picked({"releaseFrom": 20190101}), ["f-young", "f-old", "m-only", "noage"])
    eq("过滤：release 上限", picked({"releaseTo": 20160101}), ["both"])
    # 年龄区间只看「算得出的最年轻年龄」：算不出的（noage / 无发行日期）不参与判定，
    # 由 noAgeFemale 单独处理——与 Go windowHandler 同口径。
    eq("过滤：年龄下限（最年轻女演员）", picked({"femaleAgeMin": 25}),
       ["f-old", "m-only", "noage", "nodate"])
    eq("过滤：年龄上限", picked({"femaleAgeMax": 25}),
       ["f-young", "m-only", "noage", "nodate", "both"])
    eq("过滤：hideYoungFemaleAge=25", picked({"hideYoungFemaleAge": 25}),
       ["f-old", "m-only", "noage", "nodate"])
    eq("过滤：noAgeFemale=hide", picked({"noAgeFemale": "hide"}),
       ["f-young", "f-old", "m-only", "both"])
    eq("过滤：noAgeFemale=only", picked({"noAgeFemale": "only"}), ["noage", "nodate"])
    eq("过滤：localFilter=hide", picked({"localFilter": "hide", "localIds": {"f-old"}}),
       ["f-young", "m-only", "noage", "nodate", "both"])
    eq("过滤：localFilter=only", picked({"localFilter": "only", "localIds": {"f-old", "both"}}),
       ["f-old", "both"])
    eq("过滤：localIds 缺失时 only 命中空集（降级）",
       picked({"localFilter": "only", "localIds": set()}), [])
    eq("过滤：组合（hideNoMale + breast + 年龄上限 25）",
       picked({"hideNoMale": True, "breast": "natural", "femaleAgeMax": 25}),
       ["both"])
    eq("过滤：无过滤保留窗口序", picked({}), ids)


def test_female_gender_scope() -> None:
    """「女演员」口径：性别=女 + 跨性别女；「男演员」只算 MALE（跨性别男不计）。"""
    scenes = [
        scene("tf", "2020-01-01", [performer("tf1", "TRANSGENDER_FEMALE", "1998-01-01")]),
        scene("tf-m", "2020-01-01",
              [performer("tf2", "TRANSGENDER_FEMALE", "1995-01-01"),
               performer("m1", "MALE", "1990-01-01")]),
        scene("tm", "2020-01-01", [performer("tm1", "TRANSGENDER_MALE", "1990-01-01")]),
        scene("nb", "2020-01-01", [performer("nb1", "NON_BINARY", "1992-01-01")]),
    ]
    entries = {entry.id: entry for entry in build_entries(scenes)}

    check("性别口径：跨性别女算女演员", entries["tf"].has_female is True, entries["tf"])
    eq("性别口径：跨性别女算年龄（2020-1998=22）", entries["tf"].youngest_age, 22)
    check("性别口径：跨性别女 + 男 → 男女都有",
          entries["tf-m"].has_female is True and entries["tf-m"].has_male is True, entries["tf-m"])
    check("性别口径：跨性别男不算男演员", entries["tm"].has_male is False, entries["tm"])
    check("性别口径：跨性别男不算女演员", entries["tm"].has_female is False, entries["tm"])
    check("性别口径：非二元不算女演员", entries["nb"].has_female is False, entries["nb"])

    ids = [entry.id for entry in build_entries(scenes)]
    view = {"hideNoFemale": True}
    eq("性别口径：只看有女演员保留跨性别女场景",
       [ids[i] for i in apply_view(build_entries(scenes), view)], ["tf", "tf-m"])
    eq("性别口径：只看有男演员只认 MALE",
       [ids[i] for i in apply_view(build_entries(scenes), {"hideNoMale": True})], ["tf-m"])


def test_compositions() -> None:
    """场景构成（互斥分类）+ 新的 `compositions` 过滤；旧的 hideNoFemale/Male 等价。"""
    scenes = [
        scene("both", "2020-01-01", [performer("f", "FEMALE", "1990-01-01"),
                                     performer("m", "MALE", "1990-01-01")]),
        scene("fonly", "2020-01-01", [performer("f2", "FEMALE", "1990-01-01"),
                                      performer("tf", "TRANSGENDER_FEMALE", "1990-01-01")]),
        scene("monly", "2020-01-01", [performer("m2", "MALE", "1990-01-01"),
                                      performer("m3", "MALE", "1990-01-01")]),
        scene("other", "2020-01-01", [performer("nb", "NON_BINARY", "1990-01-01")]),
        scene("nogender", "2020-01-01", [performer("x", "", "1990-01-01")]),
    ]
    entries = build_entries(scenes)
    ids = [entry.id for entry in entries]
    got = {entry.id: entry.composition for entry in entries}
    eq("构成：有女有男", got["both"], "both")
    eq("构成：有女无男（含跨性别女）", got["fonly"], "female_only")
    eq("构成：无女有男", got["monly"], "male_only")
    eq("构成：只有非二元", got["other"], "other")
    eq("构成：没有性别记录", got["nogender"], "other")

    def picked(view: Dict[str, Any]) -> List[str]:
        return [ids[i] for i in apply_view(entries, view)]

    eq("构成过滤：只选有女两类", picked({"compositions": ["both", "female_only"]}),
       ["both", "fonly"])
    eq("构成过滤：只选男同", picked({"compositions": ["male_only"]}), ["monly"])
    eq("构成过滤：空列表 = 不限制", picked({"compositions": []}), ids)
    eq("构成过滤：与旧 hideNoFemale 等价", picked({"compositions": ["both", "female_only"]}),
       picked({"hideNoFemale": True}))
    eq("构成过滤：与旧 hideNoMale 等价", picked({"compositions": ["both", "male_only"]}),
       picked({"hideNoMale": True}))

    eq("构成归一：小写去杂", normalize_view({"compositions": ["BOTH", " male_only "]})["compositions"],
       ["both", "male_only"])
    eq("构成归一：旧开关换算", normalize_view({"hideNoFemale": True})["compositions"],
       ["both", "female_only"])
    eq("构成归一：非法值丢弃", normalize_view({"compositions": ["nope", "both"]})["compositions"],
       ["both"])


def test_gender_rules() -> None:
    """演员条件（按性别数人数，多条 AND）——用户两条需求的直接对应。"""
    scenes = [
        scene("both", "2020-01-01", [performer("f", "FEMALE", "1990-01-01"),
                                     performer("m", "MALE", "1990-01-01")]),
        scene("f2", "2020-01-01", [performer("f1", "FEMALE", "1990-01-01"),
                                   performer("f2b", "FEMALE", "1991-01-01")]),
        scene("m2", "2020-01-01", [performer("m1", "MALE", "1990-01-01"),
                                   performer("m2b", "MALE", "1991-01-01")]),
        scene("tf_m", "2020-01-01", [performer("tf", "TRANSGENDER_FEMALE", "1990-01-01"),
                                     performer("m3", "MALE", "1990-01-01")]),
        scene("trio", "2020-01-01", [performer("f3", "FEMALE", "1990-01-01"),
                                     performer("m4", "MALE", "1990-01-01"),
                                     performer("m5", "MALE", "1990-01-01")]),
        scene("nb", "2020-01-01", [performer("n", "NON_BINARY", "1990-01-01")]),
        scene("nogender", "2020-01-01", [performer("x", "", "1990-01-01")]),
    ]
    entries = build_entries(scenes)
    ids = [entry.id for entry in entries]

    def picked(rules: List[Dict[str, Any]]) -> List[str]:
        return [ids[i] for i in apply_view(entries, {"genderRules": rules})]

    # 需求①：必须有至少一个女演员（女 = FEMALE + 跨性别女）→ 排除纯男
    eq("演员条件：女演员≥1（排除男同）",
       picked([{"gender": "female_all", "op": "gte", "value": 1}]),
       ["both", "f2", "tf_m", "trio"])
    # 需求②：在①基础上再加「至少一个男演员」→ 排除女同
    eq("演员条件：女≥1 且 男≥1（排除男同 + 女同）",
       picked([{"gender": "female_all", "op": "gte", "value": 1},
               {"gender": "male_all", "op": "gte", "value": 1}]),
       ["both", "tf_m", "trio"])

    # 其它组合：人数上限 / 正好 / 只算真女 / 无记录 / 总数
    eq("演员条件：男演员正好 2",
       picked([{"gender": "male_all", "op": "eq", "value": 2}]), ["m2", "trio"])
    eq("演员条件：仅 FEMALE ≥1（跨性别女不算）",
       picked([{"gender": "female", "op": "gte", "value": 1}]), ["both", "f2", "trio"])
    eq("演员条件：没有男演员",
       picked([{"gender": "male_all", "op": "eq", "value": 0}]), ["f2", "nb", "nogender"])
    eq("演员条件：未知（没有性别记录）≥1",
       picked([{"gender": "unknown", "op": "gte", "value": 1}]), ["nogender"])
    eq("演员条件：其它明确性别（非二元等）≥1",
       picked([{"gender": "other_gender", "op": "gte", "value": 1}]), ["nb"])
    eq("演员条件：演员总数 ≥3",
       picked([{"gender": "any", "op": "gte", "value": 3}]), ["trio"])
    eq("演员条件：至多 1 位女演员（含跨性别女）",
       picked([{"gender": "female_all", "op": "lte", "value": 1}]),
       ["both", "m2", "tf_m", "trio", "nb", "nogender"])

    # 归一：非法值丢弃、数值夹紧、条数上限
    norm = normalize_view({"genderRules": [
        {"gender": "female_all", "op": "gte", "value": "2"},
        {"gender": "nope", "op": "gte", "value": 1},
        {"gender": "male", "op": "wat", "value": 1},
        {"gender": "male", "op": "lte", "value": 999},
    ]})["genderRules"]
    eq("演员条件归一：只留合法项", [r["gender"] for r in norm], ["female_all", "male"])
    eq("演员条件归一：数值转 int + 夹到 50", [r["value"] for r in norm], [2, 50])
    too_many = normalize_view({"genderRules": [
        {"gender": "female", "op": "gte", "value": 1} for _ in range(20)
    ]})["genderRules"]
    eq("演员条件归一：最多 6 条", len(too_many), 6)
    eq("演员条件归一：非列表按空处理", normalize_view({"genderRules": "x"})["genderRules"], [])


# ---------------------------------------------------------------- 4. 排序

def test_sorts() -> None:
    entries, ids = _filter_fixture()
    idx = list(range(len(entries)))

    def ordered(method: str, direction: str = "desc") -> List[str]:
        return [ids[i] for i in sort_indices(idx, entries, method, direction)]

    eq("排序：default 保持窗口序", ordered("default"), ids)
    # nodate 的生日算不出「拍摄时年龄」（发行日期缺失）→ youngest=-1，与 m-only/noage 同组
    eq("排序：age asc、无年龄末尾", ordered("age", "asc"),
       ["f-young", "both", "f-old", "m-only", "noage", "nodate"])
    eq("排序：age desc 反转（最年长在前，同龄保持窗口序，无年龄仍末尾）", ordered("age", "desc"),
       ["f-old", "f-young", "both", "m-only", "noage", "nodate"])
    eq("排序：date desc（新→旧，无日期末尾）", ordered("date", "desc"),
       ["f-young", "f-old", "m-only", "noage", "both", "nodate"])
    eq("排序：date asc（旧→新，无日期末尾）", ordered("date", "asc"),
       ["both", "f-young", "f-old", "m-only", "noage", "nodate"])
    check("排序：date 两个方向无日期都在最后",
          ordered("date", "desc")[-1] == "nodate" and ordered("date", "asc")[-1] == "nodate")

    scored = [scene("a", "2020-01-01", submissions=1),
              scene("b", "2020-01-01", submissions=9),
              scene("c", "2020-01-01", submissions=4)]
    scored_entries = build_entries(scored)
    scored_ids = [e.id for e in scored_entries]
    got = [scored_ids[i] for i in sort_indices(list(range(3)), scored_entries,
                                               "submissions", "desc")]
    eq("排序：submissions 降序", got, ["b", "c", "a"])
    got_asc = [scored_ids[i] for i in sort_indices(list(range(3)), scored_entries,
                                                   "submissions", "asc")]
    eq("排序：submissions 升序", got_asc, ["a", "c", "b"])
    check("排序：不修改入参", idx == list(range(len(entries))))


# ---------------------------------------------------------------- 5. 窗口元信息

def test_window_meta() -> None:
    eq("window_meta 首页", window_meta(0, 250, 1000), {"N": 250, "K": 4, "k": 1})
    eq("window_meta 第二窗", window_meta(250, 250, 1000), {"N": 250, "K": 4, "k": 2})
    eq("window_meta 不整除向上取整", window_meta(0, 250, 1200), {"N": 250, "K": 5, "k": 1})
    eq("window_meta total=0 防 0 除", window_meta(0, 250, 0), {"N": 250, "K": 1, "k": 1})
    eq("window_meta count=0 防 0 除", window_meta(0, 0, 100), {"N": 0, "K": 1, "k": 1})
    eq("effective_count 普通", effective_count(3000, True), 3000)
    eq("effective_count 超过绝对上限回落", effective_count(MAX_ALL + 1, True), ALL_FALLBACK)
    eq("effective_count 非 all 不生效", effective_count(3000, False), 0)


# ---------------------------------------------------------------- 6. 端点：对齐/分页/缓存

async def test_endpoint_window() -> None:
    big = [scene("b%04d" % i, "2020-01-01",
                 [performer("pf", "FEMALE", "1990-01-01")], submissions=i)
           for i in range(1200)]
    env = make_env(big)
    try:
        status, data = await env.post("/window", {
            "scope": {"text": "riley"}, "from": 300, "count": 250,
            "page": 1, "perPage": 40,
        })
        eq("端点：状态码 200", status, 200)
        eq("端点：from 对齐到 250", data["from"], 250)
        eq("端点：count 保持 250", data["count"], 250)
        eq("端点：total", data["total"], 1200)
        eq("端点：fetched", data["fetched"], 250)
        eq("端点：to = from + fetched", data["to"], 500)
        eq("端点：窗口元信息", data["window"], {"N": 250, "K": 5, "k": 2})
        eq("端点：page/perPage", (data["page"], data["perPage"]), (1, 40))
        eq("端点：当前页条数", len(data["scenes"]), 40)
        eq("端点：filteredTotal=窗口内条数", data["filteredTotal"], 250)
        eq("端点：sort 缺省 default", data["sort"], "default")
        eq("端点：scope 为 md5", data["scope"], queries.scope_id({"text": "riley"}))
        eq("端点：首条来自 from=250", data["scenes"][0]["id"], "b0250")
        check("端点：scenes 是完整场景对象",
              "fingerprints" in data["scenes"][0] and "performers" in data["scenes"][0])

        # 分页：page=2 应跳过前 40 条
        _, page2 = await env.post("/window", {
            "scope": {"text": "riley"}, "from": 0, "count": 250, "page": 2, "perPage": 40,
        })
        eq("端点：第 2 页首条是窗口第 41 条", page2["scenes"][0]["id"], "b0040")

        # page/perPage 钳制
        _, clamped = await env.post("/window", {
            "scope": {"text": "riley"}, "from": 0, "count": 250,
            "page": 0, "perPage": 5000,
        })
        eq("端点：page<1 归一为 1", clamped["page"], 1)
        eq("端点：perPage 上限 1000", clamped["perPage"], 1000)
        eq("端点：钳制后整页", len(clamped["scenes"]), 250)

        # 磁盘缓存：第一次抓取（miss），第二次内存命中，invalidate 后磁盘命中
        first = env.up.calls
        _, again = await env.post("/window", {
            "scope": {"text": "riley"}, "from": 300, "count": 250, "page": 1, "perPage": 40,
        })
        check("缓存：第二次请求 cached=True", again["cached"] is True, again.get("cached"))
        eq("缓存：第二次请求没有新增上游调用", env.up.calls, first)
        env.rt.window().invalidate()
        _, from_disk = await env.post("/window", {
            "scope": {"text": "riley"}, "from": 300, "count": 250, "page": 1, "perPage": 40,
        })
        check("缓存：清内存后磁盘命中 cached=True", from_disk["cached"] is True)
        eq("缓存：磁盘命中不打上游", env.up.calls, first)
        eq("缓存：磁盘结果与首次一致", [s["id"] for s in from_disk["scenes"]],
           [s["id"] for s in data["scenes"]])
        check("缓存：磁盘文件已落盘",
              any(env.rt.store.window_dir.glob("*.json")), str(env.rt.store.window_dir))

        # refresh=true 强制回源，不走缓存
        calls_before = env.up.calls
        _, refreshed = await env.post("/window", {
            "scope": {"text": "riley"}, "from": 300, "count": 250,
            "page": 1, "perPage": 40, "refresh": True,
        })
        check("缓存：refresh=True 时 cached=False", refreshed["cached"] is False)
        check("缓存：refresh=True 重新抓上游", env.up.calls > calls_before)
    finally:
        await env.aclose()


async def test_feed_sort() -> None:
    """`/window` 的上游排序（发现流用）：TRENDING / CREATED_AT 透传，未知回落 UPDATED_AT。

    与 stashdb.org 首页两条轨同口径；线上 schema 实测 TRENDING=177385、CREATED_AT=1139723。
    """
    scenes = [scene("s%04d" % i, "2020-01-01",
                    [performer("pf", "FEMALE", "1990-01-01")]) for i in range(600)]
    env = make_env(scenes)
    try:
        status, data = await env.post("/window", {
            "scope": {}, "from": 0, "count": 250, "all": False,
            "sort": "TRENDING", "page": 1, "perPage": 40,
        })
        eq("发现流：状态码 200", status, 200)
        eq("发现流：回显 sortField", data["sortField"], "TRENDING")
        check("发现流：上游查询按 TRENDING 取",
              any("sort: TRENDING" in q for q in env.up.queries), env.up.queries[:1])
        eq("发现流：空 scope 也能出片", len(data["scenes"]), 40)
        eq("发现流：view 排序仍是 default（保持窗口序）", data["sort"], "default")

        _, recent = await env.post("/window", {
            "scope": {}, "from": 0, "count": 250, "all": False,
            "sort": "CREATED_AT", "page": 1, "perPage": 40,
        })
        eq("发现流：最新添加回显", recent["sortField"], "CREATED_AT")
        check("发现流：换排序不共用缓存（各自回源）",
              any("sort: CREATED_AT" in q for q in env.up.queries))
        eq("发现流：两种排序互不覆盖", recent["scenes"][0]["id"], "s0000")

        _, bad = await env.post("/window", {
            "scope": {}, "from": 0, "count": 250, "sort": "NOPE", "page": 1, "perPage": 5,
        })
        eq("发现流：未知排序回落 UPDATED_AT", bad["sortField"], "UPDATED_AT")
        check("发现流：回落时上游也按 UPDATED_AT 取",
              any("sort: UPDATED_AT" in q for q in env.up.queries))

        _, absent = await env.post("/window", {
            "scope": {"text": "x"}, "from": 0, "count": 250, "page": 1, "perPage": 5,
        })
        eq("发现流：不带 sort 仍是老行为", absent["sortField"], "UPDATED_AT")
    finally:
        await env.aclose()


async def test_all_adaptive() -> None:
    scenes = [scene("a%04d" % i, "2020-01-01",
                    [performer("pf", "FEMALE", "1990-01-01")]) for i in range(3000)]
    env = make_env(scenes)
    try:
        status, data = await env.post("/window", {
            "scope": {"tags": ["t1"]}, "from": 0, "count": 250, "all": True,
            "page": 1, "perPage": 40,
        })
        eq("all：状态码 200", status, 200)
        eq("all：窗口扩大到 total", data["count"], 3000)
        eq("all：fetched 整集", data["fetched"], 3000)
        eq("all：total", data["total"], 3000)
        eq("all：truncated=False", data["truncated"], False)
        eq("all：窗口元信息单窗", data["window"], {"N": 3000, "K": 1, "k": 1})
        eq("all：filteredTotal=整集", data["filteredTotal"], 3000)
        eq("all：当前页仍按 perPage", len(data["scenes"]), 40)
        check("all：抓了多页（>1 次调用）", env.up.calls > 1, env.up.calls)

        # 同一 (scope, from, count) 的普通窗口不能被「全爬窗口」顶替
        calls_before = env.up.calls
        _, normal = await env.post("/window", {
            "scope": {"tags": ["t1"]}, "from": 0, "count": 250,
            "page": 1, "perPage": 40,
        })
        eq("all/非 all 缓存分离：普通窗口 count=250", normal["count"], 250)
        eq("all/非 all 缓存分离：普通窗口 fetched=250", normal["fetched"], 250)
        check("all：普通窗口重新抓取", env.up.calls > calls_before)

        # prefetch 形状（docs/90 §6）
        _, pre = await env.post("/prefetch", {
            "scope": {"tags": ["t1"]}, "sort": "DATE", "from": 0, "count": 250,
        })
        eq("prefetch：字段集合",
           sorted(pre), sorted(["scope", "from", "count", "total", "fetched",
                                "truncated", "scenes", "syncedAt", "cached"]))
        eq("prefetch：返回整段窗口", len(pre["scenes"]), 250)
        eq("prefetch：total", pre["total"], 3000)
        check("prefetch：查询用了 DATE 排序",
              any("sort: DATE" in q for q in env.up.queries))
    finally:
        await env.aclose()


async def test_popularity_sort() -> None:
    """`人气` = 唯一透传上游的排序（SceneSortEnum.POPULARITY），方向透传；与日期区间互斥。"""
    scenes = [scene("p%04d" % i, "2020-01-01",
                    [performer("pf", "FEMALE", "1990-01-01")]) for i in range(400)]
    env = make_env(scenes)
    try:
        _, data = await env.post("/window", {
            "scope": {}, "from": 0, "count": 250, "all": False,
            "view": {"method": "popularity", "direction": "desc"},
            "page": 1, "perPage": 10,
        })
        eq("人气：回显 method", data["sort"], "popularity")
        eq("人气：sortField", data["sortField"], "POPULARITY")
        check("人气：上游按 POPULARITY DESC 取",
              any("sort: POPULARITY" in q and "direction: DESC" in q for q in env.up.queries),
              env.up.queries[:1])
        eq("人气：分页照旧", len(data["scenes"]), 10)

        before = env.up.calls
        _, asc = await env.post("/window", {
            "scope": {}, "from": 0, "count": 250, "all": False,
            "view": {"method": "popularity", "direction": "asc"},
            "page": 1, "perPage": 10,
        })
        eq("人气升序：sortField", asc["sortField"], "POPULARITY")
        check("人气升序：上游按 ASC 取",
              any("sort: POPULARITY" in q and "direction: ASC" in q for q in env.up.queries),
              env.up.queries[-2:])
        check("人气升降序不共用缓存（各自回源）", env.up.calls > before)

        _, dated = await env.post("/window", {
            "scope": {}, "from": 0, "count": 250, "all": False,
            "view": {"method": "popularity", "direction": "asc",
                     "releaseFrom": 20190101, "releaseTo": 20191231},
            "page": 1, "perPage": 10,
        })
        eq("人气+日期：method 回落 date", dated["sort"], "date")
        eq("人气+日期：sortField 改成 DATE", dated["sortField"], "DATE")
        check("人气+日期：上游不按 POPULARITY 取",
              "sort: POPULARITY" not in env.up.queries[-1],
              env.up.queries[-1][:200])
    finally:
        await env.aclose()


async def test_empty_and_errors() -> None:
    env = make_env([])
    try:
        status, data = await env.post("/window", {"scope": {"text": "nothing"}})
        eq("0 结果：状态码 200", status, 200)
        eq("0 结果：total=0", data["total"], 0)
        eq("0 结果：fetched=0", data["fetched"], 0)
        eq("0 结果：scenes=[]", data["scenes"], [])
        eq("0 结果：filteredTotal=0", data["filteredTotal"], 0)
        eq("0 结果：窗口元信息不崩", data["window"], {"N": 250, "K": 1, "k": 1})
    finally:
        await env.aclose()

    # 本地快捷面板未就绪 → 前端回落上游
    env = make_env([scene("q1")])
    try:
        status, local = await env.post("/window", {"localKey": "foo", "scope": {}})
        eq("localKey：状态码 200", status, 200)
        eq("localKey：未就绪形状", local,
           {"local": True, "localKey": "foo", "error": "quick_not_ready"})
        eq("localKey：没有打上游", env.up.calls, 0)

        # 本地索引模块缺失 → localFilter=only 命中空集（不静默变「不过滤」）
        _, only = await env.post("/window", {
            "scope": {"text": "x"}, "view": {"localFilter": "only"},
        })
        eq("localFilter=only 且本地索引缺失 → 空集", only["filteredTotal"], 0)
        _, hide = await env.post("/window", {
            "scope": {"text": "x"}, "view": {"localFilter": "hide"},
        })
        eq("localFilter=hide 且本地索引缺失 → 保留全部", hide["filteredTotal"], 1)
    finally:
        await env.aclose()

    # 未配置：没有 API Key
    env = make_env([scene("q1")], api_key="")
    try:
        status, data = await env.post("/window", {"scope": {}})
        eq("未配置：状态码 200（前端据此提示去登录）", status, 200)
        eq("未配置：错误码", data.get("error"), "not_configured")
        eq("未配置：没有打上游", env.up.calls, 0)
    finally:
        await env.aclose()

    # 上游 500 → 502 upstream_failed
    env = make_env([scene("q1")], status=500)
    try:
        status, data = await env.post("/window", {"scope": {}})
        eq("上游失败：状态码 502", status, 502)
        eq("上游失败：错误码", data.get("error"), "upstream_failed")
    finally:
        await env.aclose()

    # 参数非法（EXCLUDE + 空 tags）→ 400 bad_request
    env = make_env([scene("q1")])
    try:
        status, data = await env.post("/window", {"scope": {"tag_modifier": "EXCLUDE"}})
        eq("非法过滤：状态码 400", status, 400)
        eq("非法过滤：错误码", data.get("error"), "bad_request")
        eq("非法过滤：没有打上游", env.up.calls, 0)
    finally:
        await env.aclose()

    # 错误形状（guards 层）
    resp = error_response(StashDBError("not_authorized", "HTTP 401"))
    body = json.loads(bytes(resp.body))
    eq("错误形状：not_authorized 走 200", resp.status_code, 200)
    eq("错误形状：not_authorized code", body.get("error"), "not_authorized")
    resp = error_response(StashDBError("upstream_failed", "HTTP 500"))
    eq("错误形状：upstream_failed 走 502", resp.status_code, 502)
    api_log = logging.getLogger("stashtool.stashdb.api")
    prev_level = api_log.level
    api_log.setLevel(logging.CRITICAL + 1)  # 预期内的「未捕获错误」日志，不刷屏
    try:
        resp = error_response(RuntimeError("boom"))
    finally:
        api_log.setLevel(prev_level)
    eq("错误形状：未知异常走 502", resp.status_code, 502)


# ---------------------------------------------------------------- 发现流预热（docs/90 §35）

async def test_feed_warm() -> None:
    """warm_feed 把 TRENDING / CREATED_AT 的 250 条窗口放热；随后同参数 /window 直接命中磁盘缓存；
    未知排序不进回源。"""
    scenes = [scene("w%04d" % i, "2020-01-01",
                    [performer("pf", "FEMALE", "1990-01-01")]) for i in range(320)]
    env = make_env(scenes)
    try:
        ok = await env.rt.window().warm_feed("TRENDING")
        check("预热：TRENDING 返回 True", ok is True)
        calls_after = env.up.calls
        check("预热：TRENDING 触发了上游抓取", calls_after >= 1)

        status, data = await env.post("/window", {
            "scope": {}, "from": 0, "count": 250, "all": False,
            "sort": "TRENDING", "page": 1, "perPage": 40,
        })
        eq("预热：随后 /window 状态码 200", status, 200)
        check("预热：随后 /window 命中缓存", bool(data.get("cached")))
        eq("预热：随后 /window 没有新增上游调用", env.up.calls, calls_after)
        eq("预热：场景形状不变（首条 id）", data["scenes"][0]["id"], "w0000")

        ok_created = await env.rt.window().warm_feed("CREATED_AT")
        check("预热：CREATED_AT 返回 True", ok_created is True)
        check("预热：CREATED_AT 走独立缓存（又抓了一次）", env.up.calls > calls_after)

        before_bad = env.up.calls
        bad = await env.rt.window().warm_feed("NOPE")
        check("预热：未知排序返回 False", bad is False)
        eq("预热：未知排序不回源", env.up.calls, before_bad)
    finally:
        await env.aclose()


# ---------------------------------------------------------------- 主流程

async def main_async() -> None:
    test_scope_and_filter()
    test_date_pushdown()
    test_derived_fields()
    test_filters()
    test_female_gender_scope()
    test_compositions()
    test_gender_rules()
    test_sorts()
    test_window_meta()
    await test_endpoint_window()
    await test_feed_sort()
    await test_feed_warm()
    await test_popularity_sort()
    await test_endpoint_date_pushdown()
    await test_all_adaptive()
    await test_empty_and_errors()


def main() -> int:
    # 门禁只关心断言结果：预期内的告警（本地索引未注入、快捷标签未就绪）压到 ERROR 以下。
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
