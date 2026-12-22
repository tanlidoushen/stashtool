#!/usr/bin/env python3
"""门禁：在库索引（docs/90 §7.6，B5）。

不联网、不依赖真实 Stash：用假 stash 客户端返回一组含 `stash_ids` 的场景，
断言映射口径、解析、TTL/单飞、失败保留旧索引、播放地址拼接与两个端点的形状。

跑法：`python3 scripts/verify_stashdb_local.py`，全过输出 `OK n/n` 且退出码 0。
"""
from __future__ import annotations

import asyncio
import json
import logging
import sys
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from starlette.requests import Request  # noqa: E402

from stashtool.emby import public_filter  # noqa: E402
from stashtool.stashdb import api_local  # noqa: E402
from stashtool.stashdb.local_index import SceneIndex  # noqa: E402
from verify_harness import FakeSettings  # noqa: E402

# 本脚本故意制造刷新失败（断言「保留旧索引」），日志噪声压掉，只看断言结果
logging.getLogger("stashtool").setLevel(logging.CRITICAL)

# ---------------------------------------------------------------- 假件


SCENES = [
    # stashdb 映射 + 另一家 stash-box（后者必须被忽略）
    {"id": "101", "stash_ids": [
        {"endpoint": "https://stashdb.org", "stash_id": "s-1"},
        {"endpoint": "https://fansdb.cc", "stash_id": "f-1"},
    ]},
    # endpoint 带路径（实例地址可能写成 /graphql）
    {"id": "102", "stash_ids": [{"endpoint": "https://stashdb.org/graphql", "stash_id": "s-2"}]},
    # 完全没有映射
    {"id": "103", "stash_ids": []},
    # 非 stashdb endpoint 上出现同一个 stashdb id：不能覆盖真实映射
    {"id": "104", "stash_ids": [{"endpoint": "https://fansdb.cc", "stash_id": "s-1"}]},
    # 空 stash_id：跳过
    {"id": "105", "stash_ids": [{"endpoint": "https://stashdb.org", "stash_id": ""}]},
    # 重复映射：先出现的 101 胜出
    {"id": "106", "stash_ids": [{"endpoint": "https://stashdb.org", "stash_id": "s-1"}]},
    # endpoint 大小写不同也算 stashdb
    {"id": "107", "stash_ids": [{"endpoint": "https://STASHDB.ORG", "stash_id": "s-9"}]},
    # 缺 stash_ids 键：不能崩
    {"id": "108", "stash_ids": None},
]

EXPECTED = {"s-1": "101", "s-2": "102", "s-9": "107"}


class FakeStash:
    """假本地 Stash：记录调用次数与查询那一刻公共模式是否生效。"""

    def __init__(self, scenes=None):
        self.scenes = SCENES if scenes is None else scenes
        self.calls = 0
        self.public_seen = []
        self.queries = []
        self.fail = False
        self.delay = 0.0

    async def query(self, query, variables=None):
        self.calls += 1
        self.queries.append(query)
        self.public_seen.append(public_filter.is_public_request())
        if self.delay:
            await asyncio.sleep(self.delay)
        if self.fail:
            raise RuntimeError("stash 挂了（假）")
        return {"findScenes": {"scenes": list(self.scenes)}}


class FakeRuntime:
    def __init__(self, settings, stash=None):
        self.settings = settings
        self._local = SceneIndex(self, stash)

    def local(self):
        return self._local


def settings(**override):
    base = {
        "ADMIN_AUTH_ENABLED": False,
        "STASHDB_LOCAL_MATCH": True,
        "STASHDB_REFRESH_MINUTES": 60,
        "STASHDB_PLAYER_URL": "",
        "STASH_URL": "http://stash.local:9998",
    }
    base.update(override)
    return FakeSettings(**base)


# ---------------------------------------------------------------- 断言器

_PASS = 0
_FAIL = 0
_FAILURES: list = []


def check(name, condition, detail=""):
    global _PASS, _FAIL
    if condition:
        _PASS += 1
    else:
        _FAIL += 1
        _FAILURES.append(f"{name}{('：' + detail) if detail else ''}")


def check_eq(name, actual, expected):
    check(name, actual == expected, f"期望 {expected!r}，实际 {actual!r}")


# ---------------------------------------------------------------- 端点假件


def make_request(app, body=None, raw_body=None, path="/admin/api/stashdb/resolve-scenes"):
    payload = raw_body
    if payload is None and body is not None:
        payload = json.dumps(body).encode()
    payload = payload or b""
    used = {"read": False}

    async def receive():
        if used["read"]:
            return {"type": "http.disconnect"}
        used["read"] = True
        return {"type": "http.request", "body": payload, "more_body": False}

    scope = {
        "type": "http", "http_version": "1.1", "method": "POST",
        "path": path, "raw_path": path.encode(), "query_string": b"",
        "headers": [], "app": app, "root_path": "", "scheme": "http",
        "server": ("stash.local", 80), "client": ("127.0.0.1", 12345),
    }
    return Request(scope, receive=receive)


def make_app(stash, **override):
    cfg = settings(**override)
    runtime = FakeRuntime(cfg, stash)
    app = SimpleNamespace(state=SimpleNamespace(
        settings=cfg, stash=stash, stashdb=runtime))
    return app, runtime


# ---------------------------------------------------------------- 索引行为


async def test_index():
    cfg = settings()
    stash = FakeStash()
    index = SceneIndex(FakeRuntime(cfg))
    check_eq("未注入 stash 前 ensure_fresh 返回 False", await index.ensure_fresh(), False)

    index.set_stash(stash)
    check_eq("首次 ensure_fresh 成功", await index.ensure_fresh(), True)
    check_eq("映射条数（只认 stashdb.org）", index.count(), 3)
    check_eq("非 stashdb endpoint 未进入映射", index.resolve("f-1"), None)
    check_eq("查询走全量口径", "per_page: -1" in stash.queries[-1], True)
    check_eq("查询带 stash_ids", "stash_ids" in stash.queries[-1], True)

    check_eq("命中 s-1", index.resolve("s-1"), "101")
    check_eq("命中 s-2（endpoint 带路径）", index.resolve("s-2"), "102")
    check_eq("命中 s-9（endpoint 大小写）", index.resolve("s-9"), "107")
    check_eq("重复映射先到先得", index.resolve("s-1"), "101")
    check_eq("未命中返回 None", index.resolve("nope"), None)
    check_eq("空 id 返回 None", index.resolve(""), None)
    check_eq("None 返回 None", index.resolve(None), None)

    # TTL 内不重复拉取
    before = stash.calls
    for _ in range(5):
        await index.ensure_fresh()
    check_eq("TTL 内不重复拉取", stash.calls, before)

    # 过期后重拉
    index._last_at -= 61 * 60
    await index.ensure_fresh()
    check_eq("TTL 过期后重拉一次", stash.calls, before + 1)

    # 单飞：并发 8 个请求只拉一次
    index.invalidate()
    check_eq("invalidate 后 count 归零", index.count(), 0)
    stash.delay = 0.05
    before = stash.calls
    await asyncio.gather(*[index.ensure_fresh() for _ in range(8)])
    check_eq("单飞：并发只拉一次", stash.calls, before + 1)
    stash.delay = 0.0
    check_eq("单飞后索引可用", index.count(), 3)

    # force_refresh 忽略 TTL
    before = stash.calls
    count = await index.force_refresh()
    check_eq("force_refresh 返回映射条数", count, 3)
    check_eq("force_refresh 忽略 TTL 重建", stash.calls, before + 1)

    # 公共模式：查询必须在 public_bypass 上下文里发出
    token = public_filter._PUBLIC_CTX.set(True)
    try:
        await index.force_refresh()
        check_eq("公共模式开着时索引查询仍走全量", stash.public_seen[-1], False)
        check_eq("查询后公共模式上下文已复原", public_filter.is_public_request(), True)
    finally:
        public_filter._PUBLIC_CTX.reset(token)

    # 失败保留旧索引
    stash.fail = True
    index._last_at -= 61 * 60
    before = stash.calls
    available = await index.ensure_fresh()
    check_eq("刷新失败不抛出且仍可用旧索引", available, True)
    check_eq("失败后仍尝试了一次", stash.calls, before + 1)
    check_eq("失败后旧映射仍在", index.resolve("s-1"), "101")
    check_eq("失败后冷却期内不再重试", await index.ensure_fresh(), True)
    check_eq("冷却期内没有第二次请求", stash.calls, before + 1)
    stash.fail = False
    index._retry_at = 0
    index._last_at -= 61 * 60
    await index.ensure_fresh()
    check_eq("冷却结束后恢复刷新", index.count(), 3)

    # 从未成功 + 失败 → False（端点据此报 unavailable）
    dead_stash = FakeStash()
    dead_stash.fail = True
    bad = SceneIndex(FakeRuntime(settings()), dead_stash)
    check_eq("从未成功且失败时返回 False", await bad.ensure_fresh(), False)


async def test_config():
    # LOCAL_MATCH 关掉：resolve 一律 None，且不去打本地库
    stash = FakeStash()
    off = SceneIndex(FakeRuntime(settings(STASHDB_LOCAL_MATCH=False)), stash)
    check_eq("关闭时 ensure_fresh 不拉取", await off.ensure_fresh(), False)
    check_eq("关闭时没有发起查询", stash.calls, 0)
    check_eq("关闭时 resolve 一律 None", off.resolve("s-1"), None)

    # 播放地址：player_url 优先，去尾斜杠
    on = SceneIndex(FakeRuntime(settings(STASHDB_PLAYER_URL="https://play.example/")),
                    FakeStash())
    check_eq("play_url 用 PLAYER_URL 拼接",
             on.play_url("101"), "https://play.example/scenes/101")
    fallback = SceneIndex(FakeRuntime(settings()), FakeStash())
    check_eq("play_url 回落 STASH_URL",
             fallback.play_url("101"), "http://stash.local:9998/scenes/101")
    blank = SceneIndex(FakeRuntime(settings(STASH_URL="")), FakeStash())
    check_eq("两个地址都空时 play_url 给空串", blank.play_url("101"), "")
    check_eq("play_url 空 id 给空串", on.play_url(""), "")

    weird = SceneIndex(FakeRuntime(settings(STASHDB_REFRESH_MINUTES="abc")), FakeStash())
    check_eq("非法刷新间隔回落 60 分钟", weird.refresh_minutes, 60)


# ---------------------------------------------------------------- 端点行为


async def test_api():
    stash = FakeStash()
    app, runtime = make_app(stash, STASHDB_PLAYER_URL="https://play.example")

    resp = await api_local.refresh_scenes(make_request(app))
    check_eq("refresh-scenes 返回条数", resp, {"ok": True, "count": 3})
    check_eq("refresh-scenes 后台索引已就绪", runtime.local().count(), 3)

    resp = await api_local.resolve_scenes(
        make_request(app, {"ids": ["s-1", " ", "s-1", "nope", 42]}))
    check_eq("resolve-scenes 去重并保持顺序", resp, {"results": [
        {"id": "s-1", "found": True, "localId": "101",
         "url": "https://play.example/scenes/101"},
        {"id": "nope", "found": False},
    ]})

    before = stash.calls
    resp = await api_local.resolve_scenes(make_request(app, {"ids": []}))
    check_eq("空数组回空结果", resp, {"results": []})
    check_eq("空数组不去碰索引", stash.calls, before)

    resp = await api_local.resolve_scenes(make_request(app, {}))
    check_eq("缺 ids 视作空", resp, {"results": []})

    resp = await api_local.resolve_scenes(make_request(app, raw_body=b"{not json"))
    check_eq("坏 JSON 返回 400", getattr(resp, "status_code", None), 400)

    # 播放地址为空时不给 url 字段
    plain = FakeStash()
    plain_app, _ = make_app(plain, STASHDB_PLAYER_URL="", STASH_URL="")
    resp = await api_local.resolve_scenes(make_request(plain_app, {"ids": ["s-1"]}))
    check_eq("无播放地址时不带 url", resp, {"results": [
        {"id": "s-1", "found": True, "localId": "101"}]})

    # 本地比对关闭
    off_app, _ = make_app(FakeStash(), STASHDB_LOCAL_MATCH=False)
    check_eq("关闭时 refresh-scenes 回 enabled:false",
             await api_local.refresh_scenes(make_request(off_app)), {"enabled": False})
    check_eq("关闭时 resolve-scenes 回 enabled:false",
             await api_local.resolve_scenes(make_request(off_app, {"ids": ["s-1"]})),
             {"enabled": False})

    # 索引不可用（客户端没注入）
    dead_app, _ = make_app(None)
    resp = await api_local.resolve_scenes(make_request(dead_app, {"ids": ["s-1"]}))
    check_eq("索引不可用回固定错误", resp, {"error": "scene index unavailable"})
    resp = await api_local.refresh_scenes(make_request(dead_app))
    check_eq("刷新失败回 ok:false", resp, {"ok": False, "error": "scene index unavailable"})

    paths = {getattr(route, "path", "") for route in api_local.router.routes}
    check("两个端点都已注册",
          {"/refresh-scenes", "/resolve-scenes"} <= paths, str(paths))


# ---------------------------------------------------------------- main


async def main() -> int:
    await test_index()
    await test_config()
    await test_api()
    total = _PASS + _FAIL
    if _FAIL:
        for line in _FAILURES:
            print("  ✗ " + line)
        print(f"FAIL {_PASS}/{total}")
        return 1
    print(f"OK {_PASS}/{total}")
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
