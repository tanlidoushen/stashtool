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

from .pipeline import download_winner

log = logging.getLogger("stashtool.downloads")


class DownloadPipelineMixin:
    """下载阶段：首次提交、115/PikPak 兜底、离线轮询、远程任务清理。"""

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
            winner = download_winner(primary, offline_done=offline_done, pikpak_done=pikpak_done)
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
