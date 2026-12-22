#!/usr/bin/env python3
"""门禁：演员/工作室名称搜索端点（docs/90 §20，离线）。

不联网：假 session 回 GraphQL data；断言
1) `/entity-search` 的 type 白名单、空 q、limit 夹紧；
2) 演员 / 工作室结果形状（性别中文、作品数、父工作室、别名），无 id 的行丢掉；
3) 输入 UUID / 详情页链接时走 findPerformer / findStudio 反查（名字不能只剩 8 位 id）；
4) 上游失败统一成 502 + `{error}`；路由已注册。

跑法：`python3 scripts/verify_stashdb_search.py`，全过输出 `OK n/n` 且退出码 0。
"""
from __future__ import annotations

import asyncio
import json
import logging
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, List

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from starlette.requests import Request  # noqa: E402

from stashtool.stashdb import api_search  # noqa: E402
from stashtool.stashdb.client import StashDBError  # noqa: E402

logging.getLogger("stashtool").setLevel(logging.CRITICAL)

PID = "90a42491-f3f6-4764-8da8-564be11140f6"
SID = "324ea274-1afb-4f80-aa66-c6ddb52b9b56"
PARENT = "b62bc449-c3d9-49ff-9a16-8f5b1bfa20b9"

PASSED = 0
FAILED: List[str] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    global PASSED
    if ok:
        PASSED += 1
        print(f"  ✓ {name}")
        return
    FAILED.append(name)
    print(f"  ✗ {name}{('：' + detail) if detail else ''}")


def check_eq(name: str, actual: Any, expected: Any) -> None:
    check(name, actual == expected, f"期望 {expected!r}，实际 {actual!r}")


RAW_PERFORMERS = {
    "count": 3,
    "performers": [
        {"id": PID, "name": "Riley Reid", "gender": "FEMALE", "scene_count": 1294,
         "images": [{"id": "img-1"}]},
        {"id": "", "name": "无 id", "gender": "FEMALE", "scene_count": 1, "images": []},
        {"id": "p-2", "name": "Riley", "gender": "MALE", "scene_count": 4, "images": []},
    ],
}

RAW_STUDIOS = [
    {"id": SID, "name": "Blacked", "aliases": ["Blacked Raw", ""],
     "parent": {"id": PARENT, "name": "Vixen Media Group"}},
    {"id": "", "name": "无 id 的站", "aliases": [], "parent": None},
]


class FakeSession:
    base = "https://stashdb.org"

    def __init__(self):
        self.calls: List[Dict[str, Any]] = []
        self.fail = False

    async def graphql(self, query: str, variables: Dict[str, Any] | None = None) -> Dict[str, Any]:
        variables = variables or {}
        self.calls.append({"query": query, "variables": variables})
        if self.fail:
            raise StashDBError("upstream_failed", "假失败")
        if "SearchPerformers" in query:
            return {"searchPerformers": RAW_PERFORMERS}
        if "SearchStudios" in query:
            return {"searchStudio": RAW_STUDIOS}
        if "FindPerformer" in query:
            item = RAW_PERFORMERS["performers"][0]
            return {"findPerformer": item if variables.get("id") == PID else None}
        if "FindStudio" in query:
            return {"findStudio": RAW_STUDIOS[0] if variables.get("id") == SID else None}
        return {}


class FakeRuntime:
    def __init__(self, session: FakeSession):
        self.session = session


def make_request(runtime, query: str = ""):
    app = SimpleNamespace(state=SimpleNamespace(
        settings=SimpleNamespace(get=lambda key: False), stashdb=runtime))
    scope = {
        "type": "http", "http_version": "1.1", "method": "GET",
        "path": "/admin/api/stashdb/entity-search",
        "raw_path": b"/admin/api/stashdb/entity-search",
        "query_string": query.encode(), "headers": [], "app": app, "root_path": "",
        "scheme": "http", "server": ("test", 80), "client": ("test", 123),
    }
    return Request(scope)


async def test_endpoint() -> None:
    session = FakeSession()
    runtime = FakeRuntime(session)

    resp = await api_search.entity_search(make_request(runtime, "type=performer&q=Riley"))
    check_eq("演员搜索回类型", resp["type"], "performer")
    rows = resp["results"]
    check_eq("无 id 的行被丢掉", len(rows), 2)
    check_eq("演员名字", rows[0]["name"], "Riley Reid")
    check_eq("性别中文", rows[0]["genderLabel"], "女")
    check_eq("性别图标", rows[0]["genderIcon"], "♀️")
    check_eq("作品数", rows[0]["sceneCount"], 1294)
    check_eq("首图 id", rows[0]["imageId"], "img-1")
    check_eq("无图给空串", rows[1]["imageId"], "")
    variables = [c["variables"] for c in session.calls if "SearchPerformers" in c["query"]][-1]
    check_eq("默认 limit 12", variables["limit"], 12)
    check_eq("搜索词原样传", variables["term"], "Riley")

    session.calls.clear()
    resp = await api_search.entity_search(make_request(
        runtime, "type=studio&q=Blacked&limit=999"))
    rows = resp["results"]
    check_eq("工作室搜索丢掉无 id 的行", len(rows), 1)
    check_eq("工作室名字", rows[0]["name"], "Blacked")
    check_eq("父工作室名", rows[0]["parentName"], "Vixen Media Group")
    check_eq("父工作室 id", rows[0]["parentId"], PARENT)
    check_eq("别名去空值", rows[0]["aliases"], ["Blacked Raw"])
    variables = [c["variables"] for c in session.calls if "SearchStudios" in c["query"]][-1]
    check_eq("limit 上限夹到 30", variables["limit"], 30)

    # 空 q：不打上游、直接空结果
    session.calls.clear()
    resp = await api_search.entity_search(make_request(runtime, "type=performer&q=%20"))
    check_eq("空查询回空结果", resp["results"], [])
    check_eq("空查询不打上游", len(session.calls), 0)

    # UUID / 详情页链接：按 id 反查，名字来自上游
    session.calls.clear()
    resp = await api_search.entity_search(make_request(runtime, "type=performer&q=" + PID))
    check_eq("UUID 走 findPerformer", any("FindPerformer" in c["query"] for c in session.calls), True)
    check_eq("UUID 不发起名字搜索",
             any("SearchPerformers" in c["query"] for c in session.calls), False)
    check_eq("UUID 反查回真名", resp["results"][0]["name"], "Riley Reid")

    session.calls.clear()
    link = "https://stashdb.org/studios/" + SID
    resp = await api_search.entity_search(make_request(
        runtime, "type=studio&q=" + link.replace(":", "%3A").replace("/", "%2F")))
    check_eq("详情页链接走 findStudio",
             any("FindStudio" in c["query"] for c in session.calls), True)
    check_eq("详情页链接反查回真名", resp["results"][0]["name"], "Blacked")

    resp = await api_search.entity_search(make_request(
        runtime, "type=performer&q=11111111-2222-3333-4444-555555555555"))
    check_eq("不存在的 UUID 回空结果", resp["results"], [])

    # 非法 type
    resp = await api_search.entity_search(make_request(runtime, "type=bogus&q=x"))
    check_eq("非法 type 回 400", getattr(resp, "status_code", None), 400)
    check_eq("非法 type 错误码", json.loads(resp.body)["error"], "bad_request")

    # 上游失败
    broken = FakeSession()
    broken.fail = True
    resp = await api_search.entity_search(make_request(
        FakeRuntime(broken), "type=performer&q=Riley"))
    check_eq("上游失败回 502", getattr(resp, "status_code", None), 502)
    check_eq("上游失败错误码", json.loads(resp.body)["error"], "upstream_failed")

    paths = {getattr(route, "path", "") for route in api_search.router.routes}
    check("端点已注册", "/entity-search" in paths, str(paths))


def main() -> int:
    print("== entity-search")
    asyncio.run(test_endpoint())
    total = PASSED + len(FAILED)
    if FAILED:
        print(f"FAIL {PASSED}/{total}；失败：{', '.join(FAILED)}")
        return 1
    print(f"OK {PASSED}/{total}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
