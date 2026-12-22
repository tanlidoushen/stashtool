"""下载状态机步骤分派与阶段判定门禁（离线，纯逻辑 + 假宿主单测）。

跑法：`cd /path/to/stashtool/git/repos/stashtool && PYTHONPATH=. python3 scripts/verify_pipeline_steps.py`

覆盖：
1. STAGES 与 store.ACTIVE_STATES 一一对应（状态/阶段名/处理函数均不重复）；
2. 每个阶段处理函数都真实存在于 DownloadManager（MRO 上的 mixin）；
3. dispatch：按状态调到对应处理函数；终态/未知状态原样返回；缺函数报 AttributeError；
   DownloadManager.step 与 dispatch 同口径；
4. 阶段判定路由纯函数：after_copy_route / poll_copy_route / poll_classify_route /
   copy_expect / download_winner 的真值表；
5. 共享定义单一来源：manager 与 mixin 不再各自定义 TaskNotFound/TaskStateError/_human_size，
   常量对象与 pipeline 同一份。
"""
from __future__ import annotations

import os
import sys

from stashtool.downloads import archive_pipeline, copy_pipeline, download_pipeline
from stashtool.downloads import manager, pipeline
from stashtool.downloads import store as st
from verify_harness import run

CASES = []


def case(fn):
    CASES.append(fn)
    return fn


@case
def stages_cover_active_states():
    states = [adapter.state for adapter in pipeline.STAGES]
    assert sorted(states) == sorted(st.ACTIVE_STATES), states
    assert len(set(states)) == len(states)
    names = [adapter.name for adapter in pipeline.STAGES]
    assert len(set(names)) == len(names), names
    handlers = [adapter.handler for adapter in pipeline.STAGES]
    assert len(set(handlers)) == len(handlers), handlers
    assert set(pipeline.STAGES_BY_STATE) == set(st.ACTIVE_STATES)
    assert pipeline.adapter_for("") is None
    assert pipeline.adapter_for(st.DONE) is None
    assert pipeline.adapter_for(st.FAILED) is None
    assert pipeline.adapter_for(st.CANCELLED) is None
    assert pipeline.adapter_for(st.QUEUED) is pipeline.STAGES_BY_STATE[st.QUEUED]


@case
def handlers_exist_on_manager():
    for adapter in pipeline.STAGES:
        fn = getattr(manager.DownloadManager, adapter.handler, None)
        assert callable(fn), adapter
        assert adapter.resolve(manager.DownloadManager) is fn


@case
def dispatch_routes_each_state():
    class Host:
        def __init__(self):
            self.calls = []

    host = Host()
    for adapter in pipeline.STAGES:
        def make(name):
            async def handler(task):
                host.calls.append((name, task.id))
                return {"handled": name, "id": task.id}
            return handler
        setattr(host, adapter.handler, make(adapter.name))

    host.calls.clear()
    for adapter in pipeline.STAGES:
        task = st.Task(id=7, state=adapter.state)
        out = run(pipeline.dispatch(host, task))
        assert out == {"handled": adapter.name, "id": 7}, (adapter, out)
        assert host.calls[-1] == (adapter.name, 7)

    # 终态 / 未知状态原样返回、不调任何处理函数
    before = list(host.calls)
    for state in (st.DONE, st.FAILED, st.CANCELLED, "", "unknown"):
        task = st.Task(id=9, state=state)
        assert run(pipeline.dispatch(host, task)) is task
    assert host.calls == before


@case
def dispatch_rejects_missing_handler():
    class Host:
        pass

    adapter = pipeline.STAGES[0]
    task = st.Task(id=1, state=adapter.state)
    try:
        run(pipeline.dispatch(Host(), task))
    except AttributeError as exc:
        assert adapter.handler in str(exc), str(exc)
    else:
        raise AssertionError("缺处理函数应报 AttributeError")


@case
def manager_step_uses_dispatch():
    m = object.__new__(manager.DownloadManager)

    async def fake_submit(task):
        return {"via": "submit", "id": task.id}

    m._submit_primary = fake_submit
    task = st.Task(id=3, state=st.QUEUED)
    assert run(m.step(task)) == {"via": "submit", "id": 3}
    terminal = st.Task(id=4, state=st.DONE)
    assert run(m.step(terminal)) is terminal


@case
def copy_expect_truth_table():
    assert pipeline.copy_expect(st.Task(size=100, tree="[]")) == 100
    assert pipeline.copy_expect(st.Task(size=100, tree='[{"path": "a"}]')) == 100
    assert pipeline.copy_expect(st.Task(size=100, tree='[{"path": "a"}, {"path": "b"}]')) == 0
    assert pipeline.copy_expect(st.Task(size=100, tree="")) == 100
    assert pipeline.copy_expect(st.Task(size=100, tree="not-json")) == 100
    assert pipeline.copy_expect(st.Task(size=0, tree="[]")) == 0
    assert pipeline.copy_expect(st.Task(size=55, tree='{"x": 1}')) == 55


@case
def after_copy_route_truth_table():
    assert pipeline.after_copy_route({"classify_enabled": False}, {"path_115": "/s"}) == "upload"
    assert pipeline.after_copy_route({"classify_enabled": False}, {"path_115": ""}) == "upload"
    assert pipeline.after_copy_route({"classify_enabled": True}, {"path_115": "/station"}) == "classify"
    assert pipeline.after_copy_route({"classify_enabled": True}, {"path_115": ""}) == "archive"
    assert pipeline.after_copy_route({"classify_enabled": True}, {}) == "archive"


@case
def poll_copy_route_truth_table():
    assert pipeline.poll_copy_route({"stage": "skip-local"}) == "skip-local"
    assert pipeline.poll_copy_route({"stage": "ingest"}) == "ingest"
    assert pipeline.poll_copy_route({"stage": "archive"}) == "archive"
    assert pipeline.poll_copy_route({"stage": "archive-submit"}) == "archive"
    assert pipeline.poll_copy_route({"stage": "local"}) == "local"
    assert pipeline.poll_copy_route({"stage": ""}) == "local"
    assert pipeline.poll_copy_route({}) == "local"
    assert pipeline.poll_copy_route({"stage": None}) == "local"


@case
def poll_classify_route_truth_table():
    # PikPak 本地副本（local_path 有、path_115 空）
    assert pipeline.poll_classify_route(
        {"local_path": "/l/a.mp4", "path_115": "", "stage": "rescan"}) == "rescan"
    assert pipeline.poll_classify_route(
        {"local_path": "/l/a.mp4", "path_115": "", "stage": "archive"}) == "archive"
    assert pipeline.poll_classify_route(
        {"local_path": "/l/a.mp4", "path_115": "", "stage": "archive-submit"}) == "archive"
    assert pipeline.poll_classify_route(
        {"local_path": "/l/a.mp4", "path_115": "", "stage": ""}) == "pikpak-move"
    # 115 直落（path_115 有）
    assert pipeline.poll_classify_route(
        {"path_115": "/s", "stage": "classify-submit", "classify_path": ""}) == "classify-submit"
    assert pipeline.poll_classify_route(
        {"path_115": "/s", "stage": "", "classify_path": ""}) == "finish"
    assert pipeline.poll_classify_route(
        {"path_115": "/s", "stage": "", "classify_path": "/bucket/001"}) == "classify"
    # 两路都在时按 115 直落分支
    assert pipeline.poll_classify_route(
        {"local_path": "/l", "path_115": "/s", "stage": "classify-submit"}) == "classify-submit"
    assert pipeline.poll_classify_route(
        {"local_path": "/l", "path_115": "/s", "stage": "archive"}) == "finish"


@case
def download_winner_truth_table():
    assert pipeline.download_winner("cd2", offline_done=object(), pikpak_done=object()) == "115"
    assert pipeline.download_winner("pikpak", offline_done=object(), pikpak_done=object()) == "pikpak"
    assert pipeline.download_winner("cd2", offline_done=object(), pikpak_done=None) == "115"
    assert pipeline.download_winner("cd2", offline_done=None, pikpak_done=object()) == "pikpak"
    assert pipeline.download_winner("pikpak", offline_done=None, pikpak_done=object()) == "pikpak"
    assert pipeline.download_winner("cd2", offline_done=None, pikpak_done=None) == "115"


@case
def shared_definitions_single_source():
    assert manager.TaskNotFound is pipeline.TaskNotFound
    assert manager.TaskStateError is pipeline.TaskStateError
    assert manager.TICK_SECONDS == pipeline.TICK_SECONDS == 5
    assert manager.MAX_STEP_CONCURRENCY == pipeline.MAX_STEP_CONCURRENCY == 4
    assert manager.PIKPAK_RETRY_SECONDS == pipeline.PIKPAK_RETRY_SECONDS == 600
    assert manager.EVENT_PRUNE_SECONDS == pipeline.EVENT_PRUNE_SECONDS == 3600
    assert manager.CONFLICT_BY_NAME is pipeline.CONFLICT_BY_NAME
    assert copy_pipeline._human_size is pipeline.human_size
    assert archive_pipeline._human_size is pipeline.human_size
    assert pipeline.human_size(0) == "0B"
    assert pipeline.human_size(2048) == "2KB"
    assert pipeline.human_size(5 << 20) == "5.0MB"
    assert pipeline.human_size(3 << 30) == "3.00GB"

    root = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                        "stashtool", "downloads")
    for name in ("manager.py", "download_pipeline.py", "copy_pipeline.py", "archive_pipeline.py"):
        with open(os.path.join(root, name), encoding="utf-8") as fh:
            src = fh.read()
        assert "class TaskNotFound" not in src, name
        assert "class TaskStateError" not in src, name
        assert "def _human_size" not in src, name


def main() -> None:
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
