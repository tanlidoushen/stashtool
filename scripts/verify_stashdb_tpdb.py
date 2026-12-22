#!/usr/bin/env python3
"""门禁：演员页「TPDB 场景」页签（docs/90 §34，离线）。

不联网：假本地 Stash + 假 TPDB API；断言
1) `tpdb_link_of` 的取链接优先级（stash_ids 的 UUID > urls 里的主页链接；JAV 端点和带 type= 的排除）；
2) 性别映射、`normalize_per_page` 夹紧到 25；
3) 链接解析的三种「没链路」原因（not_in_stash / no_tpdb_link / stash_unavailable）；
4) 场景载荷：封面取 background.medium、站名与 TPDB 站页、时长/日期、演员链接、在库比对；
5) 缓存命中与 `refresh` 绕过、per_page 夹紧后真的发给上游；
6) 本地比对关掉时不查本地库；
7) TPDB 的 401/403 → tpdb_key_missing、5xx → upstream_failed、缺 key → tpdb_key_missing；
8) 端点：非法 UUID 400、软错误 200（tpdb_key_missing）、未映射 200 + linked:false、正常载荷透传。

跑法：`python3 scripts/verify_stashdb_tpdb.py`，全过输出 `OK n/n` 且退出码 0。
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

from stashtool.stashdb import api_performer, tpdb  # noqa: E402
from stashtool.stashdb.api_assets import router as api_assets_router  # noqa: E402
from stashtool.stashdb.api_assets import tpdb_image_url  # noqa: E402
from stashtool.stashdb.client import StashDBError  # noqa: E402
from stashtool.stashdb.tpdb import TpdbService  # noqa: E402

logging.getLogger("stashtool").setLevel(logging.CRITICAL)

# `install_api()` 会把 `tpdb._api_json` 换掉，测错误映射时要拿回真函数
REAL_API_JSON = tpdb._api_json

PID = "01a02373-4d56-7a77-bc6d-590a126737a8"
STASH_PID = "6049"
TPDB_UUID = "0a958c86-ffbf-42cd-9e61-ffa421702fe7"
SCENE_A = "6b597a4c-3ed5-4a2c-b37b-b29c56d5364d"
SCENE_B = "adb614a0-bcdb-4a88-a145-469f1b6f85a3"
LOCAL_B = "28117"

PERFORMER_ROW = {
    "id": STASH_PID,
    "name": "Cherry Kiss Ls",
    "scene_count": 9,
    "urls": ["https://www.analvids.com/model/319211/cherry_kiss_ls"],
    "stash_ids": [
        {"endpoint": "https://stashdb.org/graphql", "stash_id": PID},
        {"endpoint": "https://theporndb.net/graphql", "stash_id": TPDB_UUID},
    ],
}

API_PAYLOAD = {
    "data": [
        {
            "id": SCENE_A,
            "title": "Two Big Dicks Destroying The Delicious Ass",
            "date": "2026-12-10T00:00:00.000000Z",
            "duration": 3467,
            "slug": "lancelotstylesevolution-two-big-dicks",
            "background": {"full": "https://cdn/bg-full.jpg", "large": "https://cdn/bg-large.jpg",
                           "medium": "https://cdn/bg-medium.jpg", "small": "https://cdn/bg-small.jpg"},
            "posters": {"full": "https://cdn/p-full.jpg", "medium": "https://cdn/p-medium.jpg"},
            "site": {"uuid": "site-a", "name": "Lancelot Styles evolution",
                     "short_name": "lancelotstylesevolution",
                     "url": "https://www.analvids.com/studios/lancelotstylesevolution"},
            "tags": [{"id": 70, "uuid": "tag-anal", "name": "Anal"},
                     {"id": 66, "uuid": "tag-gangbang", "name": "Gangbang"}],
            "performers": [
                {"id": "p-1", "name": "Axel Fox", "slug": "4344-axel-fox", "extra": {"gender": None}},
                {"id": "p-2", "name": "Cherry Kiss Ls", "slug": "4344-cherry-kiss-ls",
                 "extra": {"gender": "Female"}},
            ],
        },
        {
            "id": SCENE_B,
            "title": "The Petite And Sexy Cherry Kiss Ls",
            "date": "2026-09-01",
            "duration": "3125",
            "slug": "",
            "background": {},
            "posters": {},
            "image": "https://cdn/legacy-image.jpg",
            "site": {},
            "performers": [{"id": "p-3", "name": "Lancelot", "extra": {"gender": "Male"}}],
        },
    ],
    "links": {},
    "meta": {"current_page": 1, "last_page": 4, "per_page": 24, "total": 87},
}


# ---------------------------------------------------------------- 假件

class FakeSettings:
    def __init__(self, **values):
        self.values = {"STASHDB_LOCAL_MATCH": True, "STASHDB_PLAYER_URL": "http://stash.local",
                       "STASH_URL": "http://sjp.local:9999", **values}

    def get(self, key, default=None):
        return self.values.get(key, default)


class FakeStash:
    """只认两条查询：findPerformers（按 stash_id 反查演员）/ findScenes（TPDB 本地索引）。"""

    def __init__(self, performer=PERFORMER_ROW, local=None, fail=False):
        self.performer = performer
        self.local = local if local is not None else {SCENE_B: LOCAL_B}
        self.fail = fail
        self.calls = []

    async def query(self, query, variables=None):
        self.calls.append((query, variables or {}))
        if self.fail:
            raise RuntimeError("stash down")
        if "findPerformers" in query:
            rows = [self.performer] if self.performer else []
            return {"findPerformers": {"performers": rows}}
        if "findScenes" in query:
            scenes = []
            for tpdb_uuid, local_id in self.local.items():
                scenes.append({"id": str(local_id),
                               "stash_ids": [{"endpoint": "https://theporndb.net/graphql",
                                              "stash_id": tpdb_uuid}]})
            return {"findScenes": {"scenes": scenes}}
        raise AssertionError(f"未预期的查询：{query[:60]}")

    def count(self, needle):
        return sum(1 for query, _ in self.calls if needle in query)


class FakeRuntime:
    def __init__(self, service):
        self.settings = service.settings
        self._service = service

    def tpdb(self):
        return self._service


class FakeResponse:
    def __init__(self, status_code=200, payload=None, text=""):
        self.status_code = status_code
        self._payload = payload
        self.text = text or json.dumps(payload or {})

    def json(self):
        if self._payload is None:
            raise ValueError("not json")
        return self._payload


class FakeHttp:
    def __init__(self, response):
        self.response = response
        self.is_closed = False
        self.paths = []

    async def get(self, url):
        self.paths.append(url)
        return self.response

    async def aclose(self):
        self.closed = True


def make_service(settings=None, stash=None):
    runtime = SimpleNamespace(settings=settings or FakeSettings())
    service = TpdbService(runtime)
    service.set_stash(stash if stash is not None else FakeStash())
    return service


def install_api(payload=None, calls=None, error=None):
    """替换 TPDB 的 HTTP 层，并记下请求路径。

    `payload` 可以是单份 JSON，也可以是「按页码给 JSON」的函数：`f(page)->payload`。
    """
    async def fake(path, settings, key):
        if calls is not None:
            calls.append({"path": path, "key": key})
        if error is not None:
            raise error
        if callable(payload):
            page = int(path.rsplit("page=", 1)[-1]) if "page=" in path else 1
            return payload(page)
        return payload if payload is not None else API_PAYLOAD
    tpdb._api_json = fake


def install_key(key="secret-key"):
    from stashtool.scrape import sources
    async def fake_boxes(stash, force=False):
        return {"https://theporndb.net/graphql": key} if key else {}
    sources.stash_boxes = fake_boxes


# ---------------------------------------------------------------- 断言器

RESULTS = {"pass": 0, "fail": 0}


def check(name, condition, detail=""):
    if condition:
        RESULTS["pass"] += 1
        return True
    RESULTS["fail"] += 1
    print(f"FAIL  {name}" + (f"  [{detail}]" if detail else ""))
    return False


def check_eq(name, actual, expected):
    return check(name, actual == expected, f"actual={actual!r} expected={expected!r}")


# ---------------------------------------------------------------- 纯函数

def test_helpers():
    box = {"stash_ids": [{"endpoint": "https://stashdb.org/graphql", "stash_id": PID},
                         {"endpoint": "https://theporndb.net/graphql?type=JAV", "stash_id": "jav-id"},
                         {"endpoint": "https://theporndb.net/graphql", "stash_id": TPDB_UUID}],
           "urls": ["https://theporndb.net/performers/cherry-kiss-ls"]}
    check_eq("优先 stash_ids 的 UUID（跳过 JAV 端点）", tpdb.tpdb_link_of(box),
             {"kind": "stash_id", "id": TPDB_UUID,
              "url": f"https://theporndb.net/performers/{TPDB_UUID}"})

    check_eq("只有 urls 时取主页 slug", tpdb.tpdb_link_of({"urls": ["https://theporndb.net/performers/aaron-rock"]}),
             {"kind": "url", "id": "aaron-rock", "url": "https://theporndb.net/performers/aaron-rock"})
    check_eq("urls 是 dict 形状也认",
             tpdb.tpdb_link_of({"urls": [{"url": "https://www.theporndb.net/performers/x-1?tab=scenes"}]})["id"],
             "x-1")
    check_eq("没有 theporndb 链接给 None",
             tpdb.tpdb_link_of({"urls": ["https://www.iafd.com/person.rme/perfid=x"], "stash_ids": [
                 {"endpoint": "https://stashdb.org/graphql", "stash_id": PID}]}), None)
    check_eq("只认 performers 路径（别的站页不算）",
             tpdb.tpdb_link_of({"urls": ["https://theporndb.net/sites/foo"]}), None)

    check_eq("性别 Female", tpdb.performer_gender({"extra": {"gender": "Female"}}), "FEMALE")
    check_eq("性别 trans female", tpdb.performer_gender({"extra": {"gender": "Trans Female"}}),
             "TRANSGENDER_FEMALE")
    check_eq("性别 顶层 gender 兜底", tpdb.performer_gender({"gender": "Male"}), "MALE")
    check_eq("性别 认不出给空串", tpdb.performer_gender({"extra": {"gender": "??"}}), "")

    check_eq("per_page 默认 24", tpdb.normalize_per_page(None), 24)
    check_eq("per_page 夹紧到 25", tpdb.normalize_per_page(200), 25)
    check_eq("per_page 非法回默认", tpdb.normalize_per_page("x"), 24)
    check_eq("封面取 background.medium（优先 medium）",
             tpdb._image_url(API_PAYLOAD["data"][0]["background"], "medium", "large"), "https://cdn/bg-medium.jpg")
    check_eq("封面 字符串直链原样返回", tpdb._image_url("https://cdn/x.jpg", "medium"), "https://cdn/x.jpg")
    check_eq("封面 空 dict 给空串", tpdb._image_url({}, "medium"), "")

    # 封面代取：只放行 https + *.theporndb.net（这是个「代取任意 URL」的口子）
    check_eq("图床白名单 放行 cdn", tpdb_image_url("https://cdn.theporndb.net/a.jpg"),
             "https://cdn.theporndb.net/a.jpg")
    check_eq("图床白名单 放行 thumb", tpdb_image_url("https://thumb.theporndb.net/x/y.jpg"),
             "https://thumb.theporndb.net/x/y.jpg")
    check_eq("图床白名单 拦外站", tpdb_image_url("https://evil.example.com/a.jpg"), "")
    check_eq("图床白名单 拦 http", tpdb_image_url("http://cdn.theporndb.net/a.jpg"), "")
    check_eq("图床白名单 拦伪装域名", tpdb_image_url("https://theporndb.net.evil.com/a.jpg"), "")
    check_eq("图床白名单 空值", tpdb_image_url(None), "")


# ---------------------------------------------------------------- 链接解析

async def test_link():
    install_key()
    service = make_service()
    info = await service.link(PID)
    check_eq("链接解析命中", (info.get("found"), info.get("kind"), info.get("id")),
             (True, "stash_id", TPDB_UUID))
    check_eq("带上本地演员", info.get("stashPerformer"),
             {"id": STASH_PID, "name": "Cherry Kiss Ls", "sceneCount": 9})

    row = dict(PERFORMER_ROW, stash_ids=[{"endpoint": "https://stashdb.org/graphql", "stash_id": PID}],
               urls=["https://theporndb.net/performers/cherry-kiss-ls"])
    info = await make_service(stash=FakeStash(performer=row)).link(PID)
    check_eq("退到 urls 里的主页链接", (info.get("found"), info.get("kind"), info.get("id")),
             (True, "url", "cherry-kiss-ls"))

    row = dict(PERFORMER_ROW, stash_ids=[{"endpoint": "https://stashdb.org/graphql", "stash_id": PID}],
               urls=[])
    info = await make_service(stash=FakeStash(performer=row)).link(PID)
    check_eq("没有 TPDB 链接 → no_tpdb_link", (info.get("found"), info.get("reason")),
             (False, "no_tpdb_link"))
    check_eq("no_tpdb_link 仍带本地演员", info.get("stashPerformer", {}).get("id"), STASH_PID)
    check("no_tpdb_link 有人话提示", "刮削" in str(info.get("detail")))

    info = await make_service(stash=FakeStash(performer=None)).link(PID)
    check_eq("本地库没这个演员 → not_in_stash", (info.get("found"), info.get("reason")),
             (False, "not_in_stash"))

    service = make_service()
    service.set_stash(None)
    info = await service.link(PID)
    check_eq("没有 Stash 客户端 → stash_unavailable", info.get("reason"), "stash_unavailable")

    lookup = await make_service(stash=FakeStash()).link(PID)
    check("查询按 stash_id 反查（省略 endpoint）", lookup.get("found") is True)


# ---------------------------------------------------------------- 场景载荷

async def test_scenes():
    install_key()
    calls = []
    install_api(calls=calls)
    stash = FakeStash()
    service = make_service(stash=stash)
    data = await service.scenes(PID, 1, 24)

    check_eq("linked", data.get("linked"), True)
    check_eq("条数取 meta.total", data.get("count"), 87)
    check_eq("总页数取 meta.last_page", data.get("pages"), 4)
    check_eq("分页回显", (data.get("page"), data.get("perPage")), (1, 24))
    check_eq("链接原样带回", data.get("link", {}).get("url"),
             f"https://theporndb.net/performers/{TPDB_UUID}")

    first, second = data["scenes"]
    check_eq("场景 url 用 slug", first["url"],
             "https://theporndb.net/scenes/lancelotstylesevolution-two-big-dicks")
    check_eq("缩略图取 background.medium", first["thumbnail"], "https://cdn/bg-medium.jpg")
    check_eq("海报取 posters.medium", first["poster"], "https://cdn/p-medium.jpg")
    check_eq("日期截到 10 位", first["date"], "2026-12-10")
    check_eq("时长转整数", first["duration"], 3467)
    check_eq("站名 + TPDB 站页", (first["site"]["name"], first["site"]["tpdbUrl"]),
             ("Lancelot Styles evolution", "https://theporndb.net/sites/lancelotstylesevolution"))
    check_eq("演员带性别与 TPDB 主页", [(p["name"], p["gender"], p["url"]) for p in first["performers"]],
             [("Axel Fox", "", "https://theporndb.net/performers/4344-axel-fox"),
              ("Cherry Kiss Ls", "FEMALE", "https://theporndb.net/performers/4344-cherry-kiss-ls")])

    check_eq("在库命中带本地 id 与播放地址", second["local"],
             {"id": LOCAL_B, "url": f"http://stash.local/scenes/{LOCAL_B}"})
    check_eq("没命中的场景 local 是 None", first["local"], None)
    check_eq("没有 slug 时 url 给空串（不拼坏链接）", second["url"], "")
    check_eq("background 缺失退回 image 直链", second["thumbnail"], "https://cdn/legacy-image.jpg")
    check_eq("duration 是字符串也能收", second["duration"], 3125)

    check_eq("上游请求带 per_page/page", calls[-1]["path"],
             f"/performers/{TPDB_UUID}/scenes?per_page=24&page=1")
    check_eq("API Key 从 Stash 的 stash-box 取", calls[-1]["key"], "secret-key")

    # 缓存：同一页第二次不再打上游
    before = len(calls)
    await service.scenes(PID, 1, 24)
    check_eq("5 分钟内命中缓存不打上游", len(calls), before)
    await service.scenes(PID, 1, 24, refresh=True)
    check_eq("refresh=1 绕过缓存", len(calls), before + 1)

    # per_page 夹紧后真的发给上游
    await service.scenes(PID, 2, 999, refresh=True)
    check_eq("per_page 超上限按 25 发", calls[-1]["path"],
             f"/performers/{TPDB_UUID}/scenes?per_page=25&page=2")

    # 本地比对关掉：不查本地库、也没有 local 字段
    off_stash = FakeStash()
    service_off = make_service(settings=FakeSettings(STASHDB_LOCAL_MATCH=False), stash=off_stash)
    data_off = await service_off.scenes(PID, 1, 24)
    check_eq("本地比对关掉时 local 全空", [row["local"] for row in data_off["scenes"]], [None, None])
    check_eq("本地比对关掉时不查本地库", off_stash.count("findScenes"), 0)

    # 播放地址：STASHDB_PLAYER_URL 空时回落 STASH_URL
    fallback = make_service(settings=FakeSettings(STASHDB_PLAYER_URL="", STASH_URL="http://stash2:9999"),
                            stash=FakeStash())
    check_eq("播放地址回落 STASH_URL", fallback._play_url("7"), "http://stash2:9999/scenes/7")

    # 本地库查询失败只是没有在库角标
    broken = FakeStash(fail=True)
    service_broken = make_service(stash=broken)
    service_broken._stash = broken
    try:
        got = await service_broken._local_index()
        check("本地库失败不抛（空索引）", got == {}, repr(got))
    except Exception as exc:  # noqa: BLE001
        check("本地库失败不抛（空索引）", False, repr(exc))


# ---------------------------------------------------------------- 上游错误

async def test_upstream_errors():
    install_key()
    # 缺 key
    install_key(key="")
    service = make_service()
    try:
        await service.scenes(PID, 1, 24)
        check("缺 key 抛 tpdb_key_missing", False)
    except StashDBError as exc:
        check_eq("缺 key 抛 tpdb_key_missing", exc.code, "tpdb_key_missing")
        check("缺 key 的提示指向 Stash 设置", "stash-box" in exc.detail)

    # 401/403 / 500 / 非 JSON：直接打 `_api_json`
    install_key()
    async def run(status, payload=None, text=""):
        tpdb._client = FakeHttp(FakeResponse(status, payload, text))
        tpdb._client_key = ("secret-key", "", True)
        try:
            await REAL_API_JSON("/performers/x", FakeSettings(), "secret-key")
            return None
        except StashDBError as exc:
            return exc

    exc = await run(403)
    check_eq("403 → tpdb_key_missing", getattr(exc, "code", None), "tpdb_key_missing")
    exc = await run(500, {"message": "boom"})
    check_eq("500 → upstream_failed", getattr(exc, "code", None), "upstream_failed")
    exc = await run(200, None, "<html>captcha</html>")
    check_eq("非 JSON → upstream_failed", getattr(exc, "code", None), "upstream_failed")
    exc = await run(200, {"message": "unauthenticated"})
    check_eq("只有 message 没有 data → upstream_failed", getattr(exc, "code", None), "upstream_failed")
    tpdb._client = None
    tpdb._client_key = ()


# ---------------------------------------------------------------- 端点

def make_request(runtime, path_params=None, query="", stash=None):
    app = SimpleNamespace(state=SimpleNamespace(
        settings=SimpleNamespace(get=lambda key: False), stashdb=runtime,
        stash=stash if stash is not None else FakeStash()))
    scope = {
        "type": "http", "http_version": "1.1", "method": "GET",
        "path": "/admin/api/stashdb/performer", "raw_path": b"/admin/api/stashdb/performer",
        "query_string": query.encode(), "headers": [], "app": app, "root_path": "",
        "scheme": "http", "server": ("127.0.0.1", 80), "client": ("127.0.0.1", 1),
        "path_params": path_params or {},
    }
    return Request(scope)


async def test_api():
    install_key()
    install_api()
    service = make_service()
    runtime = FakeRuntime(service)

    resp = await api_performer.performer_tpdb(make_request(runtime, {"pid": "not-a-uuid"}))
    check_eq("非法演员 id 回 400", getattr(resp, "status_code", None), 400)
    check_eq("非法演员 id 错误码", json.loads(resp.body)["error"], "bad_request")

    calls = []
    install_api(calls=calls)
    resp = await api_performer.performer_tpdb(make_request(runtime, {"pid": PID}, query="page=1&per_page=12"))
    check_eq("端点透传场景载荷", (resp.get("linked"), resp.get("count")), (True, 87))
    check_eq("端点把 per_page 透传给上游", calls[-1]["path"],
             f"/performers/{TPDB_UUID}/scenes?per_page=12&page=1")

    # 未映射：200 + linked:false（不是错误）
    unmapped = FakeRuntime(make_service())
    resp = await api_performer.performer_tpdb(
        make_request(unmapped, {"pid": PID}, stash=FakeStash(performer=None)))
    check_eq("未映射回 200", getattr(resp, "status_code", None), None)
    check_eq("未映射回 linked:false", resp.get("linked"), False)
    check_eq("未映射带原因", resp.get("reason"), "not_in_stash")

    # 缺 key：200 + 软错误（前端显示提示而不是 0 条）
    install_key(key="")
    soft = FakeRuntime(make_service())
    resp = await api_performer.performer_tpdb(make_request(soft, {"pid": PID}))
    check_eq("缺 key 回 200", getattr(resp, "status_code", None), 200)
    check_eq("缺 key 回软错误码", json.loads(resp.body)["error"], "tpdb_key_missing")

    # 上游炸：502
    install_key()
    install_api(error=StashDBError("upstream_failed", "TPDB API 500"))
    broken = FakeRuntime(make_service())
    resp = await api_performer.performer_tpdb(make_request(broken, {"pid": PID}))
    check_eq("上游失败回 502", getattr(resp, "status_code", None), 502)
    check_eq("上游失败错误码", json.loads(resp.body)["error"], "upstream_failed")

    # 参数白名单（先把上游换回正常假件：上面「上游炸」那段装的是错误桩）
    install_api()
    for query, label in (("sort=bogus", "sort"), ("dir=up", "dir"), ("local=maybe", "local"),
                         ("tagmod=BOGUS", "tagmod")):
        resp = await api_performer.performer_tpdb(make_request(runtime, {"pid": PID}, query=query))
        check_eq(f"非法 {label} 回 400", getattr(resp, "status_code", None), 400)

    resp = await api_performer.performer_tpdb(
        make_request(runtime, {"pid": PID}, query="q=x&sort=duration&dir=ASC&local=only&tagmod=ANY"))
    check_eq("合法参数透传（任一 → OR）", (resp.get("linked"), resp.get("filtered")), (True, True))

    paths = {getattr(route, "path", "") for route in api_performer.router.routes}
    check("新端点已注册",
          {"/performer/{pid}/tpdb", "/performer/{pid}/tpdb/facets"} <= paths, str(paths))




# ---------------------------------------------------------------- 筛选 / 搜索 / 排序（全量路径）

ALL_ROWS = [
    {"id": "s1", "title": "Anal Cream Pie", "date": "2026-12-10", "duration": 3000,
     "site": {"uuid": "site-a", "name": "Site A", "short_name": "sitea"},
     "tags": [{"uuid": "tag-anal", "name": "Anal"}],
     "performers": [{"id": "p1", "name": "Alice", "slug": "alice", "extra": {"gender": "Female"}}]},
    {"id": "s2", "title": "Casting Couch", "date": "2026-09-01", "duration": 1200,
     "site": {"uuid": "site-b", "name": "Site B", "short_name": "siteb"},
     "tags": [{"uuid": "tag-anal", "name": "Anal"}, {"uuid": "tag-bb", "name": "Gangbang"}],
     "performers": [{"id": "p2", "name": "Bob", "slug": "bob", "extra": {"gender": "Male"}}]},
    {"id": "s3", "title": "Zebra Anal", "date": "2026-06-15", "duration": 7200,
     "site": {"uuid": "site-a", "name": "Site A", "short_name": "sitea"},
     "tags": [{"uuid": "tag-bb", "name": "Gangbang"}],
     "performers": [{"id": "p3", "name": "Cara", "slug": "cara", "extra": {"gender": None}}]},
]


def test_filter_helpers():
    check_eq("_date_key 年", tpdb._date_key("2026"), 20260101)
    check_eq("_date_key 年月", tpdb._date_key("2026-09"), 20260901)
    check_eq("_date_key 年月日", tpdb._date_key("2026-09-01"), 20260901)
    check_eq("_date_key 8 位数字", tpdb._date_key("20261210"), 20261210)
    check_eq("_date_key 空值", tpdb._date_key(None), 0)
    check_eq("_csv_ids 去空去重", tpdb._csv_ids("a, b ,a,,c"), ["a", "b", "c"])
    check_eq("_csv_ids 上限", len(tpdb._csv_ids(",".join(str(i) for i in range(80)))), 50)

    facets = tpdb.facet_items(ALL_ROWS)
    check_eq("facets 站点计数", [(s["name"], s["count"]) for s in facets["sites"]],
             [("Site A", 2), ("Site B", 1)])
    check_eq("facets 标签计数", [(t["name"], t["count"]) for t in facets["tags"]],
             [("Anal", 2), ("Gangbang", 2)])
    check_eq("facets 总数", facets["total"], 3)

    rows = tpdb.TpdbService.__new__(tpdb.TpdbService)
    check_eq("搜索命中标题", [r["id"] for r in tpdb.TpdbService._filter_rows(
        rows, ALL_ROWS, "casting", [], [], "ALL", 0, 0)], ["s2"])
    check_eq("搜索命中演员名", [r["id"] for r in tpdb.TpdbService._filter_rows(
        rows, ALL_ROWS, "cara", [], [], "ALL", 0, 0)], ["s3"])
    check_eq("搜索命中标签名", [r["id"] for r in tpdb.TpdbService._filter_rows(
        rows, ALL_ROWS, "gangbang", [], [], "ALL", 0, 0)], ["s2", "s3"])
    check_eq("站点筛选（uuid）", [r["id"] for r in tpdb.TpdbService._filter_rows(
        rows, ALL_ROWS, "", ["site-a"], [], "ALL", 0, 0)], ["s1", "s3"])
    check_eq("站点筛选（short_name 也认）", [r["id"] for r in tpdb.TpdbService._filter_rows(
        rows, ALL_ROWS, "", ["siteb"], [], "ALL", 0, 0)], ["s2"])
    check_eq("标签全部包含", [r["id"] for r in tpdb.TpdbService._filter_rows(
        rows, ALL_ROWS, "", [], ["tag-anal", "tag-bb"], "ALL", 0, 0)], ["s2"])
    check_eq("标签任一", [r["id"] for r in tpdb.TpdbService._filter_rows(
        rows, ALL_ROWS, "", [], ["tag-bb"], "OR", 0, 0)], ["s2", "s3"])
    check_eq("标签排除", [r["id"] for r in tpdb.TpdbService._filter_rows(
        rows, ALL_ROWS, "", [], ["tag-anal"], "EXCLUDE", 0, 0)], ["s3"])
    check_eq("日期区间", [r["id"] for r in tpdb.TpdbService._filter_rows(
        rows, ALL_ROWS, "", [], [], "ALL", 20260901, 20261231)], ["s1", "s2"])


def test_sort_helpers():
    by = lambda sort, direction="DESC": [r["id"] for r in tpdb.TpdbService._sort_rows(
        None, ALL_ROWS, sort, direction)]
    check_eq("默认排序 = 上游顺序（DESC）", by("default"), ["s1", "s2", "s3"])
    check_eq("默认排序方向可翻", by("default", "ASC"), ["s3", "s2", "s1"])
    check_eq("按日期 DESC", by("date"), ["s1", "s2", "s3"])
    check_eq("按日期 ASC", by("date", "ASC"), ["s3", "s2", "s1"])
    check_eq("按时长 DESC", by("duration"), ["s3", "s1", "s2"])
    check_eq("按时长 ASC", by("duration", "ASC"), ["s2", "s1", "s3"])
    check_eq("按标题 ASC（忽略大小写）", by("title", "ASC"), ["s1", "s2", "s3"])
    check_eq("按标题 DESC", by("title", "DESC"), ["s3", "s2", "s1"])

    # 缺值恒末尾：TPDB 上有些场景 duration 是 null
    rows = ALL_ROWS + [{"id": "s0", "title": "No Duration", "date": "", "duration": None,
                        "site": {}, "tags": [], "performers": []}]
    asc = [r["id"] for r in tpdb.TpdbService._sort_rows(None, rows, "duration", "ASC")]
    desc = [r["id"] for r in tpdb.TpdbService._sort_rows(None, rows, "duration", "DESC")]
    check_eq("时长缺失恒排末尾（ASC）", asc[-1], "s0")
    check_eq("时长缺失恒排末尾（DESC）", desc[-1], "s0")
    check_eq("时长 ASC 已知值在前", asc[:3], ["s2", "s1", "s3"])
    check_eq("日期缺失恒排末尾", [r["id"] for r in tpdb.TpdbService._sort_rows(
        None, rows, "date", "DESC")][-1], "s0")


async def test_full_path():
    """带条件走全量：翻页、过滤、在库、候选项、以及「不带条件仍走上游分页」。"""
    install_key()

    def pages(page):
        # 两页假数据：page1 = ALL_ROWS 前两条，page2 = 第三条
        return {"data": ALL_ROWS[(page - 1) * 2:page * 2][:2] if page else [],
                "meta": {"current_page": page, "last_page": 2, "per_page": 2, "total": 3}}

    calls = []
    install_api(payload=pages, calls=calls)
    stash = FakeStash(local={"s1": LOCAL_B})
    service = make_service(stash=stash)

    data = await service.scenes(PID, 1, 2, query="anal")
    check_eq("全量路径：条数按过滤后算", data["count"], 3)          # 三条标题/标签都含 anal
    check_eq("全量路径：pages 按 per_page 算", data["pages"], 2)
    check_eq("全量路径：标记 filtered", data["filtered"], True)
    check_eq("全量路径：带 facets", sorted(s["name"] for s in data["facets"]["sites"]),
             ["Site A", "Site B"])
    check_eq("全量路径：分页切片", [row["id"] for row in data["scenes"]], ["s1", "s2"])
    check_eq("全量路径：在库角标来自本地索引", data["scenes"][0]["local"]["id"], LOCAL_B)
    check("全量路径：候选标签带条数", all(t["count"] >= 1 for t in data["facets"]["tags"]))
    check_eq("全量：两页都拉了", len(calls), 2)
    check_eq("全量：透出上游总数与实际取到", (data["totalAll"], data["collected"]), (3, 3))

    # 第二页切片
    data2 = await service.scenes(PID, 2, 2, query="anal")
    check_eq("全量路径：第二页", [row["id"] for row in data2["scenes"]], ["s3"])

    # 只看在库 / 隐藏在库
    only = await service.scenes(PID, 1, 10, local="only")
    check_eq("只看在库", [row["id"] for row in only["scenes"]], ["s1"])
    hide = await service.scenes(PID, 1, 10, local="hide")
    check_eq("隐藏在库", [row["id"] for row in hide["scenes"]], ["s2", "s3"])

    # 站点筛选
    site = await service.scenes(PID, 1, 10, sites="site-a")
    check_eq("站点筛选走全量", [row["id"] for row in site["scenes"]], ["s1", "s3"])

    # 排序（无条件下也走全量，但 filtered=false）
    srt = await service.scenes(PID, 1, 10, sort="duration", direction="ASC")
    check_eq("排序走全量但不算筛选", (srt["filtered"], [r["id"] for r in srt["scenes"]]),
             (False, ["s2", "s1", "s3"]))

    # 缓存：再查一次不再打上游
    before = len(calls)
    await service.scenes(PID, 1, 10, query="anal")
    check_eq("全量缓存 30 分钟内复用", len(calls), before)

    # 改条件不重新拉全量（同一份数据换筛选）
    await service.scenes(PID, 1, 10, sites="site-b")
    check_eq("换条件只重过滤不重拉", len(calls), before)

    # facets 预览接口
    facets = await service.all_scenes(PID)
    check_eq("all_scenes 回条数与候选", (facets["total"], len(facets["facets"]["sites"])), (3, 2))

    # 本地索引只建一次（一次查询覆盖全部 uuid，而不是逐条）
    check_eq("本地索引一次查询", stash.count("findScenes"), 1)

    # 不带条件：回上游分页（filtered=false、facets 为空）
    calls.clear()
    plain = await service.scenes(PID, 1, 2)
    check_eq("无条件下推上游分页", (plain["filtered"], plain["count"], plain["pages"]), (False, 3, 2))
    check_eq("无条件下只打一次上游", len(calls), 1)


async def test_rate_limit():
    """429 要单独识别（退避用），并在第一页就失败时原样冒泡。"""
    install_key()

    async def limited(path, settings, key):
        raise StashDBError("rate_limited", "TPDB 限流（429）")

    tpdb._api_json = limited
    service = make_service()
    try:
        await service.scenes(PID, 1, 5, query="x")
        check("第一页被限流 → 抛 rate_limited", False)
    except StashDBError as exc:
        check_eq("第一页被限流 → 抛 rate_limited", exc.code, "rate_limited")

    install_api(error=StashDBError("rate_limited", "TPDB 限流（429）"), calls=[])
    resp = await api_performer.performer_tpdb(make_request(FakeRuntime(make_service()), {"pid": PID},
                                                          query="q=x"))
    check_eq("端点把限流转成 502", getattr(resp, "status_code", None), 502)


def test_tpdb_asset_endpoint():
    paths = {getattr(route, "path", "") for route in api_assets_router.routes}
    check("封面代取端点已注册", "/tpdb-img" in paths, str(paths))

# ---------------------------------------------------------------- main

async def main() -> int:
    test_helpers()
    test_filter_helpers()
    test_sort_helpers()
    test_tpdb_asset_endpoint()
    await test_link()
    await test_scenes()
    await test_full_path()
    await test_rate_limit()
    await test_upstream_errors()
    await test_api()
    total = RESULTS["pass"] + RESULTS["fail"]
    if RESULTS["fail"]:
        print(f"FAILED {RESULTS['fail']}/{total}")
        return 1
    print(f"OK {RESULTS['pass']}/{total}")
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
