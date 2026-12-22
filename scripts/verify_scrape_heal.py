"""一键补资料/重刮 + 在库索引增量（离线门禁）。

    PYTHONPATH=. python3 scripts/verify_scrape_heal.py

覆盖两件事：

1. `POST /admin/api/scrape/heal`（docs/96 §17）：按整本台账聚合「高亮点」——
   终态场景的素材缺口（雪碧图 / 预览 mp4 / 预览 webp / ed2k）→ 排 `mode=assets`；
   `failed` 任务 → 普通重试；`skipped` 行不强制重刮；dry_run 只回计划不写台账；
   单条素材查询失败记 `unchecked_scenes` 不当成缺口；超过上限标 `scenes_truncated`。
2. `SceneIndex.note_scene`（docs/90 §6.5）：刮削写库后的增量并入——索引没建过时不半建、
   只认 stashdb.org、先到先得；worker `_note_local_index` 在开关关掉 / Stash 报错时不抛。

全离线：Stash 用 FakeStash（`query` / `probe`），VTT 走 `assets._fetch_text` monkeypatch，
校验码库落在临时 config 目录。
"""
from __future__ import annotations

import asyncio
import copy
import json
import logging
import shutil
import sys
import tempfile
import traceback
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from starlette.requests import Request  # noqa: E402

from stashtool.scrape import api as scrape_api  # noqa: E402
from stashtool.scrape import assets, checksums  # noqa: E402
from stashtool.scrape.store import ScrapeStore  # noqa: E402
from stashtool.scrape.worker import ScrapeWorker  # noqa: E402
from stashtool.stashdb import runtime as stashdb_runtime  # noqa: E402
from stashtool.stashdb.local_index import SceneIndex  # noqa: E402

# 门禁自己制造刷新失败 / 缺素材，日志噪声压掉，只看断言
logging.getLogger("stashtool").setLevel(logging.CRITICAL)

CASES = []
DEFAULTS = {
    "ADMIN_AUTH_ENABLED": False,
    "SCRAPE_SCAN_TIMEOUT": 1800,
    "SCRAPE_ED2K_MAX_MB": 0,
    "SCRAPE_MIN_SIZE_MB": 100,
    "STASH_URL": "http://stash.test",
    "STASH_API_KEY": "",
    "STASH_VERIFY_TLS": False,
    "STASHDB_LOCAL_MATCH": True,
    "STASHDB_REFRESH_MINUTES": 60,
    "STASHDB_PLAYER_URL": "",
}


def case(fn):
    CASES.append(fn)
    return fn


class Settings:
    def __init__(self, config_dir, **override):
        self.config_dir = str(config_dir)
        self.data = dict(DEFAULTS)
        self.data.update(override)

    def get(self, key, default=None):
        return self.data.get(key, default)


VTT_OK = """WEBVTT

00:00:00.000 --> 00:00:09.924
1_sprite.jpg#xywh=0,0,160,90

00:00:09.924 --> 00:00:19.849
1_sprite.jpg#xywh=160,0,160,90
"""


def scene_row(sid: str) -> dict:
    return {
        "id": str(sid),
        "paths": {"vtt": f"http://stash.test/scene/{sid}_thumbs.vtt",
                  "sprite": f"http://stash.test/scene/{sid}_sprite.jpg",
                  "preview": f"http://stash.test/scene/{sid}/preview",
                  "webp": f"http://stash.test/scene/{sid}/webp"},
        "files": [{"size": 8_000_000_000,
                   "fingerprints": [{"type": "oshash", "value": f"osh-{sid}"}]}],
    }


def probe_ok(sid: str) -> dict:
    return {
        f"/scene/{sid}/preview": {"status": 206, "length": 4096, "content_type": "video/mp4"},
        f"/scene/{sid}/webp": {"status": 200, "length": 4096, "content_type": "image/webp"},
        f"/scene/{sid}_sprite.jpg": {"status": 200, "length": 4096, "content_type": "image/jpeg"},
    }


MISSING_PROBES = {"status": 404, "length": 0, "content_type": "text/plain"}


class FakeStash:
    """够用的假 Stash：素材查询 / 单场景 stash_ids / probe。"""

    def __init__(self, *, gaps=(), broken=()):
        self.gaps = set(str(x) for x in gaps)          # 这些场景「什么都没生成」
        self.broken = set(str(x) for x in broken)      # 这些场景查询直接报错
        self.probe_calls = []
        self.assets_queries = []
        self.stash_id_queries = []
        self.fail_scene_ids = False
        self.base = "http://stash.test"

    async def query(self, query, variables=None):
        variables = variables or {}
        if "stash_ids" in query:
            self.stash_id_queries.append(str(variables.get("id")))
            if self.fail_scene_ids:
                raise RuntimeError("stash 挂了（假）")
            sid = str(variables.get("id"))
            return {"findScene": {"id": sid, "stash_ids": [
                {"endpoint": "https://stashdb.org", "stash_id": f"s-{sid}"},
            ]}}
        self.assets_queries.append(str(variables.get("id")))
        sid = str(variables.get("id"))
        if sid in self.broken:
            raise RuntimeError("素材查询失败（假）")
        return {"findScene": scene_row(sid)}

    async def probe(self, path, limit=4096):
        self.probe_calls.append(path)
        sid = ""
        for part in str(path).replace("scene/", "").split("/"):
            digits = "".join(ch for ch in part if ch.isdigit())
            if digits:
                sid = digits
                break
        if sid in self.gaps:
            return copy.deepcopy(MISSING_PROBES)
        return copy.deepcopy(probe_ok(sid).get(path, MISSING_PROBES))


def fake_fetch(text):
    async def _fake(stash, url):
        return text
    return _fake


def seed_ed2k(settings, sid):
    """让「素材齐全」的场景连 ed2k 也有（库里有 = 不算缺口，不现算）。"""
    store = checksums.ChecksumStore(settings)
    try:
        store.upsert(f"/115/x/{sid}.mp4", str(sid), 8_000_000_000,
                     {"ed2k": "0f1e2d3c4b5a69788796a5b4c3d2e1f0", "oshash": f"osh-{sid}"},
                     source="gate")
    finally:
        store.close()


def patch(module, name, value):
    original = getattr(module, name)
    setattr(module, name, value)
    return lambda: setattr(module, name, original)


def tmpdir():
    return tempfile.mkdtemp(prefix="scrape-heal-")


def run(coro):
    return asyncio.run(coro)


# ---------------------------------------------------------------- 端点假件


def make_request(app, body=None, raw_body=None, path="/admin/api/scrape/heal"):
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


def heal_endpoint():
    router = scrape_api.build_scrape_router()
    for route in router.routes:
        if str(getattr(route, "path", "")).endswith("/heal"):
            return getattr(route, "endpoint")
    raise AssertionError("router 里没有 /heal")


def build_env(**override):
    """一套真 store + 真 worker + 假 Stash，返回 (app, store, settings, stash, tmp)。"""
    directory = tmpdir()
    settings = Settings(directory, **override)
    store = ScrapeStore(settings)
    stash = FakeStash()
    worker = ScrapeWorker(settings, stash, store)
    app = SimpleNamespace(state=SimpleNamespace(
        settings=settings,
        stash=stash,
        scrape=SimpleNamespace(worker=worker, store=store, stash=stash),
    ))
    return app, store, settings, stash, directory


def seed_task(store, *, state="done", scene_id="29762", path="", mode="", reason=""):
    """直接落一条终态任务（不经过 worker）。"""
    created, _ = store.enqueue([{
        "path": path, "scene_id": scene_id, "mode": mode,
        "dedup_key": f"{mode + ':' if mode else ''}{path or 'scene:' + scene_id}",
    }])
    assert created == 1
    task = store.list_tasks()[0]
    store.finish(task["id"], state, reason=reason, detail=f"{state}（门禁）")
    return store.get(task["id"])


# ---------------------------------------------------------------- store 聚合


@case
def test_store_aggregates():
    app, store, settings, stash, directory = build_env()
    restore = patch(assets, "_fetch_text", fake_fetch(VTT_OK))
    try:
        seed_task(store, state="done", scene_id="101")
        seed_task(store, state="skipped", scene_id="102", reason="already_scraped")
        seed_task(store, state="done", scene_id="101")            # 同场景第二条任务
        seed_task(store, state="failed", scene_id="103")
        seed_task(store, state="done", scene_id="")               # 只挂路径、没有场景
        assert store.terminal_scene_ids() == ["101", "102"], store.terminal_scene_ids()
        assert store.terminal_scene_ids(states=("done",)) == ["101"], store.terminal_scene_ids(states=("done",))
        assert store.terminal_scene_ids(states=()) == []
        failed = store.failed_tasks()
        assert len(failed) == 1 and failed[0]["scene_id"] == "103", failed
        assert store.failed_tasks(limit=0) == []
    finally:
        restore()
        store.close()
        shutil.rmtree(directory, ignore_errors=True)


# ---------------------------------------------------------------- 端点：dry_run


@case
def test_heal_dry_run_does_not_write():
    assets.clear_cache()
    app, store, settings, stash, directory = build_env()
    heal = heal_endpoint()
    restore = patch(assets, "_fetch_text", fake_fetch(VTT_OK))
    try:
        seed_task(store, state="done", scene_id="29762")          # 素材齐全
        seed_ed2k(settings, "29762")
        seed_task(store, state="done", scene_id="29763")          # 缺雪碧图 / 预览 / ed2k
        seed_task(store, state="failed", scene_id="29764")
        stash.gaps = {"29763"}
        plan = run(heal(make_request(app, {"dry_run": True})))
        assert plan["dry_run"] is True, plan
        assert plan["checked_scenes"] == 2, plan
        assert plan["missing_scenes"] == 1, plan
        assert plan["sample"] == [{"scene_id": "29763",
                                   "missing": ["sprite", "preview_mp4", "preview_webp", "ed2k"]}], plan
        assert plan["missing"]["sprite"] == 1 and plan["missing"]["ed2k"] == 1, plan
        assert plan["failed_tasks"] == 1, plan
        assert plan["queued_assets"] == 0 and plan["retried"] == 0, plan
        assert plan["scenes_truncated"] is False and plan["unchecked_scenes"] == 0, plan
        # 台账一条没动
        assert store.stats()["queued"] == 0, store.stats()
        assert store.stats()["failed"] == 1, store.stats()

        # 空 body 也走预览口径
        plan2 = run(heal(make_request(app)))
        assert plan2["dry_run"] is False, plan2       # 空 body = 直接执行
        assert plan2["queued_assets"] == 1, plan2
        assert plan2["retried"] == 1, plan2
    finally:
        restore()
        store.close()
        shutil.rmtree(directory, ignore_errors=True)


@case
def test_heal_apply_enqueues_assets_and_retries():
    assets.clear_cache()
    app, store, settings, stash, directory = build_env()
    heal = heal_endpoint()
    restore = patch(assets, "_fetch_text", fake_fetch(VTT_OK))
    try:
        done = seed_task(store, state="done", scene_id="29762")
        failed = seed_task(store, state="failed", scene_id="29763")
        stash.gaps = {"29762"}
        result = run(heal(make_request(app, {"dry_run": False})))
        assert result["queued_assets"] == 1, result
        assert result["retried"] == 1, result
        queued = store.list_tasks(state="queued")
        modes = {row["scene_id"]: row["mode"] for row in queued}
        assert modes.get("29762") == "assets", modes
        assert modes.get("29763") == "", modes            # 失败任务原样重排（全流程）
        assert store.get(failed["id"])["state"] == "queued", store.get(failed["id"])
        assert store.get(done["id"])["state"] == "done", store.get(done["id"])

        # 再点一次：补资料任务已在队列 → duplicate；失败任务已不在 failed → 不重排
        again = run(heal(make_request(app, {"dry_run": False})))
        assert again["queued_assets"] == 0, again
        assert again["duplicate_assets"] == 1, again
        assert again["retried"] == 0, again
    finally:
        restore()
        store.close()
        shutil.rmtree(directory, ignore_errors=True)


@case
def test_heal_skips_broken_and_truncates():
    assets.clear_cache()
    app, store, settings, stash, directory = build_env()
    heal = heal_endpoint()
    restore = patch(assets, "_fetch_text", fake_fetch(VTT_OK))
    try:
        seed_task(store, state="done", scene_id="29762")
        seed_task(store, state="done", scene_id="29763")
        seed_task(store, state="done", scene_id="29764")
        seed_ed2k(settings, "29764")
        stash.broken = {"29762"}                       # 查询直接报错
        stash.gaps = {"29763"}
        plan = run(heal(make_request(app, {"dry_run": True})))
        assert plan["unchecked_scenes"] == 1, plan
        assert plan["missing_scenes"] == 1, plan        # 报错那条不算缺口
        assert plan["sample"] == [{"scene_id": "29763",
                                   "missing": ["sprite", "preview_mp4", "preview_webp", "ed2k"]}], plan

        # 上限：超过 MAX_HEAL_SCENES 时只查前 N 个，并标 truncated
        original = scrape_api.MAX_HEAL_SCENES
        setattr(scrape_api, "MAX_HEAL_SCENES", 2)
        try:
            assets.clear_cache()
            capped = run(heal(make_request(app, {"dry_run": True})))
        finally:
            setattr(scrape_api, "MAX_HEAL_SCENES", original)
        assert capped["checked_scenes"] == 2, capped
        assert capped["scenes_truncated"] is True, capped
    finally:
        restore()
        store.close()
        shutil.rmtree(directory, ignore_errors=True)


# ---------------------------------------------------------------- 在库索引增量


class FakeRuntime:
    def __init__(self, settings, stash=None):
        self.settings = settings
        self._local = SceneIndex(self, stash)

    def local(self):
        return self._local


SYNC_SCENES = [{"id": "101", "stash_ids": [{"endpoint": "https://stashdb.org", "stash_id": "s-1"}]}]


class SyncStash:
    """只回答全量同步查询的假 Stash。"""

    async def query(self, query, variables=None):
        return {"findScenes": {"scenes": list(SYNC_SCENES)}}


@case
def test_note_scene_incremental():
    index = SceneIndex(FakeRuntime(Settings(tmpdir())))
    # 还没同步：不许半建索引（否则「隐藏已在库」会漏掉其它场景）
    added = index.note_scene("202", [{"endpoint": "https://stashdb.org", "stash_id": "s-2"}])
    assert added == 0 and index.count() == 0, (added, index.count())

    index.set_stash(SyncStash())
    assert run(index.ensure_fresh()) is True
    assert index.resolve("s-1") == "101", index.resolve("s-1")

    added = index.note_scene("202", [
        {"endpoint": "https://stashdb.org", "stash_id": "s-2"},
        {"endpoint": "https://stashdb.org/graphql", "stash_id": "s-3"},
        {"endpoint": "https://fansdb.cc", "stash_id": "f-9"},      # 非 stashdb 不收
        {"endpoint": "https://stashdb.org", "stash_id": ""},       # 空 id 不收
        "junk",
    ])
    assert added == 2, added
    assert index.resolve("s-2") == "202" and index.resolve("s-3") == "202", index.count()
    assert index.resolve("f-9") is None, index.resolve("f-9")

    # 先到先得：别的本地片已经占用 s-1
    assert index.note_scene("999", [{"endpoint": "https://stashdb.org", "stash_id": "s-1"}]) == 0
    assert index.resolve("s-1") == "101", index.resolve("s-1")
    # 自己再记一次不算新增
    assert index.note_scene("202", [{"endpoint": "https://stashdb.org", "stash_id": "s-2"}]) == 0

    # 开关关掉：一条都不写
    off = SceneIndex(FakeRuntime(Settings(tmpdir(), STASHDB_LOCAL_MATCH=False)), SyncStash())
    run(off.ensure_fresh())
    assert off.note_scene("202", [{"endpoint": "https://stashdb.org", "stash_id": "s-2"}]) == 0
    assert off.count() == 0, off.count()


@case
def test_worker_note_local_index_swallows_errors():
    app, store, settings, stash, directory = build_env()
    worker = app.state.scrape.worker
    index = SceneIndex(FakeRuntime(settings), stash)
    fake_runtime = FakeRuntime(settings)
    object.__setattr__(fake_runtime, "_local", index)     # 同一份索引，方便断言
    # worker 没有 request，必须走 bind(settings)；`runtime.of()` 只吃 request，
    # 传 Settings 进去会在 `request.app` 上炸（实测踩过），这里只放 bind。
    restore_of = patch(stashdb_runtime, "bind", lambda _settings: fake_runtime)
    try:
        # 还没同步：worker 不半建索引，也不抛
        run(worker._note_local_index("29762"))
        assert index.count() == 0, index.count()

        # 同步后：写库增量并入
        class SyncStash2:
            async def query(self, query, variables=None):
                return {"findScenes": {"scenes": []}}
        index.set_stash(SyncStash2())
        run(index.ensure_fresh())
        run(worker._note_local_index("29762"))
        assert index.resolve("s-29762") == "29762", index.count()
        assert stash.stash_id_queries == ["29762"], stash.stash_id_queries

        # Stash 报错：只记日志
        stash.fail_scene_ids = True
        run(worker._note_local_index("29763"))          # 不抛就算过
        assert index.resolve("s-29763") is None
    finally:
        restore_of()
        store.close()
        shutil.rmtree(directory, ignore_errors=True)

    # 开关关掉：根本不查 Stash
    app2, store2, settings2, stash2, directory2 = build_env(STASHDB_LOCAL_MATCH=False)
    try:
        run(app2.state.scrape.worker._note_local_index("29762"))
        assert stash2.stash_id_queries == [], stash2.stash_id_queries
    finally:
        store2.close()
        shutil.rmtree(directory2, ignore_errors=True)


# ---------------------------------------------------------------- main


@case
def test_heal_retries_skipped_fingerprint_miss_only():
    """指纹未命中的跳过行可普通重试；already_scraped / manual 跳过不动。"""
    assets.clear_cache()
    app, store, settings, stash, directory = build_env()
    heal = heal_endpoint()
    restore = patch(assets, "_fetch_text", fake_fetch(VTT_OK))
    try:
        seed_task(store, state="skipped", scene_id="29762", reason="already_scraped")
        miss = seed_task(store, state="skipped", scene_id="29763", reason="fingerprint_miss")
        manual = seed_task(store, state="skipped", scene_id="29764", reason="manual")
        seed_ed2k(settings, "29762")
        seed_ed2k(settings, "29763")
        seed_ed2k(settings, "29764")
        plan = run(heal(make_request(app, {"dry_run": True})))
        assert plan["retryable_skipped"] == 1, plan
        assert plan["failed_tasks"] == 0, plan
        assert store.stats()["queued"] == 0, store.stats()
        result = run(heal(make_request(app, {"dry_run": False})))
        assert result["retried_skipped"] == 1, result
        assert result["retried"] == 0, result
        assert store.get(miss["id"])["state"] == "queued", store.get(miss["id"])
        assert store.get(miss["id"])["forced"] is False
        assert store.get(manual["id"])["state"] == "skipped"
    finally:
        restore()
        store.close()
        shutil.rmtree(directory, ignore_errors=True)


def main() -> int:
    failed = 0
    for fn in CASES:
        try:
            fn()
            print(f"ok  {fn.__name__}")
        except Exception as exc:  # noqa: BLE001
            failed += 1
            print(f"FAIL {fn.__name__}: {exc}")
            traceback.print_exc(limit=4)
    print(f"{len(CASES) - failed}/{len(CASES)} 通过")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
