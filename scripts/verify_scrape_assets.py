"""素材状态 / 补资料（离线门禁）。

    PYTHONPATH=. python3 scripts/verify_scrape_assets.py

覆盖：雪碧图 VTT 判据（正常 9924ms / 间隔 5s / 无 vtt / 只有 1 帧）、预览齐全度
（只有 mp4 / 只有 webp / 两者都有 / probe 失败记 unknown 不定罪）、ed2k 命中与未命中、
`repair` 只在有缺口时提交 metadataGenerate（input 字段逐项核对）、ed2k 走 collect 且失败不抛、
`inspect_many` 的 TTL 缓存与单条失败隔离、`tasks.mode` 列迁移与入队读写。

全离线：VTT 走 monkeypatch（`assets._fetch_text`），Stash 用 FakeStash 提供 `query` / `probe`，
校验码库落在临时 config 目录里的 sqlite。
"""
from __future__ import annotations

import asyncio
import copy
import os
import shutil
import sqlite3
import sys
import tempfile
import traceback

from stashtool.scrape import assets, checksums
from stashtool.scrape.store import ScrapeStore

CASES = []
DEFAULTS = {
    "SCRAPE_SCAN_TIMEOUT": 1800,
    "SCRAPE_ED2K_MAX_MB": 0,
    "STASH_URL": "http://stash.test",
    "STASH_API_KEY": "",
    "STASH_VERIFY_TLS": False,
}


def case(fn):
    CASES.append(fn)
    return fn


class Settings:
    def __init__(self, config_dir):
        self.config_dir = str(config_dir)

    def get(self, key, default=None):
        return DEFAULTS.get(key, default)


VTT_OK = """WEBVTT

00:00:00.000 --> 00:00:09.924
29762_sprite.jpg#xywh=0,0,160,90

00:00:09.924 --> 00:00:19.849
29762_sprite.jpg#xywh=160,0,160,90

00:00:19.849 --> 00:00:29.774
29762_sprite.jpg#xywh=320,0,160,90
"""

VTT_BAD_INTERVAL = """WEBVTT

00:00:00.000 --> 00:00:05.000
29762_sprite.jpg#xywh=0,0,160,90

00:00:05.000 --> 00:00:10.000
29762_sprite.jpg#xywh=160,0,160,90
"""

VTT_ONE_FRAME = """WEBVTT

00:00:00.000 --> 00:00:09.924
29762_sprite.jpg#xywh=0,0,160,90
"""


def scene(sid="29762", *, vtt=True, sprite=True):
    return {
        "id": str(sid),
        "title": "Sugar Daddy Anal Tryouts",
        "paths": {
            "vtt": f"http://stash.test/scene/{sid}_thumbs.vtt" if vtt else "",
            "sprite": f"http://stash.test/scene/{sid}_sprite.jpg" if sprite else "",
            "preview": f"http://stash.test/scene/{sid}/preview",
            "webp": f"http://stash.test/scene/{sid}/webp",
            "screenshot": f"http://stash.test/scene/{sid}/screenshot",
        },
        "files": [{"size": 8_000_000_000,
                   "fingerprints": [{"type": "oshash", "value": f"osh-{sid}"},
                                    {"type": "sha1", "value": f"sha1-{sid}"}]}],
    }


def probes(sid="29762", *, mp4=True, webp=True, sprite=True):
    out = {}
    out[f"/scene/{sid}/preview"] = ({"status": 206, "length": 4096, "content_type": "video/mp4"}
                                    if mp4 else {"status": 404, "length": 0,
                                                 "content_type": "text/plain"})
    out[f"/scene/{sid}/webp"] = ({"status": 200, "length": 4096, "content_type": "image/webp"}
                                 if webp else {"status": 404, "length": 0,
                                               "content_type": "text/plain"})
    out[f"/scene/{sid}_sprite.jpg"] = ({"status": 200, "length": 4096, "content_type": "image/jpeg"}
                                       if sprite else {"status": 404, "length": 0,
                                                       "content_type": "text/plain"})
    return out


class FakeStash:
    """够用的假 Stash：findScene / metadataGenerate / jobQueue + probe。"""

    def __init__(self, scene_row=None, probe_map=None, *, job_status="FINISHED"):
        self.scene = scene_row or scene()
        self.probe_map = dict(probe_map or {})
        self.job_status = job_status
        self.probe_calls = []
        self.generate_inputs = []
        self.find_scene_calls = []
        self.base = "http://stash.test"
        self.settings = None

    async def query(self, query, variables=None):
        variables = variables or {}
        if "metadataGenerate" in query:
            self.generate_inputs.append(copy.deepcopy(variables.get("input") or {}))
            return {"metadataGenerate": "77"}
        if "jobQueue" in query:
            return {"jobQueue": [{"id": "77", "status": self.job_status}]}
        if "findScene" in query:
            sid = str(variables.get("id"))
            self.find_scene_calls.append(sid)
            if sid == "0":
                raise RuntimeError("stash 挂了")
            row = copy.deepcopy(self.scene)
            row["id"] = sid
            return {"findScene": row}
        return {}

    async def probe(self, path, limit=4096):
        self.probe_calls.append(path)
        if path in self.probe_map:
            return copy.deepcopy(self.probe_map[path])
        return {"status": 404, "length": 0, "content_type": "text/plain"}


def fake_fetch(text):
    async def _fake(stash, url):
        if text is None:
            return None
        return text
    return _fake


def patch(module, name, value):
    original = getattr(module, name)
    setattr(module, name, value)
    return lambda: setattr(module, name, original)


def tmpdir():
    return tempfile.mkdtemp(prefix="scrape-assets-")


def run(coro):
    return asyncio.run(coro)


def seed_ed2k(settings, sid="29762", *, ed2k="0f1e2d3c4b5a69788796a5b4c3d2e1f0",
              cd2_path="/115/成人影视/20_欧美AV/x/Sugar Daddy Anal Tryouts.mp4",
              size=8_000_000_000, scene_id=None, oshash="osh-29762"):
    store = checksums.ChecksumStore(settings)
    try:
        store.upsert(cd2_path, str(scene_id if scene_id is not None else sid), size,
                     {"ed2k": ed2k, "oshash": oshash, "sha1": "sha1-x"}, source="gate")
    finally:
        store.close()


# ── 雪碧图 ────────────────────────────────────────────────────


@case
def test_sprite_ok_9924():
    """实测口径：225 帧 / 首间隔 9924ms / sprite jpg 可访问 = 正常。"""
    assets.clear_cache()
    directory = tmpdir()
    settings = Settings(directory)
    seed_ed2k(settings, cd2_path="/115/x/29762.mp4")
    stash = FakeStash(scene(), probes())
    restore = patch(assets, "_fetch_text", fake_fetch(VTT_OK))
    try:
        got = run(assets.inspect(stash, settings, "29762"))
    finally:
        restore()
    assert got["sprite"]["ok"] is True, got["sprite"]
    assert got["sprite"]["reason"] == "ok", got["sprite"]
    assert got["sprite"]["frames"] == 3, got["sprite"]
    assert got["sprite"]["interval_ms"] == 9924, got["sprite"]
    assert got["sprite"]["image"] is True, got["sprite"]
    assert got["sprite"]["vtt"].endswith("_thumbs.vtt"), got["sprite"]
    assert got["preview"] == {"mp4": True, "webp": True, "ok": True}, got["preview"]
    assert got["ed2k"]["present"] is True and got["ed2k"]["link"].startswith("ed2k://|file|"), got["ed2k"]
    assert got["missing"] == [], got["missing"]
    assert set(got) == {"scene_id", "sprite", "preview", "ed2k", "missing", "checked_at"}, set(got)
    assert set(got["sprite"]) == {"ok", "reason", "frames", "interval_ms", "vtt", "image"}
    assert set(got["ed2k"]) == {"present", "value", "link"}


@case
def test_sprite_interval_out_of_range():
    assets.clear_cache()
    settings = Settings(tmpdir())
    seed_ed2k(settings)
    stash = FakeStash(scene(), probes())
    restore = patch(assets, "_fetch_text", fake_fetch(VTT_BAD_INTERVAL))
    try:
        got = run(assets.inspect(stash, settings, "29762"))
    finally:
        restore()
    assert got["sprite"]["interval_ms"] == 5000, got["sprite"]
    assert got["sprite"]["ok"] is False, got["sprite"]
    assert got["sprite"]["reason"] == "interval_out_of_range", got["sprite"]
    assert got["missing"] == ["sprite"], got["missing"]


@case
def test_sprite_no_vtt():
    assets.clear_cache()
    settings = Settings(tmpdir())
    seed_ed2k(settings)
    stash = FakeStash(scene(vtt=False), probes())
    calls = []

    async def _boom(stash_, url):
        calls.append(url)
        return VTT_OK

    restore = patch(assets, "_fetch_text", _boom)
    try:
        got = run(assets.inspect(stash, settings, "29762"))
    finally:
        restore()
    assert calls == [], "没有 vtt 就不该去拉"
    assert got["sprite"]["frames"] == 0 and got["sprite"]["interval_ms"] is None, got["sprite"]
    assert got["sprite"]["reason"] == "no_vtt" and got["sprite"]["ok"] is False, got["sprite"]
    assert got["missing"] == ["sprite"], got["missing"]


@case
def test_sprite_single_frame():
    assets.clear_cache()
    settings = Settings(tmpdir())
    seed_ed2k(settings)
    stash = FakeStash(scene(), probes())
    restore = patch(assets, "_fetch_text", fake_fetch(VTT_ONE_FRAME))
    try:
        got = run(assets.inspect(stash, settings, "29762"))
    finally:
        restore()
    assert got["sprite"]["frames"] == 1, got["sprite"]
    assert got["sprite"]["interval_ms"] is None, got["sprite"]
    assert got["sprite"]["reason"] == "too_few_frames", got["sprite"]
    assert "sprite" in got["missing"], got["missing"]


# ── 预览 ──────────────────────────────────────────────────────


@case
def test_preview_only_mp4():
    assets.clear_cache()
    settings = Settings(tmpdir())
    seed_ed2k(settings)
    stash = FakeStash(scene(), probes(webp=False))
    restore = patch(assets, "_fetch_text", fake_fetch(VTT_OK))
    try:
        got = run(assets.inspect(stash, settings, "29762"))
    finally:
        restore()
    assert got["preview"] == {"mp4": True, "webp": False, "ok": False}, got["preview"]
    assert got["missing"] == ["preview_webp"], got["missing"]


@case
def test_preview_only_webp():
    assets.clear_cache()
    settings = Settings(tmpdir())
    seed_ed2k(settings)
    stash = FakeStash(scene(), probes(mp4=False))
    restore = patch(assets, "_fetch_text", fake_fetch(VTT_OK))
    try:
        got = run(assets.inspect(stash, settings, "29762"))
    finally:
        restore()
    assert got["preview"] == {"mp4": False, "webp": True, "ok": False}, got["preview"]
    assert got["missing"] == ["preview_mp4"], got["missing"]


@case
def test_preview_both_present():
    assets.clear_cache()
    settings = Settings(tmpdir())
    seed_ed2k(settings)
    stash = FakeStash(scene(), probes())
    restore = patch(assets, "_fetch_text", fake_fetch(VTT_OK))
    try:
        got = run(assets.inspect(stash, settings, "29762"))
    finally:
        restore()
    assert got["preview"]["ok"] is True
    assert not [m for m in got["missing"] if m.startswith("preview")], got["missing"]


@case
def test_probe_failure_is_unknown_not_missing():
    """探测失败（probe 回 None）= unknown：不许判成缺失，否则网络抖动会变成假缺口。"""
    assets.clear_cache()
    settings = Settings(tmpdir())
    seed_ed2k(settings)

    class BlindStash(FakeStash):
        async def probe(self, path, limit=4096):
            self.probe_calls.append(path)
            return None

    stash = BlindStash(scene())
    restore = patch(assets, "_fetch_text", fake_fetch(VTT_OK))
    try:
        got = run(assets.inspect(stash, settings, "29762"))
    finally:
        restore()
    assert got["preview"] == {"mp4": None, "webp": None, "ok": False}, got["preview"]
    assert got["sprite"]["image"] is None, got["sprite"]
    assert got["sprite"]["ok"] is True, got["sprite"]      # 时间轴正常，图片未知不定罪
    assert got["missing"] == [], got["missing"]


# ── ed2k ─────────────────────────────────────────────────────


@case
def test_ed2k_present_and_missing():
    assets.clear_cache()
    directory = tmpdir()
    settings = Settings(directory)
    seed_ed2k(settings, cd2_path="/115/x/Sugar Daddy Anal Tryouts.mp4", size=8_000_000_000)
    stash = FakeStash(scene(), probes())
    other = FakeStash(scene("29999"), probes("29999"))
    restore = patch(assets, "_fetch_text", fake_fetch(VTT_OK))
    try:
        hit = run(assets.inspect(stash, settings, "29762"))
        miss = run(assets.inspect(other, settings, "29999"))
    finally:
        restore()
    assert hit["ed2k"]["present"] is True, hit["ed2k"]
    assert hit["ed2k"]["value"].startswith("0f1e2d3c"), hit["ed2k"]
    assert hit["ed2k"]["link"] == ("ed2k://|file|Sugar Daddy Anal Tryouts.mp4|8000000000|"
                                  "0f1e2d3c4b5a69788796a5b4c3d2e1f0|/"), hit["ed2k"]["link"]
    assert miss["ed2k"]["present"] is False and miss["ed2k"]["value"] == "", miss["ed2k"]
    assert miss["missing"] == ["ed2k"], miss["missing"]


@case
def test_ed2k_by_fingerprint_when_scene_id_missing():
    """老库行没有 scene_id：按 oshash 反查也要能命中（不现算 ed2k）。"""
    assets.clear_cache()
    settings = Settings(tmpdir())
    seed_ed2k(settings, scene_id="", cd2_path="/115/x/old.mp4", oshash="osh-29762")
    stash = FakeStash(scene(), probes())
    restore = patch(assets, "_fetch_text", fake_fetch(VTT_OK))
    try:
        got = run(assets.inspect(stash, settings, "29762"))
    finally:
        restore()
    assert got["ed2k"]["present"] is True, got["ed2k"]
    assert got["ed2k"]["link"].startswith("ed2k://|file|old.mp4|"), got["ed2k"]


@case
def test_ed2k_by_path_when_scene_and_fingerprints_missing():
    """ed2k 并行档只按 cd2 路径落库（scene_id 空、没有 oshash/sha1）：

    刮削任务在指纹阶段跳过时不会再走 `collect()`，这种行不按场景文件路径反查就永远
    显示「ed2k 缺」——用户实测踩过（ed2k 已经算完，页面还提示缺）。
    """
    assets.clear_cache()
    settings = Settings(tmpdir())

    class _Prefixed(Settings):
        def get(self, key, default=None):
            return "/netdisk/CloudDrive" if key == "SCRAPE_STASH_PREFIX" else super().get(key, default)

    settings = _Prefixed(tmpdir())
    store = checksums.ChecksumStore(settings)
    try:
        store.upsert("/115/x/old.mp4", "", 8_000_000_000,
                     {"ed2k": "0f1e2d3c4b5a69788796a5b4c3d2e1f0"}, source="stash-scrape-ed2k")
    finally:
        store.close()
    row = scene()
    row["files"] = [{
        "size": 8_000_000_000,
        "path": "/netdisk/CloudDrive/115/x/old.mp4",
        "fingerprints": [{"type": "oshash", "value": "other-osh"}],   # 指纹对不上库里的行
    }]
    stash = FakeStash(row, probes())
    restore = patch(assets, "_fetch_text", fake_fetch(VTT_OK))
    try:
        got = run(assets.inspect(stash, settings, "29762"))
    finally:
        restore()
    assert got["ed2k"]["present"] is True, got["ed2k"]
    assert got["ed2k"]["value"].startswith("0f1e2d3c"), got["ed2k"]
    assert got["ed2k"]["link"].startswith("ed2k://|file|old.mp4|8000000000|"), got["ed2k"]
    assert "ed2k" not in got["missing"], got["missing"]


# ── repair ───────────────────────────────────────────────────


@case
def test_repair_generates_only_when_missing():
    assets.clear_cache()
    settings = Settings(tmpdir())
    seed_ed2k(settings)
    stash = FakeStash(scene(), probes(webp=False))
    messages = []
    restore = patch(assets, "_fetch_text", fake_fetch(VTT_OK))
    try:
        result = run(assets.repair(settings, stash, "29762", progress=messages.append))
        # 素材齐全的场景不该动 Stash
        full = FakeStash(scene("29763"), probes("29763"))
        seed_ed2k(settings, "29763", cd2_path="/115/x/29763.mp4")
        clean = run(assets.repair(settings, full, "29763", progress=messages.append))
    finally:
        restore()
    assert result["before"]["missing"] == ["preview_webp"], result["before"]
    assert len(stash.generate_inputs) == 1, stash.generate_inputs
    payload = stash.generate_inputs[0]
    assert payload["sceneIDs"] == ["29762"], payload
    assert payload["sprites"] is True and payload["previews"] is True, payload
    assert payload["imagePreviews"] is True, payload
    assert payload["overwrite"] is False, payload
    assert result["after"] is not None and "after" in result
    assert any("job 77" in a for a in result["actions"]), result["actions"]
    assert result["error"] == "", result["error"]
    assert full.generate_inputs == [], full.generate_inputs
    assert clean["actions"] == [] and clean["error"] == "", clean
    assert any("缺" in m for m in messages), messages


@case
def test_repair_ed2k_uses_collect_and_swallows_failure():
    assets.clear_cache()
    settings = Settings(tmpdir())
    stash = FakeStash(scene(), probes())          # 素材都在，只缺 ed2k
    calls = []

    async def boom(stash_, settings_, scene_id, *, progress=None, **kwargs):
        calls.append(scene_id)
        raise RuntimeError("cd2 直链拿不到")

    async def ok(stash_, settings_, scene_id, *, progress=None, **kwargs):
        calls.append(scene_id)
        seed_ed2k(settings, scene_id)             # 模拟 collect 写库，复查才看得到
        return {"checksums": {"ed2k": "aabbccddeeff00112233445566778899"}, "error": ""}

    restore_fetch = patch(assets, "_fetch_text", fake_fetch(VTT_OK))
    restore_collect = patch(checksums, "collect", boom)
    try:
        failed = run(assets.repair(settings, stash, "29762"))
    finally:
        restore_collect()

    restore_collect = patch(checksums, "collect", ok)
    try:
        done = run(assets.repair(settings, stash, "29762"))
    finally:
        restore_collect()
        restore_fetch()

    assert calls == ["29762", "29762"], calls
    assert failed["error"], failed
    assert any("ed2k" in a for a in failed["actions"]), failed["actions"]
    assert failed["before"]["missing"] == ["ed2k"], failed["before"]
    assert failed["after"] is not None
    assert done["error"] == "", done
    assert any("ed2k" in a and "完成" in a for a in done["actions"]), done["actions"]


@case
def test_repair_reports_generate_failure_without_raising():
    assets.clear_cache()
    settings = Settings(tmpdir())
    seed_ed2k(settings)
    stash = FakeStash(scene(), probes(webp=False), job_status="FAILED")
    restore = patch(assets, "_fetch_text", fake_fetch(VTT_OK))
    try:
        result = run(assets.repair(settings, stash, "29762"))
    finally:
        restore()
    assert result["error"], result
    assert any("FAILED" in a for a in result["actions"]), result["actions"]


# ── 批量 ──────────────────────────────────────────────────────


@case
def test_inspect_many_ttl_cache():
    assets.clear_cache()
    settings = Settings(tmpdir())
    seed_ed2k(settings)
    stash = FakeStash(scene(), probes())
    restore = patch(assets, "_fetch_text", fake_fetch(VTT_OK))
    try:
        first = run(assets.inspect_many(stash, settings, ["29762", "29762"], ttl=180))
        before = len(stash.probe_calls)
        second = run(assets.inspect_many(stash, settings, ["29762"], ttl=180))
    finally:
        restore()
    assert set(first) == {"29762"} and set(second) == {"29762"}
    assert before == 3, stash.probe_calls          # preview + webp + sprite 三次
    assert len(stash.probe_calls) == before, "TTL 命中不该再探测"
    assert second["29762"]["sprite"]["interval_ms"] == 9924
    # TTL 过期（把缓存条目时间提前）：必须重新探测
    stale = assets._CACHE["29762"]
    assets._CACHE["29762"] = (stale[0] - 10000, stale[1])
    restore = patch(assets, "_fetch_text", fake_fetch(VTT_OK))
    try:
        run(assets.inspect_many(stash, settings, ["29762"], ttl=180))
    finally:
        restore()
    assert len(stash.probe_calls) > before, "TTL 过期后应重新探测"


@case
def test_inspect_many_isolates_failures():
    assets.clear_cache()
    settings = Settings(tmpdir())
    seed_ed2k(settings)
    stash = FakeStash(scene(), probes())
    restore = patch(assets, "_fetch_text", fake_fetch(VTT_OK))
    try:
        got = run(assets.inspect_many(stash, settings, ["29762", "0", "abc"]))
    finally:
        restore()
    assert set(got) == {"29762", "0"}, got.keys()      # 非数字直接丢掉
    assert got["0"].get("error"), got["0"]
    assert got["29762"]["missing"] == [], got["29762"]


# ── store.mode ───────────────────────────────────────────────


LEGACY_SCHEMA = """
CREATE TABLE batches (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  kind TEXT NOT NULL DEFAULT '', source TEXT NOT NULL DEFAULT '',
  content_type TEXT NOT NULL DEFAULT '', root TEXT NOT NULL DEFAULT '',
  note TEXT NOT NULL DEFAULT '', created_at INTEGER NOT NULL
);
CREATE TABLE tasks (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  batch_id INTEGER NOT NULL DEFAULT 0,
  path TEXT NOT NULL,
  cd2_path TEXT NOT NULL DEFAULT '',
  scene_id TEXT NOT NULL DEFAULT '',
  job_id TEXT NOT NULL DEFAULT '',
  content_type TEXT NOT NULL DEFAULT '',
  state TEXT NOT NULL DEFAULT 'queued',
  stage TEXT NOT NULL DEFAULT '',
  attempts INTEGER NOT NULL DEFAULT 0,
  forced INTEGER NOT NULL DEFAULT 0,
  hits TEXT NOT NULL DEFAULT '{}',
  sources TEXT NOT NULL DEFAULT '[]',
  elapsed REAL NOT NULL DEFAULT 0,
  error TEXT NOT NULL DEFAULT '',
  detail TEXT NOT NULL DEFAULT '',
  dedup_key TEXT NOT NULL,
  created_at INTEGER NOT NULL,
  started_at INTEGER NOT NULL DEFAULT 0,
  finished_at INTEGER NOT NULL DEFAULT 0,
  next_check_at INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE events (
  id INTEGER PRIMARY KEY AUTOINCREMENT, task_id INTEGER NOT NULL,
  at INTEGER NOT NULL, kind TEXT NOT NULL DEFAULT '', message TEXT NOT NULL DEFAULT ''
);
"""


@case
def test_store_mode_migration_and_enqueue():
    """老台账（没有 mode 列）打开时自动 ALTER；入队带 mode，retry 不改 mode。"""
    directory = tmpdir()
    base = os.path.join(directory, "scrape")
    os.makedirs(base, exist_ok=True)
    conn = sqlite3.connect(os.path.join(base, "scrape.db"))
    conn.executescript(LEGACY_SCHEMA)
    conn.execute("INSERT INTO tasks(path, dedup_key, created_at, state) VALUES('/old.mp4','/old.mp4',1,'done')")
    conn.commit()
    conn.close()

    store = ScrapeStore(Settings(directory))
    try:
        cols = {row[1] for row in store._conn.execute("PRAGMA table_info(tasks)").fetchall()}
        assert "mode" in cols, cols
        legacy = store.list_tasks()[0]
        assert legacy["mode"] == "", legacy

        created, skipped = store.enqueue([
            {"path": "", "scene_id": "29762", "mode": "assets", "dedup_key": "assets:scene:29762"},
            {"path": "", "scene_id": "29762", "mode": "assets", "dedup_key": "assets:scene:29762"},
            {"path": "", "scene_id": "29762", "dedup_key": "scene:29762"},
        ])
        assert (created, skipped) == (2, 1), (created, skipped)   # 两种模式不互相顶掉
        rows = {row["dedup_key"]: row for row in store.list_tasks(state="queued")}
        assert rows["assets:scene:29762"]["mode"] == "assets", rows
        assert rows["scene:29762"]["mode"] == "", rows
        assert rows["assets:scene:29762"]["scene_id"] == "29762"

        claimed = store.claim_next()
        assert claimed["mode"] == "assets", claimed
        store.finish(claimed["id"], "failed", error="boom")
        store.retry(claimed["id"])
        again = store.get(claimed["id"])
        assert again["state"] == "queued" and again["mode"] == "assets", again
    finally:
        store.close()
        shutil.rmtree(directory, ignore_errors=True)


@case
def test_repair_keeps_mode_level_contract():
    """repair 的返回契约：worker 只读 before/after/actions/error。"""
    assets.clear_cache()
    settings = Settings(tmpdir())
    seed_ed2k(settings)
    stash = FakeStash(scene(), probes())
    restore = patch(assets, "_fetch_text", fake_fetch(VTT_OK))
    try:
        result = run(assets.repair(settings, stash, "29762"))
    finally:
        restore()
    assert set(result) == {"before", "after", "actions", "error"}, set(result)
    assert isinstance(result["actions"], list) and isinstance(result["error"], str)
    assert result["after"]["missing"] == [], result["after"]


def main() -> int:
    failed = 0
    for fn in CASES:
        try:
            fn()
            print(f"ok  {fn.__name__}")
        except Exception as exc:  # noqa: BLE001
            failed += 1
            print(f"FAIL {fn.__name__}: {exc}")
            traceback.print_exc(limit=3)
    print(f"{len(CASES) - failed}/{len(CASES)} 通过")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
