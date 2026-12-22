"""校验码「改挂路径」门禁（离线，不连 CD2 / Stash）。

跑法：`cd /path/to/stashtool/git/repos/stashtool && PYTHONPATH=. python3 scripts/verify_checksums_relink.py`

覆盖 PikPak 兜底归档的第 6 步（docs/95 §13）：
1. `relink` 把记录从本地路径改挂到 115 路径，ed2k 原值不动；
2. 目标路径已有记录时两边合并（旧行的 ed2k/sha1 补进新行，旧行删除）；
3. `set_hashes` 只补 sha1/md5，不动 ed2k；
4. 找不到旧路径时返回 False（调用方据此记「原记录缺失」）。
"""
from __future__ import annotations

import os
import tempfile

from stashtool.scrape.checksums import ChecksumStore

CASES = []


def case(fn):
    CASES.append(fn)
    return fn


class _Settings:
    def __init__(self, config_dir: str):
        self.config_dir = config_dir


OLD = "/mnt/HDD_4/HDD_7.28T_01/stashtool测试/a b.mp4"
NEW = "/115/成人影视/20_欧美AV/20-2_工作室/目录001/a b.mp4"


def _store():
    tmp = tempfile.mkdtemp(prefix="checksums-relink-")
    return ChecksumStore(_Settings(tmp)), tmp


@case
def test_relink_moves_row_and_keeps_ed2k():
    store, _ = _store()
    store.upsert(OLD, "29771", 1024, {"ed2k": "aa" * 16, "oshash": "0123456789abcdef"})
    assert store.relink(OLD, NEW, scene_id="29771", file_size=1024) is True
    assert store.get_by_cd2_path(OLD) is None
    row = store.get_by_cd2_path(NEW)
    assert row and row["ed2k"] == "aa" * 16, row
    assert row["file_size"] == 1024 and row["stash_scene_id"] == "29771"
    store.close()


@case
def test_relink_merges_into_existing_row():
    store, _ = _store()
    store.upsert(OLD, "29771", 1024, {"ed2k": "aa" * 16, "sha1": "BB" * 20})
    store.upsert(NEW, "", 1024, {"sha1": "cc" * 20})
    assert store.relink(OLD, NEW, scene_id="29771") is True
    assert store.get_by_cd2_path(OLD) is None
    row = store.get_by_cd2_path(NEW)
    assert row["ed2k"] == "aa" * 16 and row["sha1"] == "cc" * 20, row
    assert row["stash_scene_id"] == "29771"
    store.close()


@case
def test_set_hashes_does_not_touch_ed2k():
    store, _ = _store()
    store.upsert(NEW, "29771", 1024, {"ed2k": "aa" * 16})
    assert store.set_hashes(NEW, sha1="dd" * 20, md5="ee" * 16) is True
    row = store.get_by_cd2_path(NEW)
    assert row["ed2k"] == "aa" * 16 and row["sha1"] == "dd" * 20 and row["md5"] == "ee" * 16
    store.close()


@case
def test_relink_missing_old_returns_false():
    store, _ = _store()
    assert store.relink("/nope/x.mp4", NEW) is False
    assert store.get_by_cd2_path(NEW) is None
    store.close()


@case
def test_attach_scene_fills_empty_only():
    """ed2k 并行档（scene_id 空）→ 任务结束回填场景；已有归属不许被改。"""
    store, _ = _store()
    store.upsert(OLD, "", 1024, {"ed2k": "aa" * 16})
    assert store.attach_scene(OLD, "29771") is True
    assert store.get_by_cd2_path(OLD)["stash_scene_id"] == "29771"
    assert store.attach_scene(OLD, "30000") is False, "已有归属不能被覆盖"
    assert store.get_by_cd2_path(OLD)["stash_scene_id"] == "29771"
    assert store.attach_scene("", "29771") is False
    store.close()


@case
def test_upsert_empty_scene_id_keeps_existing_owner():
    """空 scene_id 的 upsert（并行 ed2k 重算）不许把已挂好的场景清成空串。"""
    store, _ = _store()
    store.upsert(OLD, "29771", 1024, {"ed2k": "aa" * 16})
    store.upsert(OLD, "", 1024, {"ed2k": "bb" * 16}, source="stash-scrape-ed2k")
    row = store.get_by_cd2_path(OLD)
    assert row["stash_scene_id"] == "29771", row
    assert row["ed2k"] == "bb" * 16, "ed2k 本身该按新算的覆盖"
    store.close()


def main() -> int:
    failed = 0
    for fn in CASES:
        try:
            fn()
            print("ok  ", fn.__name__)
        except AssertionError as exc:
            failed += 1
            print("FAIL", fn.__name__, exc)
    print(f"{len(CASES) - failed}/{len(CASES)} 通过")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
