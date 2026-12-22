"""下载整体流程规则门禁（离线）：主/备用网盘、投递路由、完成后移动/复制规则。

    PYTHONPATH=. python3 scripts/verify_download_flow_rules.py

覆盖：
1. 设置 schema / 保存校验（DOWNLOAD_PRIMARY_BACKEND / _FALLBACK_ENABLED /
   _ROUTE_RULES / _CLASSIFY_RULES / _RESCAN_ENABLED）。
2. 路由规则按任务名（关键词/正则）覆盖主网盘与离线落点；未命中走全局主网盘。
3. PikPak 主网盘：超时/报错兜底投 115；115 先完成则采用 115、删 PikPak 任务；
   备用网盘关闭时不投 115、也不把另一侧失败连累成任务失败。
4. 完成后移动规则：按来源网盘/名称选规则、自定义目标目录与标签；
   action=copy 走 CopyFile 保留源，action=move 走 MoveFile；归档收尾按规则删/留本地。
5. 归桶后重扫开关关闭时直接完成、不提交 Stash 扫描。
"""
from __future__ import annotations

import asyncio
import json
import os
import shutil
import sys
import tempfile
import time

from stashtool.downloads import classify, flow_rules
from stashtool.downloads import store as st
from stashtool.downloads.manager import DownloadManager
from stashtool.settings import FIELDS_BY_KEY, Settings

CASES = []


def case(fn):
    CASES.append(fn)
    return fn


class _Settings:
    """最小 settings 替身（manager 只调 .get() + .config_dir + get 兜底 None）。"""

    def __init__(self, config_dir, **values):
        self.config_dir = config_dir
        base = {
            "DOWNLOADS_ENABLED": True,
            "CD2_GRPC": "127.0.0.1:1",
            "CD2_TOKEN": "t",
            "DOWNLOAD_115_DIR": "/115",
            "DOWNLOAD_PIKPAK_DIR": "/三号",
            "DOWNLOAD_PIKPAK_MOUNT": "/pikpak",
            "DOWNLOAD_CLASSIFY_ENABLED": True,
            "DOWNLOAD_CLASSIFY_ROOT": "/cd2/root",
            "DOWNLOAD_CLASSIFY_PERSONAL": "20-1_个人",
            "DOWNLOAD_CLASSIFY_STUDIO": "20-2_工作室",
            "DOWNLOAD_CLASSIFY_KEYWORDS": "onlyfans,fansly",
            "DOWNLOAD_BUCKET_PREFIX": "目录",
            "DOWNLOAD_BUCKET_SIZE": 2000,
            "DOWNLOAD_POLL_SECONDS": 30,
            "DOWNLOAD_FALLBACK_MINUTES": 5,
            "DOWNLOAD_HOT_MINUTES": 60,
            "DOWNLOAD_PIKPAK_RETRY_SECONDS": 600,
            "SCRAPE_ENABLED": False,
            "SCRAPE_CHECKSUM_ENABLED": False,
        }
        base.update(values)
        self.values = base

    def get(self, key, default=None):
        value = self.values.get(key, default)
        return default if value is None else value


class FakeCD2:
    def __init__(self):
        self.folders: dict[str, list[dict]] = {}
        self.offlines: list[tuple[str, str]] = []
        self.moves: list[tuple[list[str], str]] = []
        self.copies: list[tuple[list[str], str]] = []
        self.deleted: list[list[str]] = []
        self.removed: list[tuple] = []
        self.cleaned: list[str] = []
        self.fail_add = None
        self.add_message = "ok"

    def ensure_folder(self, path):
        self.folders.setdefault(path.rstrip("/") or "/", [])

    def offline_account(self, folder):
        return {"cloudName": "115cloud", "cloudAccountId": "1", "cloudNameCn": "115"}

    def add_offline(self, magnet, folder):
        if self.fail_add:
            raise self.fail_add
        self.offlines.append((folder, magnet))
        if self.add_message != "ok":
            return {"ok": False, "message": self.add_message}
        return {"ok": True, "message": "ok"}

    def remove_offline(self, cloud, account, info_hashes, delete_files=True, path=""):
        self.removed.append((tuple(info_hashes), bool(delete_files), path))

    def list_offline(self, cloud, account, page=1):
        return {"files": [], "pageCount": 1}

    def sub_files(self, path, force_refresh=False):
        base = path.rstrip("/") or "/"
        return [dict(row, path=row.get("path") or f"{base}/{row['name']}")
                for row in self.folders.get(base, [])]

    def find_child(self, folder, name):
        base = folder.rstrip("/") or "/"
        for row in self.folders.get(base, []):
            if row.get("name") == name:
                return dict(row, path=row.get("path") or f"{base}/{name}")
        return None

    def copy_file(self, paths, dest, conflict=None, timeout=None):
        self.copies.append((list(paths), dest))
        return {"ok": True, "message": ""}

    def move_file(self, paths, dest, conflict=None, timeout=None, recursive=True):
        self.moves.append((list(paths), dest))
        return {"ok": True, "message": ""}

    def delete_files(self, paths):
        self.deleted.append(list(paths))
        for path in paths:
            folder, _, name = str(path).rpartition("/")
            rows = self.folders.get(folder.rstrip("/") or "/")
            if rows is not None:
                self.folders[folder.rstrip("/") or "/"] = [r for r in rows if r.get("name") != name]
        self.cleaned.append("deleted:" + ",".join(paths))

    def copy_progress(self, bucket, name):
        return None


class FakePikPak:
    def __init__(self):
        self.offlines: list[tuple[str, str]] = []
        self.task_row = None
        self.deleted: list[str] = []
        self.fail_offline = None

    def ensure_folder(self, path):
        return None

    def offline(self, magnet, folder=""):
        if self.fail_offline:
            raise self.fail_offline
        self.offlines.append((folder, magnet))
        return {"id": "pk-test", "name": "test"}

    def task(self, task_id):
        return self.task_row

    def delete_task(self, task_id):
        self.deleted.append(task_id)


def _manager(tmp, fake_cd2=None, fake_pk=None, **values):
    settings = _Settings(tmp, **values)
    manager = DownloadManager(settings)
    cd2 = fake_cd2 or FakeCD2()
    pk = fake_pk or FakePikPak()
    manager.__dict__["_test_cd2"] = cd2
    manager.__dict__["_test_pikpak"] = pk
    type(manager).cd2 = property(lambda self: self.__dict__["_test_cd2"])
    type(manager).pikpak = property(lambda self: self.__dict__["_test_pikpak"])
    manager._ensure_folder = staticmethod(lambda client, path: client.ensure_folder(path))
    return manager, cd2, pk


# ─────────────────────────────────────────────── 1. schema / 保存校验


@case
def test_schema_and_validation():
    expected = {
        "DOWNLOAD_PRIMARY_BACKEND": "select",
        "DOWNLOAD_FALLBACK_ENABLED": "bool",
        "DOWNLOAD_ROUTE_RULES": "json",
        "DOWNLOAD_CLASSIFY_RULES": "json",
        "DOWNLOAD_RESCAN_ENABLED": "bool",
    }
    for key, type_name in expected.items():
        field = FIELDS_BY_KEY.get(key)
        assert field is not None, f"缺少设置字段 {key}"
        assert field.group == "downloads" and field.type == type_name, key
        assert field.restart is False, key
    assert FIELDS_BY_KEY["DOWNLOAD_PRIMARY_BACKEND"].default == "cd2"

    tmp = tempfile.mkdtemp(prefix="flow-rules-")
    try:
        settings = Settings(tmp)
        settings.update({
            "DOWNLOAD_PRIMARY_BACKEND": "pikpak",
            "DOWNLOAD_FALLBACK_ENABLED": False,
            "DOWNLOAD_ROUTE_RULES": [{
                "label": "OF→PikPak", "keywords": "onlyfans, fansly", "regex": "^OF",
                "backend": "pikpak", "dir": "/三号/精选", "enabled": True}],
            "DOWNLOAD_CLASSIFY_RULES": [
                {"id": "personal", "label": "个人", "from": ["cd2"],
                 "keywords": "onlyfans", "dir": "20-1_个人", "action": "copy"},
                {"id": "default", "label": "默认", "dir": "20-2_工作室", "action": "move"}],
            "DOWNLOAD_RESCAN_ENABLED": False,
        })
        assert settings.get("DOWNLOAD_PRIMARY_BACKEND") == "pikpak"
        assert settings.get("DOWNLOAD_FALLBACK_ENABLED") is False
        route = settings.get("DOWNLOAD_ROUTE_RULES")[0]
        assert route["keywords"] == ["onlyfans", "fansly"] and route["backend"] == "pikpak"
        rules = settings.get("DOWNLOAD_CLASSIFY_RULES")
        assert rules[0]["id"] == "personal" and rules[0]["action"] == "copy"
        assert rules[1]["from"] == [] and rules[1]["action"] == "move"

        bad_patches = [
            {"DOWNLOAD_ROUTE_RULES": [{"backend": "nope"}]},
            {"DOWNLOAD_ROUTE_RULES": [{"dir": "relative/path"}]},
            {"DOWNLOAD_ROUTE_RULES": [{"label": "空规则"}]},
            {"DOWNLOAD_ROUTE_RULES": [{"regex": "(", "backend": "cd2"}]},
            {"DOWNLOAD_ROUTE_RULES": "not-json"},
            {"DOWNLOAD_CLASSIFY_RULES": [{"id": "dup", "dir": "a"}, {"id": "dup", "dir": "b"}]},
            {"DOWNLOAD_CLASSIFY_RULES": [{"id": "bad", "dir": "a", "action": "teleport"}]},
            {"DOWNLOAD_CLASSIFY_RULES": [{"id": "bad", "from": ["s3"], "dir": "a"}]},
            {"DOWNLOAD_CLASSIFY_RULES": [{"id": "bad", "dir": ""}]},
            {"DOWNLOAD_PRIMARY_BACKEND": "ftp"},
        ]
        for patch in bad_patches:
            try:
                settings.update(patch)
            except ValueError:
                pass
            else:
                raise AssertionError(f"应拒绝：{patch}")
        generated = flow_rules.normalize_move_rules([{"dir": "a"}, {"dir": "b"}])
        assert [r["id"] for r in generated] == ["rule-1", "rule-2"]
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


# ─────────────────────────────────────────────── 2. 路由规则选主网盘/落点


@case
def test_route_rules_pick_primary_and_dir():
    async def run():
        tmp = tempfile.mkdtemp(prefix="flow-route-")
        try:
            manager, cd2, pk = _manager(
                tmp,
                DOWNLOAD_PRIMARY_BACKEND="cd2",
                DOWNLOAD_ROUTE_RULES=[
                    {"label": "OF→PikPak", "keywords": ["onlyfans"], "backend": "pikpak",
                     "dir": "/三号/精选", "enabled": True},
                    {"label": "4K→115", "regex": r"\b4K\b", "dir": "/115/4K", "enabled": True},
                ])
            task, dup = manager.submit(info_hash="a" * 40, name="OnlyFans 某合集",
                                       magnet="magnet:?xt=urn:btih:" + "a" * 40, size=1000)
            assert not dup
            for _ in range(20):
                await asyncio.sleep(0.01)
            fresh = manager.store.get(task.id)
            assert fresh["route_backend"] == "pikpak", fresh
            assert fresh["folder_pikpak"] == "/三号/精选", fresh["folder_pikpak"]
            assert fresh["state"] == st.DOWNLOADING and fresh["backend"] == "pikpak"
            assert pk.offlines == [("/三号/精选", "magnet:?xt=urn:btih:" + "a" * 40)], pk.offlines
            assert cd2.offlines == []
            events = [e["kind"] for e in manager.store.events(task.id)]
            assert "route" in events and "submit-pikpak" in events, events

            # regex 规则 + backend 留空 = 沿用全局 cd2，只覆盖落点
            task2, _ = manager.submit(info_hash="b" * 40, name="Some 4K Movie",
                                      magnet="magnet:?xt=urn:btih:" + "b" * 40, size=1000)
            for _ in range(20):
                await asyncio.sleep(0.01)
            fresh2 = manager.store.get(task2.id)
            assert fresh2["route_backend"] == "cd2", fresh2
            assert fresh2["folder_115"] == "/115/4K", fresh2["folder_115"]
            assert fresh2["state"] == st.DOWNLOADING and cd2.offlines, fresh2
            assert cd2.offlines[-1][0] == "/115/4K"
        finally:
            shutil.rmtree(tmp, ignore_errors=True)
    asyncio.run(run())

    # 未命中规则 → 全局主网盘；大小写不敏感
    assert flow_rules.pick_route(["Normal Title"], flow_rules.normalize_route_rules(
        [{"keywords": ["onlyfans"], "backend": "pikpak"}])) == {}
    assert flow_rules.pick_route(["ONLYFANS 合集"], flow_rules.normalize_route_rules(
        [{"keywords": ["onlyfans"], "backend": "pikpak"}]))["backend"] == "pikpak"


# ─────────────────────────────────────────────── 3. 主 PikPak 兜底 115 / 备用开关


@case
def test_pikpak_primary_fallback_and_winner():
    async def run():
        tmp = tempfile.mkdtemp(prefix="flow-fallback-")
        try:
            manager, cd2, pk = _manager(
                tmp, DOWNLOAD_PRIMARY_BACKEND="pikpak", DOWNLOAD_FALLBACK_ENABLED=True,
                DOWNLOAD_FALLBACK_MINUTES=5)
            now = int(time.time())
            task = manager.store.create(
                info_hash="c" * 40, name="Clip", magnet="magnet:?xt=urn:btih:" + "c" * 40,
                size=1000, folder_115="/115", folder_pikpak="/三号")
            manager.store.update(task.id, state=st.DOWNLOADING, route_backend="pikpak",
                                 backend="pikpak", pikpak_task_id="pk1",
                                 submitted_pikpak_at=now - 3600, stage_started_at=now - 3600,
                                 hot=1)
            task = manager.store.get(task.id)
            pk.task_row = {"id": "pk1", "name": "Clip", "phase": "PHASE_TYPE_RUNNING",
                           "progress": 10, "file_size": 1000}
            task = await manager._poll_download(task)
            fresh = manager.store.get(task.id)
            assert fresh["submitted_115_at"] > 0, "超时应兜底投 115"
            assert cd2.offlines and cd2.offlines[0][0] == "/115", cd2.offlines
            assert fresh["state"] == st.DOWNLOADING
            kinds = [e["kind"] for e in manager.store.events(task.id)]
            assert "submit-115" in kinds, kinds

            # 115 先完成：采用 115、删 PikPak 任务（不复制本地、直接进归类）
            cd2.folders["/115"] = [{"name": "Clip", "size": 1000, "isDirectory": False}]
            called = {}

            async def fake_start_copy(t, *, source_kind, source_name=""):
                called.update(kind=source_kind, name=source_name)
                return manager.store.get(t.id)

            manager._start_copy = fake_start_copy  # type: ignore[assignment]
            fresh["hot"] = 1
            await manager._poll_download(fresh)
            assert called.get("kind") == "115", called
            assert pk.deleted == ["pk1"], pk.deleted
            task2 = manager.store.get(task.id)
            # 状态未变（fake_start_copy 没推进），但事件已记 115-done + pikpak-cancel
            kinds = [e["kind"] for e in manager.store.events(task2.id)]
            assert "115-done" in kinds and "pikpak-cancel" in kinds, kinds
        finally:
            shutil.rmtree(tmp, ignore_errors=True)
    asyncio.run(run())


@case
def test_fallback_disabled_waits_for_primary():
    async def run():
        tmp = tempfile.mkdtemp(prefix="flow-nofallback-")
        try:
            manager, cd2, pk = _manager(
                tmp, DOWNLOAD_PRIMARY_BACKEND="pikpak", DOWNLOAD_FALLBACK_ENABLED=False)
            now = int(time.time())
            task = manager.store.create(
                info_hash="d" * 40, name="Clip", magnet="magnet:?xt=urn:btih:" + "d" * 40,
                size=1000, folder_115="/115", folder_pikpak="/三号")
            manager.store.update(task.id, state=st.DOWNLOADING, route_backend="pikpak",
                                 backend="pikpak", pikpak_task_id="pk2",
                                 submitted_pikpak_at=now - 3600)
            pk.task_row = {"id": "pk2", "name": "Clip", "phase": "PHASE_TYPE_RUNNING",
                           "progress": 50, "file_size": 1000}
            fresh = await manager._poll_download(manager.store.get(task.id))
            fresh = manager.store.get(task.id)
            assert cd2.offlines == [], "备用关闭不应投 115"
            assert fresh["submitted_115_at"] == 0
            assert fresh["state"] == st.DOWNLOADING

            # PikPak 明确报错且备用关闭 → 任务失败（不再无限挂）
            pk.task_row = {"id": "pk2", "name": "Clip", "phase": "PHASE_TYPE_ERROR",
                           "progress": 0, "file_size": 1000,
                           "error": "link invalid"}
            fresh = await manager._poll_download(manager.store.get(task.id))
            fresh = manager.store.get(task.id)
            assert fresh["state"] == st.FAILED, fresh
            assert cd2.offlines == []
        finally:
            shutil.rmtree(tmp, ignore_errors=True)
    asyncio.run(run())


# ─────────────────────────────────────────────── 4. 完成后移动/复制规则


@case
def test_move_rules_target_label_and_action():
    async def run():
        tmp = tempfile.mkdtemp(prefix="flow-move-")
        try:
            rules = [
                {"id": "personal", "label": "个人精选", "from": ["cd2"],
                 "keywords": ["onlyfans"], "dir": "精选/个人", "action": "copy"},
                {"id": "pikpak-only", "label": "PikPak 专桶", "from": ["pikpak"],
                 "keywords": [], "dir": "/abs/pikpak", "action": "move"},
                {"id": "default", "label": "默认工作室", "keywords": [],
                 "dir": "20-2_工作室", "action": "move"},
            ]
            manager, cd2, pk = _manager(
                tmp, DOWNLOAD_CLASSIFY_RULES=rules,
                DOWNLOAD_CLASSIFY_ROOT="/cd2/root")
            station = "/115/中转"
            cd2.folders["/115/中转"] = [
                {"name": "Clip OnlyFans.mp4", "size": 1000, "isDirectory": False},
                {"name": "Extra.mp4", "size": 1000, "isDirectory": False},
            ]
            task = manager.store.create(
                info_hash="e" * 40, name="Clip OnlyFans", magnet="magnet:?xt=urn:btih:" + "e" * 40,
                size=2200, folder_115="/115", folder_pikpak="/三号")
            manager.store.update(task.id, state=st.COPYING, path_115=station,
                                 next_check_at=0, hot=1)
            task = await manager._start_classify(manager.store.get(task.id), station)
            fresh = manager.store.get(task.id)
            assert fresh["classify_class"] == "personal", fresh["classify_class"]
            assert fresh["classify_path"] == "/cd2/root/精选/个人/目录001", fresh["classify_path"]
            assert len(cd2.copies) == 1 and len(cd2.moves) == 0, (cd2.copies, cd2.moves)
            assert cd2.copies[0][1] == "/cd2/root/精选/个人/目录001"
            # action=copy 不动中转站源目录（不跑 cleanup_station）
            assert cd2.cleaned == []
            kinds = [e["kind"] for e in manager.store.events(task.id)]
            assert "classify-copy" in kinds and "classify-start" in kinds, kinds
            snap = manager.snapshot(fresh)
            assert snap["classify_label"] == "个人精选", snap.get("classify_label")

            # 同一批文件但只有 pikpak 规则：cd2 来源跳过，落到工作室兜底
            manager2, cd2b, _ = _manager(
                tmp + "-2", DOWNLOAD_CLASSIFY_RULES=[
                    {"id": "pikpak-only", "label": "PikPak 专桶", "from": ["pikpak"],
                     "keywords": [], "dir": "/abs/pikpak", "action": "move"}])
            cd2b.folders["/115/中转"] = [{"name": "Other.mp4", "size": 10, "isDirectory": False}]
            task2 = manager2.store.create(
                info_hash="f" * 40, name="Other", magnet="magnet:?xt=urn:btih:" + "f" * 40,
                size=10, folder_115="/115", folder_pikpak="/三号")
            station = "/115/中转"
            manager2.store.update(task2.id, state=st.COPYING, path_115=station)
            await manager2._start_classify(manager2.store.get(task2.id), station)
            fresh2 = manager2.store.get(task2.id)
            assert fresh2["classify_class"] == "studio", fresh2["classify_class"]
            assert fresh2["classify_path"] == "/cd2/root/20-2_工作室/目录001", fresh2["classify_path"]
            assert len(cd2b.moves) == 1 and len(cd2b.copies) == 0
        finally:
            shutil.rmtree(tmp, ignore_errors=True)
            shutil.rmtree(tmp + "-2", ignore_errors=True)
    asyncio.run(run())

    # 规则匹配：来源 + 关键词/正则；from 空=任意来源
    rules = flow_rules.normalize_move_rules([
        {"id": "a", "from": ["cd2"], "keywords": ["onlyfans"], "dir": "a"},
        {"id": "b", "from": ["pikpak"], "regex": r"4K", "dir": "b"},
        {"id": "c", "keywords": [], "dir": "c"},
    ])
    fb = {"id": "fb", "label": "fallback", "dir": "fb", "action": "move", "enabled": True}
    assert flow_rules.pick_move_rule(["OnlyFans x"], rules, "cd2", fb)["id"] == "a"
    assert flow_rules.pick_move_rule(["OnlyFans x"], rules, "pikpak", fb)["id"] == "c"
    assert flow_rules.pick_move_rule(["Movie 4K"], rules, "pikpak", fb)["id"] == "b"
    assert flow_rules.pick_move_rule(["plain"], rules, "cd2", fb)["id"] == "c"
    assert flow_rules.pick_move_rule(["plain"], rules, "cd2", fb)["id"] == "c"
    assert flow_rules.pick_move_rule(["4K"], [dict(r, enabled=False) for r in rules], "pikpak", fb)["id"] == "fb"


@case
def test_finish_archive_copy_vs_move_and_rescan_switch():
    async def run():
        tmp = tempfile.mkdtemp(prefix="flow-finish-")
        try:
            local = "/mnt/local/Clip.mp4"
            bucket = "/cd2/root/20-1_个人/目录001"
            # action=copy + 关闭重扫：目标已复制，本地源保留，直接完成不提交扫描
            manager, cd2, _ = _manager(
                tmp, DOWNLOAD_RESCAN_ENABLED=False,
                DOWNLOAD_CLASSIFY_RULES=[
                    {"id": "keep", "label": "保留副本", "keywords": [],
                     "dir": "20-1_个人", "action": "copy"}])
            cd2.folders["/mnt/local"] = [{"name": "Clip.mp4", "size": 1000, "isDirectory": False}]
            task = manager.store.create(
                info_hash="1" * 40, name="Clip", magnet="magnet:?xt=urn:btih:" + "1" * 40,
                size=1000, folder_115="/115", folder_pikpak="/三号")
            manager.store.update(task.id, state=st.COPYING, stage="archive",
                                 classify_class="keep", classify_path=bucket,
                                 local_path=local, stash_scene_id="42")
            await manager._finish_archive(manager.store.get(task.id), local, bucket + "/Clip.mp4",
                                          sha1="S" * 40, expect=1000)
            fresh = manager.store.get(task.id)
            assert fresh["state"] == st.DONE, fresh
            assert cd2.deleted == [], "action=copy 不应删除本地源"
            events = [e["kind"] for e in manager.store.events(task.id)]
            assert "source-kept" in events and "rescan-submit" not in events, events
            assert "重扫未启用" in fresh["detail"], fresh["detail"]

            # action=move + 重扫关闭：删本地再完成
            manager2, cd2b, _ = _manager(
                tmp + "-b", DOWNLOAD_RESCAN_ENABLED=False)
            cd2b.folders["/mnt/local"] = [{"name": "Clip.mp4", "size": 1000, "isDirectory": False}]
            task2 = manager2.store.create(
                info_hash="2" * 40, name="Clip", magnet="magnet:?xt=urn:btih:" + "2" * 40,
                size=1000, folder_115="/115", folder_pikpak="/三号")
            manager2.store.update(task2.id, state=st.COPYING, stage="archive",
                                  classify_class="studio", classify_path=bucket,
                                  local_path=local, stash_scene_id="42")
            await manager2._finish_archive(manager2.store.get(task2.id), local,
                                           bucket + "/Clip.mp4", sha1="S" * 40, expect=1000)
            fresh2 = manager2.store.get(task2.id)
            assert fresh2["state"] == st.DONE
            assert cd2b.deleted and cd2b.deleted[0] == [local], cd2b.deleted
            kinds2 = [e["kind"] for e in manager2.store.events(task2.id)]
            assert "source-removed" in kinds2 and "rescan-submit" not in kinds2, kinds2
        finally:
            shutil.rmtree(tmp, ignore_errors=True)
            shutil.rmtree(tmp + "-b", ignore_errors=True)
    asyncio.run(run())


@case
def test_default_legacy_rules_unchanged():
    cfg_rules = classify.legacy_move_rules(["onlyfans"], "20-1_个人", "20-2_工作室")
    assert [r["id"] for r in cfg_rules] == ["individual", "studio"]
    assert cfg_rules[0]["keywords"] == ["onlyfans"] and cfg_rules[1]["keywords"] == []
    built = classify.build_move_rules([], keywords=["onlyfans"],
                                      personal_dir="20-1_个人", studio_dir="20-2_工作室")
    assert [r["id"] for r in built] == ["individual", "studio"]
    assert classify.rule_dir(built[0], "/root") == "/root/20-1_个人"
    assert classify.rule_dir({"dir": "/abs/x"}, "/root") == "/abs/x"
    assert classify.rule_dir(cfg_rules[0] | {"dir": "a/b"}, "/root/") == "/root/a/b"


def main():
    failed = 0
    for fn in CASES:
        try:
            fn()
        except Exception as exc:  # noqa: BLE001
            failed += 1
            import traceback
            print(f"FAIL  {fn.__name__}: {exc}")
            traceback.print_exc()
        else:
            print(f"ok    {fn.__name__}")
    total = len(CASES)
    print(f"\n{total - failed}/{total} 通过")
    sys.exit(1 if failed else 0)


if __name__ == "__main__":
    main()
