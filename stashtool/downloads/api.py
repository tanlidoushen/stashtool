"""管理 API：`/admin/api/downloads/**`（「下载管理」页用）。

| 端点 | 作用 |
|---|---|
| `GET    /downloads/status` | 启用状态 + 是否暂停 + 当前调度参数 + 统计 + 下一次 cron 复核时间 |
| `GET    /downloads` | 任务列表（`?state=active` / `done` / `failed` / `cancelled` / 空=全部） |
| `GET    /downloads/{id}` | 单个任务 + 事件流水（`?order=asc` 旧→新；默认 `desc` 新→旧） |
| `POST   /downloads` | 手动提交：`{magnet|hash|url, name?, source?}` |
| `POST   /downloads/torrent` | PornoLab 种子直转：`{tid, name?}`（服务端取 .torrent，内存解析） |
| `POST   /downloads/pause` | 暂停调度（幂等）：只停「取任务」，不打断进行中的任务，新任务仍可入队 |
| `POST   /downloads/resume` | 继续调度（幂等） |
| `POST   /downloads/probe` | 连通性体检（CD2 / PikPak / 目录） |
| `POST   /downloads/{id}/check` | 立即核对一轮 |
| `POST   /downloads/{id}/retry` | 重置并重新提交 |
| `POST   /downloads/{id}/cancel` | 取消（同时撤掉云端任务） |

台账**永久保留**：不提供删除单条或「清理已完成」的接口（历史任务要能一直翻回来查）。
"""
from __future__ import annotations

import logging
import time
from typing import Any, Dict, Optional

from fastapi import APIRouter, HTTPException, Request

from ..emby.auth import check_admin
from . import store as st
from .manager import TaskNotFound, TaskStateError, of as downloads_of
from .torrent import TorrentError, clean_magnet, magnet_name, parse_bytes

log = logging.getLogger("stashtool.downloads.api")

MAX_TORRENT_BYTES = 8 * 1024 * 1024


def build_downloads_router() -> APIRouter:
    router = APIRouter(prefix="/admin/api/downloads")

    def _guard(request: Request):
        settings = request.app.state.settings
        check_admin(request, settings)
        return settings

    def _manager(request: Request):
        return downloads_of(request)

    async def _body(request: Request) -> Dict[str, Any]:
        try:
            body = await request.json()
        except Exception:  # noqa: BLE001 —— 允许空 body
            return {}
        return body if isinstance(body, dict) else {}

    # ---------------------------------------------------------------- 状态
    @router.get("/status")
    async def status(request: Request):
        _guard(request)
        manager = _manager(request)
        cfg = manager.config()
        now = int(time.time())
        return {
            "enabled": manager.enabled(),
            "paused": manager.paused,
            "config": cfg,
            "stats": manager.store.stats(),
            "next_cron_at": manager._next_cron(cfg["cron"], now),  # noqa: SLF001 —— 同一模块口径
            "db_path": manager.store.path,
            "hot_window": {"poll_seconds": cfg["poll"],
                           "fallback_minutes": cfg["fallback"] // 60,
                           "hot_minutes": cfg["hot"] // 60,
                           "cron": cfg["cron"]},
        }

    @router.post("/pause")
    async def pause(request: Request):
        """暂停调度（幂等）：只让调度循环不再取任务，进行中的任务跑完当前一轮就停在那儿。

        与「设置 → 下载 → 启用」的区别：那个是总开关（关掉连入队入口一起关）。
        """
        _guard(request)
        manager = _manager(request)
        manager.pause()
        return {"ok": True, "paused": manager.paused}

    @router.post("/resume")
    async def resume(request: Request):
        """继续调度（幂等）。"""
        _guard(request)
        manager = _manager(request)
        manager.resume()
        return {"ok": True, "paused": manager.paused}

    @router.get("")
    async def list_tasks(request: Request, state: str = "", page: int = 1, page_size: int = 20):
        """任务列表（分页）：`?state=active&page=2&page_size=20`。

        `state` 取值：`active`（进行中五个状态）/ `done` / `failed` / `cancelled` / 空=全部。
        界面页签就是这四档（「需处理」= `failed`），计数来自同一个 `stats`，别在页面上另算一套。

        每行是 `manager.snapshot()` 的全字段（含 error / detail / state / stage /
        created_at / updated_at / backend / progress），前端不需要再逐条拉详情。

        台账是**永久保留**的（没有删除/清理接口，界面上也没有这些按钮）：
        历史任务要能一直翻回来查，`magnets` 表另外记磁力。
        """
        _guard(request)
        manager = _manager(request)
        states: Optional[list] = None
        if state in ("active",):
            states = list(st.ACTIVE_STATES)
        elif state:
            states = [state]
        size = max(5, min(200, int(page_size or 20)))
        page = max(1, int(page or 1))
        total = manager.store.count(states=states)
        rows = manager.store.list(states=states, limit=size, offset=(page - 1) * size)
        return {"items": [manager.snapshot(row) for row in rows],
                "total": total, "page": page, "page_size": size,
                "pages": max(1, (total + size - 1) // size),
                "stats": manager.store.stats(), "enabled": manager.enabled()}

    @router.get("/magnets")
    async def list_magnets(request: Request, limit: int = 100, q: str = ""):
        """磁力台账（解析出来的 magnet 都在这儿，任务记录清掉也不丢）。

        注意：这条必须排在 `/{task_id}` **前面**，否则 "magnets" 会被当成 task_id 解析成 422。
        """
        _guard(request)
        manager = _manager(request)
        items = manager.store.magnets(limit=limit, q=q)
        return {"items": items, "total": len(items)}


    @router.get("/{task_id:int}")
    async def get_task(task_id: int, request: Request, events: int = 30, order: str = "desc"):
        """单个任务 + 事件流水。

        `order`：`desc`（默认，新→旧，保持老调用方行为）/ `asc`（旧→新，时间正序）。
        `events` 在排序后生效：`desc` 取最近 N 条，`asc` 取最早 N 条。
        """
        _guard(request)
        manager = _manager(request)
        task = manager.store.get(task_id)
        if task is None:
            raise HTTPException(status_code=404, detail="任务不存在")
        return manager.snapshot(task, events=max(0, events), order=order)

    # ---------------------------------------------------------------- 提交
    @router.post("")
    async def submit(request: Request):
        _guard(request)
        settings = request.app.state.settings
        manager = _manager(request)
        if not manager.enabled():
            raise HTTPException(status_code=409, detail="下载管理未启用（在设置里打开）")
        body = await _body(request)
        raw = str(body.get("magnet") or body.get("url") or body.get("link") or "").strip()
        name = str(body.get("name") or "").strip()
        if not raw:
            raise HTTPException(status_code=400, detail="缺少 magnet / 链接")
        if raw.lower().startswith(("http://", "https://")) and raw.rstrip("/").endswith(".torrent"):
            torrent, info = await _fetch_torrent(raw)
            raw = info["magnet"]
            name = name or info["name"]
            task, duplicate = manager.submit(
                magnet=raw, name=name, info_hash=info["infoHash"], size=info["size"],
                source=str(body.get("source") or "url"), source_ref=raw[:300],
                tree=info.get("files"))
            return {"ok": True, "duplicate": duplicate, "task": manager.snapshot(task)}
        try:
            magnet = clean_magnet(raw, name)
        except TorrentError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        info_hash = _hash_of(magnet)
        if not info_hash:
            raise HTTPException(status_code=400, detail="只支持带 btih 的磁力链接或 .torrent 直链")
        name = name or magnet_name(magnet)
        try:
            task, duplicate = manager.submit(
                magnet=magnet, name=name or info_hash, info_hash=info_hash, size=0,
                source=str(body.get("source") or "manual"),
                source_ref=str(body.get("source_ref") or "")[:300])
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        log.info("admin audit: 提交下载 %s（%s）", info_hash, "重复" if duplicate else "新建")
        return {"ok": True, "duplicate": duplicate, "task": manager.snapshot(task)}

    @router.post("/magnet")
    async def magnet_from_torrent(request: Request):
        """PornoLab 种子 → 磁力：服务端取 `.torrent`（内存解析）→ 写磁力台账 → 回链接。

        `refresh=true` 强制重新取种子；否则**先查本地台账**（source=pornolab + tid），
        命中就直接回，不再请求站点（`cached: true`）。
        这里只解析和记账，不创建下载任务——要下载另点「下载」。
        """
        _guard(request)
        manager = _manager(request)
        body = await _body(request)
        tid = str(body.get("tid") or body.get("id") or "").strip()
        if not tid.isdigit():
            raise HTTPException(status_code=400, detail="缺少种子 id")
        refresh = bool(body.get("refresh"))
        if not refresh:
            hit = manager.store.magnet_by_source("pornolab", tid)
            if hit:
                return {"ok": True, "cached": True, "magnet": hit["magnet"],
                        "infoHash": hit["info_hash"], "name": hit.get("name") or "",
                        "size": int(hit.get("size") or 0),
                        "firstSeen": hit.get("first_seen"), "timesSeen": hit.get("times_seen")}
        runtime = getattr(request.app.state, "stashdb", None)
        if runtime is None:
            raise HTTPException(status_code=503, detail="StashDB 运行时未就绪")
        try:
            raw, _ = await runtime.pornolab().torrent(tid)
        except Exception as exc:  # noqa: BLE001 —— PornolabError 的 detail 原样带出
            detail = getattr(exc, "detail", None) or str(exc)
            raise HTTPException(status_code=502, detail=f"取种子失败：{detail}") from exc
        try:
            info = parse_bytes(raw)
        except TorrentError as exc:
            raise HTTPException(status_code=502, detail=f"种子解析失败：{exc}") from exc
        manager.store.record_magnet(info_hash=info["infoHash"], name=info["name"],
                                    magnet=info["magnet"], size=info["size"],
                                    source="pornolab", source_ref=tid)
        log.info("admin audit: PornoLab %s → 磁力 %s（已记账）", tid, info["infoHash"][:12])
        return {"ok": True, "cached": False, "magnet": info["magnet"],
                "infoHash": info["infoHash"], "name": info["name"],
                "size": info["size"], "files": len(info.get("files") or [])}

    @router.post("/torrent")
    async def submit_torrent(request: Request):
        """PornoLab 的 `.torrent` → 内存解析成磁力 → 入库提交（不落盘）。"""
        _guard(request)
        manager = _manager(request)
        if not manager.enabled():
            raise HTTPException(status_code=409, detail="下载管理未启用（在设置里打开）")
        body = await _body(request)
        tid = str(body.get("tid") or body.get("id") or "").strip()
        name = str(body.get("name") or "").strip()
        if not tid.isdigit():
            raise HTTPException(status_code=400, detail="缺少种子 id")
        runtime = getattr(request.app.state, "stashdb", None)
        if runtime is None:
            raise HTTPException(status_code=503, detail="StashDB 运行时未就绪")
        try:
            raw, _ = await runtime.pornolab().torrent(tid)
        except Exception as exc:  # noqa: BLE001 —— PornolabError 的 detail 要原样带出
            detail = getattr(exc, "detail", None) or str(exc)
            raise HTTPException(status_code=502, detail=f"取种子失败：{detail}") from exc
        try:
            info = parse_bytes(raw)
        except TorrentError as exc:
            raise HTTPException(status_code=502, detail=f"种子解析失败：{exc}") from exc
        task, duplicate = manager.submit(
            magnet=info["magnet"], name=name or info["name"], info_hash=info["infoHash"],
            size=info["size"], source="pornolab", source_ref=tid, tree=info.get("files"))
        log.info("admin audit: PornoLab %s → 下载任务 %s（%s）", tid, task.id,
                 "重复" if duplicate else "新建")
        return {"ok": True, "duplicate": duplicate, "task": manager.snapshot(task),
                "torrent": {"infoHash": info["infoHash"], "name": info["name"],
                            "size": info["size"], "files": len(info.get("files") or [])}}

    # ---------------------------------------------------------------- 体检 / 操作
    @router.post("/probe")
    async def probe(request: Request):
        _guard(request)
        import asyncio
        manager = _manager(request)
        try:
            return await asyncio.to_thread(manager.probe)
        except Exception as exc:  # noqa: BLE001 —— 体检本身不该抛 500
            return {"cd2": {"ok": False, "error": str(exc)},
                    "pikpak": {"ok": False, "error": str(exc)}, "folders": []}

    @router.get("/probe")
    async def probe_get(request: Request):
        return await probe(request)

    @router.post("/{task_id:int}/check")
    async def check(task_id: int, request: Request):
        _guard(request)
        manager = _manager(request)
        try:
            task = await manager.check_now(task_id)
        except TaskNotFound as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        return {"ok": True, "task": manager.snapshot(task, events=20)}

    @router.post("/{task_id:int}/retry")
    async def retry(task_id: int, request: Request):
        _guard(request)
        manager = _manager(request)
        try:
            task = await manager.retry(task_id)
        except TaskNotFound as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except TaskStateError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        return {"ok": True, "task": manager.snapshot(task, events=20)}

    @router.post("/{task_id:int}/cancel")
    async def cancel(task_id: int, request: Request):
        _guard(request)
        manager = _manager(request)
        try:
            task = await manager.cancel(task_id)
        except TaskNotFound as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except TaskStateError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        return {"ok": True, "task": manager.snapshot(task, events=20)}

    return router


# ---------------------------------------------------------------- 小工具
async def _fetch_torrent(url: str):
    """抓一个 `.torrent`（内存里，最多 8MB）并解析。

    管理员可提交任意 URL，所以逐跳校验：只允许 http(s) 公网地址（拒绝内网/回环），
    不自动跟随重定向（每跳重新校验），流式读取到 8MB 立刻截断。
    """
    import httpx
    from urllib.parse import urljoin
    from ..netguard import UnsafeUrlError, ensure_public_url

    scheme_ok = ("http", "https")
    current = str(url or "").strip()
    body = b""
    async with httpx.AsyncClient(timeout=30, follow_redirects=False) as client:
        for _hop in range(4):
            try:
                current = await ensure_public_url(current, schemes=scheme_ok)
            except UnsafeUrlError as exc:
                raise HTTPException(status_code=400, detail=f"种子地址不允许：{exc}") from exc
            try:
                async with client.stream("GET", current) as resp:
                    if resp.status_code in (301, 302, 303, 307, 308):
                        location = resp.headers.get("location")
                        if not location:
                            raise HTTPException(status_code=502, detail="种子地址重定向缺少 Location")
                        current = urljoin(current, location)
                        continue
                    if resp.status_code != 200:
                        raise HTTPException(status_code=502, detail=f"下载种子失败：HTTP {resp.status_code}")
                    chunks = []
                    total = 0
                    async for chunk in resp.aiter_bytes():
                        total += len(chunk)
                        if total > MAX_TORRENT_BYTES:
                            raise HTTPException(status_code=413, detail="种子文件过大")
                        chunks.append(chunk)
                    body = b"".join(chunks)
                    break
            except HTTPException:
                raise
            except Exception as exc:  # noqa: BLE001
                raise HTTPException(status_code=502, detail=f"下载种子失败：{exc}") from exc
        else:
            raise HTTPException(status_code=502, detail="种子地址重定向次数过多")
    try:
        info = parse_bytes(body)
    except TorrentError as exc:
        raise HTTPException(status_code=422, detail=f"种子解析失败：{exc}") from exc
    return body, info


def _hash_of(magnet: str) -> str:
    """从 magnet 里取 btih（40 位 hex 或 32 位 base32 都转成 hex）；非磁力返回空串。"""
    import base64
    from urllib.parse import parse_qs

    if not magnet.lower().startswith("magnet:?"):
        return ""
    params = parse_qs(magnet[8:])
    for xt in params.get("xt") or []:
        value = str(xt)
        if value.lower().startswith("urn:btih:"):
            raw = value[9:]
            if len(raw) == 32:
                try:
                    return base64.b32decode(raw.upper()).hex()
                except Exception:  # noqa: BLE001
                    return raw.lower()
            if len(raw) == 40 and all(c in "0123456789abcdefABCDEF" for c in raw):
                return raw.lower()
    return ""
