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
from .cd2 import CD2Client, CD2Error, CONFLICT_RENAME, CONFLICT_SKIP, CONFLICT_OVERWRITE
from .pikpak import PikPakCLI, PikPakError, DONE as PIKPAK_DONE, FAILED as PIKPAK_FAILED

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


def _human_size(size: int) -> str:
    """字节数给人看（detail 里只放短串）。"""
    size = int(size or 0)
    if size >= 1 << 30:
        return f"{size / (1 << 30):.2f}GB"
    if size >= 1 << 20:
        return f"{size / (1 << 20):.1f}MB"
    if size >= 1 << 10:
        return f"{size / (1 << 10):.0f}KB"
    return f"{size}B"


def _same_name(candidate: str, name: str) -> bool:
    """桶里的条目名 vs 本地文件名：CD2 同名冲突会改名成 `xxx (1).mp4`，所以前缀也算。

    与 `_poll_pikpak_move` 原来那段判据一致（前 32 字符前缀），抽出来给归档并行段复用。
    """
    if not candidate or not name:
        return False
    return candidate == name or candidate.startswith(name[:32])


class DownloadManager:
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
        state = task["state"]
        if state == st.QUEUED:
            return await self._submit_primary(task)
        if state == st.DOWNLOADING:
            return await self._poll_download(task)
        if state == st.COPYING:
            return await self._poll_copy(task)
        if state == st.CLASSIFYING:
            return await self._poll_classify(task)
        if state == st.UPLOADING:
            return await self._poll_upload(task)
        return task

    # ---- 主网盘分派（DOWNLOAD_PRIMARY_BACKEND / DOWNLOAD_ROUTE_RULES）
    async def _submit_primary(self, task: st.Task) -> st.Task:
        cfg = self.config()
        backend = flow_rules.normalize_backend(task.get("route_backend") or "", default="")
        if not backend:
            backend, route_dir, _rule = self._route_plan(task["name"], cfg)
            updates: Dict[str, Any] = {"route_backend": backend}
            if route_dir:
                if backend == "cd2":
                    updates["folder_115"] = route_dir
                else:
                    updates["folder_pikpak"] = route_dir
            task = (await asyncio.to_thread(self.store.update, task.id, **updates)) or task
        if backend == "pikpak":
            return await self._submit_pikpak_primary(task)
        return await self._submit_115(task)

    async def _submit_pikpak_primary(self, task: st.Task) -> st.Task:
        """PikPak 作主网盘：提交离线并进入 DOWNLOADING（失败即任务失败）。"""
        cfg = self.config()
        now = int(time.time())
        folder = task["folder_pikpak"] or cfg["folder_pikpak"]
        try:
            await asyncio.to_thread(self.pikpak.ensure_folder, folder)
            row = await asyncio.to_thread(self.pikpak.offline, task["magnet"], folder)
        except PikPakError as exc:
            return await self._fail(task, f"提交 PikPak 失败：{str(exc)[:200]}")
        task_id = str((row or {}).get("id") or "")
        if not task_id:
            return await self._fail(task, "提交 PikPak 失败：未返回任务 id")
        claimed = await asyncio.to_thread(
            self.store.claim, task.id, st.QUEUED, state=st.DOWNLOADING,
            backend="pikpak", route_backend="pikpak", submitted_pikpak_at=now,
            pikpak_task_id=task_id, pikpak_error_at=0, folder_pikpak=folder,
            next_check_at=now + cfg["poll"], hot=1, detail="PikPak 离线下载中")
        if not claimed:
            return (await asyncio.to_thread(self.store.get, task.id)) or task
        await asyncio.to_thread(self.store.event, task.id, "submit-pikpak",
                                f"提交 PikPak（主网盘｜{folder}）id={task_id}")
        return (await asyncio.to_thread(self.store.get, task.id)) or task

    async def _submit_115_fallback(self, task: st.Task, *, reason: str = "PikPak 超时/失败") -> st.Task:
        """PikPak 为主时的 115 兜底：只补投、不抢锁（状态仍是 downloading）。"""
        cfg = self.config()
        now = int(time.time())
        folder = task["folder_115"] or cfg["folder_115"]
        if not self._cd2_ready():
            await self._mark_115_fallback_error(task, now, "CD2 地址或 Token 未配置")
            return (await asyncio.to_thread(self.store.get, task.id)) or task
        client = self.cd2
        adopted = repushed = False
        try:
            account: Dict[str, str] = {}
            account = await asyncio.to_thread(client.offline_account, folder)
            await asyncio.to_thread(self._ensure_folder, client, folder)
            result = await asyncio.to_thread(client.add_offline, task["magnet"], folder)
        except CD2Error as exc:
            text = str(exc)
            if "10008" in text or "已存在" in text:
                try:
                    account = await asyncio.to_thread(client.offline_account, folder)
                    repushed = await asyncio.to_thread(self._repush_115, task, client, folder, account)
                except CD2Error as inner:
                    await self._mark_115_fallback_error(task, now, str(inner))
                    return (await asyncio.to_thread(self.store.get, task.id)) or task
                if not repushed:
                    await self._mark_115_fallback_error(task, now, text)
                    return (await asyncio.to_thread(self.store.get, task.id)) or task
                result = {"ok": True, "message": "已撤掉旧任务并重新投到中转站"}
            else:
                await self._mark_115_fallback_error(task, now, text)
                return (await asyncio.to_thread(self.store.get, task.id)) or task
        message = str(result.get("message") or "")
        adopted = (not repushed) and ("已存在" in message or "exist" in message.lower())
        if not (result.get("ok") or adopted):
            await self._mark_115_fallback_error(task, now, message or "115 拒绝")
            return (await asyncio.to_thread(self.store.get, task.id)) or task
        await asyncio.to_thread(
            self.store.update, task.id, submitted_115_at=now, folder_115=folder,
            fallback_115_error_at=0, backend="both" if task["pikpak_task_id"] else "115",
            cd2_account=json.dumps({**account, "adopted": adopted, "repushed": repushed},
                                   ensure_ascii=False))
        await asyncio.to_thread(self.store.event, task.id, "submit-115",
                                f"兜底提交 115（{folder}｜{reason}）{message and '：' + message}")
        return (await asyncio.to_thread(self.store.get, task.id)) or task

    async def _mark_115_fallback_error(self, task: st.Task, now: int, reason_text: str) -> None:
        last = int(task.get("fallback_115_error_at") or 0)
        retry_seconds = self._pikpak_retry_seconds()
        if not last or now - last >= retry_seconds:
            await asyncio.to_thread(self.store.event, task.id, "fallback-115-error",
                                    f"115 兜底提交失败：{str(reason_text)[:160]}")
        await asyncio.to_thread(
            self.store.update, task.id, fallback_115_error_at=now,
            detail=f"115 兜底提交失败：{str(reason_text)[:100]}（稍后重试）")
        task["fallback_115_error_at"] = now

    # ---- 提交 115
    async def _submit_115(self, task: st.Task) -> st.Task:
        cfg = self.config()
        now = int(time.time())
        if not self._cd2_ready():
            return await self._fail(task, "CD2 地址或 Token 未配置")
        client = self.cd2
        repushed = False
        try:
            folder = task["folder_115"] or cfg["folder_115"]
            account = await asyncio.to_thread(client.offline_account, folder)
            await asyncio.to_thread(self._ensure_folder, client, folder)
            result = await asyncio.to_thread(client.add_offline, task["magnet"], folder)
        except CD2Error as exc:
            text = str(exc)
            # 115 对重复磁力回 code 10008「任务已存在」。注意：那个老任务还挂在**它原来的落点**
            # （可能是别的工具/更早的目录），我们盯着自己的落点会永远等不到文件。
            # 实测唯一的解法是撤掉旧任务再投一次（delete_files=False，已下好的分片不会丢）。
            if "10008" in text or "已存在" in text:
                repushed = await self._repush_115(task, client, folder, account)
                if not repushed:
                    return await self._fail(task, f"提交 115 失败：{exc}")
                result = {"ok": True, "message": "已撤掉旧任务并重新投到中转站"}
            else:
                return await self._fail(task, f"提交 115 失败：{exc}")
        message = str(result.get("message") or "")
        # 重投成功后 `result.message` 不再带「已存在」；沿用旧任务时才是 adopted
        adopted = (not repushed) and ("已存在" in message or "exist" in message.lower())
        accepted = bool(result.get("ok")) or adopted
        if not accepted:
            # 115 侧明确拒绝（配额/链接非法）：直接判定失败，别让它挂在队列里
            return await self._fail(task, f"115 拒绝：{message or '未知原因'}")
        claimed = await asyncio.to_thread(
            self.store.claim, task.id, st.QUEUED, state=st.DOWNLOADING, backend="115",
            submitted_115_at=now, next_check_at=now + cfg["poll"], hot=1,
            cd2_account=json.dumps({**account, "adopted": adopted, "repushed": repushed},
                                   ensure_ascii=False),
            detail="115 离线下载中" + ("（沿用已有任务）" if adopted else ""))
        if not claimed:  # 另一路（调度循环/手动核对）已经推进过了
            return (await asyncio.to_thread(self.store.get, task.id)) or task
        await asyncio.to_thread(self.store.event, task.id, "submit-115",
                                f"已提交 115（{folder}）{message and '：' + message}")
        return (await asyncio.to_thread(self.store.get, task.id)) or task

    async def _repush_115(self, task: st.Task, client: CD2Client, folder: str,
                          account: Dict[str, str]) -> bool:
        """`任务已存在` 时把老任务撤掉再投一次，让它落在我们的中转站里。

        只做一次（`cd2_account.repushed` 记过就不再重复），避免「撤掉→重投→再已存在」死循环。
        已下好的分片不会丢：`delete_files=False` 只从离线列表移除任务，不动网盘文件。
        重投结果必须检查 `ok`：被 115 拒了要返回 False，否则调用方会以为重投成功。
        """
        try:
            account_info = json.loads(task["cd2_account"] or "{}")
        except ValueError:
            account_info = {}
        if account_info.get("repushed"):
            await asyncio.to_thread(self.store.event, task.id, "repush-115",
                                    "已经重投过一次仍报「任务已存在」，不再循环重投")
            return False
        try:
            await asyncio.to_thread(
                client.remove_offline, account.get("cloudName") or "",
                account.get("cloudAccountId") or "", [task["info_hash"]], delete_files=False)
            added = await asyncio.to_thread(client.add_offline, task["magnet"], folder)
        except CD2Error as exc:
            log.warning("[downloads] 任务 %s 重新投递失败：%s", task.id, exc)
            await asyncio.to_thread(self.store.event, task.id, "repush-115",
                                    f"撤掉旧任务后重投失败：{str(exc)[:120]}")
            return False
        if not added.get("ok"):
            message = str(added.get("message") or "未知原因")
            await asyncio.to_thread(self.store.event, task.id, "repush-115",
                                    f"撤掉旧任务后重投被拒：{message[:120]}")
            return False
        await asyncio.to_thread(self.store.event, task.id, "repush-115",
                                f"旧任务已存在 → 撤掉后重投到 {folder}")
        return True

    # ---- 轮询下载
    async def _poll_download(self, task: st.Task) -> st.Task:
        cfg = self.config()
        now = int(time.time())
        client = self.cd2
        detail: List[str] = []
        progress = float(task["progress"] or 0)
        pikpak_task_id = task["pikpak_task_id"]
        primary = flow_rules.normalize_backend(task.get("route_backend") or "",
                                               default=cfg["primary_backend"])

        # —— 115 侧
        offline_done = offline_failed = None  # type: Optional[Dict[str, Any]]
        if task["submitted_115_at"]:
            # 先看落点目录：新任务在离线列表里能找到，老任务（或列表被裁剪）只能靠目录核对；
            # 两条腿都算「完成」，缺一条就不会误判。
            try:
                landed = await asyncio.to_thread(self._landed_115, client, task)
            except CD2Error as exc:
                landed = None
                detail.append(f"115 目录核对失败：{str(exc)[:80]}")
            try:
                offline = await asyncio.to_thread(self._find_offline, client, task)
            except CD2Error as exc:
                detail.append(f"115 查询失败：{str(exc)[:80]}")
                offline = None
            if offline is not None:
                status = offline.get("status")
                progress = max(progress, float(offline.get("percent") or 0))
                if not int(task["size"] or 0) and int(offline.get("size") or 0):
                    # 纯 hash 磁力入库时没有大小：拿 115 报的种子体积补上，验收才有依据
                    await asyncio.to_thread(self.store.update, task.id,
                                            size=int(offline.get("size") or 0))
                    task["size"] = int(offline.get("size") or 0)
                if status == 3 and not landed:
                    offline_failed = offline
                    detail.append("115 报错")
                elif status != 2:
                    detail.append(f"115 {offline.get('statusName')} {offline.get('percent')}%")
            if landed is not None:
                offline_done = landed
            elif offline is None:
                detail.append("115 还在下（落点目录暂无条目）")

        # —— 主网盘 cd2 时的备用网盘：超时/报错把同一磁力也提给 PikPak
        # 提交失败（如 PikPak 登录失效）后冷却 DOWNLOAD_PIKPAK_RETRY_SECONDS 再试，不要每拍都打一次
        retry_seconds = self._pikpak_retry_seconds()
        if primary == "cd2":
            want_pikpak = (bool(cfg["fallback_enabled"]) and not pikpak_task_id
                           and not offline_done and (
                               now - int(task["submitted_115_at"] or now) >= cfg["fallback"]
                               or bool(offline_failed)))
            pikpak_cooling = bool(task.get("pikpak_error_at")) and (
                now - int(task.get("pikpak_error_at") or 0) < retry_seconds)
            if want_pikpak and pikpak_cooling:
                detail.append("PikPak 提交失败冷却中")
                want_pikpak = False
            if want_pikpak:
                task = await self._submit_pikpak(task, reason="115 超时/失败")
                pikpak_task_id = task["pikpak_task_id"] or ""

        # —— PikPak 侧
        pikpak_done = pikpak_failed = None
        pikpak_query_error = False
        if task["pikpak_task_id"]:
            try:
                row = await asyncio.to_thread(self.pikpak.task, task["pikpak_task_id"])
            except PikPakError as exc:
                detail.append(f"PikPak 查询失败：{str(exc)[:80]}")
                pikpak_query_error = True
                row = None
            if row is None and not pikpak_query_error:
                detail.append("PikPak 任务不在列表")
                # 任务被删/列表里查不到（不是查询失败）：不能永远停在 downloading 干等。
                # 只要 115 也失败/不存在（或压根没提交 115），直接判失败让人处理。
                if not task["submitted_115_at"] or offline_failed:
                    pikpak_failed = {"name": task["name"], "error": "PikPak 任务不存在"}
            elif row is not None:
                phase = str(row.get("phase") or "")
                progress = max(progress, float(row.get("progress") or 0))
                if not int(task["size"] or 0):
                    try:
                        seen = int(row.get("file_size") or 0)
                    except (TypeError, ValueError):
                        seen = 0
                    if seen:
                        await asyncio.to_thread(self.store.update, task.id, size=seen)
                        task["size"] = seen
                if phase in PIKPAK_DONE:
                    pikpak_done = row
                elif phase in PIKPAK_FAILED:
                    pikpak_failed = row
                    detail.append("PikPak 报错")
                else:
                    detail.append(f"PikPak {phase.replace('PHASE_TYPE_', '')} "
                                  f"{row.get('progress')}%")

        # —— 主网盘 pikpak 时的备用网盘：超时/报错把同一磁力也提给 115
        if primary == "pikpak" and not pikpak_done and not task["submitted_115_at"]:
            want_115 = bool(cfg["fallback_enabled"]) and (
                now - int(task["submitted_pikpak_at"] or now) >= cfg["fallback"]
                or bool(pikpak_failed))
            cooling_115 = bool(task.get("fallback_115_error_at")) and (
                now - int(task.get("fallback_115_error_at") or 0) < retry_seconds)
            if want_115 and cooling_115:
                detail.append("115 兜底提交失败冷却中")
            elif want_115:
                task = await self._submit_115_fallback(
                    task, reason="PikPak 报错" if pikpak_failed else "PikPak 超时")
                if not task["submitted_115_at"]:
                    detail.append("115 兜底提交失败，稍后重试")

        # —— 完成分支：两边都在用时就主网盘优先，否则谁完成用谁
        if pikpak_done or offline_done:
            winner = "pikpak" if pikpak_done and (not offline_done or primary == "pikpak") else "115"
            if winner == "pikpak":
                assert pikpak_done is not None
                # 用户口径：PikPak 下完了就撤掉 115 那边还在下载的任务
                await asyncio.to_thread(self.store.event, task.id, "pikpak-done",
                                        f"PikPak 完成（{pikpak_done.get('name') or task['name']}）")
                if task["submitted_115_at"] and not offline_done:
                    await self._remove_115_offline(task, keep_files=False,
                                                   reason="PikPak 已完成，撤掉 115 任务")
                return await self._start_copy(task, source_kind="pikpak",
                                              source_name=str(pikpak_done.get("name") or ""))
            assert offline_done is not None
            await asyncio.to_thread(self.store.event, task.id, "115-done",
                                    f"115 完成（{offline_done.get('name') or task['name']}）")
            if task["pikpak_task_id"]:
                try:
                    await asyncio.to_thread(self.pikpak.delete_task, task["pikpak_task_id"])
                    await asyncio.to_thread(self.store.event, task.id, "pikpak-cancel",
                                            "115 已完成，删掉 PikPak 任务")
                except PikPakError as exc:
                    log.debug("delete pikpak task failed: %s", exc)
            return await self._start_copy(task, source_kind="115",
                                          source_name=str(offline_done.get("name") or ""))

        # —— 失败分支
        if offline_failed and pikpak_failed:
            await self._remove_115_offline(task, keep_files=False, reason="两边都报错")
            return await self._fail(task, "两边都报错")
        if offline_failed:
            if task["pikpak_task_id"] and not pikpak_failed:
                detail.append("115 报错，继续等 PikPak")
            else:
                await self._remove_115_offline(task, keep_files=False, reason="115 离线失败")
                return await self._fail(task, f"115 离线失败：{offline_failed.get('name') or task['name']}")
        elif pikpak_failed:
            if task["submitted_115_at"] and not offline_failed:
                detail.append("PikPak 报错，继续等 115")
            else:
                return await self._fail(task, f"PikPak 离线失败：{pikpak_failed.get('name') or task['name']}")

        # —— 还没完成：算下一次核对时间
        hot = bool(task["hot"])
        started = int(task["submitted_115_at"] or task["submitted_pikpak_at"]
                      or task["created_at"] or now)
        if hot and now - started >= cfg["hot"]:
            hot = False
            await asyncio.to_thread(self.store.event, task.id, "downgrade",
                                    f"超过 {cfg['hot'] // 60} 分钟未完成，改为按 cron 复核")
        next_at = (now + cfg["poll"]) if hot else self._next_cron(cfg["cron"], now)
        await asyncio.to_thread(self.store.touch, task.id, next_check_at=next_at,
                                checks=int(task["checks"] or 0) + 1, progress=round(progress, 1),
                                detail=" · ".join(detail)[:200])
        await asyncio.to_thread(self.store.update, task.id, hot=1 if hot else 0)
        return (await asyncio.to_thread(self.store.get, task.id)) or task

    async def _submit_pikpak(self, task: st.Task, *, reason: str = "") -> st.Task:
        cfg = self.config()
        client = self.pikpak
        folder = task["folder_pikpak"] or cfg["folder_pikpak"]
        now = int(time.time())
        try:
            await asyncio.to_thread(client.ensure_folder, folder)
            row = await asyncio.to_thread(client.offline, task["magnet"], folder)
        except PikPakError as exc:
            text = str(exc)[:200]
            last = int(task.get("pikpak_error_at") or 0)
            retry_seconds = self._pikpak_retry_seconds()
            # 失败原因相同且还在退避窗口里就只记一次事件（登录失效时每拍一条会灌满流水）
            if not last or now - last >= retry_seconds:
                await asyncio.to_thread(self.store.event, task.id, "pikpak-error", text)
            await asyncio.to_thread(
                self.store.update, task.id, pikpak_error_at=now,
                detail=f"PikPak 提交失败：{str(exc)[:120]}（{max(1, retry_seconds // 60)} 分钟后重试）")
            task["pikpak_error_at"] = now
            return task
        task_id = str(row.get("id") or "")
        await asyncio.to_thread(
            self.store.update, task.id, pikpak_task_id=task_id, pikpak_error_at=0,
            submitted_pikpak_at=int(time.time()), backend="both",
            folder_pikpak=folder)
        await asyncio.to_thread(self.store.event, task.id, "submit-pikpak",
                                f"提交 PikPak（{folder}｜{reason}）id={task_id}")
        return (await asyncio.to_thread(self.store.get, task.id)) or task

    # ---- 复制到本地
    async def _start_copy(self, task: st.Task, *, source_kind: str,
                          source_name: str = "") -> st.Task:
        cfg = self.config()
        now = int(time.time())
        client = self.cd2
        name = await self._resolve_source_name(task, source_kind, source_name)
        if not name:
            return await self._fail(task, "下载完成但目标目录里找不到条目（稍后手动核对）")
        if source_kind == "115":
            source = f"{task['folder_115'] or cfg['folder_115']}/{name}"
        else:
            source = f"{cfg['pikpak_mount']}{task['folder_pikpak'] or cfg['folder_pikpak']}/{name}"
        single = len(json.loads(task["tree"] or "[]")) <= 1
        expect = int(task["size"] or 0) if single else 0
        if source_kind == "115":
            # 用户口径：115 下好的**不落本地**——中转站本身就是最终落点，直接进归类
            # （归类关闭时进 115 归档目录）。只有 115 失败、PikPak 兜底下成功的那批才复制到本地盘。
            return await self._skip_local_copy(task, source, expect=expect)
        claimed = await asyncio.to_thread(
            self.store.claim, task.id, st.DOWNLOADING, state=st.COPYING, stage="prepare",
            stage_started_at=now, progress=100,
            path_115=source if source_kind == "115" else "",
            path_pikpak=source if source_kind == "pikpak" else "",
            detail="已下载，开始复制到本地盘")
        if not claimed:  # 并发/重启时另一路已经在跑这一阶段
            return (await asyncio.to_thread(self.store.get, task.id)) or task

        local_dir = task["local_dir"] or cfg["local_dir"]
        if not local_dir:
            fresh = (await asyncio.to_thread(self.store.get, task.id)) or task
            return await self._after_copy(fresh, source, expect=expect)
        try:
            await asyncio.to_thread(self._ensure_folder, client, local_dir)
            result = await asyncio.to_thread(client.copy_file, [source], local_dir,
                                             conflict=cfg["conflict"])
        except CD2Error as exc:
            return await self._fail(task, f"复制到本地失败：{exc}")
        if not result.get("ok"):
            message = str(result.get("message") or "")
            if not any(word in message for word in ("exist", "已存在")):
                return await self._fail(task, f"复制到本地被拒：{message or '未知原因'}")
        await asyncio.to_thread(
            self.store.update, task.id, state=st.COPYING, stage="local",
            stage_started_at=now, local_dir=local_dir, local_path=f"{local_dir}/{name}",
            next_check_at=now + cfg["poll"], hot=1, detail="复制到本地盘中")
        await asyncio.to_thread(self.store.event, task.id, "copy-local",
                                f"{source} → {local_dir}")
        return (await asyncio.to_thread(self.store.get, task.id)) or task

    async def _skip_local_copy(self, task: st.Task, source: str, *, expect: int = 0) -> st.Task:
        """115 直落的任务：不复制到本地盘，直接把状态推进到归类（或旧的 115 归档）阶段。

        中转站目录就是最终落点，本地那份副本对 Stash / 刮削都没用（库根读的是 115 上的
        `20_欧美AV`），复制只是白占本地盘。状态仍走一跳 `copying`，`stage='skip-local'`
        是这一步的标记——重启时 `_poll_copy` 见它就补跑归类，不会在本地目录里空等。
        """
        now = int(time.time())
        claimed = await asyncio.to_thread(
            self.store.claim, task.id, st.DOWNLOADING, state=st.COPYING, stage="skip-local",
            stage_started_at=now, progress=100, path_115=source,
            next_check_at=now, hot=1, detail="115 已下载，跳过本地复制")
        if not claimed:  # 并发/重启时另一路已经在跑这一阶段
            return (await asyncio.to_thread(self.store.get, task.id)) or task
        await asyncio.to_thread(self.store.event, task.id, "skip-local",
                                f"115 已落点，不复制到本地：{source}")
        fresh = (await asyncio.to_thread(self.store.get, task.id)) or task
        return await self._after_copy(fresh, source, expect=expect)

    async def _poll_copy(self, task: st.Task) -> st.Task:
        cfg = self.config()
        now = int(time.time())
        if task["stage"] == "skip-local":
            # 115 直落的任务没有本地落点可等：重启/并发卡在这一步时直接补跑归类
            single = len(json.loads(task["tree"] or "[]")) <= 1
            expect = int(task["size"] or 0) if single else 0
            return await self._after_copy(task, str(task["path_115"] or ""), expect=expect)
        if task["stage"] == "ingest":
            return await self._poll_ingest(task)
        if task["stage"] in ("archive", "archive-submit"):
            return await self._poll_archive(task)
        local_dir = task["local_dir"]
        name = str(task["local_path"] or "").rsplit("/", 1)[-1]
        expect = int(task["size"] or 0)
        try:
            landed = await asyncio.to_thread(self._landed_loose, self.cd2, local_dir, name, expect)
        except CD2Error as exc:
            landed = None
            await asyncio.to_thread(self.store.update, task.id,
                                    detail=f"查本地目录失败：{str(exc)[:100]}")
        if landed:
            local_path = landed.get("path") or f"{local_dir}/{name}"
            await asyncio.to_thread(self.store.update, task.id, local_path=local_path)
            await asyncio.to_thread(self.store.event, task.id, "local-done",
                                    f"本地落盘（{int(landed.get('total') or landed.get('size') or 0)} 字节）")
            return await self._after_copy(task, local_path, expect=expect)
        # 用户口径：下载完成后的 CD2 段**不降级**，一直按 poll 间隔核对（卡住多是 CD2 排队/限速）
        elapsed = now - int(task["stage_started_at"] or now)
        detail = "复制到本地盘中"
        if elapsed >= cfg["hot"]:
            detail += f"（已持续 {elapsed // 60} 分钟，仍在密集监控）"
        await asyncio.to_thread(self.store.update, task.id, hot=1,
                                next_check_at=now + cfg["poll"], detail=detail)
        return (await asyncio.to_thread(self.store.get, task.id)) or task

    # ---- 归类（115 中转站 → 个人 / 工作室 分卷桶）
    async def _after_copy(self, task: st.Task, source: str, *, expect: int = 0) -> st.Task:
        """下载完成后的分叉（115 直落与 PikPak 落本地都会到这里）：归类开 → 搬桶；
        归类关 → 走旧的「复制到 115 归档目录」。"""
        cfg = self.config()
        if not cfg["classify_enabled"]:
            return await self._start_upload(task, source, expect=expect)
        station = str(task["path_115"] or "")
        if not station:
            # PikPak 兜底：本地副本 → **同时**复制进归类桶 + 入刮削队列，
            # 三闸都过才删本地（docs/95 §13「归档并行段」）
            return await self._start_archive(task, source, expect=expect)
        return await self._start_classify(task, station, expect=expect)

    async def _start_classify(self, task: st.Task, station: str, *, expect: int = 0) -> st.Task:
        """把中转站里的条目搬进 `20-1_个人` / `20-2_工作室` 的当前桶。

        判定只看名字（含 OnlyFans 等关键词 → 个人，否则 → 工作室），**不改名**。
        选桶 + 提交搬移在「同一目标目录」的锁里串行（并发任务不会同时挤进只剩 1 位的桶）；
        状态先落 `classify-submit`，搬移提交（幂等）成功才转 `classify` —— 两步之间崩溃时
        `_poll_classify` 会补跑，不会卡在「永远数桶」。
        """
        cfg = self.config()
        now = int(time.time())
        client = self.cd2
        try:
            items = await asyncio.to_thread(classify.source_items, client, station)
        except CD2Error as exc:
            return await self._fail(task, f"归类准备失败：{exc}")
        names = [path.rsplit("/", 1)[-1] for path in items]
        rule = classify.pick_move_rule([task["name"], *names], cfg["classify_rules"],
                                       "cd2", cfg["classify_fallback"])
        kind = str(rule.get("id") or classify.STUDIO)
        target = classify.rule_dir(rule, cfg["classify_base"])
        label = str(rule.get("label") or classify.describe(kind, rules=cfg["classify_rules"]))
        lock = self._bucket_locks.setdefault(target, asyncio.Lock())
        async with lock:
            try:
                await asyncio.to_thread(self._ensure_folder, client, target)
                bucket = await asyncio.to_thread(
                    classify.choose_bucket, client, target, prefix=cfg["bucket_prefix"],
                    limit=cfg["bucket_size"], need=len(items), digits=cfg.get("bucket_digits", 3))
            except CD2Error as exc:
                return await self._fail(task, f"归类准备失败：{exc}")
            bucket_path = str(bucket.get("path") or "")
            used = int(bucket.get("used") or 0)
            claimed = await asyncio.to_thread(
                self.store.claim, task.id, st.COPYING, state=st.CLASSIFYING,
                stage="classify-submit", stage_started_at=now, classify_class=kind,
                classify_path=bucket_path, classify_count=len(items), classify_base=used,
                classify_items=json.dumps(names, ensure_ascii=False),
                next_check_at=now + cfg["poll"], hot=1,
                detail=f"移动到「{label}」（{len(items)} 项 → {bucket_path}）")
            if not claimed:  # 并发/重启时另一路已经在跑这一阶段
                return (await asyncio.to_thread(self.store.get, task.id)) or task
            await asyncio.to_thread(self.store.event, task.id, "classify-start",
                                    f"{label}｜{station} → {bucket_path}（{len(items)} 项）")
            fresh = (await asyncio.to_thread(self.store.get, task.id)) or task
            return await self._submit_classify(fresh, station, label=label)

    async def _match_bucket_names(self, client: CD2Client, bucket: str,
                                  names: List[str]) -> List[str]:
        """桶里与期望名字对得上的条目名（CD2 同名冲突会改名成 `xxx (1).mp4`）。"""
        if not names:
            return []
        try:
            rows = await asyncio.to_thread(client.sub_files, bucket, force_refresh=True)
        except CD2Error:
            return []
        bucket_names = [str(row.get("name") or "") for row in rows if row.get("name")]
        out: List[str] = []
        for expected in names:
            hit = next((name for name in bucket_names if _same_name(name, expected)), None)
            if hit:
                out.append(hit)
        return out

    async def _submit_classify(self, task: st.Task, station: str, *, label: str = "") -> st.Task:
        """提交搬移（幂等）：崩溃/重启补跑时先看中转站是否已空、桶里是否已有这些条目。"""
        cfg = self.config()
        now = int(time.time())
        client = self.cd2
        bucket_path = str(task["classify_path"] or "")
        if not bucket_path:
            return await self._fail(task, "归类桶路径为空")
        try:
            expected_names = [str(n) for n in json.loads(task["classify_items"] or "[]") if n]
        except (TypeError, ValueError):
            expected_names = []
        kind = str(task["classify_class"] or classify.STUDIO)
        rule = classify.find_move_rule(kind, cfg["classify_rules"], cfg["classify_fallback"])
        label = label or str(rule.get("label") or classify.describe(kind, rules=cfg["classify_rules"]))
        action = str(rule.get("action") or "move")
        try:
            rows = await asyncio.to_thread(client.sub_files, station, force_refresh=True)
        except CD2Error as exc:
            if "not found" in str(exc).lower() or "不存在" in str(exc):
                rows = []
            else:
                return await self._fail(task, f"归类搬移失败：{exc}")
        if not rows:
            # 中转站已空：上一次搬移在崩溃前已提交/完成 —— 核对桶里是否已有这些名字
            matched = await self._match_bucket_names(client, bucket_path, expected_names)
            if expected_names and len(matched) < len(expected_names):
                return await self._fail(
                    task, "中转站已空但归类桶里找不到全部条目（搬移被中断，请重试）")
            await asyncio.to_thread(self.store.event, task.id, "classify-move",
                                    f"中转站已空，判定搬移已提交（桶内命中 {len(matched)} 项）")
            moved_names = set(matched) if expected_names else set()
        else:
            items = [row.get("path") or f"{station.rstrip('/')}/{row.get('name')}" for row in rows]
            mover = classify.copy_items if action == "copy" else classify.move_items
            verb = "复制" if action == "copy" else "搬移"
            try:
                moved = await asyncio.to_thread(mover, client, items, bucket_path,
                                                conflict=cfg["conflict"])
            except CD2Error as exc:
                return await self._fail(task, f"归类{verb}失败：{exc}")
            if not moved.get("ok"):
                message = str(moved.get("message") or "")
                if not any(word in message for word in ("exist", "已存在")):
                    return await self._fail(task, f"归类{verb}被拒：{message or '未知原因'}")
            moved_names = {str(p).rsplit("/", 1)[-1] for p in items if p}
            await asyncio.to_thread(self.store.event, task.id,
                                    "classify-copy" if action == "copy" else "classify-move",
                                    f"{moved.get('moved') or len(items)} 项{verb} → {bucket_path}"
                                    + ("（保留中转站源）" if action == "copy" else ""))
            # 115 会给任务建一个同名壳目录，文件搬走后它会空着留在中转站里
            if action != "copy" and cfg.get("cleanup_station", True):
                cleaned = await asyncio.to_thread(classify.cleanup_station, client, station)
                if cleaned:
                    await asyncio.to_thread(self.store.event, task.id, "classify-clean",
                                            f"中转站空目录已清理：{station}")
        claimed = await asyncio.to_thread(
            self.store.claim, task.id, st.CLASSIFYING, state=st.CLASSIFYING, stage="classify",
            stage_started_at=now, next_check_at=now + cfg["poll"], hot=1,
            detail=f"已移动到「{label}」（核对桶内条目）")
        if not claimed:
            return (await asyncio.to_thread(self.store.get, task.id)) or task
        fresh = (await asyncio.to_thread(self.store.get, task.id)) or task
        await self._notify_scrape(fresh, bucket_path, station, moved_names)
        return (await asyncio.to_thread(self.store.get, task.id)) or fresh

    async def _notify_scrape(self, task: st.Task, bucket: str, station: str,
                             moved_names: set[str] | None = None) -> None:
        """归类完成 → 登记进文件刮削队列（docs/96）。

        只认自己的归类桶：按搬移的条目名在桶里核对真正落地的名字（CD2 同名冲突会改名成
        `xxx (1).mp4`）；**对不上就只记事件、绝不把整桶入队**（桶满时一次能扫进几百条无关
        文件）。非视频后缀（.srt/.nfo 等）不登记。刮削没开 / 入队出错都只记日志，不能影响
        下载状态机。
        """
        try:
            from ..scrape import enqueue_classified
            items = await asyncio.to_thread(classify.source_items, self.cd2, bucket)
            names = [str(p).rsplit("/", 1)[-1] for p in items if p]
            if moved_names:
                matched = [n for n in names
                           if any(_same_name(n, expected) for expected in moved_names)]
                if not matched:
                    await asyncio.to_thread(
                        self.store.event, task.id, "scrape-enqueue",
                        f"桶里找不到搬移后的条目（可能已改名/被移动），不登记刮削：{bucket}")
                    return
                names = matched
            # 视频文件才登记；没有扩展名的条目（整包目录）保留
            names = [n for n in names if "." not in n or classify.is_video(n, self.settings)]
            if not names:
                return
            root = str(self.config().get("classify_root") or "")
            content_type = self._classify_content_type(root)
            created, skipped = enqueue_classified(
                bucket, names, content_type=content_type,
                note=f"下载任务 #{task.id}（{station}）")
            if created or skipped:
                await asyncio.to_thread(
                    self.store.event, task.id, "scrape-enqueue",
                    f"刮削入队 {created} 个（重复跳过 {skipped}）：{bucket}")
        except Exception as exc:  # noqa: BLE001
            log.warning("[downloads] 刮削入队失败 task=%s：%s", task.id, exc)

    # ---- PikPak 兜底：本地副本 → 入库刮削 + 校验码 → 搬 115 桶 → 重扫合并
    async def _start_ingest(self, task: st.Task, local_path: str, *, expect: int = 0) -> st.Task:
        """PikPak 下完的那份先做「入库 + 刮削 + ed2k 采集」，成功后才搬 115。

        115 直落的任务不需要这一步（文件本来就在 115 上）；这里只处理本地副本——
        库根读的是 115，本地盘不能长期放片子。刮削没开时记一条事件直接搬（轻闸门）。
        """
        cfg = self.config()
        now = int(time.time())
        claimed = await asyncio.to_thread(
            self.store.claim, task.id, st.COPYING, state=st.COPYING, stage="ingest",
            stage_started_at=now, next_check_at=now + cfg["poll"], hot=1,
            local_path=local_path, detail="入库 / 刮削 / 采集校验码")
        if not claimed:  # 并发/重启时另一路已经在跑这一阶段
            return (await asyncio.to_thread(self.store.get, task.id)) or task
        runtime = self._scrape_runtime()
        stash_path = self._to_stash_path(local_path) if runtime is not None else ""
        if runtime is None or not stash_path:
            await asyncio.to_thread(self.store.event, task.id, "ingest-skip",
                                    "文件刮削未启用，跳过入库/刮削，直接搬桶")
            fresh = (await asyncio.to_thread(self.store.get, task.id)) or task
            return await self._start_pikpak_move(fresh, local_path, expect=expect)
        content_type = self._classify_content_type(
            str(cfg.get("classify_root") or ""))
        from ..scrape import enqueue_paths
        created, skipped = enqueue_paths(
            [stash_path], content_type=content_type, kind="downloads", source=local_path,
            note=f"下载任务 #{task.id}（PikPak 兜底：入库→刮削→搬桶）", batch_root=local_path)
        row = runtime.store.find_by_path(stash_path)
        if row is not None:
            await asyncio.to_thread(self.store.update, task.id,
                                    ingest_task_id=int(row.get("id") or 0))
        await asyncio.to_thread(
            self.store.event, task.id, "ingest-enqueue",
            f"已入刮削队列（新增 {created}、重复 {skipped}）：{stash_path}")
        return (await asyncio.to_thread(self.store.get, task.id)) or task

    async def _poll_ingest(self, task: st.Task) -> st.Task:
        """盯刮削队列里的那一条：到终态后补校验码（ed2k），再搬桶。"""
        cfg = self.config()
        now = int(time.time())
        local_path = str(task["local_path"] or "")
        expect = int(task["size"] or 0)
        runtime = self._scrape_runtime()
        if runtime is None:
            return await self._start_pikpak_move(task, local_path, expect=expect)
        row = None
        ingest_id = int(task["ingest_task_id"] or 0)
        if ingest_id:
            row = runtime.store.get(ingest_id)
        if row is None and local_path:
            row = runtime.store.find_by_path(self._to_stash_path(local_path))
            if row is not None:
                await asyncio.to_thread(self.store.update, task.id,
                                        ingest_task_id=int(row.get("id") or 0))
        if row is None:
            # 台账里没有这条（被清理 / 刮削关掉）：不阻塞，直接搬桶
            await asyncio.to_thread(self.store.event, task.id, "ingest-missing",
                                    "刮削台账里找不到这条任务，按轻闸门直接搬桶")
            return await self._start_pikpak_move(task, local_path, expect=expect)
        state = str(row.get("state") or "")
        scene_id = str(row.get("scene_id") or "")
        if scene_id:
            await asyncio.to_thread(self.store.update, task.id, stash_scene_id=scene_id)
            task["stash_scene_id"] = scene_id
        if state == "failed":
            reason = str(row.get("error") or row.get("detail") or "")[:180]
            return await self._fail(task, f"入库/刮削失败：{reason or '未知原因'}")
        if state in ("done", "skipped"):
            if state == "skipped":
                await asyncio.to_thread(
                    self.store.event, task.id, "ingest-skip",
                    f"刮削跳过（{row.get('reason') or '未命中'}），按轻闸门继续搬桶")
            else:
                await asyncio.to_thread(
                    self.store.event, task.id, "ingest-done",
                    f"入库/刮削完成：场景 {scene_id}｜{row.get('detail') or ''}"[:200])
            ok, detail = await self._ensure_checksums(task, scene_id, local_path)
            if not ok:
                return await self._fail(task, detail)
            if scene_id:
                await asyncio.to_thread(self.store.update, task.id, stash_scene_id=scene_id)
                task["stash_scene_id"] = scene_id
            return await self._start_pikpak_move(task, local_path, expect=expect)
        # 还在跑：按轮询间隔再看。CD2 段不降级（只有离线下载超时才转 cron）
        detail = f"入库/刮削中（{state}）" + (f"：{row.get('detail')}"[:80] if row.get("detail") else "")
        elapsed = now - int(task["stage_started_at"] or now)
        if elapsed >= cfg["hot"]:
            detail += f"（已持续 {elapsed // 60} 分钟，仍在密集监控）"
        await asyncio.to_thread(self.store.update, task.id, hot=1,
                                next_check_at=now + cfg["poll"], detail=detail)
        return (await asyncio.to_thread(self.store.get, task.id)) or task

    async def _ensure_checksums(self, task: st.Task, scene_id: str,
                                cd2_path: str) -> Tuple[bool, str]:
        """确认这份文件已经有 ed2k（没有就现算一次）；命中缓存/额度超限除外。

        轻闸门只卡 ed2k：`SCRAPE_ED2K_MAX_MB` 设了上限而文件超限时算「采不到」，
        任务停在失败等人工决定（不会悄悄把没校验码的文件搬走）。
        """
        if not self._setting("SCRAPE_CHECKSUM_ENABLED", True):
            return True, ""
        try:
            from ..scrape import checksums
            row = await asyncio.to_thread(checksums.row_of, self.settings, cd2_path)
        except Exception as exc:  # noqa: BLE001
            return False, f"读校验码库失败：{str(exc)[:160]}"
        if row.get("ed2k"):
            await asyncio.to_thread(self.store.event, task.id, "checksum",
                                    f"ed2k 已有：{str(row['ed2k'])[:16]}…")
            return True, ""
        if not scene_id:
            return False, "入库后没有场景 id，无法采集 ed2k"
        runtime = self._scrape_runtime()
        stash = getattr(runtime, "stash", None) if runtime is not None else None
        if stash is None:
            return False, "Stash 客户端不可用，无法采集 ed2k"
        await asyncio.to_thread(self.store.event, task.id, "checksum",
                                f"开始采集校验码（ed2k 要整读一遍 {int(task['size'] or 0) / 1048576:.0f}MB）")
        try:
            from ..scrape import checksums
            result = await checksums.collect(
                stash, self.settings, scene_id, cd2_path=cd2_path,
                progress=lambda message: self.store.event(task.id, "enrich", message))
        except Exception as exc:  # noqa: BLE001
            return False, f"校验码采集失败：{str(exc)[:160]}"
        if result.get("error"):
            return False, f"校验码采集失败：{result['error']}"
        row = await asyncio.to_thread(checksums.row_of, self.settings, cd2_path)
        if not row.get("ed2k"):
            return False, "ed2k 没采到（检查压制上限 SCRAPE_ED2K_MAX_MB 或 CD2 下载直链）"
        await asyncio.to_thread(self.store.event, task.id, "checksum",
                                f"ed2k 完成：{str(row['ed2k'])[:16]}…")
        return True, ""

    # ---- 归档并行段（PikPak 兜底：复制到桶 ＋ 入库刮削 同时跑）
    async def _start_archive(self, task: st.Task, local_path: str, *,
                             expect: int = 0) -> st.Task:
        """PikPak 兜底的归档段入口：**复制进桶**与**入刮削队列**同时起跑。

        旧链路是「等刮削终态 → 采 ed2k → 才搬桶」，跨云复制这段白等；现在落盘就先发
        `MoveFile`，同时把本地路径登记进刮削队列，删本地留给 `_poll_archive` 的三道闸：
        ① 桶里落地（同名同字节 + CD2 已给 sha1）② 刮削终态 ③ ed2k 已算完。

        多文件种子（PikPak 落盘是一个目录）走 `_start_archive_dir`：按目录里的条目展开，
        每项各自复制 / 刮削 / 校验码，验收后删除整个本地目录（docs/95 §13.3）。
        """
        if await self._archive_is_dir(task, local_path):
            return await self._start_archive_dir(task, local_path, expect=expect)
        cfg = self.config()
        now = int(time.time())
        name = str(local_path or "").rsplit("/", 1)[-1]
        runtime = self._scrape_runtime()
        stash_path = self._to_stash_path(local_path) if runtime is not None else ""
        if runtime is None or not stash_path:
            # 刮削没开：退回旧的串行搬桶（复制 → 验收 → 删源 → 重扫）
            await asyncio.to_thread(self.store.event, task.id, "ingest-skip",
                                    "文件刮削未启用，跳过入库/刮削，直接搬桶")
            return await self._start_pikpak_move(task, local_path, expect=expect)
        try:
            rule = classify.pick_move_rule([task["name"], name], cfg["classify_rules"],
                                           "pikpak", cfg["classify_fallback"])
            kind = str(rule.get("id") or classify.STUDIO)
            target = classify.rule_dir(rule, cfg["classify_base"])
            label = str(rule.get("label") or classify.describe(kind, rules=cfg["classify_rules"]))
        except CD2Error as exc:
            return await self._fail(task, f"归类准备失败：{exc}")
        lock = self._bucket_locks.setdefault(target, asyncio.Lock())
        async with lock:
            try:
                await asyncio.to_thread(self._ensure_folder, self.cd2, target)
                bucket = await asyncio.to_thread(
                    classify.choose_bucket, self.cd2, target, prefix=cfg["bucket_prefix"],
                    limit=cfg["bucket_size"], need=1, digits=cfg.get("bucket_digits", 3))
            except CD2Error as exc:
                return await self._fail(task, f"归类准备失败：{exc}")
            bucket_path = str(bucket.get("path") or "")
            if not bucket_path:
                return await self._fail(task, "归类桶路径为空")
            claimed = await asyncio.to_thread(
                self.store.claim, task.id, st.COPYING, state=st.COPYING, stage="archive-submit",
                stage_started_at=now, classify_class=kind, classify_path=bucket_path,
                classify_count=1, classify_base=int(bucket.get("used") or 0),
                classify_items=json.dumps([name], ensure_ascii=False),
                next_check_at=now + cfg["poll"], hot=1, progress=0,
                detail="归档（复制到桶 + 入库刮削，并行）")
            if not claimed:   # 并发/重启时另一路已经在跑这一段
                return (await asyncio.to_thread(self.store.get, task.id)) or task
            await asyncio.to_thread(self.store.event, task.id, "archive-start",
                                    f"{label}｜并行：复制 → {bucket_path}"
                                    f" ＋ 入刮削队列（本地副本等两边都完再删）")
            ok, message = await self._submit_archive_copy(task, bucket_path, name, expect=expect)
            if not ok:
                return await self._fail(task, message)
            await self._enqueue_ingest(task, stash_path, local_path)
            await asyncio.to_thread(
                self.store.claim, task.id, st.COPYING, state=st.COPYING, stage="archive",
                stage_started_at=now, next_check_at=now + cfg["poll"], hot=1,
                detail="归档（复制到桶 + 入库刮削，并行）")
            return (await asyncio.to_thread(self.store.get, task.id)) or task

    async def _submit_archive_copy(self, task: st.Task, bucket: str, name: str, *,
                                   expect: int = 0) -> Tuple[bool, str]:
        """发跨云复制（幂等）：桶里已有同名同字节、或上传列表里已有这条就不再发一次。

        幂等是必须的：`retry()` 与「热重载打断后补跑」都会重走这段，重发一次会在桶里
        多出一份 `xxx (1).mp4`。上传列表（`GetUploadFileList`）能认出「在传但还没落地」，
        光看目录在传输期间是空的。
        """
        client = self.cd2
        local_path = str(task["local_path"] or "")
        try:
            rows = await asyncio.to_thread(client.sub_files, bucket, force_refresh=True)
        except CD2Error as exc:
            return False, f"查归类桶失败：{str(exc)[:120]}"
        hit = next((row for row in rows
                    if _same_name(str(row.get("name") or ""), name)
                    and (not expect or int(row.get("size") or 0) == int(expect))), None)
        if hit is not None:
            await asyncio.to_thread(self.store.event, task.id, "classify-copy",
                                    f"桶里已有同名同字节条目（{hit.get('name')}），跳过复制")
            return True, ""
        try:
            up = await asyncio.to_thread(client.copy_progress, bucket, name)
        except CD2Error:
            up = None
        if up is not None and up.get("active", True) and not str(up.get("error") or ""):
            await asyncio.to_thread(self.store.event, task.id, "classify-copy",
                                    f"上传列表里已有这条（{up.get('statusName') or '传输中'}），接着等")
            return True, ""
        try:
            moved = await asyncio.to_thread(client.move_file, [local_path], bucket,
                                             conflict=self.config()["conflict"], timeout=300)
        except CD2Error as exc:
            return False, f"复制到桶失败：{exc}"
        if not moved.get("ok"):
            message = str(moved.get("message") or "")
            if not any(word in message for word in ("exist", "已存在")):
                return False, f"复制被拒：{message or '未知原因'}"
        await asyncio.to_thread(self.store.event, task.id, "classify-copy",
                                f"{local_path} → {bucket}（跨云复制已提交，源保留）")
        return True, ""

    async def _enqueue_ingest(self, task: st.Task, stash_path: str,
                              local_path: str) -> int:
        """把本地路径登记进刮削队列（幂等：同路径重复入队只会累加 skipped）。"""
        runtime = self._scrape_runtime()
        if runtime is None or not stash_path:
            return 0
        cfg = self.config()
        content_type = self._classify_content_type(
            str(cfg.get("classify_root") or ""))
        from ..scrape import enqueue_paths
        created, skipped = enqueue_paths(
            [stash_path], content_type=content_type, kind="downloads", source=local_path,
            note=f"下载任务 #{task.id}（PikPak 兜底：归档并行：复制 ＋ 刮削）",
            batch_root=local_path)
        row = runtime.store.find_by_path(stash_path)
        ingest_id = int((row or {}).get("id") or 0)
        if ingest_id:
            await asyncio.to_thread(self.store.update, task.id, ingest_task_id=ingest_id)
        await asyncio.to_thread(
            self.store.event, task.id, "ingest-enqueue",
            f"已入刮削队列（新增 {created}、重复 {skipped}）：{stash_path}")
        return ingest_id

    def _ingest_row(self, task: st.Task):
        """刮削台账里这条任务的行（找不到返回 None；顺手把 id 补回台账）。"""
        runtime = self._scrape_runtime()
        if runtime is None:
            return None, None
        row = None
        ingest_id = int(task["ingest_task_id"] or 0)
        if ingest_id:
            row = runtime.store.get(ingest_id)
        if row is None:
            local_path = str(task["local_path"] or "")
            if local_path:
                row = runtime.store.find_by_path(self._to_stash_path(local_path))
                if row is not None:
                    self.store.update(task.id, ingest_task_id=int(row.get("id") or 0))
                    task["ingest_task_id"] = int(row.get("id") or 0)
        return runtime, row

    async def _poll_archive(self, task: st.Task) -> st.Task:
        """归档并行段的三道闸：桶里落地 / 刮削终态 / ed2k 已算完 → 才删本地。

        复制与刮削是并行的两路，所以这里每拍只读（桶目录 + 上传列表 + 刮削台账 +
        校验码库），`detail` 三段并列写清楚，卡在哪一段一眼能看出来。

        多文件种子落盘是目录：按目录里的条目逐项过同一套三闸，见 `_poll_archive_dir`。
        """
        if await self._archive_is_dir(task, str(task["local_path"] or "")):
            return await self._poll_archive_dir(task)
        cfg = self.config()
        now = int(time.time())
        local_path = str(task["local_path"] or "")
        bucket = str(task["classify_path"] or "")
        expect = int(task["size"] or 0)
        name = local_path.rsplit("/", 1)[-1]
        if not local_path or not bucket:
            return await self._fail(task, "归档段缺少本地路径或归类桶路径")
        if str(task["stage"] or "") == "archive-submit":
            # 起跑被打断（热重载 / 重启）：补一次「提交复制 + 入队」，两件都是幂等的
            ok, message = await self._submit_archive_copy(task, bucket, name, expect=expect)
            if not ok:
                return await self._fail(task, message)
            await self._enqueue_ingest(task, self._to_stash_path(local_path), local_path)
            await asyncio.to_thread(
                self.store.claim, task.id, st.COPYING, state=st.COPYING, stage="archive",
                stage_started_at=now, next_check_at=now + cfg["poll"], hot=1,
                detail="归档（复制到桶 + 入库刮削，并行）")
            return (await asyncio.to_thread(self.store.get, task.id)) or task
        if not int(task["ingest_task_id"] or 0):
            await self._enqueue_ingest(task, self._to_stash_path(local_path), local_path)

        # ── 闸 1：桶里落地（同名同字节 + CD2 已给 sha1 才算传完）
        target: Optional[Dict[str, Any]] = None
        new_path = sha1 = md5 = ""
        percent: Optional[float] = None
        copy_text = "复制中（桶里还没有条目）"
        try:
            rows = await asyncio.to_thread(self.cd2.sub_files, bucket, force_refresh=True)
        except CD2Error as exc:
            rows = []
            copy_text = f"查桶失败：{str(exc)[:60]}"
        for row in rows:
            if not _same_name(str(row.get("name") or ""), name):
                continue
            if expect and int(row.get("size") or 0) != expect:
                continue
            hashes = row.get("hashes") or {}
            got_sha1 = str(hashes.get(2) or hashes.get("2") or "")
            if got_sha1:
                target = row
                sha1 = got_sha1
                md5 = str(hashes.get(1) or hashes.get("1") or "")
                new_path = str(row.get("path") or f"{bucket}/{row.get('name')}")
            else:
                copy_text = "桶里有条目但 CD2 还没给 sha1（上传未完成）"
            break
        if target is not None:
            copy_text = "桶内已落地（sha1 已就绪）"
        elif not rows or copy_text.startswith("复制中"):
            try:
                up = await asyncio.to_thread(self.cd2.copy_progress, bucket, name)
            except CD2Error:
                up = None
            if up and (up.get("active", True) or up.get("error")):
                percent = float(up.get("percent") or 0)
                copy_text = (f"复制 {percent:.1f}%（{_human_size(int(up.get('transferred') or 0))}"
                             f" / {_human_size(int(up.get('size') or 0))}，"
                             f"{up.get('statusName') or '传输中'}）")
                if up.get("error"):
                    copy_text += f"｜{str(up['error'])[:60]}"

        # ── 闸 2：刮削终态
        runtime, row = self._ingest_row(task)
        ingest_state = str((row or {}).get("state") or "")
        scene_id = str((row or {}).get("scene_id") or "")
        if scene_id and scene_id != str(task["stash_scene_id"] or ""):
            await asyncio.to_thread(self.store.update, task.id, stash_scene_id=scene_id)
            task["stash_scene_id"] = scene_id
        ingest_ok = False
        if runtime is None:
            ingest_ok, ingest_text = True, "刮削不可用（按轻闸门）"
        elif row is None:
            ingest_ok, ingest_text = True, "刮削台账里没有这条（按轻闸门）"
        elif ingest_state == "failed":
            reason = str(row.get("error") or row.get("detail") or "")[:180]
            return await self._fail(task, f"入库/刮削失败：{reason or '未知原因'}")
        elif ingest_state in ("done", "skipped"):
            ingest_ok = True
            ingest_text = ("刮削完成" if ingest_state == "done"
                           else f"刮削跳过（{row.get('reason') or '未命中'}）")
        else:
            ingest_text = f"刮削 {ingest_state or '排队中'}"
            if row.get("detail"):
                ingest_text += f"：{str(row['detail'])[:60]}"

        # ── 闸 3：ed2k（刮削任务里并行算好落的；两边都过了才在这里补采一次）
        ed2k_ok, ed2k_text = True, "ed2k 未启用"
        if self._setting("SCRAPE_CHECKSUM_ENABLED", True):
            try:
                from ..scrape import checksums
                crow = await asyncio.to_thread(checksums.row_of, self.settings, local_path)
            except Exception:  # noqa: BLE001
                crow = {}
            if crow.get("ed2k"):
                ed2k_ok, ed2k_text = True, f"ed2k ✓ {str(crow['ed2k'])[:8]}…"
            else:
                ed2k_ok, ed2k_text = False, "ed2k 计算中"
                if target is not None and ingest_ok:
                    # 刮削那一路没算成（超上限 / 直链失败）：按旧口径补采一次，采不到就失败
                    ok, detail = await self._ensure_checksums(task, scene_id, local_path)
                    if not ok:
                        return await self._fail(task, detail)
                    ed2k_ok, ed2k_text = True, "ed2k ✓（归档段补采）"

        if target is not None and ingest_ok and ed2k_ok:
            return await self._finish_archive(task, local_path, new_path,
                                              sha1=sha1, md5=md5, expect=expect)
        detail = f"归档并行：{copy_text}｜{ingest_text}｜{ed2k_text}"
        elapsed = now - int(task["stage_started_at"] or now)
        if elapsed >= cfg["hot"]:
            detail += f"（已持续 {elapsed // 60} 分钟，仍在密集监控）"
        await asyncio.to_thread(
            self.store.update, task.id, hot=1, next_check_at=now + cfg["poll"], detail=detail,
            **({"progress": round(percent, 1)} if percent is not None else {}))
        return (await asyncio.to_thread(self.store.get, task.id)) or task

    async def _finish_archive(self, task: st.Task, local_path: str, new_path: str, *,
                              sha1: str = "", md5: str = "", expect: int = 0) -> st.Task:
        """三闸全过的收尾：删本地源 → 校验码改挂 → 基础重扫 → 交给 `_poll_rescan`。"""
        cfg = self.config()
        now = int(time.time())
        await asyncio.to_thread(self.store.event, task.id, "classify-done",
                                f"桶内已落地 {new_path}（{expect} 字节，sha1 已就绪）")
        rule = classify.find_move_rule(str(task["classify_class"] or classify.STUDIO),
                                       cfg["classify_rules"], cfg["classify_fallback"])
        if str(rule.get("action") or "move") == "copy":
            # 规则 action=copy：目标桶已复制好，本地源保留
            await asyncio.to_thread(self.store.event, task.id, "source-kept",
                                    f"规则「{rule.get('label') or rule.get('id')}」action=copy：保留本地副本")
        else:
            # 1) 删本地源：CD2 跨云移动不删源（实测），这里补删；删不掉只留警告，不判失败
            try:
                folder, _, name = local_path.rpartition("/")
                left = await asyncio.to_thread(self.cd2.find_child, folder or "/", name)
                if left is not None:
                    await asyncio.to_thread(self.cd2.delete_files, [local_path])
                    left = await asyncio.to_thread(self.cd2.find_child, folder or "/", name)
                    await asyncio.to_thread(
                        self.store.event, task.id,
                        "source-removed" if left is None else "source-remove-failed",
                        f"本地副本：{'已删除' if left is None else '删除后仍在'}")
            except CD2Error as exc:
                await asyncio.to_thread(self.store.event, task.id, "source-remove-failed",
                                        f"删除本地副本失败：{str(exc)[:120]}")
        # 2) 校验码：ed2k 改挂到 115 路径（不重算），sha1/md5 用 CD2 哈希零成本补
        try:
            from ..scrape import checksums
            relinked = await asyncio.to_thread(
                checksums.relink_path, self.settings, local_path, new_path,
                scene_id=str(task["stash_scene_id"] or ""), file_size=expect)
            await asyncio.to_thread(checksums.fill_hashes, self.settings, new_path,
                                    sha1=sha1, md5=md5)
            await asyncio.to_thread(
                self.store.event, task.id, "checksum-relink",
                f"ed2k 改挂 {new_path}｜sha1 {'已补' if sha1 else '缺'}（{'relinked' if relinked else '原记录缺失'}）")
        except Exception as exc:  # noqa: BLE001 —— 校验码改挂失败不能把搬移判失败
            await asyncio.to_thread(self.store.update, task.id,
                                    detail=f"校验码改挂失败：{str(exc)[:100]}")
        # 3) 重扫：对 115 新路径跑一次基础扫描（不重算预览/雪碧图），让 Stash 认出同一文件
        stash_path = self._to_stash_path(new_path)
        if not cfg["rescan_enabled"]:
            return await self._finish(
                task, detail=f"完成，已归类到 {task['classify_path']}（重扫未启用）")
        runtime = self._scrape_runtime()
        stash = getattr(runtime, "stash", None) if runtime is not None else None
        job_id = ""
        if stash is not None and stash_path:
            try:
                job_id = await self._submit_basic_scan(stash, stash_path)
            except Exception as exc:  # noqa: BLE001
                return await self._fail(task, f"重扫提交失败：{str(exc)[:160]}")
        if not job_id:
            return await self._finish(
                task, detail=f"完成，已归类到 {task['classify_path']}（重扫未提交：Stash 不可用）")
        claimed = await asyncio.to_thread(
            self.store.claim, task.id, str(task["state"]), state=st.CLASSIFYING,
            stage="rescan", scan_job_id=job_id, stage_started_at=now,
            next_check_at=now + cfg["poll"], hot=1, progress=100,
            detail="搬到 115 后重扫（基础扫描）")
        if not claimed:
            return (await asyncio.to_thread(self.store.get, task.id)) or task
        await asyncio.to_thread(self.store.event, task.id, "rescan-submit",
                                f"基础扫描已提交 {job_id}：{stash_path}")
        return (await asyncio.to_thread(self.store.get, task.id)) or task

    # ---- PikPak 兜底：多文件种子（落盘是目录）的整包归档段（docs/95 §13.3）

    @staticmethod
    def _archive_items(task: st.Task) -> List[Dict[str, Any]]:
        """读 `archive_items`（多文件归档段的逐项台账：本地路径 / 桶内落地名 / 校验码 / 场景）。"""
        try:
            rows = json.loads(task["archive_items"] or "[]")
        except (TypeError, ValueError):
            rows = []
        return [row for row in rows if isinstance(row, dict) and row.get("name")]

    async def _archive_is_dir(self, task: st.Task, local_path: str) -> bool:
        """本地副本是不是「目录」（多文件种子）。看已有清单 → 文件清单 → CD2 实条目。"""
        if self._archive_items(task):
            return True
        name = str(local_path or "").rstrip("/").rsplit("/", 1)[-1]
        if not name:
            return False
        try:
            tree = json.loads(task["tree"] or "[]")
        except (TypeError, ValueError):
            tree = []
        if len(tree) > 1:
            return True
        folder = str(local_path or "").rstrip("/").rsplit("/", 1)[0]
        try:
            row = await asyncio.to_thread(self.cd2.find_child, folder or "/", name)
        except (CD2Error, AttributeError):
            return len(tree) > 1
        return bool(row and row.get("isDirectory"))

    def _archive_dir_items(self, local_path: str) -> List[Dict[str, Any]]:
        """列本地副本目录的直接子项（一项一条）；子目录整包复制、不单独入刮削。"""
        rows = self.cd2.sub_files(local_path)
        items: List[Dict[str, Any]] = []
        for row in rows or []:
            name = str(row.get("name") or "").strip()
            if not name:
                continue
            is_dir = bool(row.get("isDirectory"))
            items.append({
                "name": name,
                "local": str(row.get("path") or f"{local_path.rstrip('/')}/{name}"),
                "size": int(row.get("size") or 0),
                "is_dir": is_dir,
                "video": (not is_dir) and classify.is_video(name, self.settings),
                "bucket_name": "",
                "sha1": "",
                "md5": "",
                "ingest_id": 0,
                "scene_id": "",
            })
        return items

    async def _start_archive_dir(self, task: st.Task, local_path: str, *,
                                 expect: int = 0) -> st.Task:
        """多文件种子的归档入口：整包按目录条目展开，逐项复制到桶 + 本地路径入刮削队列。"""
        cfg = self.config()
        now = int(time.time())
        client = self.cd2
        try:
            items = await asyncio.to_thread(self._archive_dir_items, local_path)
        except CD2Error as exc:
            return await self._fail(task, f"归档准备失败：列本地目录出错 {exc}")
        if not items:
            return await self._fail(task, "归档准备失败：本地副本目录为空")
        dir_name = str(local_path or "").rstrip("/").rsplit("/", 1)[-1]
        rule = classify.pick_move_rule([task["name"], dir_name], cfg["classify_rules"],
                                       "pikpak", cfg["classify_fallback"])
        kind = str(rule.get("id") or classify.STUDIO)
        target = classify.rule_dir(rule, cfg["classify_base"])
        label = str(rule.get("label") or classify.describe(kind, rules=cfg["classify_rules"]))
        lock = self._bucket_locks.setdefault(target, asyncio.Lock())
        async with lock:
            try:
                await asyncio.to_thread(self._ensure_folder, client, target)
                bucket = await asyncio.to_thread(
                    classify.choose_bucket, client, target, prefix=cfg["bucket_prefix"],
                    limit=cfg["bucket_size"], need=len(items), digits=cfg.get("bucket_digits", 3))
            except CD2Error as exc:
                return await self._fail(task, f"归类准备失败：{exc}")
            bucket_path = str(bucket.get("path") or "")
            if not bucket_path:
                return await self._fail(task, "归类桶路径为空")
            names = [item["name"] for item in items]
            claimed = await asyncio.to_thread(
                self.store.claim, task.id, st.COPYING, state=st.COPYING, stage="archive-submit",
                stage_started_at=now, classify_class=kind, classify_path=bucket_path,
                classify_count=len(items), classify_base=int(bucket.get("used") or 0),
                classify_items=json.dumps(names, ensure_ascii=False),
                archive_items=json.dumps(items, ensure_ascii=False),
                next_check_at=now + cfg["poll"], hot=1, progress=0,
                detail=f"归档（整包 {len(items)} 项：复制到桶 + 入库刮削，并行）")
            if not claimed:   # 并发/重启时另一路已经在跑这一段
                return (await asyncio.to_thread(self.store.get, task.id)) or task
            videos = sum(1 for item in items if item.get("video"))
            await asyncio.to_thread(
                self.store.event, task.id, "archive-start",
                f"{label}｜整包 {len(items)} 项并行：复制 → {bucket_path} ＋ 入刮削队列（{videos} 个视频）")
        fresh = (await asyncio.to_thread(self.store.get, task.id)) or task
        ok, message, items = await self._submit_archive_dir_copy(fresh, bucket_path, items)
        if not ok:
            return await self._fail(fresh, message)
        items = await self._enqueue_ingest_dir(fresh, items)
        await asyncio.to_thread(self.store.update, task.id,
                                archive_items=json.dumps(items, ensure_ascii=False))
        claimed = await asyncio.to_thread(
            self.store.claim, task.id, st.COPYING, state=st.COPYING, stage="archive",
            stage_started_at=now, next_check_at=now + cfg["poll"], hot=1,
            detail=f"归档并行：复制整包 {len(items)} 项 ＋ 入库刮削")
        return (await asyncio.to_thread(self.store.get, task.id)) or fresh

    async def _submit_archive_dir_copy(self, task: st.Task, bucket: str,
                                       items: List[Dict[str, Any]]) -> Tuple[bool, str, List[Dict[str, Any]]]:
        """把本地目录里的条目逐项复制进归类桶（幂等：桶里已落地的跳过、在传的等）。"""
        cfg = self.config()
        client = self.cd2
        try:
            rows = await asyncio.to_thread(client.sub_files, bucket, force_refresh=True)
        except CD2Error as exc:
            return False, f"查归类桶失败：{str(exc)[:120]}", items
        bucket_rows = {str(row.get("name") or ""): row for row in rows}
        pending: List[Dict[str, Any]] = []
        for item in items:
            expect = int(item.get("size") or 0)
            hit = None
            for bname, brow in bucket_rows.items():
                if not _same_name(bname, str(item["name"])):
                    continue
                if item.get("is_dir"):
                    if brow.get("isDirectory"):
                        hit = (bname, brow)
                        break
                    continue
                actual = int(brow.get("size") or 0)
                if brow.get("isDirectory") or (expect and actual != expect):
                    continue
                hit = (bname, brow)
                break
            if hit is None:
                item["bucket_name"] = ""
                item["sha1"] = ""
                item["md5"] = ""
                pending.append(item)
                continue
            bname, brow = hit
            item["bucket_name"] = bname
            if item.get("is_dir"):
                item["sha1"] = ""
                item["md5"] = ""
                continue
            hashes = brow.get("hashes") or {}
            item["sha1"] = str(hashes.get(2) or hashes.get("2") or "")
            item["md5"] = str(hashes.get(1) or hashes.get("1") or "")
        if not pending:
            return True, "", items
        send: List[Dict[str, Any]] = []
        for item in pending:
            try:
                up = await asyncio.to_thread(client.copy_progress, bucket, str(item["name"]))
            except CD2Error:
                up = None
            if up is not None and up.get("active", True) and not str(up.get("error") or ""):
                continue
            send.append(item)
        if not send:
            return True, "", items
        try:
            moved = await asyncio.to_thread(classify.move_items, client,
                                            [item["local"] for item in send], bucket,
                                            conflict=cfg["conflict"])
        except CD2Error as exc:
            return False, f"复制到桶失败：{exc}", items
        if not moved.get("ok"):
            message = str(moved.get("message") or "")
            if not any(word in message for word in ("exist", "已存在")):
                return False, f"复制被拒：{message or '未知原因'}", items
        await asyncio.to_thread(
            self.store.event, task.id, "classify-copy",
            f"整包复制 {len(send)} 项 → {bucket}（跨云复制已提交，源保留）")
        return True, "", items

    async def _enqueue_ingest_dir(self, task: st.Task,
                                  items: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """把本地目录里的视频条目逐个登记进刮削队列（幂等：同路径只入队一次）。"""
        runtime = self._scrape_runtime()
        videos = [item for item in items if item.get("video") and not item.get("is_dir")]
        if not videos:
            return items
        if runtime is None or not runtime.settings.get("SCRAPE_ENABLED"):
            return items
        cfg = self.config()
        content_type = self._classify_content_type(str(cfg.get("classify_root") or ""))
        from ..scrape import enqueue_paths
        pairs = [(item, self._to_stash_path(str(item["local"]))) for item in videos]
        pairs = [(item, path) for item, path in pairs if path]
        if not pairs:
            return items
        try:
            created, skipped = await asyncio.to_thread(
                enqueue_paths, [path for _item, path in pairs], content_type=content_type,
                kind="downloads", source=str(task["local_path"] or ""),
                note=f"下载任务 #{task.id}（PikPak 兜底：整包归档并行）",
                batch_root=str(task["local_path"] or ""))
        except Exception as exc:  # noqa: BLE001 —— 入队失败只记事件，下一拍重试
            await asyncio.to_thread(self.store.event, task.id, "ingest-enqueue-failed",
                                    f"刮削入队失败：{str(exc)[:140]}")
            return items
        for item, path in pairs:
            row = runtime.store.find_by_path(path)
            item["ingest_id"] = int((row or {}).get("id") or 0)
        await asyncio.to_thread(
            self.store.event, task.id, "ingest-enqueue",
            f"已入刮削队列（新增 {created}、重复 {skipped}）：整包 {len(pairs)} 个视频")
        return items

    async def _poll_archive_dir(self, task: st.Task) -> st.Task:
        """多文件归档段核对：三项闸按条目聚合（全部落地 / 全部刮削终态 / 全部 ed2k 就绪）。"""
        cfg = self.config()
        now = int(time.time())
        local_path = str(task["local_path"] or "")
        bucket = str(task["classify_path"] or "")
        if not local_path:
            return await self._fail(task, "归档段缺少本地路径或归类桶路径")
        items = self._archive_items(task)
        if not items:
            # 崩溃在「列目录前」/ 重试：重新建清单、选桶并起跑
            return await self._start_archive_dir(task, local_path, expect=int(task["size"] or 0))
        if not bucket:
            return await self._fail(task, "归档段缺少本地路径或归类桶路径")
        before = json.dumps(items, ensure_ascii=False)
        ok, message, items = await self._submit_archive_dir_copy(task, bucket, items)
        if not ok:
            return await self._fail(task, message)
        if str(task["stage"] or "") == "archive-submit":
            # 复制已重新提交/已在传：与单文件段一致，回到 archive 持续核对
            await asyncio.to_thread(self.store.update, task.id, stage="archive")
            task["stage"] = "archive"

        # ── 闸 1：桶里落地（同名同字节 + CD2 已给 sha1；子目录只核对条目存在）
        n = len(items)
        landed = [item for item in items
                  if item.get("bucket_name") and (item.get("is_dir") or item.get("sha1"))]
        copy_ok = len(landed) == n
        if copy_ok:
            copy_text = f"桶内已落地 {n}/{n} 项（sha1 已就绪）"
            percent: Optional[float] = None
        else:
            copy_text = f"复制中（桶内已落地 {len(landed)}/{n} 项）"
            percent = None
            pending = next((item for item in items if item not in landed), None)
            if pending is not None and not pending.get("is_dir"):
                try:
                    up = await asyncio.to_thread(self.cd2.copy_progress, bucket, str(pending["name"]))
                except CD2Error:
                    up = None
                if up and up.get("active", True):
                    percent = float(up.get("percent") or 0)
                    copy_text = (f"复制 {percent:.1f}%（{_human_size(int(up.get('transferred') or 0))}"
                                 f" / {_human_size(int(up.get('size') or 0))}，共 {n} 项已落 {len(landed)} 项）")

        # ── 闸 2：刮削终态（视频条目逐条看台账）
        runtime = self._scrape_runtime()
        scrape_on = bool(runtime is not None and runtime.settings.get("SCRAPE_ENABLED"))
        videos = [item for item in items if item.get("video") and not item.get("is_dir")]
        if scrape_on and any(not int(item.get("ingest_id") or 0) for item in videos):
            items = await self._enqueue_ingest_dir(task, items)
            before = ""
        ingest_ok = True
        states: List[str] = []
        if not scrape_on:
            ingest_text = "刮削未启用（按轻闸门）"
        elif not videos:
            ingest_text = "整包没有视频条目"
        else:
            for item in videos:
                row = None
                if runtime is not None and int(item.get("ingest_id") or 0):
                    row = await asyncio.to_thread(runtime.store.get, int(item["ingest_id"]))
                if row is None and runtime is not None:
                    row = await asyncio.to_thread(
                        runtime.store.find_by_path, self._to_stash_path(str(item["local"])))
                    if row is not None:
                        item["ingest_id"] = int(row.get("id") or 0)
                if row is None:
                    ingest_ok = False
                    states.append("无任务")
                    continue
                state = str(row.get("state") or "")
                if state == "failed":
                    reason = str(row.get("error") or row.get("detail") or "")[:180]
                    await asyncio.to_thread(self.store.update, task.id,
                                            archive_items=json.dumps(items, ensure_ascii=False))
                    return await self._fail(task, f"入库/刮削失败（{item['name']}）：{reason or '未知原因'}")
                if state in ("done", "skipped"):
                    if row.get("scene_id") and not item.get("scene_id"):
                        item["scene_id"] = str(row["scene_id"])
                    states.append("done" if state == "done" else "skipped")
                else:
                    ingest_ok = False
                    states.append(state or "queued")
            done_n = sum(1 for state in states if state in ("done", "skipped"))
            if ingest_ok:
                skipped_n = sum(1 for state in states if state == "skipped")
                ingest_text = f"刮削完成 {done_n}/{len(videos)} 项"
                if skipped_n:
                    ingest_text += f"（跳过 {skipped_n}）"
            else:
                pending_n = len(videos) - done_n
                ingest_text = f"刮削 {done_n}/{len(videos)} 项终态（{pending_n} 项排队/进行中）"

        # ── 闸 3：ed2k（视频条目逐个核对；闸 1+2 都过才尝试补采）
        checksum_on = bool(self._setting("SCRAPE_CHECKSUM_ENABLED", True)) and scrape_on
        ed2k_ok = True
        ed2k_text = "ed2k 未启用"
        if checksum_on and videos:
            from ..scrape import checksums
            missing: List[Dict[str, Any]] = []
            for item in videos:
                try:
                    crow = await asyncio.to_thread(checksums.row_of, self.settings, str(item["local"]))
                except Exception:  # noqa: BLE001
                    crow = {}
                if not crow.get("ed2k"):
                    missing.append(item)
            if not missing:
                ed2k_text = f"ed2k ✓ {len(videos)} 项"
            else:
                ed2k_ok = False
                ed2k_text = f"ed2k {len(videos) - len(missing)}/{len(videos)} 已算"
                if copy_ok and ingest_ok:
                    for item in missing:
                        ok2, detail2 = await self._ensure_checksums(
                            task, str(item.get("scene_id") or ""), str(item["local"]))
                        if not ok2:
                            await asyncio.to_thread(self.store.update, task.id,
                                                    archive_items=json.dumps(items, ensure_ascii=False))
                            return await self._fail(task, f"{item['name']}：{detail2}")
                    ed2k_ok = True
                    ed2k_text = f"ed2k ✓ {len(videos)} 项（归档段补采）"

        after = json.dumps(items, ensure_ascii=False)
        if after != before:
            await asyncio.to_thread(self.store.update, task.id, archive_items=after)

        if copy_ok and ingest_ok and ed2k_ok:
            return await self._finish_archive_dir(task, items, bucket)

        detail = f"归档并行：{copy_text}｜{ingest_text}｜{ed2k_text}"
        elapsed = now - int(task["stage_started_at"] or now)
        if elapsed >= cfg["hot"]:
            detail += f"（已持续 {elapsed // 60} 分钟，仍在密集监控）"
        extra: Dict[str, Any] = {}
        if percent is not None:
            extra["progress"] = round(percent, 1)
        await asyncio.to_thread(
            self.store.update, task.id, hot=1, next_check_at=now + cfg["poll"],
            detail=detail, **extra)
        return (await asyncio.to_thread(self.store.get, task.id)) or task

    async def _finish_archive_dir(self, task: st.Task, items: List[Dict[str, Any]],
                                  bucket: str) -> st.Task:
        """多文件归档三闸全过：删本地整包 → 逐项改挂校验码 → 基础重扫整包路径。"""
        cfg = self.config()
        now = int(time.time())
        n = len(items)
        await asyncio.to_thread(self.store.event, task.id, "classify-done",
                                f"桶内已落地整包 {n} 项（sha1 已就绪）")
        rule = classify.find_move_rule(str(task["classify_class"] or classify.STUDIO),
                                       cfg["classify_rules"], cfg["classify_fallback"])
        if str(rule.get("action") or "move") == "copy":
            await asyncio.to_thread(self.store.event, task.id, "source-kept",
                                    f"规则「{rule.get('label') or rule.get('id')}」action=copy：保留本地副本")
        else:
            local_path = str(task["local_path"] or "")
            try:
                paths = [str(item["local"]) for item in items if item.get("local")]
                if paths:
                    await asyncio.to_thread(self.cd2.delete_files, paths)
                folder, _, dname = local_path.rpartition("/")
                left = await asyncio.to_thread(self.cd2.find_child, folder or "/", dname)
                if left is not None:
                    await asyncio.to_thread(self.cd2.delete_files, [local_path])
                    left = await asyncio.to_thread(self.cd2.find_child, folder or "/", dname)
                await asyncio.to_thread(
                    self.store.event, task.id,
                    "source-removed" if left is None else "source-remove-failed",
                    "本地副本：整包已删除" if left is None else "本地副本：整包目录删除后仍在")
            except CD2Error as exc:
                await asyncio.to_thread(self.store.event, task.id, "source-remove-failed",
                                        f"删除本地副本失败：{str(exc)[:120]}")
        # 校验码：逐项把 ed2k 改挂到 115 桶路径 + 用 CD2 哈希补 sha1/md5
        from ..scrape import checksums
        relinked = filled = 0
        for item in items:
            if item.get("is_dir") or not item.get("bucket_name"):
                continue
            bpath = f"{bucket.rstrip('/')}/{item['bucket_name']}"
            try:
                if item.get("video"):
                    if await asyncio.to_thread(
                            checksums.relink_path, self.settings, str(item["local"]), bpath,
                            scene_id=str(item.get("scene_id") or ""),
                            file_size=int(item.get("size") or 0)):
                        relinked += 1
                if item.get("sha1") or item.get("md5"):
                    await asyncio.to_thread(
                        checksums.fill_hashes, self.settings, bpath,
                        sha1=str(item.get("sha1") or ""), md5=str(item.get("md5") or ""))
                    filled += 1
            except Exception as exc:  # noqa: BLE001 —— 校验码改挂失败不能把搬移判失败
                await asyncio.to_thread(self.store.update, task.id,
                                        detail=f"校验码改挂失败（{item['name']}）：{str(exc)[:100]}")
        await asyncio.to_thread(
            self.store.event, task.id, "checksum-relink",
            f"ed2k 改挂整包 {relinked} 项 → {bucket}｜sha1 已补 {filled} 项")
        # 重扫：对桶内整包的新路径跑一次基础扫描，让 Stash 认出同一批文件
        scan_paths = [self._to_stash_path(f"{bucket.rstrip('/')}/{item['bucket_name']}")
                      for item in items
                      if not item.get("is_dir") and item.get("bucket_name")]
        scan_paths = [path for path in scan_paths if path]
        if not cfg["rescan_enabled"]:
            return await self._finish(
                task, detail=f"完成，已归类到 {task['classify_path']}（整包 {n} 项，重扫未启用）")
        runtime = self._scrape_runtime()
        stash = getattr(runtime, "stash", None) if runtime is not None else None
        job_id = ""
        if stash is not None and scan_paths:
            try:
                job_id = await self._submit_basic_scan(stash, scan_paths)
            except Exception as exc:  # noqa: BLE001
                return await self._fail(task, f"重扫提交失败：{str(exc)[:160]}")
        if not job_id:
            return await self._finish(
                task, detail=f"完成，已归类到 {task['classify_path']}（整包 {n} 项，重扫未提交：Stash 不可用）")
        first_scene = next((str(item.get("scene_id")) for item in items if item.get("scene_id")), "")
        claimed = await asyncio.to_thread(
            self.store.claim, task.id, str(task["state"]), state=st.CLASSIFYING,
            stage="rescan", scan_job_id=job_id, stage_started_at=now,
            stash_scene_id=first_scene,
            next_check_at=now + cfg["poll"], hot=1, progress=100,
            detail=f"搬到 115 后重扫整包 {len(scan_paths)} 项（基础扫描）")
        if not claimed:
            return (await asyncio.to_thread(self.store.get, task.id)) or task
        await asyncio.to_thread(self.store.event, task.id, "rescan-submit",
                                f"基础扫描已提交 {job_id}：整包 {len(scan_paths)} 项")
        return (await asyncio.to_thread(self.store.get, task.id)) or task

    async def _verify_merged_dir(self, stash, items: List[Dict[str, Any]],
                                 bucket_cd2: str) -> Tuple[bool, str]:
        """多文件版重扫核对：逐个场景确认桶内新路径已挂上（冒出独立场景就并入原场景）。"""
        from ..scrape.box import SCENE_SNAPSHOT, find_scene_by_path
        bucket = str(bucket_cd2 or "").rstrip("/")
        verified = skipped = 0
        for item in items:
            if not item.get("video") or item.get("is_dir") or not item.get("bucket_name"):
                continue
            scene_id = str(item.get("scene_id") or "")
            if not scene_id:
                skipped += 1
                continue
            target_path = self._to_stash_path(f"{bucket}/{item['bucket_name']}")
            data = await stash.query(SCENE_SNAPSHOT, {"id": scene_id})
            snapshot = (data or {}).get("findScene")
            if snapshot is None:
                return False, f"场景 {scene_id} 不见了（重扫前场景 id 失效：{item['name']}）"
            files = [str(f.get("path") or "") for f in (snapshot.get("files") or [])]
            if any(path == target_path or path.startswith(target_path) for path in files):
                verified += 1
                continue
            candidate = await find_scene_by_path(stash, target_path)
            if candidate and str(candidate.get("id")) != scene_id:
                merged = await stash.query(
                    "mutation($input: SceneMergeInput!) { sceneMerge(input: $input) }",
                    {"input": {"source": [str(candidate.get("id"))],
                               "destination": scene_id, "values": {}}})
                if (merged or {}).get("sceneMerge"):
                    data = await stash.query(SCENE_SNAPSHOT, {"id": scene_id})
                    files = [str(f.get("path") or "")
                             for f in (((data or {}).get("findScene") or {}).get("files") or [])]
                    if any(path == target_path or path.startswith(target_path) for path in files):
                        verified += 1
                        continue
            return False, f"重扫后没有把 115 新路径挂到场景 {scene_id}（{item['name']}）"
        detail = f"整包 {verified} 个场景已认到 115 新路径"
        if skipped:
            detail += f"（{skipped} 项刮削未命中无场景）"
        return True, detail

    async def _start_pikpak_move(self, task: st.Task, local_path: str, *,
                                 expect: int = 0) -> st.Task:
        """把本地副本移进 115 归类桶（个人 / 工作室 → 当前分卷桶）。

        CD2 的 `MoveFile` 跨云只做复制、不删源（实测），源文件在验收后由这里删。
        """
        cfg = self.config()
        now = int(time.time())
        client = self.cd2
        name = str(local_path or "").rsplit("/", 1)[-1]
        rule = classify.pick_move_rule([task["name"], name], cfg["classify_rules"],
                                       "pikpak", cfg["classify_fallback"])
        kind = str(rule.get("id") or classify.STUDIO)
        target = classify.rule_dir(rule, cfg["classify_base"])
        label = str(rule.get("label") or classify.describe(kind, rules=cfg["classify_rules"]))
        lock = self._bucket_locks.setdefault(target, asyncio.Lock())
        async with lock:
            try:
                await asyncio.to_thread(self._ensure_folder, client, target)
                bucket = await asyncio.to_thread(
                    classify.choose_bucket, client, target, prefix=cfg["bucket_prefix"],
                    limit=cfg["bucket_size"], need=1, digits=cfg.get("bucket_digits", 3))
            except CD2Error as exc:
                return await self._fail(task, f"归类准备失败：{exc}")
            bucket_path = str(bucket.get("path") or "")
            used = int(bucket.get("used") or 0)
            claimed = await asyncio.to_thread(
                self.store.claim, task.id, st.COPYING, state=st.CLASSIFYING,
                stage="classify-submit", stage_started_at=now, classify_class=kind,
                classify_path=bucket_path, classify_count=1, classify_base=used,
                classify_items=json.dumps([name], ensure_ascii=False),
                next_check_at=now + cfg["poll"], hot=1, progress=0,
                detail=f"移动到「{label}」（{bucket_path}）")
            if not claimed:  # 并发/重启时另一路已经在跑这一阶段
                return (await asyncio.to_thread(self.store.get, task.id)) or task
            await asyncio.to_thread(self.store.event, task.id, "classify-start",
                                    f"{label}｜PikPak 本地副本 → {bucket_path}")
            fresh = (await asyncio.to_thread(self.store.get, task.id)) or task
            ok, message = await self._submit_archive_copy(fresh, bucket_path, name, expect=expect)
            if not ok:
                return await self._fail(task, f"搬移失败：{message}")
            await asyncio.to_thread(self.store.event, task.id, "classify-move",
                                    f"{local_path} → {bucket_path}（跨云复制，源在验收后删除）")
            await asyncio.to_thread(
                self.store.claim, task.id, st.CLASSIFYING, state=st.CLASSIFYING,
                stage="classify", stage_started_at=now, next_check_at=now + cfg["poll"], hot=1,
                detail=f"移动到「{label}」（等待跨云复制落地）")
            return (await asyncio.to_thread(self.store.get, task.id)) or task

    async def _poll_pikpak_move(self, task: st.Task) -> st.Task:
        """等跨云复制落地（桶里有、字节数对、CD2 已给 sha1），再删源 + 改挂校验码 + 重扫。

        复制进度从 CD2 的**上传列表**（`GetUploadFileList`，operatorType=Copy）取：
        跨云 MoveFile 在 CD2 眼里就是一条 Copy 上传任务，`transferedBytes/size` 就是真实进度。
        """
        cfg = self.config()
        now = int(time.time())
        client = self.cd2
        local_path = str(task["local_path"] or "")
        name = local_path.rsplit("/", 1)[-1]
        bucket = str(task["classify_path"] or "")
        expect = int(task["size"] or 0)
        if not bucket:
            return await self._fail(task, "归类桶路径为空")
        if str(task["stage"] or "") == "classify-submit":
            # 搬移提交被打断（热重载/重启）：幂等补发一次，再回到等待落地
            ok, message = await self._submit_archive_copy(task, bucket, name, expect=expect)
            if not ok:
                return await self._fail(task, f"搬移失败：{message}")
            await asyncio.to_thread(self.store.event, task.id, "classify-move",
                                    f"{local_path} → {bucket}（跨云复制，源在验收后删除）")
            await asyncio.to_thread(
                self.store.claim, task.id, st.CLASSIFYING, state=st.CLASSIFYING,
                stage="classify", stage_started_at=now, next_check_at=now + cfg["poll"], hot=1,
                detail="移动到桶（等待跨云复制落地）")
            return (await asyncio.to_thread(self.store.get, task.id)) or task
        try:
            rows = await asyncio.to_thread(client.sub_files, bucket, force_refresh=True)
        except CD2Error as exc:
            await asyncio.to_thread(self.store.update, task.id,
                                    detail=f"查归类桶失败：{str(exc)[:100]}",
                                    next_check_at=now + cfg["poll"])
            return (await asyncio.to_thread(self.store.get, task.id)) or task
        target = next((row for row in rows
                       if int(row.get("size") or 0) == expect
                       and _same_name(str(row.get("name") or ""), name)), None)
        hashes = (target or {}).get("hashes") or {}
        sha1 = str(hashes.get(2) or hashes.get("2") or "")
        if target is None or not sha1:
            detail = (f"跨云复制中（{target.get('name') if target else '桶里还没有'}）"
                      if target else "跨云复制中（桶里还没有条目）")
            # 进度取自 CD2 上传列表：这是唯一能反映「已传多少」的地方（目录里要等传完才出现条目）
            percent: Optional[float] = None
            try:
                up = await asyncio.to_thread(client.copy_progress, bucket, name)
            except CD2Error as exc:
                up = None
                detail += f"（查上传进度失败：{str(exc)[:60]}）"
            if up and (up.get("active", True) or up.get("error")):
                percent = float(up.get("percent") or 0)
                detail = (f"跨云复制中 {percent:.1f}%（{_human_size(int(up.get('transferred') or 0))}"
                          f" / {_human_size(int(up.get('size') or 0))}，{up.get('statusName') or '传输中'}）")
                if up.get("error"):
                    detail += f"｜{str(up['error'])[:60]}"
            # 跨云复制属于 CD2 段：不降级，一直按 poll 间隔核对
            elapsed = now - int(task["stage_started_at"] or now)
            if elapsed >= cfg["hot"]:
                detail += f"（已持续 {elapsed // 60} 分钟，仍在密集监控）"
            await asyncio.to_thread(
                self.store.update, task.id, hot=1, next_check_at=now + cfg["poll"], detail=detail,
                **({"progress": round(percent, 1)} if percent is not None else {}))
            return (await asyncio.to_thread(self.store.get, task.id)) or task
        new_path = str(target.get("path") or f"{bucket}/{target.get('name')}")
        # 收尾（删源 / 改挂 / 重扫）与归档并行段共用一份实现
        return await self._finish_archive(task, local_path, new_path, sha1=sha1,
                                          md5=str(hashes.get(1) or hashes.get("1") or ""),
                                          expect=expect)

    async def _poll_rescan(self, task: st.Task) -> st.Task:
        """等重扫完，确认 115 上这条挂到同一个场景（必要时合并），再收尾。"""
        cfg = self.config()
        now = int(time.time())
        job_id = str(task["scan_job_id"] or "")
        stash = getattr(self._scrape_runtime(), "stash", None)
        if stash is None:
            return await self._finish(task, detail=f"完成，已归类到 {task['classify_path']}（Stash 不可用，未验证重扫）")
        status = await self._job_status(stash, job_id) if job_id else "FORGOTTEN"
        if status in ("FAILED", "CANCELLED"):
            return await self._fail(task, f"重扫失败（{status}）")
        if status in ("FINISHED", "FORGOTTEN"):
            items = self._archive_items(task)
            try:
                if items:
                    ok, detail = await self._verify_merged_dir(
                        stash, items, str(task["classify_path"] or ""))
                else:
                    scene_id = str(task["stash_scene_id"] or "")
                    ok, detail = await self._verify_merged(
                        stash, scene_id, str(task["classify_path"] or ""))
            except Exception as exc:  # noqa: BLE001
                return await self._fail(task, f"重扫结果核对失败：{str(exc)[:160]}")
            if not ok:
                return await self._fail(task, detail)
            await asyncio.to_thread(self.store.event, task.id, "rescan-done", detail)
            return await self._finish(
                task, detail=f"完成，已归类到 {task['classify_path']}（入库+刮削+校验码，重扫已合并）")
        # 重扫是 CD2/Stash 段：不降级，按 poll 间隔一直核对
        elapsed = now - int(task["stage_started_at"] or now)
        detail = f"重扫核对中（{status}）"
        if elapsed >= cfg["hot"]:
            detail += f"（已持续 {elapsed // 60} 分钟，仍在密集监控）"
        await asyncio.to_thread(self.store.update, task.id, hot=1,
                                next_check_at=now + cfg["poll"], detail=detail)
        return (await asyncio.to_thread(self.store.get, task.id)) or task

    async def _submit_basic_scan(self, stash, stash_path) -> str:
        """基础入库扫描：不 rescan、不生成预览/雪碧图/phash，只为让 Stash 见到新路径。

        `stash_path` 可以是单个路径，也可以是一批（多文件整包归档后一次扫全部桶内路径）。
        """
        paths = [stash_path] if isinstance(stash_path, str) else list(stash_path or [])
        scan_input = {
            "paths": [path for path in paths if path],
            "rescan": False,
            "scanGenerateCovers": False,
            "scanGeneratePreviews": False,
            "scanGenerateImagePreviews": False,
            "scanGenerateSprites": False,
            "scanGeneratePhashes": False,
            "scanGenerateThumbnails": False,
            "scanGenerateClipPreviews": False,
        }
        data = await stash.query(
            "mutation($input: ScanMetadataInput!) { metadataScan(input: $input) }",
            {"input": scan_input})
        return str(((data or {}).get("metadataScan")) or "")

    async def _job_status(self, stash, job_id: str) -> str:
        """扫描任务状态（与 scrape worker 同款查法：jobQueue → findJob）。"""
        queue = (await stash.query("{ jobQueue { id status } }", {})).get("jobQueue") or []
        row = next((j for j in queue if str(j.get("id")) == str(job_id)), None)
        if row:
            return str(row.get("status") or "")
        data = await stash.query(
            "query($id: ID!) { findJob(input: {id: $id}) { status } }", {"id": job_id})
        job = (data or {}).get("findJob")
        if not job:
            return "FORGOTTEN"
        return str(job.get("status") or "")

    async def _verify_merged(self, stash, scene_id: str, bucket_cd2: str) -> Tuple[bool, str]:
        """确认搬过去的文件在 Stash 里挂到同一个场景；挂了新场景就合并掉。

        `bucket_cd2` 是 CD2 视角的桶路径；桶里的文件名可能被 CD2 同名冲突改过，
        所以按「场景里有没有文件落在该桶下」判定，不靠拼文件名。
        """
        from ..scrape.box import SCENE_SNAPSHOT, find_scene_by_path
        bucket_stash = self._to_stash_path(str(bucket_cd2 or "")).rstrip("/")
        data = await stash.query(SCENE_SNAPSHOT, {"id": str(scene_id)}) if scene_id else {}
        snapshot = (data or {}).get("findScene")
        if snapshot is None:
            return False, "原场景不见了（重扫前场景 id 失效）"
        files = [str(f.get("path") or "") for f in (snapshot.get("files") or [])]
        if any(path.startswith(bucket_stash + "/") for path in files):
            extra = "（同一文件两条记录）" if len(files) > 1 else "（旧路径已由新路径替换）"
            return True, f"场景 {scene_id} 已认到 115 新路径{extra}"
        # 没挂上：桶里若冒出独立场景，就把它合并进原场景
        try:
            rows = await asyncio.to_thread(self.cd2.sub_files, str(bucket_cd2))
        except CD2Error:
            rows = []
        for row in rows:
            path = str(row.get("path") or f"{bucket_cd2}/{row.get('name')}")
            candidate = await find_scene_by_path(stash, self._to_stash_path(path))
            if not candidate or str(candidate.get("id")) == str(scene_id):
                continue
            merged = await stash.query(
                "mutation($input: SceneMergeInput!) { sceneMerge(input: $input) }",
                {"input": {"source": [str(candidate.get("id"))],
                           "destination": str(scene_id), "values": {}}})
            if (merged or {}).get("sceneMerge"):
                data = await stash.query(SCENE_SNAPSHOT, {"id": str(scene_id)})
                merged_files = [str(f.get("path") or "")
                                for f in (((data or {}).get("findScene") or {}).get("files") or [])]
                if any(p.startswith(bucket_stash + "/") for p in merged_files):
                    return True, f"重扫出了新场景 {candidate.get('id')}，已合并到 {scene_id}"
        return False, "重扫后没有把 115 新路径挂到原场景"

    def _scrape_runtime(self):
        try:
            from ..scrape import current as scrape_runtime
            return scrape_runtime()
        except Exception:  # noqa: BLE001
            return None

    def _to_stash_path(self, cd2_path: str) -> str:
        """CD2 路径 → Stash 路径（与刮削队列同一套前缀换算）。"""
        runtime = self._scrape_runtime()
        settings = getattr(runtime, "settings", None) or self.settings
        try:
            from ..scrape.sources import to_stash_path
            return to_stash_path(settings, cd2_path)
        except Exception:  # noqa: BLE001
            return str(cd2_path or "")

    async def _poll_classify(self, task: st.Task) -> st.Task:
        cfg = self.config()
        now = int(time.time())
        # PikPak 兜底的那条：源是本地副本（path_115 为空），走「搬桶 → 重扫」两段
        if str(task["local_path"] or "") and not str(task["path_115"] or ""):
            if str(task["stage"] or "") == "rescan":
                return await self._poll_rescan(task)
            if str(task["stage"] or "") in ("archive", "archive-submit"):
                return await self._poll_archive(task)
            return await self._poll_pikpak_move(task)
        station = str(task["path_115"] or "")
        if str(task["stage"] or "") == "classify-submit":
            # 搬移提交被打断（热重载/重启）：补跑一次（幂等），再回到正常核对
            kind = str(task["classify_class"] or classify.STUDIO)
            rule = classify.find_move_rule(kind, cfg["classify_rules"], cfg["classify_fallback"])
            target = classify.rule_dir(rule, cfg["classify_base"])
            label = str(rule.get("label") or classify.describe(kind, rules=cfg["classify_rules"]))
            lock = self._bucket_locks.setdefault(target, asyncio.Lock())
            async with lock:
                return await self._submit_classify(task, station, label=label)
        bucket = str(task["classify_path"] or "")
        if not bucket:
            return await self._finish(task, detail="完成（未配置归类桶）")
        moved = int(task["classify_count"] or 0)
        expected = int(task["classify_base"] or 0) + moved
        try:
            expected_names = [str(n) for n in json.loads(task["classify_items"] or "[]") if n]
        except (TypeError, ValueError):
            expected_names = []
        bucket_names: List[str] = []
        try:
            rows = await asyncio.to_thread(self.cd2.sub_files, bucket, force_refresh=True)
            bucket_names = [str(row.get("name") or "") for row in rows]
            count = len(bucket_names)
        except CD2Error as exc:
            count = -1
            await asyncio.to_thread(self.store.update, task.id,
                                    detail=f"查归类桶失败：{str(exc)[:100]}")
        missing_names = ([n for n in expected_names
                          if not any(_same_name(b, n) for b in bucket_names)]
                         if count >= 0 else [])
        if count >= expected and not missing_names:
            await asyncio.to_thread(self.store.event, task.id, "classify-done",
                                    f"桶内 {count} 项（应为 {expected}）")
            return await self._finish(task, detail=f"完成，已归类到 {bucket}")
        # 归类核对是 CD2 段：不降级，按 poll 间隔一直核对（桶内条目数到齐才算完）
        elapsed = now - int(task["stage_started_at"] or now)
        detail = f"核对归类桶（{count if count >= 0 else '?'}/{expected}）"
        if missing_names:
            detail += f"，未就位 {len(missing_names)} 项"
        if elapsed >= cfg["hot"]:
            detail += f"（已持续 {elapsed // 60} 分钟，仍在密集监控）"
        await asyncio.to_thread(self.store.update, task.id, hot=1,
                                next_check_at=now + cfg["poll"], detail=detail)
        return (await asyncio.to_thread(self.store.get, task.id)) or task

    # ---- 归档到 115
    async def _start_upload(self, task: st.Task, source: str, *, fallback: str = "",
                            expect: int = 0) -> st.Task:
        cfg = self.config()
        now = int(time.time())
        upload_dir = task["upload_dir"] or cfg["upload_dir"]
        if not upload_dir:
            return await self._finish(task, detail="完成（未配置 115 归档目录）")
        name = source.rsplit("/", 1)[-1]
        if upload_dir.rstrip("/") == source.rsplit("/", 1)[0].rstrip("/"):
            # 源就在归档目录里（115 直接下到这里），不用再复制一份
            return await self._finish(task, detail="完成（已落在 115 归档目录）")
        client = self.cd2
        try:
            await asyncio.to_thread(self._ensure_folder, client, upload_dir)
            result = await asyncio.to_thread(client.copy_file, [source], upload_dir,
                                             conflict=cfg["conflict"])
        except CD2Error as exc:
            return await self._fail(task, f"上传 115 失败：{exc}")
        if not result.get("ok"):
            message = str(result.get("message") or "")
            if not any(word in message for word in ("exist", "已存在")):
                return await self._fail(task, f"上传 115 被拒：{message or '未知原因'}")
        claimed = await asyncio.to_thread(
            self.store.claim, task.id, st.COPYING, state=st.UPLOADING, stage="upload",
            stage_started_at=now, upload_dir=upload_dir, next_check_at=now + cfg["poll"],
            hot=1, detail="上传 115 归档目录中")
        if not claimed:
            return (await asyncio.to_thread(self.store.get, task.id)) or task
        await asyncio.to_thread(self.store.event, task.id, "upload-115",
                                f"{source} → {upload_dir}")
        return (await asyncio.to_thread(self.store.get, task.id)) or task

    async def _poll_upload(self, task: st.Task) -> st.Task:
        cfg = self.config()
        now = int(time.time())
        upload_dir = task["upload_dir"]
        name = str(task["local_path"] or task["path_115"] or task["path_pikpak"] or "").rsplit("/", 1)[-1]
        expect = int(task["size"] or 0)
        try:
            landed = await asyncio.to_thread(self._landed_loose, self.cd2, upload_dir, name, expect)
        except CD2Error as exc:
            landed = None
            await asyncio.to_thread(self.store.update, task.id,
                                    detail=f"查 115 目录失败：{str(exc)[:100]}")
        if landed:
            await asyncio.to_thread(self.store.event, task.id, "upload-done",
                                    f"115 归档完成（{int(landed.get('size') or 0)} 字节）")
            return await self._finish(task, detail=f"完成，已归档到 {upload_dir}")
        # 归档上传是 CD2 段：不降级，按 poll 间隔一直核对
        elapsed = now - int(task["stage_started_at"] or now)
        detail = "上传 115 归档目录中"
        if elapsed >= cfg["hot"]:
            detail += f"（已持续 {elapsed // 60} 分钟，仍在密集监控）"
        await asyncio.to_thread(self.store.update, task.id, hot=1,
                                next_check_at=now + cfg["poll"], detail=detail)
        return (await asyncio.to_thread(self.store.get, task.id)) or task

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
        client.ensure_folder(path)

    def _landed_115(self, client: CD2Client, task: st.Task) -> Optional[Dict[str, Any]]:
        """落点目录核对：115 把产物下到 `<落点>/<dn 或 hash>`。

        - 单文件种子：文件存在且字节数等于种子体积才算完（`.clfstmp` 之类的中间态名字不会命中）；
        - 多文件种子：目录存在，且种子里列出的文件逐个比对大小（最多 40 个，避免大种子拖慢轮询）；
        - 没有文件清单（纯 hash 磁力）：目录里至少要有一个非空文件。

        离线列表里有上万条历史任务、翻页找不准，所以「目录核对」是主判据。
        """
        folder = task["folder_115"] or self.config()["folder_115"]
        tree = [row for row in json.loads(task["tree"] or "[]") if row.get("path")]
        expect = int(task["size"] or 0)
        if not expect:
            # 体积未知（纯 hash 磁力、离线列表里也查不到）时**不做目录判定**：
            # 115 一入队就会建同名目录并把先到的零碎文件填进去，只看「目录存在」会把
            # 还在下/刚开了个头的任务误判成完成（实测吃过一次：360 字节的字幕当完成）。
            return None
        candidates = {str(task["name"] or "")} - {""}
        try:
            from .torrent import magnet_name
            candidates.add(magnet_name(task["magnet"]))
        except Exception:  # noqa: BLE001 —— 名字只是候选，取不到不影响
            pass
        try:
            rows = client.sub_files(folder)
        except CD2Error:
            return None
        target = next((row for row in rows if row.get("name") in candidates), None)
        if target is None:
            return None
        if not target.get("isDirectory"):
            actual = int(target.get("size") or 0)
            if actual <= 0 or actual != expect:
                return None
            return target
        if tree:
            base = str(target.get("path") or "")
            # 一次递归列目录拿到 {相对路径: 字节数}：早期是「逐文件逐级 sub_files」，
            # 100 个文件的种子每 30 秒要打几百次 RPC，大种子直接把轮询拖垮
            listing = self._walk_files(client, base)
            if listing is None:
                return None
            probe = tree if len(tree) <= 100 else tree[:100]
            for item in probe:
                rel = str(item.get("path") or "").strip("/")
                if not rel:
                    continue
                actual = listing.get(rel)
                want = int(item.get("size") or 0)
                if not actual or (want and actual != want):
                    return None
            total = sum(listing.values())
            if expect and total != expect:
                return None
            return target
        # 没有文件清单的多文件种子：把目录里的文件大小加起来对总量（递归全深度）
        total = self._tree_size(client, str(target.get("path") or ""))
        return target if total >= 0 and total == expect else None

    def _walk_files(self, client: CD2Client, base: str, *,
                    max_rows: int = 2000) -> Optional[Dict[str, int]]:
        """递归列目录 → `{相对 base 的路径: 字节数}`；条目过多或出错返回 None。"""
        out: Dict[str, int] = {}
        seen = [0]

        def walk(folder: str, rel: str) -> None:
            rows = client.sub_files(folder)
            for row in rows:
                seen[0] += 1
                if seen[0] > max_rows:
                    raise RuntimeError("目录条目过多")
                name = str(row.get("name") or "")
                child = f"{rel}/{name}" if rel else name
                if row.get("isDirectory"):
                    walk(str(row.get("path") or f"{folder.rstrip('/')}/{name}"), child)
                else:
                    out[child] = int(row.get("size") or 0)

        try:
            walk(base.rstrip("/") or "/", "")
        except (CD2Error, RuntimeError):
            return None
        return out

    def _tree_size(self, client: CD2Client, path: str, *, max_rows: int = 2000) -> int:
        """目录里文件字节数之和（递归全深度；超过 `max_rows` 条或出错返回 -1）。"""
        seen = [0]

        def walk(folder: str) -> int:
            rows = client.sub_files(folder)
            total = 0
            for row in rows:
                seen[0] += 1
                if seen[0] > max_rows:
                    raise RuntimeError("目录条目过多")
                size = int(row.get("size") or 0)
                if row.get("isDirectory"):
                    total += walk(str(row.get("path") or ""))
                else:
                    total += size
            return total

        try:
            return walk(path)
        except (CD2Error, RuntimeError):
            return -1

    def _landed_any(self, client: CD2Client, folder: str, name: str,
                    expect: int = 0) -> Optional[Dict[str, Any]]:
        """目标目录里 `name` 是否已经完整落地（复制/归档阶段的验收）。

        文件：字节数等于 `expect`（未知总量时只要 >0）；
        目录：有总量时把里面的文件大小加起来对总量，没有时只看目录存在。
        """
        row = client.find_child(folder, name)
        if row is None:
            return None
        if row.get("isDirectory"):
            if not expect:
                return row
            total = self._tree_size(client, str(row.get("path") or ""))
            if total != expect:
                return None
            row["total"] = total      # 目录条目自身的 size 是元数据，真实字节数要另算
            return row
        actual = int(row.get("size") or 0)
        if actual <= 0 or (expect and actual != expect):
            return None
        return row

    def _landed_loose(self, client: CD2Client, folder: str, name: str,
                      expect: int = 0) -> Optional[Dict[str, Any]]:
        """同名冲突后 CD2 会落成 `xxx (1).ext`：精确名没命中时在目录里按前缀 + 字节数找。"""
        landed = self._landed_any(client, folder, name, expect)
        if landed is not None:
            return landed
        try:
            rows = client.sub_files(folder)
        except CD2Error:
            return None
        for row in rows:
            candidate = str(row.get("name") or "")
            if candidate == name or not _same_name(candidate, name):
                continue
            if row.get("isDirectory"):
                total = self._tree_size(client, str(row.get("path") or ""))
                if total < 0 or (expect and total != expect):
                    continue
                row["total"] = total
                return row
            actual = int(row.get("size") or 0)
            if actual <= 0 or (expect and actual != expect):
                continue
            return row
        return None

    def _child_has_size(self, client: CD2Client, base: str, rel: str, size: int) -> bool:
        """按种子里的相对路径逐级下钻，核对最终文件字节数。"""
        parts = [part for part in str(rel or "").split("/") if part]
        if not parts:
            return True
        current = base.rstrip("/")
        try:
            for index, part in enumerate(parts):
                rows = client.sub_files(current)
                hit = next((row for row in rows if row.get("name") == part), None)
                if hit is None:
                    return False
                current = str(hit.get("path") or (current + "/" + part))
                if index == len(parts) - 1:
                    actual = int(hit.get("size") or 0)
                    return actual > 0 and (not size or actual == size)
        except CD2Error:
            return False
        return False

    def _find_offline(self, client: CD2Client, task: st.Task) -> Optional[Dict[str, Any]]:
        """在 115 离线列表里按 infoHash 找任务（大小写都试；找不到再按名字）。

        ⚠️ `page` 是 **1 起**（传 0 等于第 1 页），而且真实账号里可能有上万条历史任务，
        翻页找一个不确定位置的条目并不现实 —— 只扫最前面几页（新任务都在这里），
        找不到就当作「列表里没有」，靠落点目录核对兜底。
        """
        account = json.loads(task["cd2_account"] or "{}")
        if not account.get("cloudName"):
            account = client.offline_account(task["folder_115"] or "/115")
        hash_text = str(task["info_hash"] or "").lower()
        name = str(task["name"] or "")
        for page in range(1, 4):
            result = client.list_offline(account["cloudName"], account["cloudAccountId"],
                                         page=page)
            for row in result.get("files") or []:
                if hash_text and str(row.get("infoHash") or "").lower() == hash_text:
                    return row
            for row in result.get("files") or []:
                if name and str(row.get("name") or "") == name:
                    return row
            if int(result.get("pageCount") or 0) <= page:
                break
        return None

    async def _resolve_source_name(self, task: st.Task, source_kind: str,
                                   source_name: str) -> str:
        """确认下载产物在 CD2 上的名字（115/pikpak 的落盘名可能带后缀或与 dn 不同）。"""
        cfg = self.config()
        folder = (task["folder_115"] or cfg["folder_115"]) if source_kind == "115" \
            else f"{cfg['pikpak_mount']}{task['folder_pikpak'] or cfg['folder_pikpak']}"
        want = {source_name, str(task["name"] or "")} - {""}
        for attempt in range(3):
            try:
                rows = await asyncio.to_thread(self.cd2.sub_files, folder)
            except CD2Error as exc:
                log.debug("sub_files %s failed: %s", folder, exc)
                rows = []
            for row in rows:
                if row.get("name") in want:
                    return str(row["name"])
            for row in rows:  # 名字对不上时：取以任务名开头的第一个条目
                for candidate in want:
                    if row.get("name", "").startswith(candidate[:24]):
                        return str(row["name"])
            if attempt < 2:
                await asyncio.sleep(3)
        return next(iter(want), "")

    async def _remove_115_offline(self, task: st.Task, *, keep_files: bool = True,
                                  reason: str = "") -> None:
        account = json.loads(task["cd2_account"] or "{}")
        if not account.get("cloudName"):
            return
        info_hash = str(task["info_hash"] or "")
        if not info_hash:
            return
        # 沿用的既有任务（提交时 115 回「任务已存在」）不动它的文件：
        # 那可能是用户之前下好的一份，删任务只清净队列，不删数据。
        if account.get("adopted"):
            keep_files = True
        try:
            await asyncio.to_thread(self.cd2.remove_offline, account["cloudName"],
                                    account["cloudAccountId"], [info_hash],
                                    delete_files=not keep_files,
                                    path=task["folder_115"] or "")
            await asyncio.to_thread(self.store.event, task.id, "remove-115",
                                    f"已删除 115 离线任务（{reason}"
                                    f"{'，保留文件' if keep_files else ''}）")
        except CD2Error as exc:
            await asyncio.to_thread(self.store.event, task.id, "remove-115-error",
                                    f"删除 115 任务失败：{str(exc)[:160]}")

    async def _remove_remote(self, task: st.Task) -> None:
        if task["pikpak_task_id"]:
            try:
                await asyncio.to_thread(self.pikpak.delete_task, task["pikpak_task_id"])
            except PikPakError as exc:
                log.debug("cancel pikpak task failed: %s", exc)
        await self._remove_115_offline(task, keep_files=False, reason="任务取消")

    # ------ cron
    def _next_cron(self, expression: str, after: int) -> int:
        """按 cron 表达式算下一次核对时刻；表达式非法时退回 8 小时。"""
        expression = (expression or "").strip()
        if expression:
            try:
                from croniter import croniter
                import datetime
                base = datetime.datetime.fromtimestamp(after)
                return int(croniter(expression, base).get_next(datetime.datetime).timestamp())
            except Exception as exc:  # noqa: BLE001
                log.warning("[downloads] cron 表达式不可用（%s）：%s", expression, exc)
        return after + 8 * 3600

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
