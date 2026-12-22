"""下载状态机的步骤分派与阶段判定（纯逻辑，可独立单测）。

原先 4 个模块（manager / download_pipeline / copy_pipeline / archive_pipeline）
各自拷了一份常量、TaskNotFound / TaskStateError、_human_size；步骤分派写成
`step()` 里的一串 if，各阶段轮询里的分支判定（stage 字段 / 路径组合）也埋在
协程里。这里收口成单一来源：

1. 共享常量 / 异常 / human_size；
2. `StageAdapter` + `STAGES`：状态 → 阶段处理函数 的显式分派表（manager.step 只转发）；
3. 纯函数路由：`after_copy_route` / `poll_copy_route` / `poll_classify_route` /
   `copy_expect` / `download_winner`，阶段协程按返回值分叉。
"""
from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from typing import Any, Optional, Tuple

from . import store as st
from .cd2 import CONFLICT_OVERWRITE, CONFLICT_RENAME, CONFLICT_SKIP

log = logging.getLogger("stashtool.downloads")

TICK_SECONDS = 5          # 调度循环粒度（任务自己带 next_check_at）
MAX_STEP_CONCURRENCY = 4  # 同一拍最多并行推进几条任务（都是阻塞 RPC，to_thread 包着）
PIKPAK_RETRY_SECONDS = 600  # PikPak 提交失败后的重试间隔（登录失效时不要每 30 秒打一次）
EVENT_PRUNE_SECONDS = 3600  # 事件流水裁剪周期
CONFLICT_BY_NAME = {"rename": CONFLICT_RENAME, "skip": CONFLICT_SKIP,
                    "overwrite": CONFLICT_OVERWRITE}


class TaskNotFound(ValueError):
    """任务不存在（API 映射 404）。"""


class TaskStateError(ValueError):
    """任务当前状态不允许该操作（API 映射 409）。"""


def human_size(size: int) -> str:
    """字节数给人看（detail 里只放短串）。"""
    size = int(size or 0)
    if size >= 1 << 30:
        return f"{size / (1 << 30):.2f}GB"
    if size >= 1 << 20:
        return f"{size / (1 << 20):.1f}MB"
    if size >= 1 << 10:
        return f"{size / (1 << 10):.0f}KB"
    return f"{size}B"


# ---------------------------------------------------------------- 步骤分派

@dataclass(frozen=True)
class StageAdapter:
    """一个活跃状态对应的阶段适配器：把状态映射到宿主（DownloadManager）上的处理协程。"""

    state: str
    name: str
    handler: str

    def resolve(self, host: Any):
        fn = getattr(host, self.handler, None)
        if fn is None:
            raise AttributeError(
                f"阶段 {self.name} 的处理函数 {self.handler} 不在 {type(host).__name__} 上")
        return fn

    async def run(self, host: Any, task: st.Task) -> st.Task:
        return await self.resolve(host)(task)


# 每个活跃状态恰好一个阶段（verify_pipeline_steps 会核对覆盖 ACTIVE_STATES）
STAGES: Tuple[StageAdapter, ...] = (
    StageAdapter(st.QUEUED, "submit", "_submit_primary"),
    StageAdapter(st.DOWNLOADING, "download", "_poll_download"),
    StageAdapter(st.COPYING, "copy", "_poll_copy"),
    StageAdapter(st.CLASSIFYING, "classify", "_poll_classify"),
    StageAdapter(st.UPLOADING, "upload", "_poll_upload"),
)
STAGES_BY_STATE = {stage.state: stage for stage in STAGES}


def adapter_for(state: str) -> Optional[StageAdapter]:
    return STAGES_BY_STATE.get(str(state or ""))


async def dispatch(host: Any, task: st.Task) -> st.Task:
    """按任务状态分派到阶段适配器；终态 / 未知状态原样返回。"""
    adapter = adapter_for(task.get("state") or "")
    if adapter is None:
        return task
    return await adapter.run(host, task)


# ---------------------------------------------------------------- 阶段判定路由

def copy_expect(task: Any) -> int:
    """复制/搬移的期望字节数：单文件才按 size 验收，多文件（种子目录）返回 0。"""
    try:
        tree = json.loads(task.get("tree") or "[]")
    except (TypeError, ValueError):
        tree = []
    single = len(tree) <= 1 if isinstance(tree, list) else True
    return int(task.get("size") or 0) if single else 0


def after_copy_route(cfg: Any, task: Any) -> str:
    """下载完成后的分叉：upload（归类关）/ archive（PikPak 落本地）/ classify（115 直落中转站）。"""
    if not cfg["classify_enabled"]:
        return "upload"
    if str(task.get("path_115") or ""):
        return "classify"
    return "archive"


def poll_copy_route(task: Any) -> str:
    """copying 状态的下一段：skip-local / ingest / archive / local（等本地复制落地）。"""
    stage = str(task.get("stage") or "")
    if stage == "skip-local":
        return "skip-local"
    if stage == "ingest":
        return "ingest"
    if stage in ("archive", "archive-submit"):
        return "archive"
    return "local"


def poll_classify_route(task: Any) -> str:
    """classifying 状态的下一段：rescan / archive / pikpak-move / classify-submit / finish / classify。"""
    stage = str(task.get("stage") or "")
    if str(task.get("local_path") or "") and not str(task.get("path_115") or ""):
        if stage == "rescan":
            return "rescan"
        if stage in ("archive", "archive-submit"):
            return "archive"
        return "pikpak-move"
    if stage == "classify-submit":
        return "classify-submit"
    if not str(task.get("classify_path") or ""):
        return "finish"
    return "classify"


def download_winner(primary: str, *, offline_done: Any, pikpak_done: Any) -> str:
    """两边都完成时采用谁：主网盘优先（主为 pikpak 时用 pikpak），否则谁完成用谁。"""
    return "pikpak" if pikpak_done and (not offline_done or primary == "pikpak") else "115"
