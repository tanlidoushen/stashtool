"""下载管理·台账 + 接口（离线门禁）。

跑法：`cd /path/to/stashtool/git/repos/stashtool && PYTHONPATH=. python3 scripts/verify_downloads_api.py`

覆盖口径（对应「下载管理」页与刮削队列对齐的那一轮改造）：

1. `pause` / `resume` 改 `status.paused`，且**不动台账里的任务状态**（幂等）；
2. 暂停时调度循环不取任务、新任务的「首轮 kick」也不跑（显式「核对/重试」例外）；
3. `GET /downloads?state=active|done|failed|cancelled|''` 的过滤、total / pages 计算；
4. 行里带 error / detail / state / stage / created_at / updated_at / backend / progress（失败行必须有 error）；
5. 详情事件顺序：`order=asc` 旧→新、默认 `desc` 新→旧（老调用方行为不变）；
6. `stats` 汇总（total / by_state / active / magnets）；
7. 页签「需处理」的计数 = `failed` 的条数（页面不许另算一套）。

不联网、不起调度循环：临时 config 目录 + 真 SQLite 台账 + FastAPI TestClient。
"""
from __future__ import annotations

import asyncio
import os
import sys
import tempfile

from fastapi import FastAPI
from fastapi.testclient import TestClient

import stashtool.downloads.manager as dm
from stashtool.downloads import store as st
from stashtool.downloads.api import build_downloads_router
from stashtool.downloads.manager import DownloadManager

BASE = "/admin/api/downloads"
CASES = []


def case(fn):
    CASES.append(fn)
    return fn


class _Settings:
    """最小 settings 替身：manager 只会调 `.get(key)` / `.config_dir`。"""

    def __init__(self, config_dir: str):
        self.config_dir = config_dir
        self.values = {
            "ADMIN_AUTH_ENABLED": False,   # 门禁不测鉴权，省掉 token 头
            "DOWNLOADS_ENABLED": True,
            "CD2_GRPC": "",                 # 空 = 不会去连 CD2（真跑 step 时直接判失败）
            "DOWNLOAD_CLASSIFY_ENABLED": True,
        }

    def get(self, key: str, default=None):
        return self.values.get(key, default)


def _fresh():
    """新建临时台账 + TestClient（不启调度循环）。"""
    tmp = tempfile.mkdtemp(prefix="downloads-api-")
    settings = _Settings(tmp)
    manager = DownloadManager(settings)
    app = FastAPI()
    app.include_router(build_downloads_router())
    app.state.settings = settings
    app.state.downloads = manager
    return TestClient(app), manager, tmp


def _task(store, hash_char: str, state: str = st.QUEUED, **fields):
    """造一条任务：先入库（queued）再直接落到指定状态。"""
    task = store.create(info_hash=hash_char * 40, name=f"任务-{hash_char}", magnet=f"magnet:?xt=urn:btih:{hash_char * 40}",
                        size=1024, source="manual", folder_115="/115", folder_pikpak="/三号")
    patch = {"state": state}
    patch.update(fields)
    store.update(task.id, **patch)
    return store.get(task.id)


# --------------------------------------------------------------------- 暂停
@case
def test_pause_resume_status():
    client, manager, _ = _fresh()
    store = manager.store
    queued = _task(store, "a")
    running = _task(store, "b", st.DOWNLOADING, backend="115", progress=42.0)
    before = {row.id: (row["state"], row["updated_at"]) for row in (queued, running)}

    assert client.get(f"{BASE}/status").json()["paused"] is False

    first = client.post(f"{BASE}/pause")
    assert first.status_code == 200, first.text
    assert first.json() == {"ok": True, "paused": True}, first.json()
    assert client.get(f"{BASE}/status").json()["paused"] is True
    # 幂等：再点一次还是 paused，不报错
    assert client.post(f"{BASE}/pause").json()["paused"] is True

    # 暂停 ≠ 改任务：状态与 updated_at 都不动（暂停纯内存，不写台账）
    after = {row.id: (row["state"], row["updated_at"]) for row in (store.get(queued.id), store.get(running.id))}
    assert after == before, (before, after)

    resumed = client.post(f"{BASE}/resume")
    assert resumed.json() == {"ok": True, "paused": False}
    assert client.get(f"{BASE}/status").json()["paused"] is False
    assert client.post(f"{BASE}/resume").json()["paused"] is False


@case
def test_pause_blocks_scheduler_and_kick():
    """暂停只停「取任务」：调度循环空转、首轮 kick 不跑；显式 force 仍能单步推进。"""
    client, manager, _ = _fresh()
    store = manager.store
    task = _task(store, "c")

    calls = []

    async def fake_run_due():
        calls.append("due")

    async def fake_step(row):
        calls.append(("step", row["id"]))
        return row

    manager._run_due = fake_run_due          # noqa: SLF001 —— 门禁替身，避免联网
    manager.step = fake_step                 # noqa: SLF001

    # 循环立刻空转，不用等 5 秒（走 __dict__ 绕开「常量」的类型标注）
    original_tick = dm.__dict__["TICK_SECONDS"]
    dm.__dict__["TICK_SECONDS"] = 0.0
    try:
        async def drain():
            loop = asyncio.create_task(manager._loop())
            await asyncio.sleep(0.05)
            loop.cancel()
            try:
                await loop
            except asyncio.CancelledError:
                pass

        manager.pause()
        asyncio.run(drain())
        assert calls == [], f"暂停时调度循环不该取任务：{calls}"

        manager.resume()
        asyncio.run(drain())
        assert calls.count("due") > 0, f"继续后调度循环应恢复取任务：{calls}"
    finally:
        dm.__dict__["TICK_SECONDS"] = original_tick

    manager.pause()
    calls.clear()
    asyncio.run(manager._kick(task.id))                 # 新任务的首轮：暂停时不跑
    assert calls == [], f"暂停时首轮 kick 不该推进任务：{calls}"
    asyncio.run(manager._kick(task.id, force=True))     # 显式「核对/重试」例外
    assert calls == [("step", task.id)], calls
    manager.resume()


# --------------------------------------------------------------------- 列表
@case
def test_list_state_filters():
    client, manager, _ = _fresh()
    store = manager.store
    _task(store, "1", st.QUEUED)
    _task(store, "2", st.DOWNLOADING)
    _task(store, "3", st.COPYING)
    _task(store, "4", st.DONE, progress=100.0)
    _task(store, "5", st.DONE, progress=100.0)
    _task(store, "6", st.FAILED, error="115 拒绝：配额不足")
    _task(store, "7", st.CANCELLED)

    every = client.get(BASE).json()
    assert every["total"] == 7, every
    assert every["stats"]["total"] == 7

    active = client.get(f"{BASE}?state=active").json()
    assert active["total"] == 3, active
    assert {row["state"] for row in active["items"]} == {"queued", "downloading", "copying"}

    done = client.get(f"{BASE}?state=done").json()
    assert done["total"] == 2 and all(row["state"] == "done" for row in done["items"]), done

    failed = client.get(f"{BASE}?state=failed").json()
    assert failed["total"] == 1, failed
    assert failed["items"][0]["error"] == "115 拒绝：配额不足"

    cancelled = client.get(f"{BASE}?state=cancelled").json()
    assert cancelled["total"] == 1 and cancelled["items"][0]["state"] == "cancelled"

    # 空 state 与显式传空串等价（页签「全部」）
    assert client.get(f"{BASE}?state=").json()["total"] == 7


@case
def test_paging_and_totals():
    client, manager, _ = _fresh()
    store = manager.store
    for char in "abcdefg":
        _task(store, char, st.DONE if char > "d" else st.QUEUED)

    page1 = client.get(f"{BASE}?state=&page=1&page_size=5").json()
    assert (page1["total"], page1["page"], page1["pages"], page1["page_size"]) == (7, 1, 2, 5), page1
    assert len(page1["items"]) == 5

    page2 = client.get(f"{BASE}?page=2&page_size=5").json()
    assert (page2["page"], len(page2["items"]), page2["pages"]) == (2, 2, 2), page2
    # 倒序稳定：第 1 页最新 5 条，第 2 页剩下 2 条，两页不重叠
    ids1 = {row["id"] for row in page1["items"]}
    ids2 = {row["id"] for row in page2["items"]}
    assert not (ids1 & ids2) and len(ids1 | ids2) == 7

    # 越界页：items 空但 pages 仍 ≥1（前端 PagerBar 不会算出 0 页）
    beyond = client.get(f"{BASE}?page=9&page_size=20").json()
    assert beyond["items"] == [] and beyond["pages"] == 1 and beyond["page"] == 9, beyond

    # page_size 下限 5 / 上限 200（接口夹紧，前端传什么都安全）
    assert client.get(f"{BASE}?page_size=1").json()["page_size"] == 5
    assert client.get(f"{BASE}?page_size=9999").json()["page_size"] == 200

    # 按状态过滤后 pages 按过滤后的 total 算
    done = client.get(f"{BASE}?state=done&page_size=5").json()
    assert (done["total"], done["pages"]) == (3, 1), done


@case
def test_row_fields_for_ui():
    """行里必须有页面要用的字段（失败行尤其要有 error），免得每条再拉一次详情。"""
    client, manager, _ = _fresh()
    store = manager.store
    _task(store, "f", st.FAILED, error="L" * 300, detail="下载失败：PikPak 报错",
          backend="both", progress=73.5, stage="download")

    row = client.get(f"{BASE}?state=failed").json()["items"][0]
    for key in ("id", "name", "state", "stage", "backend", "progress", "size",
                "error", "detail", "source", "created_at", "updated_at", "path_115"):
        assert key in row, f"行里缺字段 {key}：{sorted(row)}"
    assert row["error"] and row["state"] == "failed"
    assert row["detail"] == "下载失败：PikPak 报错"
    assert row["progress"] == 73.5 and row["backend"] == "both"
    assert row["created_at"] > 0 and row["updated_at"] >= row["created_at"]


# --------------------------------------------------------------------- 详情
@case
def test_detail_event_order():
    client, manager, _ = _fresh()
    store = manager.store
    task = _task(store, "e", st.DONE)
    store.event(task.id, "submit-115", "已提交 115")
    store.event(task.id, "115-done", "115 完成")
    store.event(task.id, "done", "完成")

    # 默认 desc：新→旧（老调用方行为不变）
    latest = client.get(f"{BASE}/{task.id}").json()["events"]
    kinds_desc = [event["kind"] for event in latest]
    assert kinds_desc[0] == "done" and kinds_desc[-1] == "create", kinds_desc

    # order=asc：旧→新（时间正序，详情面板要的就是这个）
    ascending = client.get(f"{BASE}/{task.id}?order=asc").json()["events"]
    kinds_asc = [event["kind"] for event in ascending]
    assert kinds_asc == ["create", "submit-115", "115-done", "done"], kinds_asc
    ids = [event["id"] for event in ascending]
    assert ids == sorted(ids), f"asc 必须按 id 递增：{ids}"
    ats = [event["at"] for event in ascending]
    assert ats == sorted(ats), f"asc 必须时间不减：{ats}"
    for event in ascending:
        assert {"id", "at", "kind", "message"} <= set(event), event

    # limit 在排序之后生效：desc 取最近 N 条，asc 取最早 N 条
    assert [e["kind"] for e in client.get(f"{BASE}/{task.id}?events=2").json()["events"]] == ["done", "115-done"]
    assert [e["kind"] for e in client.get(f"{BASE}/{task.id}?events=2&order=asc").json()["events"]] == ["create", "submit-115"]

    # 不传 order / 传不认识的值都退回 desc（不会 500）
    assert [e["kind"] for e in client.get(f"{BASE}/{task.id}?order=nonsense").json()["events"]][0] == "done"


# --------------------------------------------------------------------- 统计
@case
def test_stats_aggregate():
    client, manager, _ = _fresh()
    store = manager.store
    _task(store, "1", st.QUEUED)
    _task(store, "2", st.DOWNLOADING)
    _task(store, "3", st.DONE, progress=100.0)
    _task(store, "4", st.DONE, progress=100.0)
    _task(store, "5", st.FAILED, error="boom")
    _task(store, "6", st.CANCELLED)

    status = client.get(f"{BASE}/status").json()
    listing = client.get(BASE).json()
    for payload in (status["stats"], listing["stats"]):
        assert payload["total"] == 6, payload
        assert payload["by_state"] == {"queued": 1, "downloading": 1, "done": 2,
                                       "failed": 1, "cancelled": 1}, payload
        assert payload["active"] == 2, payload
        assert payload["magnets"] == 6, payload      # 每条 create 都记了一笔磁力台账
    assert status["stats"] == listing["stats"]
    assert listing["enabled"] is True


@case
def test_attention_tab_equals_failed():
    """页签「需处理」= failed 计数：不再把 done/cancelled 混进来，也不许页面另算一套。"""
    client, manager, _ = _fresh()
    store = manager.store
    _task(store, "1", st.FAILED, error="提交 115 失败：配额")
    _task(store, "2", st.FAILED, error="归类搬移被拒")
    _task(store, "3", st.DONE, progress=100.0)
    _task(store, "4", st.CANCELLED)
    _task(store, "5", st.QUEUED)

    stats = client.get(BASE).json()["stats"]
    tab_attention = stats["by_state"].get("failed", 0)
    assert tab_attention == 2, stats
    # 页签点下去发出的请求就是 state=failed，条数必须与页签显示一致
    rows = client.get(f"{BASE}?state=failed").json()
    assert rows["total"] == tab_attention
    assert all(row["error"] for row in rows["items"]), rows["items"]

    tab_done = stats["by_state"].get("done", 0)
    assert tab_done == client.get(f"{BASE}?state=done").json()["total"] == 1
    assert stats["total"] == (tab_attention + tab_done + stats["by_state"].get("cancelled", 0)
                              + stats["by_state"].get("queued", 0))


@case
def test_cancel_only_before_archive_and_pikpak_backoff():
    """取消只对 queued/downloading 生效；PikPak 提交失败按窗口退避且只记一条事件。"""
    client, manager, _ = _fresh()
    store = manager.store
    copying = _task(store, "d", st.COPYING, stage="local")
    blocked = client.post(f"{BASE}/{copying.id}/cancel")
    assert blocked.status_code == 409, blocked.text
    assert store.get(copying.id)["state"] == st.COPYING

    downloading = _task(store, "e", st.DOWNLOADING)
    ok = client.post(f"{BASE}/{downloading.id}/cancel")
    assert ok.status_code == 200 and store.get(downloading.id)["state"] == st.CANCELLED

    class PP:
        def ensure_folder(self, p):
            return None

        def offline(self, *a):
            raise dm.PikPakError("PikPak 登录失效（AccessProhibited）")

    original = dm.PikPakCLI
    dm.PikPakCLI = lambda cli: PP()
    try:
        task = _task(store, "f", st.DOWNLOADING, submitted_115_at=1)
        asyncio.run(manager._submit_pikpak(store.get(task.id)))
        asyncio.run(manager._submit_pikpak(store.get(task.id)))   # 冷却窗口内：不再写事件
    finally:
        dm.PikPakCLI = original
    events = [e for e in store.events(task.id, limit=50) if e["kind"] == "pikpak-error"]
    assert len(events) == 1, events
    assert store.get(task.id)["pikpak_error_at"] > 0


def main() -> int:
    failed = 0
    for fn in CASES:
        try:
            fn()
            print(f"ok  {fn.__name__}")
        except Exception as exc:  # noqa: BLE001 —— 门禁一次跑完，全部报告
            failed += 1
            print(f"FAIL {fn.__name__}: {exc}")
    print(f"{len(CASES) - failed}/{len(CASES)} 通过")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
