"""文件刮削·台账状态机（离线门禁）。

跑法：`PYTHONPATH=. python3 scripts/verify_scrape_store.py`
"""
from __future__ import annotations

import os
import sys
import tempfile
import time

from stashtool.scrape.store import ScrapeStore


class _Settings:
    def __init__(self, config_dir):
        self.config_dir = config_dir


CASES = []


def case(fn):
    CASES.append(fn)
    return fn


def _store():
    tmp = tempfile.mkdtemp(prefix="scrape-store-")
    return ScrapeStore(_Settings(tmp)), tmp


@case
def test_enqueue_dedupe():
    store, _ = _store()
    rows = [{"path": "/a.mp4", "dedup_key": "/a.mp4"},
            {"path": "/a.mp4", "dedup_key": "/a.mp4"},
            {"path": "/b.mp4", "dedup_key": "/b.mp4"}]
    created, skipped = store.enqueue(rows)
    assert (created, skipped) == (2, 1), (created, skipped)
    assert store.stats()["queued"] == 2
    # 已有活跃任务时再入队 → 跳过
    created, skipped = store.enqueue([{"path": "/b.mp4", "dedup_key": "/b.mp4"}])
    assert (created, skipped) == (0, 1)
    store.close()


@case
def test_claim_only_once():
    store, _ = _store()
    store.enqueue([{"path": "/a.mp4", "dedup_key": "/a.mp4"}])
    first = store.claim_next()
    assert first and first["state"] == "scanning" and first["attempts"] == 1
    assert store.claim_next() is None
    store.close()


@case
def test_finish_and_retry():
    store, _ = _store()
    store.enqueue([{"path": "/a.mp4", "dedup_key": "/a.mp4"}])
    task = store.claim_next()
    store.finish(task["id"], "failed", error="boom", elapsed=1.5)
    row = store.get(task["id"])
    assert row["state"] == "failed" and row["error"] == "boom"
    store.retry(task["id"])
    row = store.get(task["id"])
    assert row["state"] == "queued"
    assert int(row["attempts"]) == 0
    assert store.claim_next()["id"] == task["id"]
    store.close()


@case
def test_requeue_active_after_restart():
    store, _ = _store()
    store.enqueue([{"path": "/a.mp4", "dedup_key": "/a.mp4"},
                   {"path": "/b.mp4", "dedup_key": "/b.mp4"}])
    one = store.claim_next()
    store.set_state(one["id"], "scraping", stage="scrape")
    assert store.requeue_active() == 1
    assert store.get(one["id"])["state"] == "queued"
    assert store.claim_next() is not None
    store.close()


@case
def test_skip_and_clear():
    store, _ = _store()
    store.enqueue([{"path": "/a.mp4", "dedup_key": "/a.mp4"}])
    task = store.claim_next()
    store.skip(task["id"], "test")
    assert store.get(task["id"])["state"] == "skipped"
    assert store.clear_finished() == 1
    assert store.get(task["id"]) is None
    store.close()


@case
def test_retry_forced_flag_and_reason():
    """跳过原因落库；手动重试不改强制标记，显式 forced 才改（UI 的「强制重刮」靠它）。"""
    store, _ = _store()
    store.enqueue([{"path": "/a.mp4", "dedup_key": "/a.mp4"}])
    task = store.claim_next()
    store.finish(task["id"], "skipped", detail="已有 2 个 stash_id", reason="already_scraped")
    row = store.get(task["id"])
    assert row["reason"] == "already_scraped" and row["forced"] is False
    store.retry(task["id"], forced=True)
    row = store.get(task["id"])
    assert row["state"] == "queued" and row["forced"] is True
    assert row["reason"] == "" and row["detail"] == "" and int(row["attempts"]) == 0
    # 不带 forced：保持已有标记（这条此前被强制过，重试后仍然强制）
    store.claim_next()
    store.skip(task["id"])
    store.retry(task["id"])
    assert store.get(task["id"])["forced"] is True
    # 手动重试只接受终态：先把这条（queued）再走一次终态，再验证 forced=False 清除标记
    store.finish(task["id"], "skipped", detail="test", reason="manual")
    store.retry(task["id"], forced=False)
    assert store.get(task["id"])["forced"] is False
    store.close()


@case
def test_clear_finished_keeps_failed():
    """默认清理不动失败（失败是待办，删了就没有线索）；事件流水跟着删，不留孤儿行。"""
    store, _ = _store()
    rows = [{"path": f"/{i}.mp4", "dedup_key": f"/{i}.mp4"} for i in range(3)]
    store.enqueue(rows)
    ids = []
    for _ in range(3):
        task = store.claim_next()
        ids.append(task["id"])
        store.event(task["id"], "scan", "hello")
    done_id, failed_id, skipped_id = ids
    store.finish(done_id, "done")
    store.finish(failed_id, "failed", error="boom")
    store.finish(skipped_id, "skipped", reason="fingerprint_miss")
    assert store.clear_finished() == 2
    assert store.get(done_id) is None and store.get(skipped_id) is None
    assert store.get(failed_id) is not None
    assert store.events(done_id) == []
    assert store.clear_finished(["done"]) == 0          # 已完成已经清过了
    assert store.clear_finished(["failed"]) == 1
    try:
        store.clear_finished(["queued"])                # 非终态不许清
        raise AssertionError("非终态应当报错")
    except ValueError:
        pass
    store.close()


@case
def test_attention_filter():
    """「需处理」= 失败 + 需要人管的跳过（already_scraped / manual 不算，否则计数被撑爆）。"""
    store, _ = _store()
    rows = [{"path": f"/{i}.mp4", "dedup_key": f"/{i}.mp4"} for i in range(4)]
    store.enqueue(rows)
    ids = []
    for _ in range(4):
        ids.append(store.claim_next()["id"])
    store.finish(ids[0], "done")
    store.finish(ids[1], "skipped", reason="already_scraped")
    store.finish(ids[2], "failed", error="boom")
    store.finish(ids[3], "skipped", reason="fingerprint_miss")
    store.enqueue([{"path": "/q.mp4", "dedup_key": "/q.mp4"},
                   {"path": "/r.mp4", "dedup_key": "/r.mp4"}])
    assert store.count_tasks(state="attention") == 2, store.count_tasks(state="attention")
    rows = store.list_tasks(state="attention")
    states = {row["state"] for row in rows}
    assert states == {"skipped", "failed"}, states
    assert {row["reason"] for row in rows if row["state"] == "skipped"} == {"fingerprint_miss"}
    assert store.stats()["attention"] == 2
    assert store.count_tasks(state="active") == 2      # 排队 + 正在跑
    store.close()


@case
def test_position_and_events():
    store, _ = _store()
    store.enqueue([{"path": f"/{i}.mp4", "dedup_key": f"/{i}.mp4"} for i in range(3)])
    first = store.claim_next()
    assert store.position(first["id"]) == 0  # 已不是 queued
    queue = store.list_tasks(state="queued")
    assert store.position(queue[-1]["id"]) == 1
    assert store.position(queue[0]["id"]) == 2
    store.event(first["id"], "scan", "hello")
    assert store.events(first["id"])[0]["message"] == "hello"
    # 已完成后可以再次入队同一路径（部分唯一索引只约束活跃态）
    store.finish(first["id"], "done")
    created, skipped = store.enqueue([{"path": "/0.mp4", "dedup_key": "/0.mp4"}])
    assert (created, skipped) == (1, 0)
    store.close()


@case
def test_skip_waits_ed2k_only_for_downloads_and_errors_decoupled_from_attempts():
    """跳过不再白等 ed2k（非 downloads 直接取消）；重试预算只看 errors，不看 attempts。"""
    store, _ = _store()
    store.enqueue([{"path": "/a.mp4", "dedup_key": "/a.mp4"}])
    task = store.claim_next()
    assert task["attempts"] == 1 and task.get("errors", 0) == 0
    # 连续记两次失败，attempts 不参与重试预算
    assert store.note_error(task["id"]) == 1
    assert store.note_error(task["id"]) == 2
    store.set_state(task["id"], "queued", stage="retry", available_at=int(time.time()) + 600)
    assert store.claim_next() is None, "退避未到期不该被领取（旧实现是在 worker 里 sleep 阻塞）"
    store.set_state(task["id"], "queued", stage="retry", available_at=0)
    again = store.claim_next()
    assert again["attempts"] == 2 and again["errors"] == 2
    store.finish(again["id"], "done")
    assert store.get(again["id"])["errors"] == 0, "完成后重置失败计数"

    # 批次 kind：downloads 的跳过才需要等 ed2k
    bid = store.create_batch(kind="downloads", source="x", content_type="western")
    assert store.batch_kind(bid) == "downloads"
    assert store.batch_kind(999999) == ""
    store.close()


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
