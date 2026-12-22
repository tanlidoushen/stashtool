"""下载调度：磁力 → 115 中转站 → （5 分钟没完成）PikPak 兜底 → 本地复制 → 归类进桶。

时间线（默认值都可在「设置 → 下载」里改）：

    t0            提交 CD2/115 离线下载（落点是**中转站**目录，不是最终位置）
    t0+30s 起     每 30 秒查一次（CD2 离线列表 / PikPak 任务）
    t0+5min       115 还没完成 → 同一磁力也提给 PikPak，两边一起盯
    谁先完成      另一边还在下就撤掉它（PikPak 完成 → 删 115 任务）
    下载完成      115 直落：中转站就是最终落点，**不复制本地**，直接移动到归类桶
                  PikPak 兜底：PikPak 挂载目录 → 复制到本地盘 → 完成（115 那边没货，不归类）
    t0+60min      离线还没完成（115 / PikPak 两边都没下完）→ 降级：不再 30 秒轮询，
                  改为按 cron 复核（默认每 8 小时）
    下载完成      之后一律保持密集监控：复制 / 入库刮削 / 搬桶 / 重扫 这些 CD2 段**不降级**，
                  每个 DOWNLOAD_POLL_SECONDS 都核对一次
    明确失败      离线 ERROR / PikPak PHASE_TYPE_ERROR → 记账 + 删掉那一侧的任务

“明确失败”与“慢”是两件事：只要任务还在 DOWNLOADING/RUNNING 就一直算慢，
降级后按 cron 复核，不会误判成失败。

**降级只服务“离线下载”这一段**（`_poll_download`）：115 / PikPak 离线都超时没下完才转 cron。
一旦某一侧下完、进入后续 CD2 复制链路（复制到本地 / 入库刮削 / 搬归类桶 / 重扫合并），
任务就回到密集监控并一直保持——这些步骤卡住多是 CD2 侧排队或限速，按 8 小时才看一眼太粗。

本地复制只服务「115 失败、PikPak 兜底成功」的那批（用户口径：115 下好的白占本地盘）；
归类同理只处理 115 直落的任务。
"""
from __future__ import annotations

import asyncio
import json
import logging
import time
from typing import Any, Dict, List, Optional, Tuple

from . import classify
from . import flow_rules
from . import store as st
from .backends import BackendClients
from . import archive_ops, landing
from .archive_pipeline import ArchivePipelineMixin
from .copy_pipeline import CopyPipelineMixin
from .download_pipeline import DownloadPipelineMixin
from .landing import same_name as _same_name
from .cd2 import CD2Client, CD2Error, CONFLICT_RENAME, CONFLICT_SKIP, CONFLICT_OVERWRITE
from .pikpak import PikPakCLI, PikPakError, DONE as PIKPAK_DONE, FAILED as PIKPAK_FAILED

from . import pipeline
from .pipeline import (
    CONFLICT_BY_NAME, EVENT_PRUNE_SECONDS, MAX_STEP_CONCURRENCY, PIKPAK_RETRY_SECONDS,
    TICK_SECONDS, TaskNotFound, TaskStateError,
)

log = logging.getLogger("stashtool.downloads")


class DownloadManager(DownloadPipelineMixin, CopyPipelineMixin, ArchivePipelineMixin):
    """进程级单例：持有 store + 一个 asyncio 循环。"""

    def __init__(self, settings, *, backends=None):
        self.settings = settings
        self.store = st.DownloadStore(settings.config_dir)
        # CD2/PikPak 客户端与连接态在 backends（BackendClients）；测试可传替身
        self._backends = backends if backends is not None else BackendClients(settings)
        self._loop_task: Optional[asyncio.Task] = None
        self._locks: Dict[int, asyncio.Lock] = {}
        self._started = False
        self._stopping = False
        # 暂停开关（内存态，和 scrape worker 一致）：只让调度循环不再取任务，
        # **不打断**已经在跑的那一轮，也不阻止新任务入队。
        self._paused = False
        self._bg: set[asyncio.Task] = set()
        # 同一归类目标目录（20-1_个人 / 20-2_工作室）的「选桶 + 提交搬移」串行，
        # 避免两个并发任务同时挑中同一只剩 1 位的桶
        self._bucket_locks: Dict[str, asyncio.Lock] = {}
        self._prune_at = 0.0

    # ---------------------------------------------------------------- 配置
    def _setting(self, key: str, default: Any = "") -> Any:
        try:
            value = self.settings.get(key)
        except Exception:  # noqa: BLE001 —— 字段还没加进 schema 时给默认值
            return default
        return default if value in (None, "") else value

    def enabled(self) -> bool:
        return bool(self._setting("DOWNLOADS_ENABLED", False))

    @property
    def cd2(self) -> CD2Client:
        """CD2 客户端（缓存/重建/关闭都在 backends.BackendClients）。"""
        return self._backends.cd2

    @property
    def pikpak(self) -> PikPakCLI:
        """PikPak CLI（由 backends.BackendClients 按设置构造）。"""
        return self._backends.pikpak

    def _pikpak_retry_seconds(self) -> int:
        """PikPak 失败冷却秒数（设置 `DOWNLOAD_PIKPAK_RETRY_SECONDS`，默认 600）。"""
        try:
            value = int(self._setting("DOWNLOAD_PIKPAK_RETRY_SECONDS", PIKPAK_RETRY_SECONDS))
        except (TypeError, ValueError):
            value = PIKPAK_RETRY_SECONDS
        return max(0, value)

    def _classify_content_type(self, base_dir: str) -> str:
        """下载归档自动入刮削队列时用的内容类型。

        `DOWNLOAD_CLASSIFY_CONTENT_TYPE`：auto（默认）= 按归类根路径里是否含「日本」
        判 JAV，否则欧美（旧口径）；western / jav = 固定。
        """
        mode = str(self._setting("DOWNLOAD_CLASSIFY_CONTENT_TYPE", "auto") or "auto").strip().lower()
        if mode in ("western", "jav"):
            return mode
        return "jav" if "日本" in str(base_dir or "") else "western"

    def config(self) -> Dict[str, Any]:
        """调度用到的全部参数（每次现读，改设置立即生效、不用重启）。"""
        cfg = {
            "folder_115": str(self._setting("DOWNLOAD_115_DIR", "/115")).rstrip("/") or "/115",
            "folder_pikpak": str(self._setting("DOWNLOAD_PIKPAK_DIR", "/三号")).rstrip("/"),
            "pikpak_mount": str(self._setting("DOWNLOAD_PIKPAK_MOUNT", "/pikpak")).rstrip("/"),
            "local_dir": str(self._setting("DOWNLOAD_LOCAL_DIR", "")).rstrip("/"),
            "upload_dir": str(self._setting("DOWNLOAD_UPLOAD_DIR", "")).rstrip("/"),
            "poll": max(5, int(self._setting("DOWNLOAD_POLL_SECONDS", 30) or 30)),
            "fallback": max(1, int(self._setting("DOWNLOAD_FALLBACK_MINUTES", 5) or 5)) * 60,
            "hot": max(5, int(self._setting("DOWNLOAD_HOT_MINUTES", 60) or 60)) * 60,
            "cron": str(self._setting("DOWNLOAD_CRON", "0 */8 * * *")).strip(),
            "conflict": CONFLICT_BY_NAME.get(
                str(self._setting("DOWNLOAD_COPY_CONFLICT", "rename")).lower(), CONFLICT_RENAME),
            # —— 归类（中转站 → 20-1_个人 / 20-2_工作室 分卷桶）
            "classify_enabled": bool(self._setting("DOWNLOAD_CLASSIFY_ENABLED", True)),
            "classify_root": str(self._setting(
                "DOWNLOAD_CLASSIFY_ROOT", "/115/成人影视/20_欧美AV")).rstrip("/"),
            "classify_personal": str(self._setting(
                "DOWNLOAD_CLASSIFY_PERSONAL", "20-1_个人")).strip("/") or "20-1_个人",
            "classify_studio": str(self._setting(
                "DOWNLOAD_CLASSIFY_STUDIO", "20-2_工作室")).strip("/") or "20-2_工作室",
            "classify_keywords": classify.normalize_keywords(
                self._setting("DOWNLOAD_CLASSIFY_KEYWORDS", ",".join(classify.DEFAULT_KEYWORDS))),
            "classify_content_type": self._classify_content_type(
                str(self._setting("DOWNLOAD_CLASSIFY_ROOT", "/115/成人影视/20_欧美AV"))),
            "bucket_prefix": str(self._setting("DOWNLOAD_BUCKET_PREFIX", "目录")),
            "bucket_size": max(1, int(self._setting("DOWNLOAD_BUCKET_SIZE", 2000) or 2000)),
            "bucket_digits": max(1, min(6, int(self._setting("DOWNLOAD_BUCKET_DIGITS", 3) or 3))),
            "cleanup_station": bool(self._setting("DOWNLOAD_CLEANUP_STATION", True)),
        }
        cfg.update({
            "primary_backend": flow_rules.normalize_backend(
                self._setting("DOWNLOAD_PRIMARY_BACKEND", "cd2")),
            "fallback_enabled": bool(self._setting("DOWNLOAD_FALLBACK_ENABLED", True)),
            "route_rules": flow_rules.normalize_route_rules(
                self._setting("DOWNLOAD_ROUTE_RULES", [])),
            "rescan_enabled": bool(self._setting("DOWNLOAD_RESCAN_ENABLED", True)),
        })
        cfg["classify_base"] = str(cfg.get("classify_" + "r" + "o" + "o" + "t") or "")
        cfg["classify_rules"] = classify.build_move_rules(
            self._setting("DOWNLOAD_CLASSIFY_RULES", []),
            keywords=cfg["classify_keywords"], personal_dir=cfg["classify_personal"],
            studio_dir=cfg["classify_studio"])
        cfg["classify_fallback"] = classify.fallback_move_rule(cfg["classify_studio"])
        return cfg

    @staticmethod
    def _route_plan(name: str, cfg: Dict[str, Any]) -> Tuple[str, str, Dict[str, Any]]:
        """按任务名匹配投递路由规则 → (primary backend, 离线落点覆盖, 命中规则)。"""
        rule = flow_rules.pick_route([name or ""], cfg["route_rules"])
        backend = str(rule.get("backend") or cfg["primary_backend"])
        folder = str(rule.get("dir") or "")
        return backend, folder, rule

    # ---------------------------------------------------------------- 生命周期
    async def start(self) -> None:
        if self._started:
            return
        self._started = True
        self._stopping = False
        self._loop_task = asyncio.create_task(self._loop(), name="downloads-loop")
        log.info("[downloads] 调度循环启动（%s）", "已启用" if self.enabled() else "未启用")

    async def stop(self) -> None:
        self._stopping = True
        task = self._loop_task
        self._loop_task = None
        if task is not None:
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
            except Exception as exc:  # noqa: BLE001
                log.warning("[downloads] 调度循环退出异常：%s", exc)
        # 在飞的 `_kick`（首轮/重试触发）也要取消，避免关停后写台账/调 CD2
        pending = list(self._bg)
        for kick in pending:
            kick.cancel()
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)
        self._bg.clear()
        close_backends = getattr(self._backends, "close", None)
        if callable(close_backends):
            close_backends()
        self._started = False

    def _spawn(self, coro) -> asyncio.Task:
        task = asyncio.create_task(coro)
        self._bg.add(task)
        task.add_done_callback(self._bg.discard)
        return task

    async def _loop(self) -> None:
        while not self._stopping:
            try:
                # 挂掉的 task 事件流水会无限涨：每小时裁一次（每任务只留最近 80 条）
                now = time.time()
                if now - self._prune_at >= EVENT_PRUNE_SECONDS:
                    self._prune_at = now
                    await asyncio.to_thread(self.store.prune_events, 80)
                # 暂停：不取任务（新任务照样能入队，只是没人推进）；已开始的 step 不受影响
                if self.enabled() and not self._paused:
                    await self._run_due()
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 —— 单轮出错不能让循环停
                log.warning("[downloads] 调度轮次失败：%s", exc)
            await asyncio.sleep(TICK_SECONDS)

    # ---- 暂停 / 继续（幂等，纯内存开关，不写台账）
    @property
    def paused(self) -> bool:
        """调度是否暂停。与 scrape worker 同语义：只停「取任务」，不中断进行中的任务。"""
        return self._paused

    def pause(self) -> None:
        if not self._paused:
            log.info("[downloads] 调度已暂停（新任务仍可入队，调度器不取）")
        self._paused = True

    def resume(self) -> None:
        if self._paused:
            log.info("[downloads] 调度已继续")
        self._paused = False

    async def _run_due(self) -> None:
        tasks = await asyncio.to_thread(self.store.due)
        if not tasks:
            return
        # 大部分时间是 CD2/PikPak/Stash 的阻塞 RPC（to_thread 包着）：有界并发推进，
        # 一条慢任务不再把同拍其它任务全堵在后面。同一个任务仍由 per-task lock 串行。
        sem = asyncio.Semaphore(MAX_STEP_CONCURRENCY)

        async def one(task: st.Task) -> None:
            async with sem:
                lock = self._locks.setdefault(task.id, asyncio.Lock())
                if lock.locked():
                    return
                async with lock:
                    fresh = await asyncio.to_thread(self.store.get, task.id)
                    if fresh is None or fresh["state"] not in st.ACTIVE_STATES:
                        return
                    try:
                        await self.step(fresh)
                    except asyncio.CancelledError:
                        raise
                    except Exception as exc:  # noqa: BLE001 —— 记录并把下次核对往后推
                        log.warning("[downloads] 任务 %s 处理失败：%s", fresh.id, exc)
                        await asyncio.to_thread(
                            self.store.update, fresh.id,
                            next_check_at=int(time.time()) + 60,
                            detail=f"处理失败：{str(exc)[:120]}")
                        await asyncio.to_thread(
                            self.store.event, fresh.id, "error",
                            f"处理失败：{str(exc)[:200]}")

        await asyncio.gather(*(one(task) for task in tasks))

    # ---------------------------------------------------------------- 入口
    def submit(self, *, magnet: str, name: str = "", info_hash: str = "", size: int = 0,
               source: str = "", source_ref: str = "",
               tree: Optional[List[Dict[str, Any]]] = None) -> Tuple[st.Task, bool]:
        """入库一条下载任务；同一 infoHash 有活跃任务时直接返回它（duplicate=True）。"""
        hash_text = (info_hash or "").strip().lower()
        if not hash_text:
            raise ValueError("缺少 infoHash，无法提交下载")
        existing = self.store.by_hash(hash_text) if hash_text else None
        if existing:
            return existing, True
        cfg = self.config()
        backend, route_dir, route_rule = self._route_plan(name, cfg)
        folder_115 = cfg["folder_115"]
        folder_pikpak = cfg["folder_pikpak"]
        if route_dir:
            if backend == "cd2":
                folder_115 = route_dir
            else:
                folder_pikpak = route_dir
        task = self.store.create(
            info_hash=hash_text, name=name or hash_text, magnet=magnet, size=size,
            source=source, source_ref=source_ref, folder_115=folder_115,
            folder_pikpak=folder_pikpak, local_dir=cfg["local_dir"],
            upload_dir=cfg["upload_dir"], tree=tree or [])
        task = self.store.update(task.id, route_backend=backend) or task
        if route_rule or backend != "cd2" or route_dir:
            label = str((route_rule or {}).get("label") or "").strip()
            text = f"主下载 → {flow_rules.BACKEND_LABELS.get(backend, backend)}"
            if route_dir:
                text += f"（落点 {route_dir}）"
            if label:
                text = f"路由规则「{label}」：{text}"
            self.store.event(task.id, "route", text)
        self._spawn(self._kick(task.id))
        return task, False

    async def _kick(self, task_id: int, *, force: bool = False) -> None:
        """新建/手动触发后立刻跑一轮，不等 5 秒调度粒度。

        暂停时**不跑**（这就是「新任务仍可入队，调度器不取」）；
        `force=True` 只给用户显式点的「核对 / 重试」用，避免暂停后按钮全变哑巴。
        """
        if self._paused and not force:
            return
        task = await asyncio.to_thread(self.store.get, task_id)
        if task is None:
            return
        lock = self._locks.setdefault(task_id, asyncio.Lock())
        async with lock:
            try:
                await self.step(task)
            except Exception as exc:  # noqa: BLE001
                log.warning("[downloads] 任务 %s 首轮失败：%s", task_id, exc)
                await asyncio.to_thread(self.store.update, task_id,
                                        detail=f"首轮失败：{str(exc)[:120]}")

    async def check_now(self, task_id: int) -> st.Task:
        """手动核对（界面按钮）：把下次核对拉到当前并立刻跑一轮。"""
        task = await asyncio.to_thread(self.store.get, task_id)
        if task is None:
            raise TaskNotFound("任务不存在")
        if task["state"] in (st.DONE, st.FAILED, st.CANCELLED):
            return task
        await asyncio.to_thread(self.store.update, task_id, next_check_at=0)
        await self._kick(task_id, force=True)   # 用户显式点的：暂停期间也能单步推进
        fresh = await asyncio.to_thread(self.store.get, task_id)
        return fresh or task

    async def retry(self, task_id: int) -> st.Task:
        """重试失败/已取消的任务（终态 done 不允许；活跃任务正在跑也不允许）。

        只有 FAILED / CANCELLED 可以重试；状态迁移走 `claim_any` 原子占位，
        同一 infoHash 已有活跃任务时唯一索引冲突 → 409（`TaskStateError`）。
        重试会清掉上一次运行留下的派生字段，避免旧路径污染后续分支。
        """
        task = await asyncio.to_thread(self.store.get, task_id)
        if task is None:
            raise TaskNotFound("任务不存在")
        if task["state"] not in (st.FAILED, st.CANCELLED):
            raise TaskStateError(
                f"当前状态（{task['state']}）不支持重试：只有失败/已取消的任务可以重试")
        lock = self._locks.setdefault(task_id, asyncio.Lock())
        async with lock:
            task = await asyncio.to_thread(self.store.get, task_id)
            if task is None:
                raise TaskNotFound("任务不存在")
            if task["state"] not in (st.FAILED, st.CANCELLED):
                raise TaskStateError(f"当前状态（{task['state']}）不支持重试")
            cfg = self.config()
            now = int(time.time())
            name = task["name"]
            base_reset: Dict[str, Any] = {
                "error": "", "hot": 1, "next_check_at": 0, "submitted_115_at": 0,
                "submitted_pikpak_at": 0, "pikpak_task_id": "", "pikpak_error_at": 0,
                "route_backend": "", "fallback_115_error_at": 0,
                "stage_started_at": 0,
                "progress": 0, "ingest_task_id": 0, "scan_job_id": "",
                "finished_at": 0, "checks": 0, "cd2_account": "", "classify_items": "",
                "archive_items": "",
                "folder_115": cfg["folder_115"], "folder_pikpak": cfg["folder_pikpak"],
                "local_dir": cfg["local_dir"], "upload_dir": cfg["upload_dir"],
            }
            target_state = st.QUEUED
            fields = {**base_reset, "stage": "", "path_115": "", "path_pikpak": "",
                      "local_path": "", "classify_class": "", "classify_path": "",
                      "classify_count": 0, "classify_base": 0, "stash_scene_id": "",
                      "detail": "重试"}
            local_path = str(task["local_path"] or "")
            # PikPak 兜底的那条已经落过本地：只重跑归档段，别把整包重新下一遍
            if task["state"] == st.FAILED and local_path:
                folder, _, file_name = local_path.rpartition("/")
                try:
                    still_there = await asyncio.to_thread(
                        self.cd2.find_child, folder or "/", file_name) is not None
                except CD2Error:
                    still_there = True   # 查不到就当还在：按归档段重跑，失败了会再报
                if still_there:
                    archive_raw = str(task["archive_items"] or "")
                    if archive_raw:
                        # 重跑归档段：刮削任务重新入队（上次的 ingest_id 指向失败行，清掉；
                        # 桶内已落地的条目/校验码信息保留，复制会按幂等跳过）
                        revived = self._archive_items(task)
                        for entry in revived:
                            entry["ingest_id"] = 0
                        archive_raw = json.dumps(revived, ensure_ascii=False)
                    target_state = st.COPYING
                    fields = {**base_reset, "stage": "archive-submit",
                              "local_path": local_path,
                              "classify_class": task["classify_class"] or "",
                              "classify_path": task["classify_path"] or "",
                              "classify_count": task["classify_count"] or 0,
                              "classify_base": task["classify_base"] or 0,
                              "archive_items": archive_raw,
                              "stash_scene_id": task["stash_scene_id"] or "",
                              "detail": "重试归档（本地副本还在，不重新下载）"}
                    event_kind, event_text = "retry-phase", "本地副本还在：重跑「复制到桶 + 入库刮削」并行段"
                elif task["classify_path"] and (task["stash_scene_id"] or task["archive_items"]):
                    target_state = st.CLASSIFYING
                    fields = {**base_reset, "stage": "rescan",
                              "classify_class": task["classify_class"] or "",
                              "classify_path": task["classify_path"] or "",
                              "classify_count": task["classify_count"] or 0,
                              "classify_base": task["classify_base"] or 0,
                              "archive_items": task["archive_items"] or "",
                              "stash_scene_id": task["stash_scene_id"] or "",
                              "detail": "重试重扫核对（文件已在 115，本地副本已删）"}
                    event_kind, event_text = "retry-phase", "文件已在 115：只重跑重扫合并核对"
                else:
                    event_kind, event_text = "retry", "手动重试"
            else:
                event_kind, event_text = "retry", "手动重试"
            if target_state == st.QUEUED and (not name or name == task["info_hash"]):
                from .torrent import magnet_name
                name = magnet_name(task["magnet"]) or name
                fields["name"] = name
            if target_state == st.QUEUED:
                route_backend, route_dir, _rule = self._route_plan(name, cfg)
                fields["route_backend"] = route_backend
                if route_dir:
                    if route_backend == "cd2":
                        fields["folder_115"] = route_dir
                    else:
                        fields["folder_pikpak"] = route_dir
            try:
                claimed = await asyncio.to_thread(
                    self.store.claim_any, task_id, (st.FAILED, st.CANCELLED),
                    state=target_state, **fields)
            except Exception as exc:  # noqa: BLE001 —— 唯一索引冲突等
                raise TaskStateError(f"重试失败：{exc}") from exc
            if not claimed:
                raise TaskStateError("任务状态已变化，或同一磁力已有活跃任务，请刷新后重试")
            await asyncio.to_thread(self.store.event, task_id, event_kind, event_text)
        # 锁外触发首轮（_kick 自己会拿同一把 lock；持锁调用会死锁）
        await self._kick(task_id, force=True)   # 手动重试不等暂停解除
        fresh = await asyncio.to_thread(self.store.get, task_id)
        return fresh or task

    async def cancel(self, task_id: int, *, remove_remote: bool = True) -> st.Task:
        """取消下载中的任务；终态任务直接原样返回（不覆盖状态、不删远端）。

        只有「云端还没下完」的阶段能取消（queued / downloading）：过了这一步就已经落进
        中转站/本地盘并开始归类，撤云端任务撤不掉已提交的 CD2 复制/搬移，还会留下没主
        的桶内副本与刮削任务 —— 这类任务请等它跑完，失败后走「重试」。
        """
        task = await asyncio.to_thread(self.store.get, task_id)
        if task is None:
            raise TaskNotFound("任务不存在")
        if task["state"] not in st.ACTIVE_STATES:
            return task
        if task["state"] not in (st.QUEUED, st.DOWNLOADING):
            raise TaskStateError(
                f"任务当前状态（{task['state']}）已进入归档/归类阶段，不能取消；请等它完成或失败后重试")
        lock = self._locks.setdefault(task_id, asyncio.Lock())
        async with lock:
            fresh = await asyncio.to_thread(self.store.get, task_id)
            if fresh is None:
                raise TaskNotFound("任务不存在")
            if fresh["state"] not in st.ACTIVE_STATES:
                return fresh
            if fresh["state"] not in (st.QUEUED, st.DOWNLOADING):
                raise TaskStateError("任务已进入归档/归类阶段，不能取消")
            claimed = await asyncio.to_thread(
                self.store.claim_any, task_id, (st.QUEUED, st.DOWNLOADING), state=st.CANCELLED,
                finished_at=int(time.time()), detail="已取消", hot=0, next_check_at=0)
            if not claimed:
                return (await asyncio.to_thread(self.store.get, task_id)) or fresh
            await asyncio.to_thread(self.store.event, task_id, "cancel", "手动取消")
            if remove_remote:
                await self._remove_remote(fresh)
            return (await asyncio.to_thread(self.store.get, task_id)) or fresh

    # ---------------------------------------------------------------- 状态机
    async def step(self, task: st.Task) -> st.Task:
        return await pipeline.dispatch(self, task)

    # ---- 主网盘分派（DOWNLOAD_PRIMARY_BACKEND / DOWNLOAD_ROUTE_RULES）




    # ---- 提交 115


    # ---- 轮询下载


    # ---- 复制到本地



    # ---- 归类（115 中转站 → 个人 / 工作室 分卷桶）





    # ---- PikPak 兜底：本地副本 → 入库刮削 + 校验码 → 搬 115 桶 → 重扫合并



    # ---- 归档并行段（PikPak 兜底：复制到桶 ＋ 入库刮削 同时跑）






    # ---- PikPak 兜底：多文件种子（落盘是目录）的整包归档段（docs/95 §13.3）

    @staticmethod
    def _archive_items(task: st.Task) -> List[Dict[str, Any]]:
        return archive_ops.archive_items(task)

    async def _archive_is_dir(self, task: st.Task, local_path: str) -> bool:
        return await archive_ops.archive_is_dir(self.cd2, task, local_path)

    def _archive_dir_items(self, local_path: str) -> List[Dict[str, Any]]:
        return archive_ops.archive_dir_items(self.cd2, local_path, self.settings)










    async def _submit_basic_scan(self, stash, stash_path) -> str:
        return await archive_ops.submit_basic_scan(stash, stash_path)

    async def _job_status(self, stash, job_id: str) -> str:
        return await archive_ops.job_status(stash, job_id)





    # ---- 归档到 115


    async def _finish(self, task: st.Task, *, detail: str = "") -> st.Task:
        claimed = await asyncio.to_thread(
            self.store.claim_any, task.id, st.ACTIVE_STATES, state=st.DONE, progress=100,
            finished_at=int(time.time()), detail=detail or "完成",
            next_check_at=0, hot=0)
        if not claimed:
            return (await asyncio.to_thread(self.store.get, task.id)) or task
        await asyncio.to_thread(self.store.event, task.id, "done", detail or "完成")
        return (await asyncio.to_thread(self.store.get, task.id)) or task

    async def _fail(self, task: st.Task, reason: str) -> st.Task:
        claimed = await asyncio.to_thread(
            self.store.claim_any, task.id, st.ACTIVE_STATES, state=st.FAILED,
            error=reason[:300], finished_at=int(time.time()), detail=reason[:200],
            next_check_at=0, hot=0)
        if not claimed:
            return (await asyncio.to_thread(self.store.get, task.id)) or task
        await asyncio.to_thread(self.store.event, task.id, "fail", reason)
        log.warning("[downloads] 任务 %s 失败：%s", task.id, reason)
        return (await asyncio.to_thread(self.store.get, task.id)) or task

    # ---------------------------------------------------------------- 辅助
    def _cd2_ready(self) -> bool:
        return bool(str(self._setting("CD2_GRPC", "")).strip())

    @staticmethod
    def _ensure_folder(client: CD2Client, path: str) -> None:
        landing.ensure_folder(client, path)

    def _landed_115(self, client: CD2Client, task: st.Task) -> Optional[Dict[str, Any]]:
        return landing.landed_115(client, task, self.config()["folder_115"])

    def _walk_files(self, client: CD2Client, base: str, *,
                    max_rows: int = 2000) -> Optional[Dict[str, int]]:
        return landing.walk_files(client, base, max_rows=max_rows)

    def _tree_size(self, client: CD2Client, path: str, *, max_rows: int = 2000) -> int:
        return landing.tree_size(client, path, max_rows=max_rows)

    def _landed_any(self, client: CD2Client, folder: str, name: str,
                    expect: int = 0) -> Optional[Dict[str, Any]]:
        return landing.landed_any(client, folder, name, expect)

    def _landed_loose(self, client: CD2Client, folder: str, name: str,
                      expect: int = 0) -> Optional[Dict[str, Any]]:
        return landing.landed_loose(client, folder, name, expect)

    def _child_has_size(self, client: CD2Client, base: str, rel: str, size: int) -> bool:
        return landing.child_has_size(client, base, rel, size)

    def _find_offline(self, client: CD2Client, task: st.Task) -> Optional[Dict[str, Any]]:
        return landing.find_offline(client, task)




    # ------ cron
    def _next_cron(self, expression: str, after: int) -> int:
        return archive_ops.next_cron(expression, after)

    # ---------------------------------------------------------------- 界面用快照
    def snapshot(self, task: st.Task, *, events: int = 0, order: str = "desc") -> Dict[str, Any]:
        """界面用快照：任务全字段（`tree` 截前 40 条）+ 可选事件流水。

        `order` 直接透给 `store.events`：默认 `desc`（新→旧，老行为不变），`asc` = 时间正序。
        """
        row = {key: value for key, value in task.items() if key != "tree"}
        row["tree"] = json.loads(task["tree"] or "[]")[:40]
        if task.get("classify_class"):
            kind = str(task["classify_class"])
            cfg = self.config()
            rule = classify.find_move_rule(kind, cfg["classify_rules"], cfg["classify_fallback"])
            row["classify_label"] = str(rule.get("label") or kind)
        if events:
            row["events"] = self.store.events(task.id, limit=events, order=order)
        return row

    def probe(self) -> Dict[str, Any]:
        """连通性体检（界面「测试连接」用）：CD2 + PikPak + 目录。"""
        cfg = self.config()
        cd2_info: Dict[str, Any] = {"ok": False}
        pikpak_info: Dict[str, Any] = {"ok": False}
        try:
            info = self.cd2.system_info()
            cd2_info = {"ok": bool(info.get("ready")), **info}
            account = self.cd2.offline_account(cfg["folder_115"])
            cd2_info["account"] = account
            cd2_info["folder_entries"] = len(self.cd2.sub_files(cfg["folder_115"]))
        except CD2Error as exc:
            cd2_info = {"ok": False, "error": str(exc)}
        try:
            quota = self.pikpak.quota()
            pikpak_info = {"ok": bool(quota), "quota": quota,
                           "folder_entries": len(self.pikpak.ls(cfg["folder_pikpak"]))}
        except PikPakError as exc:
            pikpak_info = {"ok": False, "error": str(exc)}
        folders = [
            {"key": "115", "path": cfg["folder_115"]},
            {"key": "pikpak", "path": cfg["folder_pikpak"]},
            {"key": "local", "path": cfg["local_dir"]},
            {"key": "upload", "path": cfg["upload_dir"]},
            {"key": "classify", "path": f"{cfg['classify_root']}/{cfg['classify_personal']}"},
            {"key": "classify", "path": f"{cfg['classify_root']}/{cfg['classify_studio']}"},
        ]
        return {"cd2": cd2_info, "pikpak": pikpak_info, "folders": folders}


# ---------------------------------------------------------------- 进程级单例
_manager: Optional[DownloadManager] = None
_manager_settings_id: Optional[int] = None


def bind(settings) -> DownloadManager:
    global _manager, _manager_settings_id
    key = id(settings)
    if _manager is None or _manager_settings_id != key:
        _manager = DownloadManager(settings)
        _manager_settings_id = key
    return _manager


def of(request) -> DownloadManager:
    manager = getattr(request.app.state, "downloads", None)
    if manager is None:
        manager = bind(request.app.state.settings)
    return manager
