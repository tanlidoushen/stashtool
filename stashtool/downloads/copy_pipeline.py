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

from .pipeline import after_copy_route, copy_expect, human_size as _human_size, poll_classify_route, poll_copy_route

log = logging.getLogger("stashtool.downloads")


class CopyPipelineMixin:
    """复制/归类阶段：本地复制、搬桶归类、PikPak 搬移、刮削通知、上传。"""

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
        expect = copy_expect(task)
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
        route = poll_copy_route(task)
        if route == "skip-local":
            # 115 直落的任务没有本地落点可等：重启/并发卡在这一步时直接补跑归类
            return await self._after_copy(task, str(task["path_115"] or ""),
                                          expect=copy_expect(task))
        if route == "ingest":
            return await self._poll_ingest(task)
        if route == "archive":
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

    async def _after_copy(self, task: st.Task, source: str, *, expect: int = 0) -> st.Task:
        """下载完成后的分叉（115 直落与 PikPak 落本地都会到这里）：归类开 → 搬桶；
        归类关 → 走旧的「复制到 115 归档目录」。"""
        cfg = self.config()
        route = after_copy_route(cfg, task)
        if route == "upload":
            return await self._start_upload(task, source, expect=expect)
        station = str(task["path_115"] or "")
        if route == "archive":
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

    async def _poll_classify(self, task: st.Task) -> st.Task:
        cfg = self.config()
        now = int(time.time())
        route = poll_classify_route(task)
        # PikPak 兜底的那条：源是本地副本（path_115 为空），走「搬桶 → 重扫」两段
        if route == "rescan":
            return await self._poll_rescan(task)
        if route == "archive":
            return await self._poll_archive(task)
        if route == "pikpak-move":
            return await self._poll_pikpak_move(task)
        station = str(task["path_115"] or "")
        if route == "finish":
            return await self._finish(task, detail="完成（未配置归类桶）")
        if route == "classify-submit":
            # 搬移提交被打断（热重载/重启）：补跑一次（幂等），再回到正常核对
            kind = str(task["classify_class"] or classify.STUDIO)
            rule = classify.find_move_rule(kind, cfg["classify_rules"], cfg["classify_fallback"])
            target = classify.rule_dir(rule, cfg["classify_base"])
            label = str(rule.get("label") or classify.describe(kind, rules=cfg["classify_rules"]))
            lock = self._bucket_locks.setdefault(target, asyncio.Lock())
            async with lock:
                return await self._submit_classify(task, station, label=label)
        bucket = str(task["classify_path"] or "")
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
