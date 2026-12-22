#!/usr/bin/env python3
"""门禁：场景详情页（docs/90 §19，离线）。

不联网：假 session 直接回 GraphQL data；断言
1) `queries.build_scene_detail_query` 的形状与字段；
2) `scene.py` 的载荷映射（时长文案、中文标签别名、演员中文性别、外链域名、指纹计数）；
3) TTL 缓存命中与 `refresh=1` 绕缓存；不存在 → `not_found`；
4) 端点 UUID 校验 / 404 / 正常载荷。

跑法：`python3 scripts/verify_stashdb_scene.py`，全过输出 `OK n/n` 且退出码 0。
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

from stashtool.stashdb import api_scene, queries  # noqa: E402
from stashtool.stashdb.client import StashDBError  # noqa: E402
from stashtool.stashdb.scene import SceneService, duration_text  # noqa: E402

logging.getLogger("stashtool").setLevel(logging.CRITICAL)

SID = "01a21c74-6622-7c60-8c94-45a86e325e87"
STUDIO_ID = "94a7608a-e145-4116-bbc9-54465a0f4f2f"
PERF_ID = "01a1fda6-9469-7dbf-875c-1ad44539aa9e"
TAG_ID = "5e79dc9d-db04-4198-b9fd-1beed718a97f"

RAW_SCENE = {
    "id": SID,
    "title": "Trey II",
    "details": "Back for seconds.",
    "release_date": None,
    "production_date": "2020-05",
    "duration": 3723,
    "director": None,
    "code": "FR-002",
    "deleted": False,
    "created": "2026-11-28T06:04:49Z",
    "updated": "2026-11-28T06:04:49Z",
    "urls": [{"url": "https://www.example.com/scene", "site": {"id": "s1", "name": "Studio"}}],
    "studio": {"id": STUDIO_ID, "name": "Fratmen.TV", "images": [{"id": "img-studio"}]},
    "performers": [{
        "as": None,
        "performer": {"id": PERF_ID, "name": "Trey", "gender": "TRANSGENDER_FEMALE",
                      "birth_date": "1996", "age": 0, "images": [{"id": "img-perf"}]},
    }],
    "tags": [
        {"id": TAG_ID, "name": "Solo Male", "aliases": ["Solo Boy", "单人（男）"]},
        {"id": "tag-2", "name": "Masturbation", "aliases": []},
        {"id": "", "name": "无 id 的标签", "aliases": []},
    ],
    "images": [{"id": "img-1", "width": 1920, "height": 1080}, {"id": "", "width": 0, "height": 0}],
    "fingerprints": [
        {"hash": "abc", "algorithm": "OSHASH", "duration": 3723, "submissions": 3, "reports": 0},
        {"hash": "", "algorithm": "MD5", "duration": 0, "submissions": 0, "reports": 0},
    ],
}


class FakeSession:
    base = "https://stashdb.org"

    def __init__(self):
        self.calls: List[Dict[str, Any]] = []
        self.scene: Dict[str, Any] | None = RAW_SCENE

    async def graphql(self, query: str, variables: Dict[str, Any] | None = None) -> Dict[str, Any]:
        self.calls.append({"query": query, "variables": variables or {}})
        if "findScene" in query:
            return {"findScene": self.scene}
        raise AssertionError(f"没有预期到的查询：{query[:60]}")


class FakeRuntime:
    def __init__(self, session, tag_index=None):
        self.session = session
        self._scene = None
        self._tag_index = tag_index

    def tags(self):
        return self._tag_index

    def scene(self):
        if self._scene is None:
            self._scene = SceneService(self)
        return self._scene


class FakeTagIndex:
    def __init__(self, names=None):
        self.names = dict(names or {})
        self.fresh_calls = 0

    async def ensure_fresh(self):
        self.fresh_calls += 1
        return True

    def name_for_stashdb_id(self, stashdb_id):
        return self.names.get(stashdb_id, "")


# ---------------------------------------------------------------- 断言器

_PASS = 0
_FAIL = 0
_FAILURES: List[str] = []


def check(name, condition, detail=""):
    global _PASS, _FAIL
    if condition:
        _PASS += 1
    else:
        _FAIL += 1
        _FAILURES.append(f"{name}{('：' + detail) if detail else ''}")


def check_eq(name, actual, expected):
    check(name, actual == expected, f"期望 {expected!r}，实际 {actual!r}")


def make_request(runtime, path_params=None, query=""):
    app = SimpleNamespace(state=SimpleNamespace(
        settings=SimpleNamespace(get=lambda key: False), stashdb=runtime))
    scope = {
        "type": "http", "http_version": "1.1", "method": "GET",
        "path": "/admin/api/stashdb/scene", "raw_path": b"/admin/api/stashdb/scene",
        "query_string": query.encode(), "headers": [], "app": app, "root_path": "",
        "scheme": "http", "server": ("127.0.0.1", 80), "client": ("127.0.0.1", 1),
        "path_params": path_params or {},
    }
    return Request(scope)


# ---------------------------------------------------------------- 用例


def test_queries():
    q = queries.build_scene_detail_query()
    check("详情查询用 findScene 变量", "findScene(id: $id)" in q)
    for field in ("title", "details", "release_date", "production_date", "duration",
                  "director", "code", "urls", "studio", "performers", "tags", "images",
                  "fingerprints"):
        check(f"详情查询含字段 {field}", field in q)
    check("指纹字段带提交/举报数", "submissions" in q and "reports" in q)


def test_duration():
    check_eq("时长 3723 秒 → 1:02:03", duration_text(3723), "1:02:03")
    check_eq("时长 2071 秒 → 34:31", duration_text(2071), "34:31")
    check_eq("时长 0 → 空串", duration_text(0), "")
    check_eq("时长 None → 空串", duration_text(None), "")
    check_eq("时长非法 → 空串", duration_text("abc"), "")


async def test_detail():
    session = FakeSession()
    svc = FakeRuntime(session).scene()

    data = await svc.detail(SID)
    scene = data["scene"]
    check_eq("载荷带站点地址", data["siteUrl"], "https://stashdb.org")
    check_eq("标题原样", scene["title"], "Trey II")
    check_eq("时长文案", scene["durationText"], "1:02:03")
    check_eq("没有发行日期给空串", scene["releaseDate"], "")
    check_eq("拍摄日期回显", scene["productionDate"], "2020-05")
    check_eq("番号回显", scene["code"], "FR-002")
    check_eq("工作室名", scene["studio"]["name"], "Fratmen.TV")
    check_eq("工作室 logo 保留", [i["id"] for i in scene["studio"]["images"]], ["img-studio"])
    check_eq("演员中文性别", scene["performers"][0]["genderLabel"], "跨性别女")
    check_eq("演员图标非空", bool(scene["performers"][0]["genderIcon"]), True)
    check_eq("演员缺 age 时给 0", scene["performers"][0]["age"], 0)
    check_eq("标签中文取自中文别名", scene["tags"][0]["zh"], "单人（男）")
    check_eq("没有中文别名时 zh 为空", scene["tags"][1]["zh"], "")
    check_eq("无 id 的标签被丢弃", len(scene["tags"]), 2)
    check_eq("无 id 的剧照被丢弃", len(scene["images"]), 1)
    check_eq("外链去掉 www", scene["urls"][0]["domain"], "example.com")
    check_eq("外链带站点名", scene["urls"][0]["site"], "Studio")
    check_eq("指纹丢弃空 hash", len(scene["fingerprints"]), 1)
    check_eq("指纹时长文案", scene["fingerprints"][0]["durationText"], "1:02:03")
    check_eq("计数字段", (scene["performerCount"], scene["tagCount"], scene["imageCount"],
                      scene["fingerprintCount"]), (1, 2, 1, 1))

    # 缓存：同 id 第二次不再打上游；refresh 绕缓存
    before = len(session.calls)
    await svc.detail(SID)
    check_eq("同 id 命中详情缓存", len(session.calls), before)
    await svc.detail(SID, refresh=True)
    check_eq("refresh=1 绕缓存", len(session.calls), before + 1)

    # 不存在 → not_found
    empty = FakeSession()
    empty.scene = None
    try:
        await FakeRuntime(empty).scene().detail(SID)
        check("场景不存在抛 not_found", False)
    except StashDBError as exc:
        check_eq("场景不存在抛 not_found", exc.code, "not_found")


async def test_local_tag_mapping():
    """zh 优先本地 Stash 映射主名；没映射才回落上游中文别名。"""
    session = FakeSession()
    index = FakeTagIndex({TAG_ID: "本地主名"})
    svc = FakeRuntime(session, tag_index=index).scene()

    data = await svc.detail(SID)
    scene = data["scene"]
    check_eq("本地映射优先于上游别名", scene["tags"][0]["zh"], "本地主名")
    check_eq("没映射的标签回落英文（空串）", scene["tags"][1]["zh"], "")
    check_eq("取映射前刷新索引一次", index.fresh_calls, 1)

    # 没有映射到的标签仍用上游中文别名兜底
    session2 = FakeSession()
    session2.scene = dict(RAW_SCENE, tags=[
        {"id": "tag-other", "name": "Solo Male", "aliases": ["单人（男）"]},
    ])
    svc2 = FakeRuntime(session2, tag_index=FakeTagIndex({TAG_ID: "本地主名"})).scene()
    scene2 = (await svc2.detail(SID))["scene"]
    check_eq("无本地映射时回落上游别名", scene2["tags"][0]["zh"], "单人（男）")

    # 索引刷新炸了也不能拖垮详情（回落上游别名）
    session3 = FakeSession()
    boom = FakeTagIndex({TAG_ID: "本地主名"})
    async def _boom():
        raise RuntimeError("stash down")
    boom.ensure_fresh = _boom
    svc3 = FakeRuntime(session3, tag_index=boom).scene()
    scene3 = (await svc3.detail(SID))["scene"]
    check_eq("本地索引失败时详情照出", scene3["title"], "Trey II")
    check_eq("本地索引失败时回落上游别名", scene3["tags"][0]["zh"], "单人（男）")


async def test_api():
    session = FakeSession()
    runtime = FakeRuntime(session)

    resp = await api_scene.scene_detail(make_request(runtime, {"sid": "not-a-uuid"}))
    check_eq("非法场景 id 回 400", getattr(resp, "status_code", None), 400)
    check_eq("非法场景 id 错误码", json.loads(resp.body)["error"], "bad_request")

    resp = await api_scene.scene_detail(make_request(runtime, {"sid": SID}))
    check_eq("端点回场景载荷", resp["scene"]["id"], SID)

    resp = await api_scene.scene_detail(make_request(runtime, {"sid": SID}, query="refresh=1"))
    check_eq("refresh 透传后仍返回场景", resp["scene"]["title"], "Trey II")

    empty = FakeSession()
    empty.scene = None
    resp = await api_scene.scene_detail(make_request(FakeRuntime(empty), {"sid": SID}))
    check_eq("场景不存在回 404", getattr(resp, "status_code", None), 404)
    check_eq("场景不存在错误码", json.loads(resp.body)["error"], "not_found")

    paths = {getattr(route, "path", "") for route in api_scene.router.routes}
    check("场景端点已注册", "/scene/{sid}" in paths)


async def main():
    test_queries()
    test_duration()
    await test_detail()
    await test_local_tag_mapping()
    await test_api()

    print()
    if _FAIL:
        for item in _FAILURES:
            print("  ✗ " + item)
        print(f"FAIL {_PASS}/{_PASS + _FAIL}")
        return 1
    print(f"OK {_PASS}/{_PASS}")
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
