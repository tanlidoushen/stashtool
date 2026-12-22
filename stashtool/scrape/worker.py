"""刮削 worker：单线程顺序执行 + SQLite 台账 + 监控目录。

流程（docs/96 §3）：
  扫描入库 → 定位场景 → 判类型 → 指纹查库 → 时长校验 → 拉全量 → 合并 → 写库 → 通知

并发只发生在「源之间」（指纹 / 拉全量 / 封面候选）；任务与任务之间串行，
避免同一时刻把 Stash 与 stash-box 打满。
"""
from __future__ import annotations

import asyncio
import logging
import time
from typing import Any, Dict, List, Optional, Tuple

import httpx

from ..media_rules import (is_video_name, setting_bool, setting_int,
                           setting_tags, setting_text, video_exts)
from . import box, merge, notify, tpdb_bio, write
from .sources import (load_routes, load_sources, looks_like_jav, route_sources,
                      stash_boxes, tags_say_type, to_cd2_path, to_stash_path, type_label)

log = logging.getLogger("stashtool.scrape.worker")

# 写库后增量更新 StashDB 浏览页的「在库」索引只需要这一条（别拉全量场景）
LOCAL_STASH_IDS_QUERY = ("query($id: ID!) { findScene(id: $id) "
                         "{ id stash_ids { endpoint stash_id } } }")

SKIP_REASONS = {
    "jav_not_implemented": "JAV（未接入）",
    "jav_route_empty": "JAV 路由为空",
    "already_scraped": "已刮过（有 stash_id）",
    "no_fingerprint": "无指纹（先跑一次扫描）",
    "fingerprint_miss": "指纹未命中",
    "not_video": "不是视频文件",
    "too_small": "文件太小（按最小体积跳过）",
}

_VIDEO_SUFFIXES = tuple("." + ext for ext in video_exts(None))


def _is_video_name(name: str, settings=None) -> bool:
    """视频后缀判定（`VIDEO_EXTS`，设置 → 媒体文件规则）。"""
    return is_video_name(name, video_exts(settings))

# `_enrich()` 跑完时落的结束标记（见 enrich_completed）
ENRICH_DONE = "附加活：完成"


def enrich_completed(events: Optional[List[Dict[str, Any]]]) -> bool:
    """上一次写库之后，附加活（合集/章节/写真/校验码）是否已经跑完。

    靠 worker 自己在 `_enrich()` 末尾落的 `ENRICH_DONE` 事件判断。没有它就说明上次是
    在写库之后、附加活没跑完的中间态被打断的，需要补做一次。
    """
    rows = list(events or [])
    last_write = -1
    for idx, row in enumerate(rows):
        if row.get("kind") == "write":
            last_write = idx
    for row in rows[last_write + 1:]:
        if (row.get("kind") == "enrich"
                and str(row.get("message") or "").startswith(ENRICH_DONE)):
            return True
    return False


class SkipTask(Exception):
    def __init__(self, reason: str, detail: str = ""):
        self.reason = reason
        self.detail = detail or SKIP_REASONS.get(reason, reason)
        super().__init__(self.detail)


class ScrapeWorker:
    def __init__(self, settings, stash, store, gallery=None):
        self.settings = settings
        self.stash = stash
        self.store = store
        self.gallery = gallery
        self._task: Optional[asyncio.Task] = None
        self._http: Optional[httpx.AsyncClient] = None
        self._pause = False
        self._stopping = False
        self._watch_at = 0.0
        self._warned_cd2 = False
        # 本任务的并行 ed2k（docs/96 §12.2）：一开始就起，收尾前必须合流
        self._ed2k_job: Optional[asyncio.Task] = None
        self._ed2k_task_id = 0
        self._ed2k_cd2 = ""
        self._ed2k_result = ""
        self._ed2k_size = 0
        self._ed2k_attempted = False

    # ---------------------------------------------------------------- lifecycle
    async def start(self) -> None:
        if self._task and not self._task.done():
            return
        self._stopping = False
        self._task = asyncio.create_task(self._loop(), name="stash-scrape-worker")

    async def stop(self) -> None:
        self._stopping = True
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except (asyncio.CancelledError, Exception):  # noqa: BLE001
                pass
            self._task = None
        if self._http and not self._http.is_closed:
            await self._http.aclose()
            self._http = None

    @property
    def paused(self) -> bool:
        return self._pause

    @property
    def running(self) -> bool:
        return bool(self._task and not self._task.done())

    def pause(self) -> None:
        self._pause = True

    def resume(self) -> None:
        self._pause = False

    def _client(self) -> httpx.AsyncClient:
        if self._http is None or self._http.is_closed:
            # 封面候选之类的外网直连：同样走「SCRAPE_PROXY → STASHDB_PROXY」回落，
            # 否则 TPDB 的 CDN 在容器里直连不通（实测）
            from .sources import proxy_url
            self._http = httpx.AsyncClient(
                timeout=httpx.Timeout(45.0, connect=15.0),
                proxy=proxy_url(self.settings), verify=False, follow_redirects=True,
                limits=httpx.Limits(max_connections=8, max_keepalive_connections=4))
        return self._http

    # ---------------------------------------------------------------- enqueue
    def enqueue_paths(self, paths: List[str], *, content_type: str = "", kind: str = "manual",
                      source: str = "", note: str = "", forced: bool = False,
                      batch_root: str = "", mode: str = "") -> Tuple[int, int]:
        prefix = str(self.settings.get("SCRAPE_STASH_PREFIX") or "")
        key_prefix = "assets:" if mode == "assets" else ""
        rows = []
        skipped = 0
        for raw in paths:
            path = str(raw or "").strip()
            if not path:
                continue
            stash_path = to_stash_path(self.settings, path)
            name = stash_path.rstrip("/").rsplit("/", 1)[-1]
            # 有扩展名的非视频文件（.srt/.nfo/.jpg…）不该进刮削队列；没有扩展名的条目
            # （整包目录）保留。下载归类一次搬一整个种子目录时会混进字幕/封面。
            if "." in name and not _is_video_name(name, self.settings):
                skipped += 1
                continue
            rows.append({"path": stash_path,
                         "cd2_path": to_cd2_path(self.settings, stash_path),
                         "content_type": content_type, "forced": forced,
                         "mode": mode, "dedup_key": f"{key_prefix}{stash_path}"})
        if not rows:
            return 0, skipped
        batch = self.store.create_batch(kind=kind, source=source, content_type=content_type,
                                        root=batch_root or (rows[0]["path"] if rows else ""),
                                        note=note)
        for row in rows:
            row["batch_id"] = batch
        created, dup = self.store.enqueue(rows)
        return created, skipped + dup

    def enqueue_scene_ids(self, scene_ids: List[str], *, content_type: str = "",
                          kind: str = "backfill", source: str = "", note: str = "",
                          forced: bool = False, mode: str = "") -> Tuple[int, int]:
        """rows 的 dedup_key 按模式区分：补资料任务不应与同场景的元数据任务互相顶掉。"""
        prefix = "assets:" if mode == "assets" else ""
        rows = [{"path": "", "scene_id": str(sid), "content_type": content_type,
                 "forced": forced, "mode": mode, "dedup_key": f"{prefix}scene:{sid}"}
                for sid in scene_ids if str(sid).strip()]
        if not rows:
            return 0, 0
        batch = self.store.create_batch(kind=kind, source=source, content_type=content_type,
                                        note=note)
        for row in rows:
            row["batch_id"] = batch
        return self.store.enqueue(rows)

    # ---------------------------------------------------------------- loop
    async def _loop(self) -> None:
        log.info("[scrape] worker 启动")
        while not self._stopping:
            try:
                if self._pause:
                    await asyncio.sleep(1.0)
                    continue
                if not self.settings.get("SCRAPE_ENABLED"):
                    await asyncio.sleep(3.0)
                    continue
                # 监控目录跟总开关一起停：关掉后不该继续往台账里堆新任务
                await self._watch_tick()
                task = self.store.claim_next()
                if task is None:
                    await asyncio.sleep(1.5)
                    continue
                await self._process(task)
                await self._ed2k_drain()   # 兜底：任何出口都别把 ed2k 留到下一个任务
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001 —— 单任务异常不能让 worker 死掉
                log.exception("[scrape] worker 循环异常")
                await asyncio.sleep(2.0)
        log.info("[scrape] worker 停止")

    # ---------------------------------------------------------------- ed2k（并行那一路）
    def _start_ed2k(self, task: Dict[str, Any]) -> None:
        """任务一开始就把 ed2k 丢到后台算：它只认 cd2 路径，不需要场景。

        ed2k 是唯一「整读一遍文件」的步骤（4GB ≈ 1~2 分钟）。以前它挂在 `_enrich()`
        最末尾串行跑，任务耗时 = 刮削 + ed2k；现在与扫描/指纹/拉全量/合集章节并行，
        耗时 = max(刮削, ed2k)。任务之间仍严格串行：`_process` 的每个收尾出口都先
        `_ed2k_drain()`，下一个任务开始时本任务的 ed2k 一定已经结束。
        """
        self._ed2k_job = None
        self._ed2k_result = ""
        self._ed2k_task_id = 0
        self._ed2k_cd2 = ""
        self._ed2k_size = 0
        self._ed2k_attempted = False
        if not setting_bool(self.settings, "SCRAPE_ED2K_ENABLED", True):
            return
        if not self.settings.get("SCRAPE_CHECKSUM_ENABLED"):
            return
        if str(task.get("mode") or "") in ("assets", "metadata"):
            # 补资料由 assets.repair 自己采；只刮元数据不读整文件算 ed2k
            return
        path = str(task.get("path") or "")
        if not path:
            return          # 只有 scene_id 的任务没有路径，回落到 collect 现场算
        try:
            cd2_path = to_cd2_path(self.settings, path)
        except Exception:  # noqa: BLE001
            return
        if not cd2_path:
            return
        task_id = int(task["id"])
        size = int(task.get("size") or 0)
        self._ed2k_task_id = task_id
        self._ed2k_cd2 = cd2_path
        self._ed2k_attempted = True
        self._ed2k_job = asyncio.create_task(
            self._ed2k_worker(task_id, cd2_path, size), name=f"scrape-ed2k-{task_id}")
        self.store.event(task_id, "enrich",
                         f"校验码：ed2k 并行计算已启动（与刮削同时跑）：{cd2_path.rsplit('/', 1)[-1]}")

    async def _ed2k_worker(self, task_id: int, cd2_path: str, size: int) -> None:
        from . import checksums

        def note(message: str) -> None:
            self.store.event(task_id, "enrich", message)

        def saw_size(actual: int) -> None:
            # ed2k_only 从 CD2 问到文件大小后回传：_ed2k_drain 据此放宽等待时长
            try:
                self._ed2k_size = int(actual or 0)
            except (TypeError, ValueError):
                self._ed2k_size = 0

        try:
            result = await checksums.ed2k_only(self.settings, cd2_path,
                                               expected_size=size, progress=note,
                                               on_size=saw_size)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 —— 并行支路失败不影响主任务
            log.warning("[scrape] ed2k 并行任务异常 task=%s：%s", task_id, exc)
            result = {"ed2k": "", "error": str(exc)[:120]}
        if result.get("error"):
            note(f"校验码：ed2k 并行计算未完成（{result['error']}）")
        self._ed2k_result = str(result.get("ed2k") or "")

    async def _ed2k_drain(self) -> str:
        """等本任务的 ed2k 算完并取结果（任务边界：不让它跑到下一个任务里）。

        等待时长随文件大小放宽：38GB 这类大文件在 FUSE 速度下要 20+ 分钟，固定
        `SCRAPE_ED2K_TIMEOUT(1200s)+90` 必然超时，超时后 collect 又会从头整读一遍。
        """
        job = self._ed2k_job
        if job is not None:
            task_id = self._ed2k_task_id
            started = time.time()
            base = float(self.settings.get("SCRAPE_ED2K_TIMEOUT") or 1200)
            deadline = started + base + 90
            try:
                while not job.done():
                    if self._ed2k_size:
                        # 下限按 10MB/s 估算读取时长（实测 FUSE 28MB/s 左右，留足余量）
                        scaled = self._ed2k_size / (10 * 1024 * 1024) + 120
                        deadline = max(deadline, started + scaled)
                    wait = min(max(0.0, deadline - time.time()), 30.0)
                    if wait <= 0:
                        job.cancel()
                        self.store.event(task_id, "enrich",
                                         f"校验码：ed2k 并行计算超过 {time.time() - started:.0f}s，本任务先收尾")
                        break
                    await asyncio.wait({job}, timeout=wait)
            except asyncio.CancelledError:
                job.cancel()
                raise
            if not job.done():
                try:
                    await asyncio.gather(job, return_exceptions=True)
                except Exception:  # noqa: BLE001
                    pass
            elif job.cancelled():
                pass
            else:
                try:
                    job.result()
                except Exception:  # noqa: BLE001 —— 原因已由 _ed2k_worker 记事件
                    pass
            self._ed2k_job = None
        return self._ed2k_result

    async def _ed2k_cancel(self) -> None:
        """放弃本任务的并行 ed2k（跳过/失败的任务不该白等整读）。"""
        job = self._ed2k_job
        if job is not None and not job.done():
            job.cancel()
            try:
                await asyncio.gather(job, return_exceptions=True)
            except Exception:  # noqa: BLE001
                pass
        self._ed2k_job = None
        self._ed2k_result = ""

    def _skip_needs_ed2k(self, task: Dict[str, Any]) -> bool:
        """被跳过的任务要不要等 ed2k 收尾：只有下载归档（kind=downloads）需要它才删本地。"""
        if self._ed2k_result:
            return True
        job = self._ed2k_job
        if job is not None and job.done():
            return True
        try:
            return self.store.batch_kind(int(task.get("batch_id") or 0)) == "downloads"
        except Exception:  # noqa: BLE001 —— 测试替身没有这个查询方法时按「不需要」处理
            return False

    async def _ed2k_merge(self, task_id: int) -> Tuple[str, str]:
        """取本任务并行算好的 ed2k → (cd2 路径, ed2k)。不属于本任务的当没有。"""
        if self._ed2k_task_id and self._ed2k_task_id != int(task_id):
            return "", ""
        if self._ed2k_job is None and not self._ed2k_result:
            return "", ""
        cd2_hint = self._ed2k_cd2
        digest = await self._ed2k_drain()
        if digest:
            self.store.event(task_id, "enrich", f"校验码：ed2k 并行结果已合流（{digest[:16]}…）")
        return cd2_hint, digest

    async def _ed2k_attach(self, scene_id: str) -> None:
        """把并行算的 ed2k 挂到本任务的场景上。

        `ed2k_only` 落库时场景还没定位到，`stash_scene_id` 是空串；跳过 / 失败的任务
        又不会再走 `collect()`，这条记录就一直挂不上场景 —— 素材检查按 scene_id 查不到、
        也没有 oshash/sha1 能反查，页面就永远显示「ed2k 缺」。
        """
        cd2 = self._ed2k_cd2
        sid = str(scene_id or "").strip()
        if not cd2 or not sid:
            return
        try:
            from .checksums import ChecksumStore
            store = ChecksumStore(self.settings)
            try:
                attached = store.attach_scene(cd2, sid)
            finally:
                store.close()
            if attached:
                self.store.event(self._ed2k_task_id, "enrich",
                                 f"校验码：ed2k 记录已挂到场景 {sid}")
        except Exception as exc:  # noqa: BLE001 —— 回填失败不影响任务结论
            log.warning("[scrape] ed2k 记录回填场景失败 %s -> %s：%s", cd2, sid, exc)

    # ---------------------------------------------------------------- one task
    async def _process(self, task: Dict[str, Any]) -> None:
        t0 = time.time()
        task_id = int(task["id"])
        summary: Dict[str, Any] = {}
        scene: Optional[Dict[str, Any]] = None
        # ed2k 一进来就并行算（只认路径）：这是单任务里唯一整读文件的一步
        self._start_ed2k(task)
        try:
            scene = await self._ensure_scene(task)
            scene_id = str(scene.get("id"))
            self.store.set_state(task_id, "resolving", stage="resolve", scene_id=scene_id,
                                 detail=f"场景 {scene_id}")
            self.store.event(task_id, "scene", f"定位场景 {scene_id}｜{scene.get('path', '')[-80:]}")

            mode = str(task.get("mode") or "")
            if mode == "assets":
                # 「补资料」任务：不碰元数据，只补雪碧图 / 预览（webp+mp4）/ ed2k
                await self._repair_assets(task_id, scene)
                await self._ed2k_drain()
                return

            content_type = self._detect_type(task, scene)
            self.store.set_state(task_id, "scraping", stage="detect",
                                 content_type=content_type, detail=f"类型 {type_label(content_type)}")
            if content_type == "jav":
                if not self.settings.get("SCRAPE_JAV_ENABLED"):
                    raise SkipTask("jav_not_implemented")
                if not load_routes(self.settings).get("jav"):
                    raise SkipTask("jav_route_empty")

            summary, hits, used = await self._scrape_and_write(
                task_id, scene, content_type, 1 if task.get("forced") else 0, mode=mode)
            # 终态必须晚于 ed2k：下一个任务开始时本任务的 ed2k 一定已经结束
            await self._ed2k_drain()
            await self._ed2k_attach(scene_id)
            elapsed = time.time() - t0
            self.store.finish(task_id, "done", detail=self._done_detail(summary, used),
                              hits=hits, sources=used, elapsed=elapsed)
            self.store.event(task_id, "done", f"完成｜{self._done_detail(summary, used)}")
            task = self.store.get(task_id) or task
            await notify.send_result(self.settings, {**task, "elapsed": elapsed}, summary,
                                     ok=True, cover=summary.get("_cover") or "",
                                     scene=scene, stash=self.stash)
        except SkipTask as exc:
            scene_id = str((scene or {}).get("id") or "")
            # 「已刮过」但**本条任务自己写过库**：说明这一条的活其实已经干完了，只是被
            # 热重载/重启打断后重跑。这时：① 附加活没跑完才补做；② 状态记 done，别标成
            # 「跳过」——否则在列表里看着像失败，反复点重试还会反复重跑附加活。
            if exc.reason == "already_scraped" and scene is not None:
                events = self.store.events(task_id)
                if any(row.get("kind") == "write" for row in events):
                    # 补做附加活要用到并行算好的 ed2k → 合流
                    await self._ed2k_drain()
                    await self._ed2k_attach(scene_id)
                    if not enrich_completed(events) and str(task.get("mode") or "") != "metadata":
                        try:
                            self.store.event(task_id, "enrich", "补做附加活（上次在写库后被中断）")
                            await self._enrich(task_id, scene, {})
                        except Exception:  # noqa: BLE001
                            log.exception("[scrape] 补做附加活失败 task=%s", task_id)
                    detail = f"已刮过（本任务此前已写库：{exc.detail}）"
                    self.store.finish(task_id, "done", detail=detail, elapsed=time.time() - t0)
                    self.store.event(task_id, "done", f"完成｜{detail}")
                    log.info("[scrape] task=%s 此前已写库，按完成收尾：%s", task_id, exc.detail)
                    return
            # 跳过不必等 ed2k：只有下载归档（kind=downloads）要拿这条 ed2k 才肯删本地；
            # already_scraped / fingerprint_miss 这类跳过若还白等整读，会白占单 worker 好几分钟
            if self._skip_needs_ed2k(task):
                await self._ed2k_drain()
                await self._ed2k_attach(scene_id)
            else:
                await self._ed2k_cancel()
            self.store.finish(task_id, "skipped", detail=exc.detail, elapsed=time.time() - t0,
                              reason=exc.reason)
            self.store.event(task_id, "skip", f"跳过：{exc.detail}")
            log.info("[scrape] 跳过 task=%s：%s", task_id, exc.detail)
        except Exception as exc:  # noqa: BLE001
            # 重试/失败也是任务边界：ed2k 要么已经算完（合并结果），要么取消，
            # 不能留到下一个任务里
            if self._skip_needs_ed2k(task) or self._ed2k_result:
                await self._ed2k_drain()
                await self._ed2k_attach(str((scene or {}).get("id") or ""))
            else:
                await self._ed2k_cancel()
            elapsed = time.time() - t0
            message = str(exc)[:500] or exc.__class__.__name__
            # 重试预算只看「真正的失败次数」（errors）：进程重启续跑只涨 attempts，不消耗预算
            errors = int(self.store.note_error(task_id))
            max_attempts = int(self.settings.get("SCRAPE_MAX_ATTEMPTS") or 3)
            if errors < max_attempts and not isinstance(exc, ValueError):
                base_delay = setting_int(self.settings, "SCRAPE_RETRY_BASE_SEC", 15, 0, 3600)
                max_delay = setting_int(self.settings, "SCRAPE_RETRY_MAX_SEC", 120, 0, 86400)
                delay = min(max_delay, base_delay * errors)
                self.store.set_state(task_id, "queued", stage="retry",
                                     detail=f"第 {errors} 次失败，{delay}s 后重试",
                                     available_at=int(time.time()) + delay)
                self.store.event(task_id, "retry", message)
                log.warning("[scrape] task=%s 第 %s 次失败，%ss 后重试：%s",
                            task_id, errors, delay, message)
                return
            self.store.finish(task_id, "failed", detail="失败", error=message, elapsed=elapsed)
            self.store.event(task_id, "failed", message)
            log.warning("[scrape] task=%s 失败：%s", task_id, message)
            task = self.store.get(task_id) or task
            await notify.send_result(self.settings, {**task, "elapsed": elapsed}, summary,
                                     ok=False, error=message, scene=scene, stash=self.stash)

    @staticmethod
    def _done_detail(summary: Dict[str, Any], used: List[str]) -> str:
        parts = [f"{summary.get('title') or '（无标题）'}"]
        if summary.get("studio"):
            parts.append(f"工作室 {summary['studio']}")
        parts.append("+".join(used) or "—")
        return "｜".join(parts)

    # ---------------------------------------------------------------- scan / scene
    async def _ensure_scene(self, task: Dict[str, Any]) -> Dict[str, Any]:
        task_id = int(task["id"])
        scene_id = str(task.get("scene_id") or "")
        if scene_id:
            scene = await box.scene_snapshot(self.stash, scene_id)
            if scene:
                return scene
            if not task.get("path"):
                raise RuntimeError(f"场景 {scene_id} 不存在")
        path = str(task.get("path") or "")
        if not path:
            raise RuntimeError("任务既没有路径也没有场景 id")
        scene = await box.find_scene_by_path(self.stash, path)
        if scene:
            self.store.event(task_id, "scan", "文件已在库（跳过扫描）")
            return scene
        self.store.set_state(task_id, "scanning", stage="scan", detail="提交扫描")
        # 重启前已提交过扫描：先接着等那个任务，别重复提交（Stash 不会去重）
        existing_job = str(task.get("job_id") or "")
        if existing_job:
            status = await self._job_status(existing_job)
            if status in ("RUNNING", "READY"):
                self.store.event(task_id, "scan", f"继续等待已提交的扫描任务 {existing_job}")
                status = await self._wait_job(existing_job)
                scene = await box.find_scene_by_path(self.stash, path)
                if scene:
                    return scene
                raise RuntimeError(f"扫描未完成（{status}）")
        mode = str(self.settings.get("SCRAPE_SCAN_MODE") or "full")
        scan_input = {
            "paths": [path],
            "rescan": mode == "full",
            "scanGenerateCovers": False,
            "scanGeneratePreviews": mode == "full",
            "scanGenerateImagePreviews": mode == "full",
            "scanGenerateSprites": mode == "full",
            "scanGeneratePhashes": True,
            "scanGenerateThumbnails": mode == "full",
            "scanGenerateClipPreviews": mode == "full",
        }
        data = await self.stash.query(
            "mutation($input: ScanMetadataInput!) { metadataScan(input: $input) }",
            {"input": scan_input})
        job_id = str(((data or {}).get("metadataScan")) or "")
        if not job_id:
            raise RuntimeError("metadataScan 没有返回任务 id")
        self.store.set_job(task_id, job_id)
        self.store.event(task_id, "scan", f"扫描任务 {job_id}（{mode}）")
        status = await self._wait_job(job_id)
        if status not in ("FINISHED", "FORGOTTEN"):
            raise RuntimeError(f"扫描未完成（{status}）")
        scene = await box.find_scene_by_path(self.stash, path)
        if not scene:
            raise SkipTask("not_video", "扫描后仍没有场景（后缀不受支持或文件损坏）")
        self.store.event(task_id, "scan", f"入库场景 {scene['id']}")
        return scene

    async def _job_status(self, job_id: str) -> str:
        queue = (await self.stash.query(
            "{ jobQueue { id status } }", {})).get("jobQueue") or []
        row = next((j for j in queue if str(j.get("id")) == str(job_id)), None)
        if row:
            return str(row.get("status") or "")
        data = await self.stash.query(
            "query($id: ID!) { findJob(input: {id: $id}) { status } }", {"id": job_id})
        job = (data or {}).get("findJob")
        if not job:
            return "FORGOTTEN"
        return str(job.get("status") or "")

    async def _wait_job(self, job_id: str) -> str:
        timeout = float(self.settings.get("SCRAPE_SCAN_TIMEOUT") or 1800)
        deadline = time.time() + timeout
        interval = max(1.0, float(self.settings.get("SCRAPE_POLL_SECONDS") or 3))
        while time.time() < deadline:
            queue = (await self.stash.query(
                "{ jobQueue { id status progress description } }", {})).get("jobQueue") or []
            row = next((j for j in queue if str(j.get("id")) == str(job_id)), None)
            if row:
                status = str(row.get("status") or "")
                if status in ("FINISHED", "FAILED", "CANCELLED"):
                    return status
            else:
                data = await self.stash.query(
                    "query($id: ID!) { findJob(input: {id: $id}) { status error } }",
                    {"id": job_id})
                job = (data or {}).get("findJob")
                if not job:
                    return "FORGOTTEN"
                status = str(job.get("status") or "")
                if status in ("FINISHED", "FAILED", "CANCELLED"):
                    return status
            await asyncio.sleep(interval)
        return "TIMEOUT"

    # ---------------------------------------------------------------- type
    def _detect_type(self, task: Dict[str, Any], scene: Dict[str, Any]) -> str:
        forced = str(task.get("content_type") or "")
        if forced in ("western", "jav"):
            return forced
        names: List[str] = []
        for tag in scene.get("tags") or []:
            names.append(str(tag.get("name") or ""))
            names.extend(str(a) for a in (tag.get("aliases") or []))
        by_tag = tags_say_type(names, self.settings)
        if by_tag:
            return by_tag
        filename = (scene.get("path") or task.get("path") or "").rsplit("/", 1)[-1]
        if looks_like_jav(filename, self.settings):
            return "jav"
        return "western"

    async def _stash_id_conflict(self, scene: Dict[str, Any]) -> str:
        """已有 stash_id 的场景，跳过前逐条复核时长：任何一条明显不符就算挂错。

        跳过判据只看「有 stash_id + 元数据非空」。老链路挂错片时（实测场景 11037：
        stashdb 挂了另一部 Wild Girls Night 3079s，本地 3929s，而 TPDB 那条是对的）
        这条会被永久跳过、永远不自愈。所以**逐条**看：只要有一条对不上就不跳、按未刮重刮。
        查不到时长的源不参与判断（远端没给 duration 时不能据此定罪）。
        """
        if not self.settings.get("SCRAPE_DURATION_CHECK"):
            return ""
        local = scene.get("duration")
        rows = [r for r in (scene.get("stash_ids") or [])
                if r.get("endpoint") and r.get("stash_id")]
        if not local or not rows:
            return ""
        try:
            boxes = await stash_boxes(self.stash)
        except Exception as exc:  # noqa: BLE001 —— 复核失败不阻断「跳过」
            log.warning("[scrape] 跳过前复核 stash_id 失败（读 stashBoxes）：%s", exc)
            return ""
        tol, min_sec = box.duration_rule(self.settings)
        by_endpoint = {s.endpoint.rstrip("/"): s for s in load_sources(self.settings)}
        http = self._client()
        bad: List[str] = []
        for row in rows:
            source = by_endpoint.get(str(row.get("endpoint") or "").rstrip("/"))
            if not source:
                continue
            key = boxes.get(source.normalized, "")
            if not key:
                continue
            remote = await box.source_duration(http, source, key, str(row["stash_id"]))
            if remote is None:
                continue
            if box.duration_mismatch(local, remote, tolerance=tol, min_sec=min_sec):
                bad.append(f"{source.name}={int(remote)}s")
        if not bad:
            return ""
        return (f"已有 stash_id 与本地时长不符（本地 {int(float(local))}s）："
                + "、".join(bad))

    # ---------------------------------------------------------------- 在库索引
    async def _note_local_index(self, scene_id: str) -> None:
        """写库后把这条场景并进 StashDB 浏览页的「在库」索引（增量，不触发全量同步）。

        浏览页的「隐藏已在库」靠 `stashdb.local_index`；它的全量同步默认 60 分钟一次，
        不增量的话刚入库的场景还会当成「不在库」继续显示（用户实测反馈「经常漏」）。
        附加信息：任何异常只记日志，不影响本次刮削结果。
        """
        sid = str(scene_id or "").strip()
        if not sid or not self.settings.get("STASHDB_LOCAL_MATCH"):
            return
        try:
            from ..emby.public_filter import public_bypass
            from ..stashdb import runtime as stashdb_runtime

            index = stashdb_runtime.bind(self.settings).local()
            index.set_stash(self.stash)
            if not index.ready:
                return          # 索引还没建过：下一次全量同步自然会带上这条（别白查一次 Stash）
            with public_bypass():
                data = await self.stash.query(LOCAL_STASH_IDS_QUERY, {"id": sid})
            row = (data or {}).get("findScene") or {}
            added = index.note_scene(row.get("id") or sid, row.get("stash_ids") or [])
            if added:
                log.info("[scrape] 在库索引增量写入：场景 %s 新增 %d 条 stashdb 映射", sid, added)
        except Exception as exc:  # noqa: BLE001 —— 索引是附加信息，不拖垮任务
            log.warning("[scrape] 在库索引增量更新失败 scene=%s：%s", sid, exc)

    # ---------------------------------------------------------------- scrape
    async def _scrape_and_write(self, task_id: int, scene: Dict[str, Any],
                                content_type: str, forced: int,
                                mode: str = "") -> Tuple[Dict[str, Any], Dict[str, str], List[str]]:
        skip_fields = setting_tags(self.settings, "SCRAPE_SKIP_SCRAPED_FIELDS",
                                   list(box.DEFAULT_SKIP_FIELDS))
        if (self.settings.get("SCRAPE_SKIP_SCRAPED") and scene.get("stash_ids")
                and not forced):
            if box.looks_scraped(scene, skip_fields):
                conflict = await self._stash_id_conflict(scene)
                if not conflict:
                    raise SkipTask("already_scraped", f"已有 {len(scene['stash_ids'])} 个 stash_id")
                # 挂错了片：时长对不上就不跳，按未刮重刮（否则永远停在错的元数据上）
                self.store.event(task_id, "scene", f"{conflict}，按未刮重刮")
            else:
                # 有 stash_id 但没有已刮元数据 = 残条，按未刮继续（否则永远停在空壳）
                self.store.event(task_id, "scene",
                                 f"已有 {len(scene['stash_ids'])} 个 stash_id 但元数据为空，按未刮继续")
        fingerprints = scene.get("fingerprints") or {}
        if not fingerprints:
            raise SkipTask("no_fingerprint")
        sources = route_sources(self.settings, content_type)
        if not sources:
            raise RuntimeError(f"{type_label(content_type)} 没有可用刮削源（检查源启停与路由）")
        http = self._client()
        boxes = await stash_boxes(self.stash)
        ready = [s for s in sources if boxes.get(s.normalized)]
        missing = [s.name for s in sources if not boxes.get(s.normalized)]
        if missing:
            self.store.event(task_id, "sources", f"缺 Stash API Key：{', '.join(missing)}")
        if not ready:
            raise RuntimeError("路由里的源都没有 API Key（先在 Stash 的 stash-box 配置里填）")

        concurrency = int(self.settings.get("SCRAPE_SOURCE_CONCURRENCY") or 3)
        duration_check = bool(self.settings.get("SCRAPE_DURATION_CHECK"))
        tol, min_sec = box.duration_rule(self.settings)
        hits = await box.fingerprint_hits(http, ready, boxes, fingerprints, concurrency,
                                         local_duration=scene.get("duration"),
                                         duration_check=duration_check,
                                         tolerance=tol, min_sec=min_sec)
        self.store.event(task_id, "fingerprint",
                         "命中：" + ("、".join(f"{k}→{v[:8]}" for k, v in hits.items()) or "无"))
        if not hits:
            raise SkipTask("fingerprint_miss", f"{len(ready)} 个源均未命中")

        scraped = await box.fetch_all(self.stash, ready, hits, str(scene["id"]), concurrency)
        if not scraped:
            raise RuntimeError("命中但没有拉到任何全量数据")
        local_duration = scene.get("duration")
        hits, scraped, duration_detail = await box.prune_by_duration(
            http, ready, boxes, local_duration, hits, scraped,
            enabled=bool(self.settings.get("SCRAPE_DURATION_CHECK")),
            tolerance=tol, min_sec=min_sec, concurrency=concurrency)
        if duration_detail:
            self.store.event(task_id, "duration", duration_detail)
        if not scraped:
            raise SkipTask("fingerprint_miss", "时长校验后没有存活源")

        items: List[Tuple[Any, Dict[str, Any]]] = []
        for src in ready:
            data = scraped.get(src.id)
            if not data:
                continue
            if (str(getattr(src, "endpoint", "")).find("theporndb") >= 0
                    and not self.settings.get("SCRAPE_TPDB_TAG_CREATE_NEW")):
                # 按 endpoint 域名判（不是按源 id 硬编码）：以后再加 theporndb 的 JAV 实例时
                # 这条策略不会漏掉，与 scanner 按源 identity 判断同口径。
                known = await write._tag_index(self.stash)
                kept = [t for t in data.get("tags") or [] if str(t).strip().lower() in known]
                if len(kept) != len(data.get("tags") or []):
                    self.store.event(task_id, "tags",
                                     f"TPDB 标签策略：丢弃本地不存在 {len(data.get('tags') or []) - len(kept)} 个")
                data["tags"] = kept
            items.append((src, data))
        merged = merge.merge_all(items, settings=self.settings)
        self.store.event(task_id, "merge",
                         f"合并 {len(items)} 源｜{merged.get('title') or '（无标题）'}｜"
                         f"演员 {len(merged.get('performers') or [])} 标签 {len(merged.get('tags') or [])}")

        # 演员简介：stash-box 接口没有 bio，theporndb 只能登录网页抓（scanner 同款做法）
        filled = await tpdb_bio.fill_performer_bios(merged, self.settings)
        if filled:
            self.store.event(task_id, "performer",
                             f"补演员简介 {len(filled)} 位：{'、'.join(filled[:5])}")

        cover = ""
        best = await merge.pick_best_image(http, merged.get("image_candidates") or [])
        if best:
            cover = str(best.get("url") or "")
            self.store.event(task_id, "cover",
                             f"封面 {best.get('kind')} {best.get('width')}×{best.get('height')}")

        self.store.set_state(task_id, "writing", stage="write", detail="写库")
        add_tag = ""
        if setting_bool(self.settings, "SCRAPE_ADD_REGION_TAG", True):
            if content_type == "jav":
                add_tag = setting_text(self.settings, "SCRAPE_ADD_TAG_JAV", "日本影片")
            else:
                add_tag = setting_text(self.settings, "SCRAPE_ADD_TAG_WESTERN", "欧美制作")
        summary = await write.write_scene(
            self.stash, scene, merged, cover_url=cover, add_tag=add_tag,
            progress=lambda message: self.store.event(task_id, "write", message))
        summary["_cover"] = cover
        await self._note_local_index(str(scene.get("id") or ""))
        if mode == "metadata":
            # 「只刮削元数据」：跳过合集/章节/写真/ed2k 这些附加活
            self.store.event(task_id, "enrich", "按「只刮削元数据」模式跳过附加活")
            self.store.event(task_id, "enrich", ENRICH_DONE)
        else:
            await self._enrich(task_id, scene, summary)
        return summary, hits, [s.id for s, _d in items]

    # ---------------------------------------------------------------- 补资料（雪碧图/预览/ed2k）
    async def _repair_assets(self, task_id: int, scene: Dict[str, Any]) -> None:
        """「补资料」模式：只补雪碧图 / 预览（webp+mp4）/ ed2k，不写元数据。

        逐项修复由 `scrape.assets.repair()` 决定（先 inspect 再按缺口动手）；这里只负责
        状态机与事件流水。整个过程失败也不影响别的任务，最后的收尾口径与 `_enrich` 一致：
        能补多少算多少，缺口如实写进 detail。
        """
        began = time.time()
        scene_id = str(scene.get("id"))
        self.store.set_state(task_id, "writing", stage="assets", detail="补资料")
        self.store.event(task_id, "enrich", "补资料：检查雪碧图 / 预览 / ed2k")
        try:
            from . import assets

            result = await assets.repair(
                self.settings, self.stash, scene_id,
                progress=lambda message: self.store.event(task_id, "enrich", message))
        except Exception as exc:  # noqa: BLE001 —— 修复失败要落 failed，不能静默
            elapsed = time.time() - began
            message = str(exc)[:500] or exc.__class__.__name__
            self.store.finish(task_id, "failed", detail="补资料失败", error=message, elapsed=elapsed)
            self.store.event(task_id, "failed", message)
            log.warning("[scrape] 补资料失败 task=%s scene=%s：%s", task_id, scene_id, message)
            return
        after = result.get("after") or {}
        missing = list(after.get("missing") or [])
        labels = {"sprite": "雪碧图", "preview_mp4": "预览 mp4",
                  "preview_webp": "预览 webp", "ed2k": "ed2k"}
        if missing:
            detail = "仍有缺口：" + "、".join(labels.get(key, key) for key in missing)
        else:
            detail = "资料齐全（雪碧图 / 预览 / ed2k）"
        if result.get("error"):
            detail = f"{detail}（{str(result['error'])[:120]}）"
        elapsed = time.time() - began
        # 「命中源」列只放源 id（stashdb/theporndb…）。补资料任务的动作清单写进事件流水就够了，
        # 塞进 sources 会让一长串「采集 ed2k：完成 …」越过列宽、压到「耗时」列上。
        self.store.finish(task_id, "done", detail=detail, elapsed=elapsed, sources=[])
        self.store.event(task_id, "done", f"完成｜{detail}")

    # ---------------------------------------------------------------- enrich（合集/章节/写真/校验码）
    async def _enrich(self, task_id: int, scene: Dict[str, Any], summary: Dict[str, Any]) -> None:
        """写库之后的四件「附加活」：合集+章节（含图预览）、演员写真、校验码。

        每一件都单独 try —— 任何一环失败只记事件，不能把已经写好的元数据任务判失败
        （现役 scanner 的图库/校验码就是这么挂在主流程后面的）。
        """
        scene_id = str(scene.get("id"))

        def note(message: str) -> None:
            self.store.event(task_id, "enrich", message)

        # 1) 合集 / 章节 / 章节图预览
        if self.settings.get("SCRAPE_MARKERS_ENABLED"):
            try:
                from . import extras

                began = time.time()
                result = await extras.sync_scene(self.stash, self.settings, scene_id, progress=note)
                if result.get("error"):
                    note(f"合集/章节：{result['error']}")
                else:
                    counts = []
                    for label, key in (("tt", "tt"), ("TPDB", "tpdb")):
                        stats = result.get(key)
                        if stats:
                            counts.append(f"{label} 新建{stats['created']} 更新{stats['updated']}"
                                          f" 跳过{stats['skipped']}")
                    note("章节：" + ("；".join(counts) if counts else "无外部标记")
                         + f"（{time.time() - began:.1f}s）")
                    summary["markers"] = counts
                    summary["groups"] = result.get("groups") or 0
                    if result.get("job"):
                        summary["marker_job"] = result["job"]
            except Exception as exc:  # noqa: BLE001
                log.warning("[scrape] 合集/章节同步失败 scene=%s：%s", scene_id, exc)
                note(f"合集/章节：失败（{str(exc)[:120]}）")

        # 2) 演员写真（后台串行队列，不阻塞本任务收尾）
        if self.gallery is not None and self.gallery.enabled:
            try:
                if self.gallery.enqueue(scene_id):
                    note("写真：已入队（后台串行同步）")
            except Exception as exc:  # noqa: BLE001
                log.warning("[scrape] 写真入队失败 scene=%s：%s", scene_id, exc)

        # 3) 校验码（ed2k / sha1 / md5 / oshash / phash）
        #    ed2k 在任务一开始就并行算了（`_start_ed2k`），这里只合流结果 + 补其余指纹；
        #    并行那一路没跑（只有 scene_id 的任务 / 补资料任务）时退回现场全采。
        if self.settings.get("SCRAPE_CHECKSUM_ENABLED"):
            try:
                from . import checksums

                cd2_hint, precomputed = await self._ed2k_merge(task_id)
                skip_ed2k = bool(self._ed2k_attempted) and not precomputed
                if skip_ed2k:
                    note("校验码：ed2k 并行未完成，本次不重复整读（可在补资料里补采）")
                kwargs: Dict[str, Any] = {
                    "cd2_path": cd2_hint, "progress": note, "precomputed_ed2k": precomputed,
                }
                if skip_ed2k:
                    kwargs["skip_ed2k"] = True
                result = await checksums.collect(self.stash, self.settings, scene_id, **kwargs)
                if result.get("error"):
                    note(f"校验码：{result['error']}")
                else:
                    summary["checksums"] = result.get("checksums") or {}
                    summary["ed2k_link"] = result.get("ed2k_link") or ""
            except Exception as exc:  # noqa: BLE001
                log.warning("[scrape] 校验码采集失败 scene=%s：%s", scene_id, exc)
                note(f"校验码：失败（{str(exc)[:120]}）")

        note(ENRICH_DONE)

    # ---------------------------------------------------------------- watch dirs
    async def _watch_tick(self) -> None:
        dirs = [d for d in (self.settings.get("SCRAPE_WATCH_DIRS") or []) if d.get("enabled", True)]
        if not dirs:
            return
        interval = max(1, int(self.settings.get("SCRAPE_WATCH_MINUTES") or 10)) * 60
        now = time.time()
        if now - self._watch_at < interval:
            return
        self._watch_at = now
        if not str(self.settings.get("CD2_TOKEN") or "").strip():
            if not self._warned_cd2:
                self._warned_cd2 = True
                log.warning("[scrape] 监控目录需要 CD2 令牌，当前未配置，跳过")
            return
        try:
            from ..downloads import classify
            from ..downloads.cd2 import CD2Client
        except Exception:  # noqa: BLE001
            return
        client = CD2Client(str(self.settings.get("CD2_GRPC") or "127.0.0.1:19798"),
                           str(self.settings.get("CD2_TOKEN") or ""))
        known = self.store.recent_paths() | self.store.watch_seen_paths()
        seen_batch: List[str] = []
        min_size = int(self.settings.get("SCRAPE_MIN_SIZE_MB") or 100) * 1024 * 1024
        try:
            for entry in dirs:
                root = str(entry.get("path") or "")
                if not root:
                    continue
                try:
                    rows = await asyncio.to_thread(client.sub_files, root, force_refresh=True)
                except Exception as exc:  # noqa: BLE001
                    log.warning("[scrape] 监控目录列失败 %s：%s", root, exc)
                    continue
                paths = []
                eligible: List[str] = []
                for row in rows:
                    if row.get("isDirectory"):
                        continue
                    name = str(row.get("name") or "")
                    if not classify.is_video(name, self.settings):
                        continue
                    if int(row.get("size") or 0) < min_size:
                        continue
                    stash_path = to_stash_path(self.settings, str(row.get("path") or ""))
                    if not stash_path:
                        continue
                    eligible.append(stash_path)
                    if stash_path not in known:
                        paths.append(stash_path)
                # 已见过的路径也记进独立表：以后清台账/超 5000 条也不会被重新入队
                if eligible:
                    seen_batch.extend(eligible)
                if paths:
                    created, skipped = self.enqueue_paths(
                        paths, content_type=str(entry.get("content_type") or "western"),
                        kind="watch", source=root, batch_root=root)
                    known.update(paths)
                    log.info("[scrape] 监控目录 %s：新增 %d（跳过 %d）", root, created, skipped)
        finally:
            client.close()
            if seen_batch:
                self.store.mark_watch_seen(seen_batch)
