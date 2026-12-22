"""归档并行段 + 刮削内并行 ed2k 的离线门禁。

跑法：`cd /path/to/stashtool/git/repos/stashtool && PYTHONPATH=. python3 scripts/verify_archive_parallel.py`

覆盖口径（docs/95 §13「归档并行段」/ docs/96 §12.2）：

A. 下载侧 `_start_archive` / `_poll_archive` / `_finish_archive`
  1. 落本地就**同时**起两件：跨云复制已提交 + 本地路径已入刮削队列，本地文件先不删；
  2. 三道闸（桶里落地且有 sha1 / 刮削终态 / ed2k 已算完）缺一条就不删本地，detail 三段并列；
  3. 三闸全过才删本地 → ed2k 改挂到 115 路径 → 提交基础重扫（stage=rescan）；
  4. 刮削 failed → 任务 failed，本地与桶里那份都留着（重试可续跑，不重下）；
  5. 刮削跳过后 ed2k 仍缺 → 归档段补采失败 → 判失败，**不静默搬走**；
  6. 复制幂等：桶里已有同名同字节、或上传列表里已有这条 → 不重发 MoveFile；
  7. `retry()` 对本地还在的失败任务重新起跑归档段（stage=archive-submit，不回 queued 重下）。

B. 刮削侧并行 ed2k（`ScrapeWorker`）
  8. 任务一开始就起后台 ed2k，`_ed2k_merge` 能等它并拿到结果；
  9. `_enrich` 把并行结果交给 `checksums.collect(precomputed_ed2k=…)`，不重复整读；
 10. 任务之间不串味：没起过 ed2k 的任务取不到上一个任务的结果（任务边界）。

不联网、不起调度循环/worker：临时 config 目录 + 真 SQLite 台账 + CD2 / Stash 替身。
"""
from __future__ import annotations

import asyncio
import json
import os
import sys
import tempfile

import stashtool.scrape as scrape
import stashtool.downloads.manager as dm
from stashtool.downloads import store as st
from stashtool.downloads.manager import DownloadManager
from stashtool.scrape import checksums as ck
from stashtool.scrape.store import ScrapeStore
from stashtool.scrape.worker import ScrapeWorker

CASES = []


def case(fn):
    CASES.append(fn)
    return fn


LOCAL_DIR = "/mnt/HDD_4/HDD_7.28T_01/pikpak下载"
LOCAL_PATH = f"{LOCAL_DIR}/Sample Scene 1080p.mp4"
SIZE = 1000
BUCKET = "/netdisk/CloudDrive/115/成人影视/20_欧美AV/20-2_工作室/目录001"


class _Settings:
    """最小 settings 替身：manager / worker / checksums 只调 `.get()` 与 `.config_dir`。"""

    def __init__(self, config_dir: str):
        self.config_dir = config_dir
        self.values = {
            "DOWNLOADS_ENABLED": True,
            "CD2_GRPC": "127.0.0.1:1",
            "CD2_TOKEN": "t",
            "DOWNLOAD_CLASSIFY_ENABLED": True,
            "DOWNLOAD_CLASSIFY_ROOT": "/netdisk/CloudDrive/115/成人影视/20_欧美AV",
            "DOWNLOAD_CLASSIFY_KEYWORDS": "onlyfans,fansly",
            "DOWNLOAD_BUCKET_PREFIX": "目录",
            "DOWNLOAD_BUCKET_SIZE": 2000,
            "DOWNLOAD_LOCAL_DIR": LOCAL_DIR,
            "DOWNLOAD_POLL_SECONDS": 30,
            "SCRAPE_ENABLED": True,
            "SCRAPE_CHECKSUM_ENABLED": True,
            "SCRAPE_ED2K_MAX_MB": 0,
            "SCRAPE_ED2K_TIMEOUT": 5,
            "SCRAPE_MARKERS_ENABLED": False,
            "SCRAPE_STASH_PREFIX": "",
        }

    def get(self, key: str, default=None):
        return self.values.get(key, default)


class FakeCD2:
    """CD2 替身：本地目录 / 归类桶 / 上传列表都是内存里的表。"""

    def __init__(self):
        self.local = {LOCAL_PATH: SIZE}
        self.bucket_rows = []
        self.upload = None
        self.moves = []
        self.deleted = []

    # -- 目录
    def ensure_folder(self, path):        # noqa: D401 - 替身
        return None

    def sub_files(self, path, force_refresh=False):
        base = str(path or "").rstrip("/")
        return [dict(row, path=f"{base}/{row['name']}") for row in self.bucket_rows]

    def find_child(self, folder, name):
        base = str(folder or "").rstrip("/")
        key = f"{base}/{name}"
        if key in self.local:
            return {"name": name, "size": self.local[key], "path": key}
        if base == BUCKET:
            for row in self.bucket_rows:
                if row["name"] == name:
                    return dict(row, path=f"{base}/{name}")
        return None

    def copy_progress(self, dest_folder, name):
        return self.upload

    def move_file(self, paths, dest, conflict=None, timeout=None):
        self.moves.append((list(paths), dest))
        return {"ok": True}

    def delete_files(self, paths):
        for path in paths:
            self.deleted.append(path)
            self.local.pop(path, None)


def _fresh(*, stage: str = "archive", classify_path: str = BUCKET,
           ingest_state: str = "queued", ed2k: str = "", scraped: bool = True):
    """建一套「已落本地、正在归档」的现场。返回 (manager, fake_cd2, task, scrape_store)。"""
    tmp = tempfile.mkdtemp(prefix="archive-parallel-")
    settings = _Settings(tmp)
    manager = DownloadManager(settings)
    fake = FakeCD2()
    manager.__dict__["_test_cd2"] = fake
    type(manager).cd2 = property(lambda self: self.__dict__["_test_cd2"])
    manager._ensure_folder = staticmethod(lambda client, path: None)   # type: ignore[assignment]

    async def fake_scan(stash, stash_path):
        return "job-test"

    manager._submit_basic_scan = fake_scan   # type: ignore[assignment]

    scrape_store = ScrapeStore(settings)

    class FakeStash:
        """Stash 替身：只回空（查不到场景）——校验码采集会据此走失败分支。"""

        async def query(self, *args, **kwargs):
            return {}

    runtime = type("Runtime", (), {"settings": settings, "stash": FakeStash(),
                                   "store": scrape_store})()
    scrape._runtime = runtime

    def fake_enqueue(paths, **kwargs):
        rows = [{"path": path, "content_type": kwargs.get("content_type") or "",
                 "dedup_key": str(path)} for path in paths]
        return scrape_store.enqueue(rows)

    scrape.enqueue_paths = fake_enqueue          # manager 在调用时 import，改模块属性即可

    task = manager.store.create(
        info_hash="a" * 40, name="Sample Scene 1080p", magnet="magnet:?xt=urn:btih:" + "a" * 40,
        size=SIZE, source="manual", folder_115="/115", folder_pikpak="/pikpak")
    patch = {"state": st.COPYING, "stage": stage, "local_path": LOCAL_PATH,
             "local_dir": LOCAL_DIR, "classify_path": classify_path,
             "classify_count": 1, "classify_base": 0, "hot": 1,
             "stage_started_at": 0, "next_check_at": 0}
    manager.store.update(task.id, **patch)
    task = manager.store.get(task.id)

    if scraped:
        cache = os.path.join(tmp, "checksums")
        os.makedirs(cache, exist_ok=True)
        ck.ChecksumStore(settings).upsert(LOCAL_PATH, "42", SIZE,
                                          {"ed2k": ed2k} if ed2k else {}, source="test")
        scrape_store.enqueue([{"path": LOCAL_PATH, "content_type": "western",
                               "dedup_key": LOCAL_PATH}])
        row = scrape_store.find_by_path(LOCAL_PATH)
        manager.store.update(task.id, ingest_task_id=int(row["id"]))
        # 只有 done 才带 scene_id（skipped 留空 → 归档段的 ed2k 补采会明确报「没有场景 id」）
        scrape_store.set_state(int(row["id"]), ingest_state,
                               scene_id="42" if ingest_state == "done" else "",
                               detail="测试" if ingest_state != "done" else "")
        task = manager.store.get(task.id)
    else:
        cache = os.path.join(tmp, "checksums")
        os.makedirs(cache, exist_ok=True)
    return manager, fake, task, scrape_store


def _land(fake: FakeCD2, *, sha1: str = "S" * 40, name: str | None = None):
    fake.bucket_rows.append({"name": name or LOCAL_PATH.rsplit("/", 1)[-1], "size": SIZE,
                             "hashes": {2: sha1} if sha1 else {}})


# ───────────────────────────────────────────────── A. 下载侧
@case
def test_start_archive_runs_copy_and_scrape_together():
    manager, fake, task, scrape_store = _fresh(stage="ingest", ingest_state="queued", scraped=False)
    fixed = asyncio.run(manager._start_archive(task, LOCAL_PATH, expect=SIZE))
    assert fixed["stage"] == "archive", fixed["stage"]
    assert fake.moves and fake.moves[0][0] == [LOCAL_PATH], "复制没有起跑"
    assert fake.moves[0][1].startswith("/netdisk/CloudDrive/115/成人影视/20_欧美AV"), fake.moves
    row = scrape_store.find_by_path(LOCAL_PATH)
    assert row is not None, "归档段没有把本地路径入刮削队列"
    assert int(fixed["ingest_task_id"] or 0) == int(row["id"])
    assert LOCAL_PATH in fake.local, "复制起跑阶段不许删本地"
    events = [e["kind"] for e in manager.store.events(task.id, order="asc")]
    assert "archive-start" in events and "classify-copy" in events, events


@case
def test_archive_gates_hold_local_until_all_pass():
    manager, fake, task, _ = _fresh(ingest_state="scraping")
    out = asyncio.run(manager._poll_archive(task))
    assert out["stage"] == "archive", out["stage"]
    assert LOCAL_PATH in fake.local, "桶里没落地就删了本地"
    assert out["detail"].startswith("归档并行："), out["detail"]
    assert out["detail"].count("｜") == 2, "三闸要并列显示：" + out["detail"]

    # 桶里已经落地有 sha1，但刮削还在跑 → 仍然不删（闸 1 过、闸 2 没过）
    _land(fake)
    task = manager.store.get(task.id)
    out = asyncio.run(manager._poll_archive(task))
    assert LOCAL_PATH in fake.local, "刮削没跑完就删了本地"
    assert "桶内已落地" in out["detail"], out["detail"]
    assert out["stage"] == "archive", out["stage"]


@case
def test_archive_deletes_after_three_gates_and_relinks():
    manager, fake, task, _ = _fresh(ingest_state="done", ed2k="E" * 32)
    _land(fake)
    out = asyncio.run(manager._poll_archive(task))
    assert out["stage"] == "rescan", out["stage"]
    assert out["state"] == st.CLASSIFYING, out["state"]
    assert LOCAL_PATH in fake.deleted, "三闸全过却没删本地"
    assert LOCAL_PATH not in fake.local
    events = [e["kind"] for e in manager.store.events(task.id, order="asc")]
    for kind in ("classify-done", "source-removed", "checksum-relink", "rescan-submit"):
        assert kind in events, (kind, events)
    new_path = f"{BUCKET}/{LOCAL_PATH.rsplit('/', 1)[-1]}"
    row = ck.ChecksumStore(manager.settings).get_by_cd2_path(new_path)
    assert row and row["ed2k"] == "E" * 32, row
    assert not ck.ChecksumStore(manager.settings).get_by_cd2_path(LOCAL_PATH), "旧路径的记录没改挂"
    assert "重扫" in (out["detail"] or ""), out["detail"]


@case
def test_archive_scrape_failed_keeps_local_and_copy():
    manager, fake, task, _ = _fresh(ingest_state="failed")
    _land(fake)
    out = asyncio.run(manager._poll_archive(task))
    assert out["state"] == st.FAILED, out["state"]
    assert LOCAL_PATH in fake.local, "刮削失败后删了本地，没法续跑"
    assert fake.bucket_rows, "桶里那份不该被撤（续跑靠它）"


@case
def test_archive_missing_ed2k_fails_without_moving_on():
    manager, fake, task, _ = _fresh(ingest_state="skipped")
    _land(fake)
    out = asyncio.run(manager._poll_archive(task))
    assert out["state"] == st.FAILED, out["state"]
    assert LOCAL_PATH in fake.local, "ed2k 采不到却把本地删了（重算要靠它）"
    assert "ed2k" in (out["error"] or ""), out["error"]


@case
def test_submit_copy_is_idempotent():
    manager, fake, task, _ = _fresh(stage="archive-submit", ingest_state="queued")
    _land(fake)                                  # 桶里已有同名同字节 → 不再发
    ok, message = asyncio.run(manager._submit_archive_copy(task, BUCKET, "Sample Scene 1080p.mp4",
                                                           expect=SIZE))
    assert ok and not fake.moves, (message, fake.moves)

    fake.bucket_rows.clear()
    fake.upload = {"percent": 12.5, "statusName": "Transferring", "transferred": 125, "size": 1000}
    ok, message = asyncio.run(manager._submit_archive_copy(task, BUCKET, "Sample Scene 1080p.mp4",
                                                           expect=SIZE))
    assert ok and not fake.moves, ("上传列表里已有这条还重发了", message, fake.moves)

    fake.upload = None
    ok, message = asyncio.run(manager._submit_archive_copy(task, BUCKET, "Sample Scene 1080p.mp4",
                                                           expect=SIZE))
    assert ok and len(fake.moves) == 1, (message, fake.moves)


@case
def test_retry_resumes_archive_instead_of_redownloading():
    manager, fake, task, _ = _fresh(ingest_state="failed")
    manager.store.update(task.id, state=st.FAILED, error="x")
    out = asyncio.run(manager.retry(task.id))
    assert out["state"] == st.COPYING, out["state"]
    assert out["stage"] in ("archive", "archive-submit"), out["stage"]
    assert out["local_path"] == LOCAL_PATH
    assert len(fake.moves) == 1, fake.moves      # 续跑只发一次复制，没回 queued 重下
    kinds = [e["kind"] for e in manager.store.events(task.id, order="asc")]
    assert "retry-phase" in kinds, kinds


# ───────────────────────────────────────────────── A2. 多文件种子（PikPak 落盘是目录）

DIR_NAME = "Double Trouble #02 1080р"
DIR_PATH = f"{LOCAL_DIR}/{DIR_NAME}"
DIR_FILES = (
    ("DoubleTrouble02_s01_Lutro_CharlieDean_1080p.mp4", 2077711760),
    ("DoubleTrouble02_s02_Lutro_LadyDee_1080p.mp4", 2221955476),
    ("DoubleTrouble02_s03_AlbertoBlanco_SashaSparrow_1080p.mp4", 1943883725),
    ("DoubleTrouble02_s04_ErikEverhard_CharlieDean_1080p.mp4", 2375830172),
)
DIR_TOTAL = sum(size for _name, size in DIR_FILES)


class FakeCD2Dir(FakeCD2):
    """本地副本是一个目录（多文件种子）：子文件 / 目录条目 / 删除都按真形状。"""

    def __init__(self):
        super().__init__()
        self.local.pop(LOCAL_PATH, None)
        self.dir_present = True
        self.items = {f"{DIR_PATH}/{name}": size for name, size in DIR_FILES}

    def sub_files(self, path, force_refresh=False):
        base = str(path or "").rstrip("/")
        if base == DIR_PATH:
            return [{"name": p.rsplit("/", 1)[-1], "path": p, "size": size,
                     "isDirectory": False} for p, size in self.items.items()]
        if base == BUCKET:
            return [dict(row, path=f"{base}/{row['name']}") for row in self.bucket_rows]
        return []

    def find_child(self, folder, name):
        base = str(folder or "").rstrip("/")
        if base == LOCAL_DIR and name == DIR_NAME:
            return ({"name": DIR_NAME, "path": DIR_PATH, "isDirectory": True}
                    if self.dir_present else None)
        key = f"{base}/{name}"
        if key in self.items:
            return {"name": name, "size": self.items[key], "path": key, "isDirectory": False}
        for row in self.bucket_rows:
            if row["name"] == name:
                return dict(row, path=f"{base}/{name}", size=row.get("size", 0))
        return None

    def delete_files(self, paths):
        for path in paths:
            path = str(path)
            self.deleted.append(path)
            if path == DIR_PATH:
                self.dir_present = False
                self.items.clear()
            elif path.startswith(DIR_PATH + "/"):
                self.items.pop(path, None)
            self.local.pop(path, None)


def _dir_fresh():
    manager, _fake, task, scrape_store = _fresh(ingest_state="queued", scraped=False)
    fake = FakeCD2Dir()
    manager.__dict__["_test_cd2"] = fake
    manager.store.update(
        task.id, local_path=DIR_PATH, size=DIR_TOTAL, stage="local",
        tree=json.dumps([{"path": name, "size": size} for name, size in DIR_FILES],
                        ensure_ascii=False))
    return manager, fake, manager.store.get(task.id), scrape_store


def _dir_paths():
    return [f"{DIR_PATH}/{name}" for name, _size in DIR_FILES]


def _land_dir(fake, names=None):
    chosen = list(names) if names is not None else [name for name, _size in DIR_FILES]
    sizes = dict(DIR_FILES)
    fake.bucket_rows = [
        {"name": name, "size": sizes[name], "hashes": {2: "A" * 39 + str(idx)}}
        for idx, name in enumerate(chosen)
    ]


def _mark_dir_scrape(scrape_store, names=None, state="done"):
    chosen = list(names) if names is not None else [name for name, _size in DIR_FILES]
    for idx, name in enumerate(chosen):
        row = scrape_store.find_by_path(f"{DIR_PATH}/{name}")
        assert row is not None, name
        scene = f"scene-{idx}" if state == "done" else ""
        scrape_store.set_state(int(row["id"]), state, scene_id=scene, detail="test")


def _seed_dir_ed2k(manager, names=None):
    store = ck.ChecksumStore(manager.settings)
    sizes = dict(DIR_FILES)
    for name in (names or [name for name, _size in DIR_FILES]):
        store.upsert(f"{DIR_PATH}/{name}", "", sizes[name], {"ed2k": "E" * 32}, source="test")


@case
def test_archive_dir_expands_items_for_copy_and_scrape():
    manager, fake, task, scrape_store = _dir_fresh()
    out = asyncio.run(manager._start_archive(task, DIR_PATH, expect=DIR_TOTAL))
    assert out["stage"] == "archive", (out["stage"], out["detail"])
    assert fake.dir_present and len(fake.items) == 4
    assert len(fake.moves) == 1 and fake.moves[0][0] == _dir_paths(), fake.moves
    assert fake.moves[0][1] == BUCKET, fake.moves
    items = json.loads(out["archive_items"])
    assert len(items) == 4 and all(it["ingest_id"] > 0 for it in items), items
    assert all(it["video"] for it in items)
    assert int(out["classify_count"]) == 4
    for path in _dir_paths():
        assert scrape_store.find_by_path(path) is not None, path
    kinds = [e["kind"] for e in manager.store.events(task.id, order="asc")]
    for kind in ("archive-start", "classify-copy", "ingest-enqueue"):
        assert kind in kinds, kinds


@case
def test_archive_dir_three_gates_and_finish():
    manager, fake, task, scrape_store = _dir_fresh()
    out = asyncio.run(manager._start_archive(task, DIR_PATH, expect=DIR_TOTAL))
    # 桶里未落地、刮削排队 → 闸未过：不删本地，三段并列
    out = asyncio.run(manager._poll_archive(out))
    assert out["stage"] == "archive" and fake.dir_present, (out["stage"], out["detail"])
    assert out["detail"].startswith("归档并行："), out["detail"]
    assert out["detail"].count("｜") == 2, out["detail"]
    assert "桶内已落地 0/4" in out["detail"], out["detail"]
    # 只落地前两项 → 仍不删本地
    first_two = [DIR_FILES[0][0], DIR_FILES[1][0]]
    _land_dir(fake, first_two)
    _mark_dir_scrape(scrape_store, first_two[:1])
    out = asyncio.run(manager._poll_archive(out))
    assert fake.dir_present, "闸 1 未全过就删了本地"
    assert "2/4" in out["detail"], out["detail"]
    # 全部落地 + 刮削终态 + ed2k 就绪 → 删本地整包 + 逐项改挂 + 整包重扫
    _land_dir(fake)
    _mark_dir_scrape(scrape_store)
    _seed_dir_ed2k(manager)
    out = asyncio.run(manager._poll_archive(out))
    assert out["stage"] == "rescan" and out["state"] == st.CLASSIFYING, (
        out["state"], out["stage"], out["detail"])
    assert not fake.dir_present and not fake.items, "三闸全过后本地整包没删干净"
    store = ck.ChecksumStore(manager.settings)
    for name, _size in DIR_FILES:
        row = store.get_by_cd2_path(f"{BUCKET}/{name}")
        assert row and row["ed2k"] == "E" * 32, (name, row)
        assert not store.get_by_cd2_path(f"{DIR_PATH}/{name}"), ("旧路径记录没改挂", name)
    kinds = [e["kind"] for e in manager.store.events(task.id, order="asc")]
    for kind in ("classify-done", "source-removed", "checksum-relink", "rescan-submit"):
        assert kind in kinds, (kind, kinds)
    assert "重扫" in (out["detail"] or ""), out["detail"]


@case
def test_archive_dir_scrape_failed_keeps_local_and_bucket():
    manager, fake, task, scrape_store = _dir_fresh()
    out = asyncio.run(manager._start_archive(task, DIR_PATH, expect=DIR_TOTAL))
    _land_dir(fake)
    bad = DIR_FILES[1][0]
    row = scrape_store.find_by_path(f"{DIR_PATH}/{bad}")
    scrape_store.set_state(int(row["id"]), "failed", error="指纹源 502", detail="失败")
    out = asyncio.run(manager._poll_archive(out))
    assert out["state"] == st.FAILED, (out["state"], out["detail"])
    assert "入库/刮削失败" in (out["error"] or "") and bad in (out["error"] or ""), out["error"]
    assert fake.dir_present and len(fake.items) == 4, "刮削失败后删了本地，没法续跑"
    assert fake.bucket_rows, "桶里那份不该被撤（续跑靠它）"


@case
def test_archive_dir_missing_ed2k_fails_and_keeps_local():
    manager, fake, task, scrape_store = _dir_fresh()
    out = asyncio.run(manager._start_archive(task, DIR_PATH, expect=DIR_TOTAL))
    _land_dir(fake)
    first_three = [name for name, _size in DIR_FILES[:3]]
    _mark_dir_scrape(scrape_store, first_three)
    _mark_dir_scrape(scrape_store, [DIR_FILES[3][0]], state="skipped")
    _seed_dir_ed2k(manager, first_three)
    out = asyncio.run(manager._poll_archive(out))
    assert out["state"] == st.FAILED, (out["state"], out["detail"])
    assert DIR_FILES[3][0] in (out["error"] or "") and "ed2k" in (out["error"] or ""), out["error"]
    assert fake.dir_present and len(fake.items) == 4, "ed2k 采不到却把本地删了"


@case
def test_archive_dir_recovers_before_items_and_retry_keeps_items():
    manager, fake, task, scrape_store = _dir_fresh()
    # 崩溃在归档起跑前：清单还没写、桶还没选 → 下一拍自己补建
    manager.store.update(task.id, state=st.COPYING, stage="archive-submit",
                         classify_path="", archive_items="")
    task = manager.store.get(task.id)
    out = asyncio.run(manager._poll_archive(task))
    assert out["stage"] == "archive" and fake.moves, (out["stage"], fake.moves)
    assert len(json.loads(out["archive_items"])) == 4
    # 复制已发但被中断后重跑：同一份清单接着等，不重新选桶/丢条目
    manager.store.update(task.id, stage="archive-submit")
    out = asyncio.run(manager._poll_archive(manager.store.get(task.id)))
    assert len(json.loads(out["archive_items"])) == 4
    assert out["classify_path"] == BUCKET, out["classify_path"]
    # 复制在 CD2 上传列表里（在传）时不重发
    moves = len(fake.moves)
    fake.upload = {"active": True, "percent": 10.0, "statusName": "Transferring",
                   "transferred": 100, "size": 1000}
    out = asyncio.run(manager._poll_archive(manager.store.get(task.id)))
    assert len(fake.moves) == moves, "在传的整包被重复发起复制"
    fake.upload = None

    # 刮削失败 → retry 保留清单、不重发已落地的复制、刮削重新入队
    _land_dir(fake)
    bad = DIR_FILES[0][0]
    _mark_dir_scrape(scrape_store, [bad], state="failed")
    out = asyncio.run(manager._poll_archive(manager.store.get(task.id)))
    assert out["state"] == st.FAILED, (out["state"], out["detail"])
    moves_after_fail = len(fake.moves)
    out = asyncio.run(manager.retry(task.id))
    items = json.loads(out["archive_items"])
    assert len(items) == 4, items
    assert all(it["ingest_id"] > 0 for it in items), items
    assert len(fake.moves) == moves_after_fail, "重试把已落地的整包复制又发了一次"
    assert out["stage"] == "archive", (out["stage"], out["detail"])


class FakeMergeStash:
    """重扫核对用的 Stash 替身：快照 / 按路径查场景 / sceneMerge。"""

    def __init__(self):
        self.files = {}
        self.candidates = {}
        self.merged = []

    async def query(self, query, variables=None):
        variables = variables or {}
        text = str(query or "")
        if "sceneMerge" in text:
            data = variables.get("input") or {}
            dest = str(data.get("destination") or "")
            for src in data.get("source") or []:
                self.merged.append((str(src), dest))
                for path, cid in list(self.candidates.items()):
                    if cid == str(src):
                        self.files.setdefault(dest, []).append(path)
                        self.candidates[path] = dest
            return {"sceneMerge": True}
        if "findScene(id" in text:
            sid = str(variables.get("id") or "")
            if sid not in self.files:
                return {"findScene": None}
            return {"findScene": {"id": sid,
                                  "files": [{"path": p} for p in self.files.get(sid, [])]}}
        if "findScenes" in text:
            path = str(variables.get("path") or "")
            cid = self.candidates.get(path)
            if not cid:
                return {"findScenes": {"count": 0, "scenes": []}}
            return {"findScenes": {"count": 1,
                                   "scenes": [{"id": cid, "files": [{"path": path}]}]}}
        return {}


@case
def test_verify_merged_dir_handles_merge_and_missing_scene():
    manager, _fake, _task, _store = _dir_fresh()
    items = [
        {"name": "a.mp4", "local": f"{DIR_PATH}/a.mp4", "size": 1, "is_dir": False,
         "video": True, "bucket_name": "a.mp4", "sha1": "A", "md5": "",
         "ingest_id": 0, "scene_id": "s1"},
        {"name": "b.mp4", "local": f"{DIR_PATH}/b.mp4", "size": 1, "is_dir": False,
         "video": True, "bucket_name": "b.mp4", "sha1": "A", "md5": "",
         "ingest_id": 0, "scene_id": "s2"},
        {"name": "notes.srt", "local": f"{DIR_PATH}/notes.srt", "size": 1, "is_dir": False,
         "video": False, "bucket_name": "notes.srt", "sha1": "A", "md5": "",
         "ingest_id": 0, "scene_id": ""},
    ]
    stash = FakeMergeStash()
    stash.files["s1"] = [f"{BUCKET}/a.mp4"]            # 重扫直接把桶路径认到原场景
    stash.files["s2"] = [f"{DIR_PATH}/b.mp4"]          # 冒出独立场景 new-b → 合并进 s2
    stash.candidates[f"{BUCKET}/b.mp4"] = "new-b"
    ok, detail = asyncio.run(manager._verify_merged_dir(stash, items, BUCKET))
    assert ok, detail
    assert "2" in detail, detail
    assert ("new-b", "s2") in stash.merged, stash.merged
    assert f"{BUCKET}/b.mp4" in stash.files["s2"]

    broken = [dict(items[1], scene_id="s2")]
    ok, detail = asyncio.run(manager._verify_merged_dir(FakeMergeStash(), broken, BUCKET))
    assert not ok and "b.mp4" in detail, detail


# ───────────────────────────────────────────────── B. 刮削侧并行 ed2k
class FakeWorkerStore:
    def __init__(self):
        self.events = []
        self.finished = []

    def event(self, task_id, kind, message):
        self.events.append((int(task_id), kind, message))

    def set_state(self, task_id, state, **fields):
        return None

    def finish(self, task_id, state, **fields):
        self.finished.append((int(task_id), state, fields))

    def events_for(self, task_id):
        return [row for row in self.events if row[0] == int(task_id)]


@case
def test_worker_starts_ed2k_before_scanning_and_merges():
    tmp = tempfile.mkdtemp(prefix="worker-ed2k-")
    settings = _Settings(tmp)
    store = FakeWorkerStore()
    worker = ScrapeWorker(settings, object(), store)

    started, release = asyncio.Event(), asyncio.Event()

    async def fake_ed2k_only(settings_, cd2_path, *, expected_size=0, progress=None, timeout=None,
                             on_size=None):
        started.set()
        await release.wait()
        if progress:
            progress("校验码：ed2k 完成 " + "D" * 8 + "…")
        return {"cd2_path": cd2_path, "file_size": expected_size, "ed2k": "D" * 32,
                "ed2k_link": "", "skipped": False, "error": ""}

    original = ck.ed2k_only
    ck.ed2k_only = fake_ed2k_only
    try:
        async def run():
            worker._start_ed2k({"id": 7, "path": LOCAL_PATH, "size": SIZE})
            await asyncio.wait_for(started.wait(), timeout=2)
            assert worker._ed2k_job is not None and not worker._ed2k_job.done()
            release.set()
            cd2_hint, digest = await worker._ed2k_merge(7)
            return cd2_hint, digest

        cd2_hint, digest = asyncio.run(run())
    finally:
        ck.ed2k_only = original

    assert cd2_hint == LOCAL_PATH, cd2_hint
    assert digest == "D" * 32, digest
    assert any("并行计算已启动" in message for _, _, message in store.events_for(7)), store.events
    assert any("并行结果已合流" in message for _, _, message in store.events_for(7)), store.events


@case
def test_enrich_hands_precomputed_ed2k_to_collect():
    tmp = tempfile.mkdtemp(prefix="worker-enrich-")
    settings = _Settings(tmp)
    store = FakeWorkerStore()
    worker = ScrapeWorker(settings, object(), store)
    seen = {}

    async def fake_ed2k_only(settings_, cd2_path, *, expected_size=0, progress=None, timeout=None,
                             on_size=None):
        return {"cd2_path": cd2_path, "file_size": expected_size, "ed2k": "C" * 32,
                "ed2k_link": "", "skipped": False, "error": ""}

    async def fake_collect(stash_, settings_, scene_id, *, cd2_path="", store=None,
                           progress=None, precomputed_ed2k=""):
        seen.update({"scene_id": scene_id, "cd2_path": cd2_path,
                     "precomputed": precomputed_ed2k})
        return {"cd2_path": cd2_path, "file_size": SIZE, "checksums": {"ed2k": precomputed_ed2k},
                "ed2k_link": "ed2k://|file|x|1|" + precomputed_ed2k + "|/"}

    original_ed2k, original_collect = ck.ed2k_only, ck.collect
    ck.ed2k_only, ck.collect = fake_ed2k_only, fake_collect
    try:
        summary = {}

        async def run():
            worker._start_ed2k({"id": 8, "path": LOCAL_PATH, "size": SIZE})
            await worker._enrich(8, {"id": "42"}, summary)

        asyncio.run(run())
    finally:
        ck.ed2k_only, ck.collect = original_ed2k, original_collect

    assert seen["precomputed"] == "C" * 32, seen
    assert seen["cd2_path"] == LOCAL_PATH, seen
    assert summary["checksums"]["ed2k"] == "C" * 32, summary


@case
def test_ed2k_never_leaks_into_next_task():
    tmp = tempfile.mkdtemp(prefix="worker-boundary-")
    settings = _Settings(tmp)
    worker = ScrapeWorker(settings, object(), FakeWorkerStore())

    async def run():
        worker._ed2k_task_id, worker._ed2k_cd2, worker._ed2k_result = 9, LOCAL_PATH, "B" * 32
        first = await worker._ed2k_merge(9)
        other = await worker._ed2k_merge(10)
        return first, other

    (cd2_hint, digest), other = asyncio.run(run())
    assert digest == "B" * 32 and cd2_hint == LOCAL_PATH, (cd2_hint, digest)
    assert other == ("", ""), "上一个任务的 ed2k 串到了下一个任务"


def main() -> int:
    failed = 0
    for fn in CASES:
        try:
            fn()
            print(f"PASS  {fn.__name__}")
        except AssertionError as exc:
            failed += 1
            print(f"FAIL  {fn.__name__}: {exc}")
        except Exception as exc:  # noqa: BLE001
            failed += 1
            print(f"ERROR {fn.__name__}: {exc.__class__.__name__}: {exc}")
    total = len(CASES)
    print(f"\n{total - failed}/{total} 通过")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
