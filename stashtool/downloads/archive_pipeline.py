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
from .landing import same_name as _same_name
from .cd2 import CD2Client, CD2Error, CONFLICT_RENAME, CONFLICT_SKIP, CONFLICT_OVERWRITE
from .pikpak import PikPakCLI, PikPakError, DONE as PIKPAK_DONE, FAILED as PIKPAK_FAILED

from .pipeline import human_size as _human_size

log = logging.getLogger("stashtool.downloads")


class ArchivePipelineMixin:
    """入库/归档阶段：入库队列、校验码、单文件/目录归档、重扫合并核对。"""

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
        return archive_ops.to_stash_path(self.settings, cd2_path, self._scrape_runtime())
