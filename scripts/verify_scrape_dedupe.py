"""重复文件检测（双 stash_id 场景）离线门禁。

跑法：`cd /path/to/stashtool/git/repos/stashtool && PYTHONPATH=. python3 scripts/verify_scrape_dedupe.py`

覆盖：oshash 跨场景成组 / 无 oshash 时 size+duration 容差边界 / 同场景多 files /
ed2k 不一致不成组 / stash_id_count 过滤变量 / 保留评分优先级 / 忽略清单持久化与过滤 /
分页与 stats 汇总 / 缓存命中不重扫 / 超上限 truncated /
队列侧 `map` 端点（只读缓存、绝不触发扫描、stale 标记、ignored 透传）。
"""
from __future__ import annotations

import asyncio
import json
import os
import sys
import tempfile
import time

from stashtool.scrape import dedupe, dedupe_delete
from verify_harness import FakeSettings
from stashtool.stash.client import StashError

PREFIX = "/netdisk/CloudDrive"
CASES = []


def case(fn):
    CASES.append(fn)
    return fn


# ── 夹具 ────────────────────────────────────────────────────


class FakeStash:
    """回放分页场景，并记下每次请求的变量（用来验证过滤条件）。

    扫描器现在走 `findFiles`（全库视频文件）：这里把场景夹具摊成文件行，并带上
    `scenes` 反向引用，形状与 Stash 一致；`findScenes` 仍然回场景行（门禁里还有
    直接喂场景行的用例）。
    """

    def __init__(self, scenes, per_page: int = 250):
        self.scenes = list(scenes)
        self.per_page = per_page
        self.calls = []

    def _files(self):
        out = []
        for scene_row in self.scenes:
            lite = {key: scene_row.get(key) for key in
                    ("id", "title", "code", "organized", "updated_at",
                     "studio", "tags", "performers", "stash_ids")}
            for file in scene_row.get("files") or []:
                out.append({**file, "scenes": [lite]})
        return out

    async def query(self, query: str, variables=None):
        variables = variables or {}
        self.calls.append({"query": query, "variables": variables})
        page = int(variables.get("page") or 1)
        per = variables.get("per")
        per = self.per_page if per in (None, 0) else int(per)   # -1 = 一次给全
        if "findFiles" in query:
            rows = self._files()
            chunk = rows if per < 0 else rows[(page - 1) * per: page * per]
            return {"findFiles": {"count": len(rows), "files": chunk}}
        chunk = self.scenes[(page - 1) * self.per_page: page * self.per_page]
        return {"findScenes": {"count": len(self.scenes), "scenes": chunk}}


def scene(scene_id, *, files, title="", studio="", performers=0, tags=0, stash_ids=2):
    return {
        "id": str(scene_id),
        "title": title,
        "code": "",
        "date": "",
        "organized": False,
        "updated_at": "",
        "studio": {"id": "9", "name": studio} if studio else None,
        "tags": [{"id": str(i)} for i in range(tags)],
        "performers": [{"id": str(i)} for i in range(performers)],
        "stash_ids": [{"endpoint": f"https://src{i}.example/graphql", "stash_id": f"x{i}"}
                      for i in range(stash_ids)],
        "files": files,
    }


def file_row(path, size, duration=None, *, oshash="", width=0, height=0, phash="",
             file_id=""):
    fps = []
    if oshash:
        fps.append({"type": "oshash", "value": oshash})
    if phash:
        fps.append({"type": "phash", "value": phash})
    row = {"path": path, "size": size, "duration": duration,
           "width": width, "height": height, "fingerprints": fps}
    if file_id:
        row["id"] = file_id
    return row


def settings_for(tmp, **extra):
    data = {"SCRAPE_STASH_PREFIX": PREFIX}
    data.update(extra)
    return FakeSettings(tmp, **data)


# ── 分组判据 ─────────────────────────────────────────────────


@case
def test_same_oshash_across_scenes_groups():
    rows = [
        scene(29762, files=[file_row(f"{PREFIX}/A/x.mp4", 1000, 2240.2, oshash="abc123")]),
        scene(29763, files=[file_row(f"{PREFIX}/B/y.mp4", 1000, 2240.0, oshash="abc123")]),
    ]
    groups = dedupe.build_groups(rows)
    assert len(groups) == 1, groups
    group = groups[0]
    assert group["kind"] == "oshash", group
    assert group["key"] == "oshash:abc123"
    assert len(group["members"]) == 2
    assert group["reclaim_bytes"] == 1000


@case
def test_size_duration_tolerance_boundary():
    with tempfile.TemporaryDirectory() as tmp:
        st = settings_for(tmp, SCRAPE_DUPLICATE_DURATION_TOLERANCE_SEC=2)
        rows = [
            scene(1, files=[file_row(f"{PREFIX}/A/x.mp4", 1000, 2240.0)]),
            scene(2, files=[file_row(f"{PREFIX}/B/y.mp4", 1000, 2241.0)]),
        ]
        groups = dedupe.build_groups(rows, settings=st, tolerance=2)
        assert len(groups) == 1, groups
        assert groups[0]["kind"] == "size"
        assert groups[0]["key"] == "size:1000:dur:2240", groups[0]["key"]

        rows = [
            scene(1, files=[file_row(f"{PREFIX}/A/x.mp4", 1000, 2240.0)]),
            scene(2, files=[file_row(f"{PREFIX}/B/y.mp4", 1000, 2243.0)]),
        ]
        assert dedupe.build_groups(rows, settings=st, tolerance=2) == []

        # 大小不同：即使时长一样也不成组
        rows = [
            scene(1, files=[file_row(f"{PREFIX}/A/x.mp4", 1000, 2240.0)]),
            scene(2, files=[file_row(f"{PREFIX}/B/y.mp4", 1001, 2240.0)]),
        ]
        assert dedupe.build_groups(rows, settings=st, tolerance=2) == []


@case
def test_same_scene_multi_files_group():
    rows = [scene(29762, files=[
        file_row(f"{PREFIX}/A/part1.mp4", 1000, 100.0, oshash="same"),
        file_row(f"{PREFIX}/A/part2.mp4", 1000, 100.0, oshash="same"),
    ])]
    groups = dedupe.build_groups(rows)
    assert len(groups) == 1, groups
    assert groups[0]["kind"] == "scene"
    assert groups[0]["scope"] == "scene"
    assert groups[0]["confidence"] == "strong"
    assert groups[0]["key"] == "scene:29762"
    assert "同一场景挂了多份文件" in groups[0]["advice"], groups[0]["advice"]


@case
def test_weak_group_marked_for_confirmation():
    """只有「大小 + 时长」证据 → confidence=weak、建议=待确认；不能当可清理。"""
    rows = [
        {"path": f"{PREFIX}/A/x.mp4", "size": 1000, "duration": 100.0,
         "fingerprints": [], "scenes": [{"id": "1", "title": ""}]},
        {"path": f"{PREFIX}/B/x.mkv", "size": 1000, "duration": 100.5,
         "fingerprints": [], "scenes": [{"id": "2", "title": ""}]},
    ]
    groups = dedupe.build_groups(rows)
    assert len(groups) == 1, groups
    group = groups[0]
    assert group["confidence"] == "weak", group
    assert "疑似" in group["advice"] or "证据只有大小+时长" in group["advice"], group["advice"]
    assert [m["recommendation"] for m in group["members"]] == ["建议保留", "待确认"], group


@case
def test_orphan_files_are_scanned():
    """没有被任何场景引用的视频文件也算成员（场景被删/入库失败留下的那份同样占盘）。"""
    rows = [
        {"path": f"{PREFIX}/A/x.mp4", "size": 1000, "duration": 100.0,
         "fingerprints": [{"type": "oshash", "value": "o1"}], "scenes": [{"id": "5", "title": "T"}]},
        {"path": f"{PREFIX}/B/x.mp4", "size": 1000, "duration": 100.0,
         "fingerprints": [{"type": "oshash", "value": "o1"}], "scenes": []},
    ]
    groups = dedupe.build_groups(rows)
    assert len(groups) == 1, groups
    assert groups[0]["scope"] == "files", groups[0]
    orphans = [m for m in groups[0]["members"] if not m["scene_id"]]
    assert len(orphans) == 1 and orphans[0]["scene_count"] == 0, groups[0]["members"]


@case
def test_stash_id_count_no_longer_decides_keep():
    """stash_id 更多不再赢：副本命名 + 下载目录的那份照样判成可清理。"""
    with tempfile.TemporaryDirectory() as tmp:
        st = settings_for(tmp)
        rows = [
            scene(1, stash_ids=4, title="T",
                  files=[file_row(f"{PREFIX}/下载/x (1).mp4", 1000, 100.0, oshash="a")]),
            scene(2, stash_ids=1, title="T",
                  files=[file_row(f"{PREFIX}/20_欧美AV/20-2_工作室/x.mp4", 1000, 100.0,
                                  oshash="a")]),
        ]
        group = dedupe.build_groups(rows, settings=st)[0]
        keep = group["keep"]
        assert keep["scene_id"] == "2", keep
        assert all("stash_id" not in reason for reason in
                   [r for m in group["members"] for r in (m.get("reasons") or [])]), group


@case
def test_exclude_paths_are_dropped():
    """排除路径（目录边界匹配）：命中的文件既不成组、也不会成为可清理成员。"""
    with tempfile.TemporaryDirectory() as tmp:
        st = settings_for(tmp, SCRAPE_DUPLICATE_EXCLUDE_PATHS=["/path/to/library", "/mnt/HDD_1/pt下载/"])
        rows = [
            # 命中排除路径：同 oshash 也不进池子
            {"path": "/path/to/library/A/x.mp4", "size": 1000, "duration": 100.0,
             "fingerprints": [{"type": "oshash", "value": "o1"}], "scenes": [{"id": "1"}]},
            {"path": "/mnt/HDD_1/pt下载/torrents/x.mp4", "size": 1000, "duration": 100.0,
             "fingerprints": [{"type": "oshash", "value": "o1"}], "scenes": [{"id": "2"}]},
            # 不命中：前缀只按目录边界匹配（/path/to/library2 和 /mnt/HDD_1/pt下载2 不算）
            {"path": "/path/to/library2/B/x.mp4", "size": 2000, "duration": 100.0,
             "fingerprints": [{"type": "oshash", "value": "o2"}], "scenes": [{"id": "3"}]},
            {"path": "/mnt/HDD_1/新式毛片/C/x.mp4", "size": 2000, "duration": 100.0,
             "fingerprints": [{"type": "oshash", "value": "o2"}], "scenes": [{"id": "4"}]},
        ]
        groups = dedupe.build_groups(rows, settings=st)
        assert len(groups) == 1, groups
        paths = sorted(m["path"] for m in groups[0]["members"])
        assert paths == ["/mnt/HDD_1/新式毛片/C/x.mp4", "/path/to/library2/B/x.mp4"], paths
        assert dedupe.exclude_prefixes(st) == ["/path/to/library", "/mnt/HDD_1/pt下载"]
        assert dedupe._count_excluded(rows, dedupe.exclude_prefixes(st)) == 2


@case
def test_ed2k_mismatch_never_groups():
    with tempfile.TemporaryDirectory() as tmp:
        st = settings_for(tmp)
        rows = [
            scene(1, files=[file_row(f"{PREFIX}/A/x.mp4", 1000, 2240.0, oshash="same")]),
            scene(2, files=[file_row(f"{PREFIX}/B/y.mp4", 1000, 2240.0, oshash="same")]),
        ]
        checksums = {
            "1": {"ed2k": "aaaa", "file_size": 1000, "cd2_path": ""},
            "2": {"ed2k": "bbbb", "file_size": 1000, "cd2_path": ""},
        }
        assert dedupe.build_groups(rows, settings=st, checksums=checksums) == []
        # 双方都缺 ed2k 时照旧成组（交叉确认只在双方都有值时生效）
        checksums = {"1": {"ed2k": "aaaa", "file_size": 1000}, "2": {"file_size": 1000}}
        assert len(dedupe.build_groups(rows, settings=st, checksums=checksums)) == 1


# ── 扫描器 ───────────────────────────────────────────────────


@case
def test_scan_pools_all_video_files():
    """候选池 = 全库视频文件：不再按 stash_id 数量过滤（旧口径会漏掉未刮副本）。"""
    with tempfile.TemporaryDirectory() as tmp:
        st = settings_for(tmp)
        scenes = [
            scene(1, stash_ids=0, files=[file_row(f"{PREFIX}/A/x.mp4", 1000, 2240.0, oshash="a")]),
            scene(2, stash_ids=1, files=[file_row(f"{PREFIX}/B/x.mp4", 1000, 2240.0, oshash="a")]),
            scene(3, stash_ids=2, files=[file_row(f"{PREFIX}/C/x.mp4", 1000, 2240.0, oshash="a")]),
        ]
        fake = FakeStash(scenes)
        scanner = dedupe.DuplicateScanner(st, fake)
        stat = asyncio.run(scanner.scan(force=True))
        assert stat["scanned_files"] == 3
        assert stat["file_count"] == 3
        assert stat["truncated"] is False
        assert fake.calls, "扫描必须真的请求 Stash"
        count_call = fake.calls[0]
        assert "findFiles" in count_call["query"] and "per_page: 0" in count_call["query"], count_call
        data_call = fake.calls[1]
        assert "findFiles" in data_call["query"]
        assert "per_page: $per" in data_call["query"], data_call["query"]
        assert data_call["variables"]["per"] == -1, "量不大时必须一次拿全（per_page: -1）"
        variables = json.dumps(data_call["variables"], ensure_ascii=False)
        assert "stash_id_count" not in variables, "不能再拿 stash_id 数量当候选池条件"
        assert data_call["variables"]["file_filter"]["path"]["modifier"] == "MATCHES_REGEX"
        assert "mp4" in data_call["variables"]["file_filter"]["path"]["value"]
        # 0/1/2 条 stash_id 的三个文件都进池子 → 成同一组
        assert scanner.view()["total"] == 1


@case
def test_pagination_and_stats_summary():
    with tempfile.TemporaryDirectory() as tmp:
        st = settings_for(tmp)
        scenes = []
        for index in range(5):
            pair = index * 2
            scenes.append(scene(100 + pair, files=[file_row(
                f"{PREFIX}/A/{index}.mp4", 1000 * (index + 1), 100.0, oshash=f"h{index}")]))
            scenes.append(scene(101 + pair, files=[file_row(
                f"{PREFIX}/B/{index}.mp4", 1000 * (index + 1), 100.0, oshash=f"h{index}")]))
        scanner = dedupe.DuplicateScanner(st, FakeStash(scenes))
        asyncio.run(scanner.scan(force=True))

        page1 = scanner.view(page=1, page_size=2)
        assert page1["total"] == 5, page1["total"]
        assert page1["pages"] == 3
        assert len(page1["items"]) == 2
        assert page1["stats"]["groups"] == 5
        assert page1["stats"]["redundant_files"] == 5
        assert page1["stats"]["scenes"] == 10, page1["stats"]
        assert page1["stats"]["scanned_files"] == 10
        assert page1["stats"]["file_count"] == 10

        page3 = scanner.view(page=3, page_size=2)
        assert len(page3["items"]) == 1
        # 组按可回收体积降序：第 1 页是最大的两组
        assert page1["items"][0]["reclaim_bytes"] > page1["items"][1]["reclaim_bytes"]
        expected = sum(1000 * (index + 1) for index in range(5))
        assert page1["stats"]["reclaim_bytes"] == expected, page1["stats"]


@case
def test_ignore_persistence_and_filtering():
    with tempfile.TemporaryDirectory() as tmp:
        st = settings_for(tmp)
        scenes = [
            scene(1, files=[file_row(f"{PREFIX}/A/x.mp4", 1000, 100.0, oshash="a")]),
            scene(2, files=[file_row(f"{PREFIX}/B/x.mp4", 1000, 100.0, oshash="a")]),
            scene(3, files=[file_row(f"{PREFIX}/C/y.mp4", 2000, 100.0, oshash="b")]),
            scene(4, files=[file_row(f"{PREFIX}/D/y.mp4", 2000, 100.0, oshash="b")]),
        ]
        scanner = dedupe.DuplicateScanner(st, FakeStash(scenes))
        asyncio.run(scanner.scan(force=True))
        key = scanner.view()["items"][0]["key"]

        dedupe.save_ignored(st, [key])
        assert dedupe.load_ignored(st) == [key]
        assert os.path.exists(dedupe.ignored_path(st))

        plain = scanner.view(ignored=False)
        assert plain["total"] == 1, plain["total"]
        assert all(not group["ignored"] for group in plain["items"])
        assert plain["stats"]["ignored_count"] == 1

        hidden = scanner.view(ignored=True)
        assert hidden["total"] == 1
        assert hidden["items"][0]["key"] == key
        assert hidden["items"][0]["ignored"] is True

        dedupe.save_ignored(st, [])
        assert scanner.view(ignored=False)["total"] == 2


@case
def test_cache_hit_does_not_rescan():
    with tempfile.TemporaryDirectory() as tmp:
        st = settings_for(tmp, SCRAPE_DUPLICATE_CACHE_MINUTES=10)
        scenes = [
            scene(1, files=[file_row(f"{PREFIX}/A/x.mp4", 1000, 100.0, oshash="a")]),
            scene(2, files=[file_row(f"{PREFIX}/B/x.mp4", 1000, 100.0, oshash="a")]),
        ]
        fake = FakeStash(scenes)
        scanner = dedupe.DuplicateScanner(st, fake)
        asyncio.run(scanner.scan(force=True))
        base = len(fake.calls)          # count + 一次全拿
        assert base == 2, fake.calls

        asyncio.run(scanner.ensure())
        assert len(fake.calls) == base, "TTL 内必须命中缓存"

        # 新实例也要读磁盘缓存（进程重启后不重扫）
        other = dedupe.DuplicateScanner(st, fake)
        views = other.view()
        assert views["total"] == 1
        assert len(fake.calls) == base

        asyncio.run(scanner.scan(force=True))
        assert len(fake.calls) == base * 2, "强制重扫必须真的再请求一次"


@case
def test_truncated_by_max_scenes():
    with tempfile.TemporaryDirectory() as tmp:
        st = settings_for(tmp, SCRAPE_DUPLICATE_MAX_SCENES=2)
        scenes = [
            scene(1, files=[file_row(f"{PREFIX}/A/x.mp4", 1000, 100.0, oshash="a")]),
            scene(2, files=[file_row(f"{PREFIX}/B/x.mp4", 1000, 100.0, oshash="a")]),
            scene(3, files=[file_row(f"{PREFIX}/C/x.mp4", 1000, 100.0, oshash="a")]),
        ]
        fake = FakeStash(scenes)
        scanner = dedupe.DuplicateScanner(st, fake)
        stat = asyncio.run(scanner.scan(force=True))
        assert stat["truncated"] is True
        assert stat["scanned_files"] == 2
        assert len(fake.calls) == 2, "count + 一次全拿（上限只截断结果，不多拉页）"
        assert fake.calls[1]["variables"]["per"] == -1
        assert scanner.view()["stats"]["truncated"] is True


@case
def test_large_library_falls_back_to_paging():
    """库比 SINGLE_SHOT_MAX 还大 → 退回分页（PAGE_SIZE/页），不再 250 条/页。"""
    with tempfile.TemporaryDirectory() as tmp:
        st = settings_for(tmp)
        scenes = [scene(i, files=[file_row(f"{PREFIX}/A/{i}.mp4", 1000, 100.0, oshash="same")])
                  for i in range(1, 6)]
        fake = FakeStash(scenes)
        old_single, old_page = dedupe.SINGLE_SHOT_MAX, dedupe.PAGE_SIZE
        dedupe.SINGLE_SHOT_MAX, dedupe.PAGE_SIZE = 2, 2   # 造出「5 条 > 一次上限 2」
        try:
            scanner = dedupe.DuplicateScanner(st, fake)
            stat = asyncio.run(scanner.scan(force=True))
        finally:
            dedupe.SINGLE_SHOT_MAX, dedupe.PAGE_SIZE = old_single, old_page
        assert stat["scanned_files"] == 5
        per_values = [call["variables"].get("per") for call in fake.calls[1:]]
        assert -1 not in per_values, f"超过一次上限就不该整包拉：{per_values}"
        assert per_values and all(value == 2 for value in per_values), per_values


# ── 保留评分 ─────────────────────────────────────────────────


@case
def test_keep_priority_metadata_then_path_then_id():
    with tempfile.TemporaryDirectory() as tmp:
        st = settings_for(tmp)
        # ① 元数据多的赢（哪怕场景 id 更大、路径不在规范根）
        rows = [
            scene(1, files=[file_row(f"{PREFIX}/下载/x.mp4", 1000, 100.0, oshash="a")]),
            scene(2, title="标题", studio="Studio", performers=2, tags=4,
                  files=[file_row(f"{PREFIX}/B/y.mp4", 1000, 100.0, oshash="a")]),
        ]
        group = dedupe.build_groups(rows, settings=st)[0]
        assert group["keep"]["scene_id"] == "2", group["keep"]
        assert "元数据更完整" in group["keep"]["reasons"][0]
        assert group["keep"]["score"] > [m for m in group["members"] if m["scene_id"] == "1"][0]["score"]

        # ② 元数据相同 → 规范根赢
        rows = [
            scene(1, title="T", files=[file_row(f"{PREFIX}/下载/x.mp4", 1000, 100.0, oshash="a")]),
            scene(2, title="T", files=[file_row(f"{PREFIX}/20_欧美AV/20-2_工作室/y.mp4",
                                                1000, 100.0, oshash="a")]),
        ]
        group = dedupe.build_groups(rows, settings=st)[0]
        assert group["keep"]["scene_id"] == "2", group["keep"]
        assert any("规范根" in reason for reason in group["keep"]["reasons"])

        # ③ 仍然相同 → 场景 id 升序
        rows = [
            scene(9, title="T", files=[file_row(f"{PREFIX}/20_欧美AV/20-2_工作室/x.mp4",
                                                1000, 100.0, oshash="a")]),
            scene(3, title="T", files=[file_row(f"{PREFIX}/20_欧美AV/20-2_工作室/y.mp4",
                                                1000, 100.0, oshash="a")]),
        ]
        group = dedupe.build_groups(rows, settings=st)[0]
        assert group["keep"]["scene_id"] == "3", group["keep"]
        assert [m["scene_id"] for m in group["members"]] == ["3", "9"]
        assert all(member["reasons"] for member in group["members"])
        assert group["members"][1]["reasons"][-1] == "可清理"


@case
def test_member_shape_and_checksum_crossfill():
    with tempfile.TemporaryDirectory() as tmp:
        st = settings_for(tmp)
        rows = [scene(1, files=[file_row(f"{PREFIX}/A/x.mp4", 1000, 100.0)])]
        rows.append(scene(2, files=[file_row(f"{PREFIX}/B/x.mp4", 1000, 100.0)]))
        checksums = {
            "1": {"ed2k": "e1", "sha1": "s1", "md5": "m1", "oshash": "aaa",
                  "video_width": 0, "file_size": 1000, "cd2_path": ""},
            "2": {"ed2k": "e1", "sha1": "s1", "md5": "m1", "oshash": "aaa",
                  "file_size": 1000, "cd2_path": ""},
        }
        group = dedupe.build_groups(rows, settings=st, checksums=checksums)[0]
        member = group["members"][0]
        for field in ("scene_id", "scene_title", "path", "size", "duration", "oshash",
                      "phash", "ed2k", "sha1", "md5", "stash_ids", "reasons", "score"):
            assert field in member, f"member 缺字段 {field}"
        assert member["oshash"] == "aaa", "校验码库的 oshash 应回填（单文件场景）"
        assert member["ed2k"] == "e1"
        assert all(set(row) == {"endpoint"} for row in member["stash_ids"])


@case
def test_api_contract_and_guard():
    from types import SimpleNamespace

    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from stashtool.scrape import api_dedupe

    with tempfile.TemporaryDirectory() as tmp:
        st = settings_for(tmp, ADMIN_AUTH_ENABLED=True, ACCESS_TOKEN="t0ken")
        scenes = [
            scene(1, files=[file_row(f"{PREFIX}/A/x.mp4", 1000, 100.0, oshash="a")]),
            scene(2, files=[file_row(f"{PREFIX}/B/x.mp4", 1000, 100.0, oshash="a")]),
            scene(3, files=[file_row(f"{PREFIX}/C/y.mp4", 2000, 100.0, oshash="b")]),
            scene(4, files=[file_row(f"{PREFIX}/D/y.mp4", 2000, 100.0, oshash="b")]),
        ]
        fake = FakeStash(scenes)
        app = FastAPI()
        app.state.settings = st
        app.state.scrape = SimpleNamespace(stash=fake, settings=st)
        app.include_router(api_dedupe.router)
        client = TestClient(app)

        url = "/admin/api/scrape/duplicates"
        assert client.get(url).status_code == 401, "管理接口必须鉴权"
        headers = {"X-Admin-Token": "t0ken"}
        first = client.get(url, headers=headers, params={"page_size": 1})
        assert first.status_code == 200, first.text
        body = first.json()
        assert body["total"] == 2 and len(body["items"]) == 1 and body["pages"] == 2, body
        assert body["stats"]["ignored_count"] == 0
        calls_after_first = len(fake.calls)
        client.get(url, headers=headers)
        assert len(fake.calls) == calls_after_first, "第二次 GET 必须命中缓存"

        # 队列侧的 map：鉴权同口径、只回请求到的场景、不触发扫描
        mapping = client.get(f"{url}/map", headers=headers, params={"scene_ids": "1, 2,99"})
        assert mapping.status_code == 200, mapping.text
        mapped = mapping.json()
        assert set(mapped["groups"]) == {"1", "2"}, mapped["groups"].keys()
        assert mapped["requested"] == 3 and mapped["found"] == 2, mapped
        assert mapped["stats"]["groups"] == 2
        assert len(fake.calls) == calls_after_first, "map 必须只读缓存"
        assert client.get(f"{url}/map", params={"scene_ids": "1"}).status_code == 401

        key = body["items"][0]["key"]
        ignored = client.post(f"{url}/ignore", headers=headers, json={"key": key, "ignored": True})
        assert ignored.status_code == 200, ignored.text
        assert ignored.json()["ignored_count"] == 1
        hidden = client.get(url, headers=headers, params={"ignored": 1}).json()
        assert hidden["total"] == 1 and hidden["items"][0]["key"] == key
        assert client.get(url, headers=headers).json()["total"] == 1

        rescanned = client.post(f"{url}/scan", headers=headers)
        assert rescanned.status_code == 200, rescanned.text
        assert rescanned.json()["groups"] == 2, rescanned.json()

        # 运行时未初始化 → 503（鉴权通过之后才检查）
        bare = FastAPI()
        bare.state.settings = st
        bare.include_router(api_dedupe.router)
        assert TestClient(bare).get(url, headers=headers).status_code == 503


@case
def test_scene_map_reads_cache_only():
    with tempfile.TemporaryDirectory() as tmp:
        st = settings_for(tmp)
        scenes = [
            scene(1, files=[file_row(f"{PREFIX}/A/x.mp4", 1000, 100.0, oshash="a")]),
            scene(2, files=[file_row(f"{PREFIX}/B/x.mp4", 1000, 100.0, oshash="a")]),
            scene(3, files=[file_row(f"{PREFIX}/C/y.mp4", 2000, 100.0, oshash="b")]),
        ]
        fake = FakeStash(scenes)
        scanner = dedupe.DuplicateScanner(st, fake)

        # 没有缓存：回 cached=False，而且绝不请求 Stash（队列 5–20 秒轮询一次）
        empty = scanner.map_for_scenes(["1", "3"])
        assert empty["cached"] is False and empty["groups"] == {}, empty
        assert fake.calls == [], "队列侧查询不得触发扫描"

        asyncio.run(scanner.scan(force=True))
        calls = len(fake.calls)
        fresh = dedupe.DuplicateScanner(st, fake).map_for_scenes(["1", "3", "2"])
        assert fresh["cached"] is True and fresh["stale"] is False, fresh
        assert set(fresh["groups"]) == {"1", "2"}, fresh["groups"].keys()
        assert fresh["requested"] == 3 and fresh["found"] == 2
        assert len(fake.calls) == calls, "读缓存不能再查 Stash"

        group = fresh["groups"]["1"][0]
        assert group["member_count"] == 2, group
        assert group["keep"]["scene_id"] in {"1", "2"}
        assert group["ignored"] is False
        for member in group["members"]:
            assert member["recommendation"] in {"建议保留", "可清理"}, member
            assert "ed2k" not in member and "score" not in member, "map 响应只带队列要用的字段"
        assert fresh["stats"]["groups"] == 1
        assert fresh["stats"]["reclaim_bytes"] == 1000
        # 请求里混进来的非数字/不存在的场景不该报错
        assert dedupe.DuplicateScanner(st, fake).map_for_scenes(["", "  ", None])["groups"] == {}


@case
def test_scene_map_stale_and_ignored():
    with tempfile.TemporaryDirectory() as tmp:
        st = settings_for(tmp, SCRAPE_DUPLICATE_CACHE_MINUTES=10)
        scenes = [
            scene(1, files=[file_row(f"{PREFIX}/A/x.mp4", 1000, 100.0, oshash="a")]),
            scene(2, files=[file_row(f"{PREFIX}/B/x.mp4", 1000, 100.0, oshash="a")]),
        ]
        asyncio.run(dedupe.DuplicateScanner(st, FakeStash(scenes)).scan(force=True))

        # 把缓存改成 1 小时前扫的：过期只标 stale，建议照给（不重扫）
        payload = json.load(open(dedupe.cache_path(st), encoding="utf-8"))
        payload["scanned_ts"] = time.time() - 3600
        with open(dedupe.cache_path(st), "w", encoding="utf-8") as fh:
            json.dump(payload, fh)
        stale = dedupe.DuplicateScanner(st, FakeStash([])).map_for_scenes(["1"])
        assert stale["cached"] is True and stale["stale"] is True, stale
        assert stale["groups"]["1"], "过期缓存照样给建议"

        # 忽略清单在 map 里透传（前端据此不再在队列里催）
        key = stale["groups"]["1"][0]["key"]
        dedupe.save_ignored(st, [key])
        ignored = dedupe.DuplicateScanner(st, FakeStash([])).map_for_scenes(["1"])
        assert ignored["groups"]["1"][0]["ignored"] is True
        assert ignored["stats"]["ignored_count"] == 1


@case
def test_keep_prefers_checksums_and_copy_name():
    """线上实测场景 29054：`x(1).mp4` 空手、`x.mp4` 有 ed2k/sha1，保留必须落在后者。"""
    with tempfile.TemporaryDirectory() as tmp:
        st = settings_for(tmp)
        base = f"{PREFIX}/115/新式毛片/MDCX/新欧美/归类后/目录001"
        copy_path = f"{base}/hucows.plum(1).mp4"
        plain_path = f"{base}/hucows.plum.mp4"
        rows = [scene(29054, title="HuCow Test", files=[
            file_row(copy_path, 1573616901, 949.35, oshash="fbdeadeb"),
            file_row(plain_path, 1573616901, 949.35, oshash="fbdeadeb"),
        ])]
        plain_row = {"cd2_path": plain_path[len(PREFIX):], "file_size": 1573616901,
                     "ed2k": "e652a1bf", "sha1": "CF1BF9A5"}
        checksums = {"scenes": {"29054": plain_row},
                     "files": {plain_path[len(PREFIX):]: plain_row}}
        group = dedupe.build_groups(rows, settings=st, checksums=checksums)[0]
        keep = group["keep"]
        assert keep["path"] == plain_path, keep["path"]
        assert keep["sha1"] == "CF1BF9A5" and keep["ed2k"] == "e652a1bf"
        assert "副本" in keep["reasons"][0], keep["reasons"]
        cleanable = [m for m in group["members"] if m["recommendation"] == "可清理"][0]
        assert cleanable["path"] == copy_path
        assert cleanable["sha1"] == "", "场景行不能糊到另一个文件头上"
        assert "副本" in cleanable["reasons"][0], cleanable["reasons"]


@case
def test_keep_prefers_checksums_when_names_clean():
    """两个名字都干净时，才有「校验码更全」这条判据；且它排在校验码之前的是副本命名。"""
    with tempfile.TemporaryDirectory() as tmp:
        st = settings_for(tmp)
        base = f"{PREFIX}/115/新欧美/归类后/目录001"
        clean_path, other_path = f"{base}/a.mp4", f"{base}/b.mp4"
        rows = [scene(7, title="T", files=[file_row(clean_path, 1000, 100.0, oshash="a"),
                                          file_row(other_path, 1000, 100.0, oshash="a")])]
        row = {"cd2_path": other_path[len(PREFIX):], "file_size": 1000, "sha1": "S9"}
        group = dedupe.build_groups(rows, settings=st,
                                    checksums={"files": {other_path[len(PREFIX):]: row}})[0]
        assert group["keep"]["path"] == other_path, group["keep"]["path"]
        assert "校验码更全" in group["keep"]["reasons"][0], group["keep"]["reasons"]


@case
def test_dup_name_penalty_ignores_year_but_flags_copies():
    assert dedupe._dup_name_penalty("/a/x(1).mp4") == 1
    assert dedupe._dup_name_penalty("/a/x（2）.mp4") == 1
    assert dedupe._dup_name_penalty("/a/x - 副本.mp4") == 1
    assert dedupe._dup_name_penalty("/a/x copy 2.mp4") == 1
    assert dedupe._dup_name_penalty("/a/Title (2021).mp4") == 0, "年份不是副本"
    assert dedupe._dup_name_penalty("/a/x.mp4") == 0


@case
def test_apply_checksums_keeps_plain_and_drops_conflicts():
    with tempfile.TemporaryDirectory() as tmp:
        st = settings_for(tmp)
        base = f"{PREFIX}/A"
        copy_path, plain_path = f"{base}/x(1).mp4", f"{base}/x.mp4"
        rows = [scene(1, title="T", files=[file_row(copy_path, 1000, 100.0, oshash="a"),
                                           file_row(plain_path, 1000, 100.0, oshash="a")])]
        # ① 没有任何校验码：副本命名已足以让保留落在原件上
        assert dedupe.build_groups(rows, settings=st)[0]["keep"]["path"] == plain_path

        # ② 只有副本有 sha1（原件还没算）：副本命名排在校验码之前，保留仍在原件
        copy_row = {"cd2_path": copy_path[len(PREFIX):], "file_size": 1000, "sha1": "S1"}
        with_copy = dedupe.build_groups(rows, settings=st,
                                        checksums={"files": {copy_path[len(PREFIX):]: copy_row}})
        assert with_copy[0]["keep"]["path"] == plain_path, with_copy[0]["keep"]["path"]

        # ③ 115 复核补齐原件 sha1（一致）→ 结论不变，理由仍是副本命名
        same = {plain_path: {"sha1": "S1", "size": 1000}, copy_path: {"sha1": "S1", "size": 1000}}
        fixed, stats = dedupe.apply_checksums(with_copy, same, settings=st)
        assert stats["filled"] == 1 and stats["dropped"] == 0, stats
        assert fixed[0]["keep"]["path"] == plain_path, fixed[0]["keep"]["path"]
        assert "副本" in fixed[0]["members"][1]["reasons"][0]

        # sha1 不一致 = 不是同一份文件：整组不再提示清理
        differ = {plain_path: {"sha1": "S1", "size": 1000}, copy_path: {"sha1": "S2", "size": 1000}}
        dropped, stats2 = dedupe.apply_checksums(
            dedupe.build_groups(rows, settings=st), differ, settings=st)
        assert dropped == [] and stats2["dropped"] == 1, stats2

        # 115 侧大小对不上：宁可不用这条 sha1
        wrong_size = {plain_path: {"sha1": "S1", "size": 999}}
        kept, stats3 = dedupe.apply_checksums(
            dedupe.build_groups(rows, settings=st), wrong_size, settings=st)
        assert stats3["filled"] == 0 and kept[0]["keep"]["path"] == plain_path


@case
def test_115_lookup_skipped_without_cd2():
    """没配 CD2 时不许去连（门禁/本机 dev 白等超时）。"""
    with tempfile.TemporaryDirectory() as tmp:
        st = settings_for(tmp)
        rows = [scene(1, files=[file_row(f"{PREFIX}/A/x.mp4", 1000, 100.0, oshash="a")]),
                scene(2, files=[file_row(f"{PREFIX}/B/x.mp4", 1000, 100.0, oshash="a")])]
        groups = dedupe.build_groups(rows, settings=st)
        assert dedupe.DuplicateScanner(st, FakeStash([]))._lookup_hashes(groups) == {}
        # 删除前的 115 复核同口径：没 CD2 一律「只有 oshash 证据」，不去连
        verdict = asyncio.run(dedupe_delete._verify_oshash(
            st, groups[0], [{"file_id": "1", "path": f"{PREFIX}/B/x.mp4", "size": 1000}]))
        assert verdict["1"]["code"] == "oshash_unverified", verdict


# ── 真删除（docs/96 §16.5） ──────────────────────────────────


class DeleteStash(FakeStash):
    """在 FakeStash 上补删除相关 RPC：记下调用、按需制造 primary 拦截。"""

    def __init__(self, scenes, *, primary_ids=(), boom=(), per_page: int = 250):
        super().__init__(scenes, per_page=per_page)
        self.primary_ids = set(primary_ids)   # 第一次删会报 cannot delete primary file
        self.boom = dict(boom)                # file_id -> 错误文本
        self.deleted = []
        self.flipped = []
        self.ops = []

    async def query(self, query: str, variables=None):
        variables = variables or {}
        text = (query or "").strip()
        if "deleteFiles" in text:
            file_id = str((variables.get("ids") or [""])[0])
            self.ops.append(("delete", file_id))
            if file_id in self.primary_ids:
                self.primary_ids.discard(file_id)
                raise StashError(f"cannot delete primary file /lib/{file_id}.mp4")
            if file_id in self.boom:
                raise StashError(self.boom[file_id])
            self.deleted.append(file_id)
            return {"deleteFiles": True}
        if "sceneUpdate" in text:
            self.ops.append(("primary", str(variables.get("file"))))
            self.flipped.append((str(variables.get("id")), str(variables.get("file"))))
            return {"sceneUpdate": {"id": str(variables.get("id"))}}
        if "findScene(" in text:
            self.ops.append(("files", str(variables.get("id"))))
            scene_id = str(variables.get("id"))
            for row in self.scenes:
                if str(row.get("id")) == scene_id:
                    return {"findScene": {"id": scene_id, "files": row.get("files") or []}}
            return {"findScene": None}
        return await super().query(query, variables)


def two_file_group(tmp, **extra):
    """同场景两份文件（keep 走 ed2k 证据更硬的那份），返回 (settings, group)。"""
    st = settings_for(tmp, **extra)
    rows = [scene(7, files=[
        file_row(f"{PREFIX}/A/x.mp4", 1000, 100.0, oshash="same", file_id="71"),
        file_row(f"{PREFIX}/B/x.mp4", 1000, 100.0, oshash="same", file_id="72"),
    ])]
    checksums = {"scenes": {"7": {"file_size": 1000, "ed2k": "E1", "oshash": "same"}},
                 "files": {"/A/x.mp4": {"file_size": 1000, "ed2k": "E1", "oshash": "same"}}}
    groups = dedupe.build_groups(rows, settings=st, checksums=checksums)
    assert len(groups) == 1, groups
    return st, groups[0]


@case
def test_delete_plan_guards():
    with tempfile.TemporaryDirectory() as tmp:
        _st, group = two_file_group(tmp)
        keep, dup = group["keep"], [m for m in group["members"] if m is not group["keep"]][0]
        assert keep["file_id"] == "71" and dup["file_id"] == "72", (keep, dup)

        # 默认 = 全部可清理成员；证据按强校验码优先
        # 注意：B（副本）自己那条 cd2 记录没有 ed2k，只有 oshash —— 场景行不再糊到第二个
        # 文件头上（那会把原件的 ed2k 算给副本，保留结论就反了），所以这里的证据是 oshash。
        plan = dedupe_delete.plan(group)
        assert [item["file_id"] for item in plan["items"]] == ["72"], plan
        assert plan["items"][0]["evidence"] == "oshash" and plan["blocked"] == [], plan
        assert plan["reclaim_bytes"] == 1000 and plan["keep"]["file_id"] == "71"

        # 传保留项 → 明确拒绝
        blocked = dedupe_delete.plan(group, [{"scene_id": "7", "path": keep["path"]}])
        assert blocked["items"] == [] and "保留" in blocked["blocked"][0]["error"]

        # 认不出来的路径 → 拒绝（客户端只用来定位，不当事实）
        unknown = dedupe_delete.plan(group, [{"scene_id": "7", "path": f"{PREFIX}/Z/nope.mp4"}])
        assert unknown["items"] == [] and "不在这个重复组里" in unknown["blocked"][0]["error"]

        # 没有强校验码、oshash 也对不上 → 证据不足
        weak = dict(group)
        weak["members"] = [dict(keep), {**dup, "ed2k": "", "oshash": "other"}]
        weak["keep"] = weak["members"][0]
        assert dedupe_delete.plan(weak)["items"] == []
        assert "没有一致的" in dedupe_delete.plan(weak)["blocked"][0]["error"]

        # 删完场景就没有文件了（跨场景单文件）→ 拒绝，提示先去 Stash 合并
        cross = dedupe.build_groups([
            scene(8, files=[file_row(f"{PREFIX}/A/y.mp4", 2000, 100.0, oshash="z", file_id="81")]),
            scene(9, files=[file_row(f"{PREFIX}/B/y.mp4", 2000, 100.0, oshash="z", file_id="91")]),
        ], settings=settings_for(tmp))
        plan = dedupe_delete.plan(cross[0])
        assert plan["items"] == [], plan
        assert "没有文件了" in plan["blocked"][0]["error"], plan["blocked"]

        # 缓存里没有 file id → 拒绝并让人重扫
        no_id = dict(group)
        no_id["members"] = [dict(keep), {**dup, "file_id": ""}]
        no_id["keep"] = no_id["members"][0]
        assert "没有这个文件的 id" in dedupe_delete.plan(no_id)["blocked"][0]["error"]


@case
def test_delete_execute_primary_flip_and_failures():
    with tempfile.TemporaryDirectory() as tmp:
        st, group = two_file_group(tmp)
        plan = dedupe_delete.plan(group)

        stash = DeleteStash([], primary_ids={"72"})
        result = asyncio.run(dedupe_delete.execute(stash, group, plan, settings=st,
                                                   force_oshash=True))
        assert result["deleted"][0]["file_id"] == "72", result
        assert result["deleted"][0]["primary_flipped"] == "71", "primary 应换到保留项"
        assert stash.ops == [("delete", "72"), ("primary", "71"), ("delete", "72")], stash.ops
        assert result["reclaim_bytes"] == 1000 and result["failed"] == []

        # 一条失败不拖累整条链：另一条照删
        stash2 = DeleteStash([], boom={"72": "boom"})
        result2 = asyncio.run(dedupe_delete.execute(stash2, group, plan, settings=st,
                                                    force_oshash=True))
        assert result2["deleted"] == [] and "boom" in result2["failed"][0]["error"], result2

        # primary 被拦且没有接替者 → 报错，不胡乱换 primary
        pool = DeleteStash([], primary_ids={"72"})
        async def no_successor(stash, group, item, deleting):
            return ""
        original = dedupe_delete._successor
        dedupe_delete._successor = no_successor
        try:
            result3 = asyncio.run(dedupe_delete.execute(pool, group, plan, settings=st,
                                                        force_oshash=True))
        finally:
            dedupe_delete._successor = original
        assert result3["deleted"] == [] and "primary" in result3["failed"][0]["error"], result3
        assert pool.flipped == [], "没接替者时不许换 primary"


@case
def test_delete_execute_oshash_gate():
    with tempfile.TemporaryDirectory() as tmp:
        st, group = two_file_group(tmp)
        # 把成员降级成「只有 oshash 证据」，模拟 115 复核前
        group = json.loads(json.dumps(group))
        for member in group["members"]:
            member["ed2k"] = member["sha1"] = member["md5"] = ""
        group["keep"] = next(m for m in group["members"] if m["path"].endswith("A/x.mp4"))
        plan = dedupe_delete.plan(group)
        assert plan["items"][0]["evidence"] == "oshash", plan

        original = dedupe_delete._verify_oshash

        # 115 复核一致 → 按 checksum 证据删
        async def agrees(settings, grp, items):
            return {item["file_id"]: {"evidence": "checksum"} for item in items}
        dedupe_delete._verify_oshash = agrees
        try:
            stash = DeleteStash([])
            ok = asyncio.run(dedupe_delete.execute(stash, group, plan, settings=st))
            assert ok["deleted"][0]["evidence"] == "checksum", ok

            # 复核拿不到哈希 → 默认不删
            async def unknown(settings, grp, items):
                return {item["file_id"]: {"code": "oshash_unverified", "error": "取不到 sha1"}
                        for item in items}
            dedupe_delete._verify_oshash = unknown
            stash2 = DeleteStash([])
            blocked = asyncio.run(dedupe_delete.execute(stash2, group, plan, settings=st))
            assert blocked["deleted"] == [] and stash2.deleted == [], blocked
            assert blocked["failed"][0]["code"] == "oshash_unverified", blocked
            # force_oshash 之后才真删
            forced = asyncio.run(dedupe_delete.execute(stash2, group, plan, settings=st,
                                                       force_oshash=True))
            assert forced["deleted"][0]["evidence"] == "oshash", forced

            # 哈希冲突 → 永远不删，force 也不行
            async def conflicts(settings, grp, items):
                return {item["file_id"]: {"code": "hash_conflict", "error": "sha1 不一致"}
                        for item in items}
            dedupe_delete._verify_oshash = conflicts
            stash3 = DeleteStash([])
            clashed = asyncio.run(dedupe_delete.execute(stash3, group, plan, settings=st,
                                                        force_oshash=True))
            assert clashed["deleted"] == [] and stash3.deleted == [], clashed
        finally:
            dedupe_delete._verify_oshash = original


@case
def test_delete_transfers_checksums_to_keep():
    """删掉本地副本后，它那条 ed2k 记录要转挂到 115 那份保留项上（docs/96 §16.5）。"""
    from stashtool.scrape.checksums import ChecksumStore

    with tempfile.TemporaryDirectory() as tmp:
        st, group = two_file_group(tmp)
        keep = group["keep"]
        assert keep["path"].endswith("A/x.mp4"), keep["path"]
        store = ChecksumStore(st)
        store.upsert("/A/x.mp4", "7", 1000, {"sha1": "A" * 40, "oshash": "same"})
        store.upsert("/B/x.mp4", "7", 1000, {"ed2k": "E" * 32, "oshash": "same"})
        store.close()

        plan = dedupe_delete.plan(group)
        stash = DeleteStash([])
        result = asyncio.run(dedupe_delete.execute(stash, group, plan, settings=st,
                                                   force_oshash=True))
        assert result["deleted"][0]["file_id"] == "72", result
        moved = result["checksums"]
        assert len(moved) == 1 and moved[0]["from"] == "/B/x.mp4" \
            and moved[0]["to"] == "/A/x.mp4", moved
        assert "ed2k" in moved[0]["fields"], moved
        assert "sha1" not in moved[0]["fields"], "保留项自己的 sha1 不该被算成搬过来的"

        store = ChecksumStore(st)
        try:
            assert store.get_by_cd2_path("/B/x.mp4") is None, "旧路径的死记录要删掉"
            row = store.get_by_cd2_path("/A/x.mp4")
            assert row["ed2k"] == "E" * 32 and row["sha1"] == "A" * 40, row
            assert row["stash_scene_id"] == "7" and row["file_size"] == 1000, row
        finally:
            store.close()

        # 保留项已经有 ed2k → 不覆盖，只清旧行
        store = ChecksumStore(st)
        store.upsert("/A/x.mp4", "7", 1000, {"ed2k": "K" * 32, "sha1": "A" * 40})
        store.upsert("/B/x.mp4", "7", 1000, {"ed2k": "E" * 32})
        store.close()
        stash2 = DeleteStash([])
        again = asyncio.run(dedupe_delete.execute(stash2, group, plan, settings=st,
                                                  force_oshash=True))
        assert again["checksums"][0]["fields"] == [], again["checksums"]
        assert again["checksums"][0]["conflicts"] == ["ed2k"], "两份都算过但值不同要报冲突"
        store = ChecksumStore(st)
        try:
            assert store.get_by_cd2_path("/A/x.mp4")["ed2k"] == "K" * 32, "保留项自己的 ed2k 被覆盖了"
            assert store.get_by_cd2_path("/B/x.mp4") is None, "旧行没清掉"
        finally:
            store.close()
        # 空串占位的老行同样要能被补上（NULLIF，不是纯 COALESCE）
        store = ChecksumStore(st)
        store.upsert("/A/x.mp4", "7", 1000, {"ed2k": "K" * 32})
        with store._lock:                    # upsert 会把空串写成 NULL，这里直接造空串
            store._conn.execute("UPDATE file_checksums SET ed2k='' WHERE cd2_path='/A/x.mp4'")
            store._conn.commit()
        store.upsert("/B/x.mp4", "7", 1000, {"ed2k": "E" * 32})
        store.close()
        asyncio.run(dedupe_delete.execute(DeleteStash([]), group, plan, settings=st,
                                          force_oshash=True))
        store = ChecksumStore(st)
        try:
            assert store.get_by_cd2_path("/A/x.mp4")["ed2k"] == "E" * 32, "空串占位挡住了补值"
        finally:
            store.close()

        # 删除失败 → 一条都不许转（记录必须还在旧路径）
        store = ChecksumStore(st)
        store.upsert("/B/x.mp4", "7", 1000, {"ed2k": "E" * 32})
        store.close()
        boom = DeleteStash([], boom={"72": "boom"})
        failed = asyncio.run(dedupe_delete.execute(boom, group, plan, settings=st,
                                                   force_oshash=True))
        assert failed["deleted"] == [] and failed["checksums"] == [], failed
        store = ChecksumStore(st)
        try:
            assert store.get_by_cd2_path("/B/x.mp4") is not None
        finally:
            store.close()


@case
def test_api_delete_endpoint():
    from types import SimpleNamespace

    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from stashtool.scrape import api_dedupe

    with tempfile.TemporaryDirectory() as tmp:
        st = settings_for(tmp, ADMIN_AUTH_ENABLED=True, ACCESS_TOKEN="t0ken")
        groups = dedupe.build_groups([
            scene(7, files=[
                file_row(f"{PREFIX}/A/x.mp4", 1000, 100.0, oshash="same", file_id="71"),
                file_row(f"{PREFIX}/B/x.mp4", 1000, 100.0, oshash="same", file_id="72"),
            ])
        ], settings=st)
        stash = DeleteStash([
            scene(7, files=[
                file_row(f"{PREFIX}/A/x.mp4", 1000, 100.0, oshash="same", file_id="71"),
                file_row(f"{PREFIX}/B/x.mp4", 1000, 100.0, oshash="same", file_id="72"),
            ])
        ])
        app = FastAPI()
        app.state.settings = st
        app.state.scrape = SimpleNamespace(stash=stash, settings=st)
        app.include_router(api_dedupe.router)
        client = TestClient(app)
        headers = {"X-Admin-Token": "t0ken"}
        url = "/admin/api/scrape/duplicates/delete"

        assert client.post(url, json={"key": "scene:7"}).status_code == 401
        assert client.post(url, headers=headers, json={}).status_code == 400
        assert client.post(url, headers=headers,
                           json={"key": "x", "targets": [{"path": "p"}]}).status_code == 400
        assert client.post(url, headers=headers, json={"key": "nope"}).status_code == 404

        # dry_run：只回计划，一条 RPC 都不发
        calls = len(stash.calls)
        preview = client.post(url, headers=headers, json={"key": "scene:7", "dry_run": True})
        assert preview.status_code == 200, preview.text
        assert preview.json()["items"][0]["file_id"] == "72", preview.json()
        assert len(stash.calls) == calls and stash.deleted == [], "dry_run 不许动文件"

        # 实删：oshash 证据 + 没配 CD2 → 默认拒；force 后才删，并刷掉缓存
        denied = client.post(url, headers=headers, json={"key": "scene:7"})
        assert denied.status_code == 200 and denied.json()["deleted"] == [], denied.text
        assert denied.json()["failed"][0]["code"] == "oshash_unverified", denied.json()

        done = client.post(url, headers=headers, json={"key": "scene:7", "force_oshash": True})
        assert done.status_code == 200, done.text
        body = done.json()
        assert body["ok"] is True and body["deleted"][0]["file_id"] == "72", body
        assert stash.deleted == ["72"], stash.deleted
        assert body["stats"] and body["stats"]["groups"] == 1, body["stats"]
        cache_file = os.path.join(tmp, "scrape", "dedupe-cache.json")
        assert os.path.exists(cache_file), "删完要重扫写回缓存"

        # 只删指定的那一行（targets 定位）也能走通
        stash.deleted.clear()
        again = client.post(url, headers=headers, json={
            "key": "scene:7", "force_oshash": True,
            "targets": [{"scene_id": "7", "path": f"{PREFIX}/B/x.mp4"}]})
        assert again.status_code == 200 and stash.deleted == ["72"], again.text


@case
def test_api_delete_all_endpoint():
    from types import SimpleNamespace

    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from stashtool.scrape import api_dedupe

    def pair(scene_id, base, size, oshash):
        return scene(scene_id, files=[
            file_row(f"{PREFIX}/A/{base}.mp4", size, 100.0, oshash=oshash, file_id=f"{scene_id}1"),
            file_row(f"{PREFIX}/B/{base}.mp4", size, 100.0, oshash=oshash, file_id=f"{scene_id}2"),
        ])

    with tempfile.TemporaryDirectory() as tmp:
        st = settings_for(tmp, ADMIN_AUTH_ENABLED=True, ACCESS_TOKEN="t0ken")
        stash = DeleteStash([
            pair(11, "a", 1000, "aa"), pair(12, "b", 2000, "bb"), pair(13, "c", 3000, "cc"),
        ])
        app = FastAPI()
        app.state.settings = st
        app.state.scrape = SimpleNamespace(stash=stash, settings=st)
        app.include_router(api_dedupe.router)
        client = TestClient(app)
        headers = {"X-Admin-Token": "t0ken"}
        url = "/admin/api/scrape/duplicates/delete-all"

        assert client.post(url, json={}).status_code == 401          # 鉴权同口径

        client.get("/admin/api/scrape/duplicates", headers=headers)   # 先扫一轮写缓存
        payload = json.load(open(dedupe.cache_path(st), encoding="utf-8"))
        assert sorted(str(g["key"]) for g in payload["groups"]) == ["scene:11", "scene:12", "scene:13"]
        dedupe.save_ignored(st, ["scene:13"])                        # 忽略的组一键清理不碰

        calls = len(stash.calls)
        preview = client.post(url, headers=headers, json={"dry_run": True})
        assert preview.status_code == 200, preview.text
        body = preview.json()
        assert body["dry_run"] is True and body["groups"] == 2, body
        assert len(body["items"]) == 2 and body["reclaim_bytes"] == 3000, body
        assert len(stash.calls) == calls and stash.deleted == [], "dry_run 不许发 RPC"

        # 只有 oshash 证据 + 没配 CD2：默认一条都不删，全部落进 failed
        denied = client.post(url, headers=headers, json={})
        assert denied.status_code == 200, denied.text
        assert denied.json()["deleted"] == [] and stash.deleted == [], denied.json()
        assert {row["code"] for row in denied.json()["failed"]} == {"oshash_unverified"}, denied.json()

        # force_oshash（页面二次确认）才真删：忽略组的 132 一条不动
        done = client.post(url, headers=headers, json={"force_oshash": True})
        assert done.status_code == 200, done.text
        out = done.json()
        assert sorted(stash.deleted) == ["112", "122"], stash.deleted
        assert out["ok"] is True and out["groups_cleaned"] == 2 and out["reclaim_bytes"] == 3000, out
        assert out["stats"] is not None, "删完要重扫写回缓存"
        assert os.path.exists(os.path.join(tmp, "scrape", "dedupe-cache.json"))

        # 没有可清理成员时不该报错，也不该动文件
        stash.deleted.clear()
        dedupe.save_ignored(st, ["scene:11", "scene:12", "scene:13"])
        empty = client.post(url, headers=headers, json={"force_oshash": True})
        assert empty.status_code == 200 and empty.json()["deleted"] == [], empty.text
        assert stash.deleted == []

        # max_groups 类型不对 → 400（别拿字符串去比较）
        assert client.post(url, headers=headers,
                           json={"max_groups": "many"}).status_code == 400


def main() -> int:
    failed = 0
    for fn in CASES:
        try:
            fn()
            print(f"ok   {fn.__name__}")
        except Exception as exc:  # noqa: BLE001
            failed += 1
            print(f"FAIL {fn.__name__}: {exc}")
    print(f"{len(CASES) - failed}/{len(CASES)} 通过")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
