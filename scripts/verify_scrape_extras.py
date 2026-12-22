"""文件刮削·附加活（合集 / 章节 / 章节图预览 / 写真 / ed2k 校验码）离线门禁。

跑法：`PYTHONPATH=. python3 scripts/verify_scrape_extras.py`

不联网、不碰真 Stash：用 FakeStash 接住 GraphQL，断言的是**决策与载荷形状**
（哪些字段写进去、哪些保留、哪些跳过），不是真机数据。
"""
from __future__ import annotations

import asyncio
import copy
import json
import os
import sys
import tempfile
from typing import List

from stashtool.scrape import checksums, ed2k, extras, gallery, write

CASES = []


def case(fn):
    CASES.append(fn)
    return fn


# ── 假 Stash ────────────────────────────────────────────────


class FakeStash:
    """按查询里的关键字回放响应，并记录每一次 commit 类调用的变量。"""

    def __init__(self, *, scene=None, groups=None, tags=None, image_ids=None, boxes=None):
        self.scene = scene or {}
        self.boxes = list(boxes or [])
        self.groups = list(groups or [])
        self.tags = list(tags or [{"id": "1", "name": "示例标签A", "aliases": ["Anal"]},
                                  {"id": "2", "name": "吮阳", "aliases": ["Blowjob"]}])
        self.image_ids = list(image_ids or [])
        self.probes = {}          # path -> {"status": ..., "length": ...}（marker 产物探测）
        self.calls = []

    async def probe(self, path, limit=4096):
        return self.probes.get(path)

    async def query(self, query, variables=None):
        variables = variables or {}
        self.calls.append({"query": query, "variables": variables})
        if "findScene" in query:
            # 真 Stash 每次 findScene 都是一份快照；这里也返回深拷贝，
            # 免得「写库后再查」在假服务里白拿到刚写进去的内容。
            return {"findScene": copy.deepcopy(self.scene)}
        if "findTags" in query:
            return {"findTags": {"tags": self.tags}}
        if "tagCreate" in query:
            name = (variables.get("input") or {}).get("name")
            tid = str(100 + len(self.tags))
            self.tags.append({"id": tid, "name": name, "aliases": []})
            return {"tagCreate": {"id": tid}}
        if "findGroups" in query:
            crit = (variables.get("f") or {})
            url = ((crit.get("url") or {}).get("value") or "")
            name = ((crit.get("name") or {}).get("value") or "")
            for row in self.groups:
                if url and url in (row.get("urls") or []):
                    return {"findGroups": {"groups": [row]}}
                if name and (row.get("name") or "") == name:
                    return {"findGroups": {"groups": [row]}}
            return {"findGroups": {"groups": []}}
        if "groupCreate" in query:
            gid = str(500 + len(self.groups))
            self.groups.append({"id": gid, "name": (variables.get("input") or {}).get("name"),
                                "urls": (variables.get("input") or {}).get("urls") or []})
            return {"groupCreate": {"id": gid}}
        if "groupUpdate" in query:
            return {"groupUpdate": {"id": (variables.get("input") or {}).get("id")}}
        if "sceneUpdate" in query:
            return {"sceneUpdate": {"id": (variables.get("input") or {}).get("id")}}
        if "sceneMarkerCreate" in query:
            return {"sceneMarkerCreate": {"id": "m-new"}}
        if "sceneMarkerUpdate" in query:
            return {"sceneMarkerUpdate": {"id": "m-upd"}}
        if "metadataGenerate" in query:
            return {"metadataGenerate": "job-42"}
        if "findImages" in query:
            return {"findImages": {"images": [{"id": i} for i in self.image_ids]}}
        if "findGallery" in query:
            return {"findGallery": {"id": variables.get("id")}}
        if "galleryCreate" in query:
            return {"galleryCreate": {"id": "777"}}
        if "addGalleryImages" in query:
            return {"addGalleryImages": True}
        if "jobQueue" in query:
            return {"jobQueue": []}
        if "metadataScan" in query:
            return {"metadataScan": "job-9"}
        if "configuration" in query:
            return {"configuration": {"general": {"stashBoxes": self.boxes}}}
        return {}

    def inputs(self, needle: str):
        return [c["variables"].get("input") for c in self.calls if needle in c["query"]]


# ── ed2k ────────────────────────────────────────────────────


@case
def test_ed2k_matches_naive_algorithm():
    """与「朴素实现」逐字节对齐：分块 MD4 → 拼接 → 整块数时补空哈希 → 再 MD4。"""
    from Crypto.Hash import MD4

    def naive(data: bytes) -> str:
        size = ed2k.MD4_BLOCK_SIZE
        blocks = [MD4.new(data[i:i + size]).digest() for i in range(0, len(data), size)]
        if len(data) % size == 0:
            blocks.append(MD4.new(b"").digest())
        return MD4.new(b"".join(blocks)).hexdigest()

    size = ed2k.MD4_BLOCK_SIZE
    payload = bytes(range(256)) * ((size * 2 + 12345) // 256 + 1)
    payload = payload[:size * 2 + 12345]        # 2 个整块 + 尾巴
    assert ed2k.Ed2kHash(payload).hexdigest() == naive(payload)
    assert ed2k.Ed2kHash(payload[:size]).hexdigest() == naive(payload[:size])  # 整块边界
    assert ed2k.Ed2kHash(b"x").hexdigest() == naive(b"x")


@case
def test_ed2k_stream_matches_oneshot_across_block_boundaries():
    block = ed2k.MD4_BLOCK_SIZE
    payload = bytes(range(256)) * ((block * 2 + 12345) // 256 + 1)
    payload = payload[:block * 2 + 12345]        # 2 个整块 + 尾巴
    one = ed2k.Ed2kHash(payload).hexdigest()
    hasher = ed2k.Ed2kHash()
    for i in range(0, len(payload), 777_777):    # 故意不是块大小的倍数
        hasher.update(payload[i:i + 777_777])
    assert hasher.hexdigest() == one
    assert ed2k.ed2k_hash(payload)[1] == one
    assert ed2k.ed2k_hash(payload)[0] == len(payload)


# ── 标记（章节） ────────────────────────────────────────────


@case
def test_normalize_markers_tt_ms_and_tpdb_seconds():
    rows = [
        {"name": "Blowjob", "start_time": 785000, "tag_name": "Blowjob"},      # tt：毫秒
        {"title": "Anal", "start_time": 920},                                   # TPDB：秒
        {"name": "Blowjob", "start_time": 785000, "tag_name": "Blowjob"},       # 重复 → 去重
        {"name": "", "start_time": 1000},                                       # 无标题 → 丢
    ]
    out = extras.normalize_markers(rows)
    assert [r["seconds"] for r in out] == [785, 920], out
    assert out[0]["tag_name"] == "Blowjob"
    assert out[1]["tag_name"] == "Anal"        # TPDB 没有 tag_name 时回退标题


@case
def test_sync_markers_create_skip_update():
    scene = {"id": "1", "scene_markers": [
        {"id": "m1", "title": "[TsTrade] Blowjob", "seconds": 785,
         "primary_tag": {"id": "2", "name": "吮阳"}},
        {"id": "m2", "title": "旧标题", "seconds": 920,
         "primary_tag": {"id": "1", "name": "示例标签A"}},
    ]}
    rows = [
        {"name": "Blowjob", "start_time": 785000, "tag_name": "Blowjob"},  # 已存在同秒同名 → 跳过
        {"name": "Anal", "start_time": 920000, "tag_name": "Anal"},        # 同秒不同标题 → 覆盖更新
        {"name": "Cowgirl", "start_time": 1371000, "tag_name": "Cowgirl"},  # 新秒 → 新建
    ]
    stash = FakeStash()
    stats = asyncio.run(extras.sync_markers(stash, scene, rows, label="[tt]", add_title=True,
                                           title_prefix="[TsTrade] "))
    assert stats == {"created": 1, "updated": 1, "skipped": 1}, stats
    created = stash.inputs("sceneMarkerCreate")
    assert created[0]["title"] == "[TsTrade] Cowgirl"
    assert created[0]["seconds"] == 1371.0
    updated = stash.inputs("sceneMarkerUpdate")
    assert updated[0]["id"] == "m2" and updated[0]["title"] == "[TsTrade] Anal"


@case
def test_sync_markers_skip_existing_mode():
    scene = {"id": "1", "scene_markers": [
        {"id": "m1", "title": "x", "seconds": 10, "primary_tag": {"id": "1", "name": "示例标签A"}}]}
    stats = asyncio.run(extras.sync_markers(
        FakeStash(), scene, [{"title": "y", "start_time": 10}],
        label="[TPDB]", skip_existing=True))
    assert stats == {"created": 0, "updated": 0, "skipped": 1}, stats


class WritingFakeStash(FakeStash):
    """`sceneMarkerCreate` / `sceneUpdate` 真的落进快照里（模拟 Stash 的「写后可见」）。"""

    async def query(self, query, variables=None):
        result = await super().query(query, variables)
        if "sceneMarkerCreate" in query:
            inp = (variables or {}).get("input") or {}
            self.scene.setdefault("scene_markers", []).append({
                "id": "m%d" % (len(self.scene["scene_markers"]) + 1),
                "title": inp.get("title"),
                "seconds": int(inp.get("seconds") or 0),
                "primary_tag": {"id": str(inp.get("primary_tag_id") or ""), "name": ""},
            })
        if "sceneUpdate" in query:
            inp = (variables or {}).get("input") or {}
            if "groups" in inp:
                self.scene["groups"] = [
                    {"group": {"id": g["group_id"]}, "scene_index": g.get("scene_index")}
                    for g in inp["groups"]]
        return result


@case
def test_sync_scene_tpdb_sees_tt_markers_created_in_same_run():
    """tt 同一轮刚建的秒点，TPDB 补缺必须看得见——旧快照会让每章建两条。"""
    scene = {"id": "1", "title": "He Made Me Gape!",
             "stash_ids": [{"endpoint": "https://stashdb.org/graphql", "stash_id": "sd-1"},
                           {"endpoint": "https://theporndb.net/graphql", "stash_id": "tp-1"}],
             "groups": [], "scene_markers": []}
    stash = WritingFakeStash(scene=scene)
    settings = {"SCRAPE_MARKER_TT_TITLE": True, "SCRAPE_MARKER_TPDB_TITLE": True,
                "SCRAPE_MARKER_GENERATE": False}
    tt = {"scene_id": "t1", "markers": [
        {"name": "Blowjob", "start_time": 202000, "tag_name": "Blowjob"},
        {"name": "Anal", "start_time": 1039000, "tag_name": "Anal"}]}
    tpdb = {"markers": [
        {"title": "Blowjob", "start_time": 202},
        {"title": "Anal", "start_time": 1039}]}

    async def fake_tt(http, stashdb_id):
        return tt

    async def fake_tpdb(http, endpoint, key, tpdb_id):
        return tpdb

    orig_tt, orig_tpdb = extras.fetch_tt_scene, extras.fetch_tpdb_scene
    extras.fetch_tt_scene, extras.fetch_tpdb_scene = fake_tt, fake_tpdb
    try:
        summary = asyncio.run(extras.sync_scene(stash, settings, "1"))
    finally:
        extras.fetch_tt_scene, extras.fetch_tpdb_scene = orig_tt, orig_tpdb

    assert summary["tt"] == {"created": 2, "updated": 0, "skipped": 0}, summary
    assert summary["tpdb"] == {"created": 0, "updated": 0, "skipped": 2}, summary
    assert len(stash.scene["scene_markers"]) == 2, stash.scene["scene_markers"]


@case
def test_sync_scene_tpdb_keeps_group_linked_by_tt():
    """TPDB 那轮按快照拼 groups 整表替换，旧快照会把 tt 刚关联的合集成掉。"""
    scene = {"id": "1", "title": "t",
             "stash_ids": [{"endpoint": "https://stashdb.org/graphql", "stash_id": "sd-1"},
                           {"endpoint": "https://theporndb.net/graphql", "stash_id": "tp-1"}],
             "groups": [], "scene_markers": []}
    stash = WritingFakeStash(scene=scene)
    settings = {"SCRAPE_MARKER_GENERATE": False}
    tt = {"scene_id": "t1",
          "markers": [{"name": "Blowjob", "start_time": 202000, "tag_name": "Blowjob"}],
          "movies": [{"id": "mv-tt", "title": "TT Saga",
                      "scenes": [{"scene_id": "t1", "scene_index": 2}]}]}
    tpdb = {"markers": [{"title": "Blowjob", "start_time": 202}],
            "movies": [{"title": "TPDB Saga", "url": "https://theporndb.net/movies/9"}]}

    async def fake_tt(http, stashdb_id):
        return tt

    async def fake_tpdb(http, endpoint, key, tpdb_id):
        return tpdb

    orig_tt, orig_tpdb = extras.fetch_tt_scene, extras.fetch_tpdb_scene
    extras.fetch_tt_scene, extras.fetch_tpdb_scene = fake_tt, fake_tpdb
    try:
        asyncio.run(extras.sync_scene(stash, settings, "1"))
    finally:
        extras.fetch_tt_scene, extras.fetch_tpdb_scene = orig_tt, orig_tpdb

    linked_ids = [row["group"]["id"] for row in stash.scene["groups"]]
    assert len(linked_ids) == 2, stash.scene["groups"]        # tt 的 + TPDB 的都在
    assert len(stash.inputs("sceneUpdate")) >= 1


@case
def test_marker_previews_missing_counts_placeholder_and_404():
    """产物判据：占位图（1199 字节）/ 404 算缺；正常产物（几百 KB）不算；探测失败不判。"""
    scene = {"scene_markers": [
        {"id": "m1", "preview": "http://h/scene/1/scene_marker/m1/preview"},
        {"id": "m2", "preview": "http://h/scene/1/scene_marker/m2/preview"},
        {"id": "m3", "preview": "http://h/scene/1/scene_marker/m3/preview"},
        {"id": "m4", "preview": "http://h/scene/1/scene_marker/m4/preview"},
        {"id": "m5"},                                    # 没有 preview 字段 → 不参与
    ]}
    stash = FakeStash()
    stash.probes = {
        "/scene/1/scene_marker/m1/preview": {"status": 206, "length": 4096},   # 正常
        "/scene/1/scene_marker/m2/preview": {"status": 200, "length": 1199},   # 占位图
        "/scene/1/scene_marker/m3/preview": {"status": 404, "length": 0},      # 文件没了
        # m4 探测失败（None）→ 不算缺
    }
    assert asyncio.run(extras.marker_previews_missing(stash, scene)) == 2
    assert asyncio.run(extras.marker_previews_missing(stash, {"scene_markers": []})) == 0
    assert asyncio.run(extras.marker_previews_missing(stash, {})) == 0


@case
def test_sync_scene_regenerates_previews_when_missing():
    """标记没变（全跳过）但预览产物缺失 → 仍要补提交生成任务（实测 29764/29761）。"""
    scene = {"id": "1", "title": "t",
             "stash_ids": [{"endpoint": "https://stashdb.org/graphql", "stash_id": "sd-1"}],
             "groups": [],
             "scene_markers": [{"id": "m1", "title": "[TsTrade] Blowjob", "seconds": 202,
                                "primary_tag": {"id": "2", "name": "吮阳"},
                                "preview": "http://h/scene/1/scene_marker/m1/preview"}]}
    stash = FakeStash(scene=scene)
    stash.probes = {"/scene/1/scene_marker/m1/preview": {"status": 200, "length": 1199}}
    settings = {"SCRAPE_MARKER_TT_TITLE": True, "SCRAPE_MARKER_GENERATE": True}
    tt = {"scene_id": "t1", "markers": [
        {"name": "Blowjob", "start_time": 202000, "tag_name": "Blowjob"}]}   # 同秒同名 → 跳过

    async def fake_tt(http, stashdb_id):
        return tt

    async def fake_tpdb(http, endpoint, key, tpdb_id):
        return None

    orig_tt, orig_tpdb = extras.fetch_tt_scene, extras.fetch_tpdb_scene
    extras.fetch_tt_scene, extras.fetch_tpdb_scene = fake_tt, fake_tpdb
    try:
        summary = asyncio.run(extras.sync_scene(stash, settings, "1"))
    finally:
        extras.fetch_tt_scene, extras.fetch_tpdb_scene = orig_tt, orig_tpdb

    assert summary["tt"] == {"created": 0, "updated": 0, "skipped": 1}, summary
    assert stash.inputs("metadataGenerate"), "预览缺失时应补提交生成任务"


# ── 合集 ────────────────────────────────────────────────────


@case
def test_tt_movies_only_for_this_scene():
    tt = {"scene_id": "t1", "movies": [
        {"id": "mv1", "title": "Saga", "scenes": [
            {"scene_id": "t0", "scene_index": 1}, {"scene_id": "t1", "scene_index": 2}]},
        {"id": "mv2", "title": "Other", "scenes": [{"scene_id": "t9", "scene_index": 1}]},
    ]}
    rows = extras.tt_movies_for_scene(tt)
    assert [r["title"] for r in rows] == ["Saga"]
    assert rows[0]["_scene_index"] == 2


@case
def test_apply_movies_creates_then_keeps_existing_groups():
    scene = {"id": "1", "groups": [{"group": {"id": "9001", "name": "老合集"}, "scene_index": 4}]}
    stash = FakeStash()
    stats = asyncio.run(extras.apply_movies(
        stash, scene, [{"id": "mv1", "title": "Saga", "description": "d", "release_date": "2024-01-01"}],
        label="[tt]", url_of=lambda m: extras.TT_MOVIE_URL % m["id"],
        index_of=lambda m: 2))
    assert stats["created"] == 1 and stats["linked"] == 1, stats
    payload = stash.inputs("sceneUpdate")[0]["groups"]
    assert {"group_id": "9001", "scene_index": 4} in payload      # 原有合集保留
    assert any(g.get("scene_index") == 2 for g in payload)        # 新合集带序号


@case
def test_apply_movies_updates_existing_and_is_idempotent():
    existing = {"id": "500", "name": "Saga", "urls": [], "synopsis": "",
                "director": "", "date": "", "front_image_path": ""}
    stash = FakeStash(groups=[existing])
    movie = {"id": "mv1", "title": "Saga", "description": "简介",
             "release_date": "2024-02-02", "image": "https://img/f.jpg"}
    asyncio.run(extras.apply_movies(stash, {"id": "1", "groups": []}, [movie], label="[tt]",
                                    url_of=lambda m: extras.TT_MOVIE_URL % m["id"]))
    upd = stash.inputs("groupUpdate")[0]
    assert upd["id"] == "500"
    assert upd["synopsis"] == "简介" and upd["date"] == "2024-02-02"
    assert upd["front_image"] == "https://img/f.jpg"
    assert upd["urls"] == [extras.TT_MOVIE_URL % "mv1"]
    assert not stash.inputs("groupCreate")
    # 同一场景第二次跑：已关联的 group 不重复追加
    scene2 = {"id": "1", "groups": [{"group": {"id": "500"}, "scene_index": None}]}
    stats = asyncio.run(extras.apply_movies(stash, scene2, [movie], label="[tt]",
                                            url_of=lambda m: extras.TT_MOVIE_URL % m["id"]))
    assert stats["linked"] == 0, stats


# ── 校验码 ──────────────────────────────────────────────────


def _settings(tmp):
    class S:
        config_dir = tmp

        def __init__(self):
            self.data = {"SCRAPE_ED2K_MAX_MB": 0, "CD2_GRPC": "127.0.0.1:19798",
                         "CD2_TOKEN": "", "SCRAPE_ED2K_TIMEOUT": 10}

        def get(self, key, default=None):
            return self.data.get(key, default)

    return S()


@case
def test_checksum_store_upsert_keeps_existing_values():
    with tempfile.TemporaryDirectory() as tmp:
        store = checksums.ChecksumStore(_settings(tmp))
        store.upsert("/115/a.mp4", "1", 100, {"ed2k": "abc", "sha1": "s1", "oshash": "o1"})
        store.upsert("/115/a.mp4", "1", 100, {"sha1": "s1"})       # 二次只带 sha1
        row = store.get_by_cd2_path("/115/a.mp4")
        assert row["ed2k"] == "abc", row        # 旧值不被 NULL 覆盖
        assert row["stash_scene_id"] == "1"
        assert store.get_by_hash("sha1", "s1")["cd2_path"] == "/115/a.mp4"
        stats = store.stats()
        assert stats["rows"] == 1 and stats["ed2k"] == 1, stats
        store.close()


@case
def test_checksum_reuse_and_link_format():
    assert checksums._same_content({"sha1": "AA"}, {"sha1": "aa"})
    assert not checksums._same_content({"sha1": "AA"}, {"sha1": "bb"})
    link = checksums.ed2k_link("/115/成人影视/a b.mp4", 12345, "f" * 32)
    assert link == "ed2k://|file|a b.mp4|12345|" + "f" * 32 + "|/", link
    assert checksums.ed2k_link("/115/a.mp4", 1, "") == ""


@case
def test_checksum_region_detection():
    assert checksums._region({"tags": [{"name": "欧美制作", "aliases": ["Non-JAV"]}]}) == "Non-JAV"
    assert checksums._region({"tags": [{"name": "日本影片", "aliases": ["JAV"]}]}) == "JAV"
    assert checksums._region({"tags": [], "code": "START-626"}) == "JAV"
    assert checksums._region({"tags": []}) == ""


# ── 写真 ────────────────────────────────────────────────────


@case
def test_gallery_skip_needs_all_endpoints_and_linked_images():
    from stashtool.scrape.sources import invalidate_boxes

    with tempfile.TemporaryDirectory() as tmp:
        settings = _settings(tmp)
        settings.data.update({"SCRAPE_GALLERY_ENABLED": True, "SCRAPE_GALLERY_PATH": tmp})
        pdir = os.path.join(tmp, "42")
        os.makedirs(pdir)
        stashdb = "https://stashdb.org/graphql"
        tpdb = "https://theporndb.net/graphql"
        performer = {"id": "42", "name": "X",
                     "stash_ids": [{"endpoint": stashdb, "stash_id": "s"},
                                   {"endpoint": tpdb, "stash_id": "t"}]}
        boxes = [{"endpoint": stashdb, "api_key": "k1"}, {"endpoint": tpdb, "api_key": "k2"}]
        index_file = os.path.join(pdir, "index.json")

        def write_index(**extra):
            payload = {"files": {}, "galleries": {stashdb: "7540"}, "performer_id": "42"}
            payload.update(extra)
            with open(index_file, "w", encoding="utf-8") as fh:
                json.dump(payload, fh)

        def run(box_list, who):
            """跑一次 _sync_one，返回「真的去 stash-box 问了哪些端点」。"""
            asked: List[str] = []

            async def fake_images(endpoint, key, stash_id):
                asked.append(endpoint)
                return []

            invalidate_boxes()
            syncer = gallery.GallerySyncer(settings, FakeStash(boxes=box_list))
            syncer._stashbox_images = fake_images        # 不联网，只记录问了谁
            asyncio.run(syncer._sync_one(who, tmp))
            return asked

        # ① 图库建过但一张图都没关联（半成品）→ 不能当已同步，要继续去问
        write_index()
        assert run(boxes, performer), "半成品 index 不应被当成已同步"

        # ② 图库齐了、图也关联过 → 直接跳过，一个 stash-box 请求都不发
        write_index(linked_total=8)
        performer_one = {"id": "42", "name": "X",
                         "stash_ids": [{"endpoint": stashdb, "stash_id": "s"}]}
        assert run([{"endpoint": stashdb, "api_key": "k1"}], performer_one) == []

        # ③ 后来补了一个端点（theporndb）→ 不能跳过，要补建那个图库
        asked = run(boxes, performer)
        assert tpdb in asked, asked
        assert stashdb in asked, asked


@case
def test_gallery_paths_helpers():
    assert gallery.domain_of("https://stashdb.org/graphql") == "stashdb.org"
    assert gallery.performer_page("https://stashdb.org/graphql", "abc") == \
        "https://stashdb.org/performers/abc"


@case
def test_tag_index_hits_english_alias():
    # tt/TPDB 给的是英文标签名，本地标签是中文 + 英文别名 → 必须复用而不是新建
    stash = FakeStash()
    ids = asyncio.run(write.ensure_tag_ids(stash, ["Anal", "Blowjob", "Brand New"]))
    assert ids[0] == "1" and ids[1] == "2"
    assert ids[2].startswith("10")          # 新标签走 tagCreate
    assert stash.inputs("tagCreate")         # 只在缺的时候建


def main() -> int:
    failed = 0
    for fn in CASES:
        try:
            fn()
            print(f"ok  {fn.__name__}")
        except Exception as exc:  # noqa: BLE001
            failed += 1
            print(f"FAIL {fn.__name__}: {exc}")
    print(f"{len(CASES) - failed}/{len(CASES)} 通过")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
