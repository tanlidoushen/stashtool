"""`/admin/api/scrape/**`：状态、队列、源配置、手动/补刮/监控。"""
from __future__ import annotations

import asyncio
import logging
from typing import Any, Dict, List

import httpx
from fastapi import APIRouter, HTTPException, Request

from ..emby.auth import check_admin
from . import assets, box, notify
from .config_fields import (CONTENT_TYPES, cross_check, validate_routes,
                            validate_sources, validate_watch_dirs)
from .sources import (invalidate_boxes, load_routes, load_sources, stash_boxes,
                      to_stash_path, type_label)
from .store import DEFAULT_CLEAR_STATES, FINAL_STATES

log = logging.getLogger("stashtool.scrape.api")

# 任务模式：'' = 全流程（元数据 + 附加活）；metadata = 只刮元数据；assets = 只补素材
MODES = ("", "metadata", "assets")
MAX_CHECK_SCENES = 60
# 一键处理的上限：一次请求里查多少场景的素材、重排多少条失败任务。
# 素材检查是 3 次探测/场景（并发 6、TTL 180s），300 个约 10–20 秒；超出的留到下一次点。
MAX_HEAL_SCENES = 300
MAX_HEAL_RETRY = 200


def build_scrape_router() -> APIRouter:
    router = APIRouter(prefix="/admin/api/scrape")

    def _guard(request: Request):
        settings = request.app.state.settings
        check_admin(request, settings)
        runtime = getattr(request.app.state, "scrape", None)
        if runtime is None:
            raise HTTPException(status_code=503, detail="刮削运行时未初始化")
        return settings, runtime

    def _worker(request: Request):
        return request.app.state.scrape.worker

    def _store(request: Request):
        return request.app.state.scrape.store

    # ---------------------------------------------------------------- 状态
    @router.get("/status")
    async def status(request: Request):
        settings, runtime = _guard(request)
        worker = runtime.worker
        stores = runtime.store.stats()
        boxes = await stash_boxes(runtime.stash)
        sources = []
        for src in load_sources(settings):
            sources.append({
                "id": src.id, "name": src.name, "endpoint": src.endpoint,
                "kind": src.kind, "fingerprint": src.fingerprint,
                "domain": src.domain, "enabled": src.enabled,
                "key_ready": bool(boxes.get(src.normalized)),
            })
        return {
            "enabled": bool(settings.get("SCRAPE_ENABLED")),
            "paused": worker.paused,
            "worker_running": worker.running,
            "stats": stores,
            "config": {
                "auto_on_classify": bool(settings.get("SCRAPE_AUTO_ON_CLASSIFY")),
                "jav_enabled": bool(settings.get("SCRAPE_JAV_ENABLED")),
                "scan_mode": str(settings.get("SCRAPE_SCAN_MODE") or "full"),
                "stash_prefix": str(settings.get("SCRAPE_STASH_PREFIX") or ""),
                "proxy": str(settings.get("SCRAPE_PROXY") or ""),
                "concurrency": int(settings.get("SCRAPE_SOURCE_CONCURRENCY") or 3),
                "skip_scraped": bool(settings.get("SCRAPE_SKIP_SCRAPED")),
                "duration_check": bool(settings.get("SCRAPE_DURATION_CHECK")),
                "tpdb_tag_create_new": bool(settings.get("SCRAPE_TPDB_TAG_CREATE_NEW")),
                "backfill_limit": int(settings.get("SCRAPE_BACKFILL_LIMIT") or 200),
                "watch_minutes": int(settings.get("SCRAPE_WATCH_MINUTES") or 10),
                "watch_dirs": settings.get("SCRAPE_WATCH_DIRS") or [],
                "tg": {
                    "enabled": bool(settings.get("SCRAPE_TG_ENABLED")),
                    "configured": notify.configured(settings),
                    "notify": str(settings.get("SCRAPE_TG_NOTIFY") or "both"),
                },
            },
            "routes": load_routes(settings),
            "content_types": CONTENT_TYPES,
            "sources": sources,
            "stash": {"url": settings.get("STASH_URL")},
        }

    # ---------------------------------------------------------------- 队列
    @router.get("/tasks")
    async def tasks(request: Request, state: str = "", page: int = 1, page_size: int = 20):
        _guard(request)
        size = max(5, min(200, int(page_size or 20)))
        page = max(1, int(page or 1))
        store = _store(request)
        total = store.count_tasks(state=state)
        rows = store.list_tasks(state=state, limit=size, offset=(page - 1) * size)
        return {"items": rows, "total": total, "page": page, "page_size": size,
                "pages": max(1, (total + size - 1) // size), "stats": store.stats()}

    @router.get("/tasks/{task_id}")
    async def task_detail(request: Request, task_id: int):
        _guard(request)
        store = _store(request)
        task = store.get(task_id)
        if not task:
            raise HTTPException(status_code=404, detail="任务不存在")
        task["events"] = store.events(task_id)
        task["position"] = store.position(task_id)
        return task

    @router.post("/tasks")
    async def enqueue(request: Request):
        settings, _runtime = _guard(request)
        payload = await request.json()
        if not isinstance(payload, dict):
            raise HTTPException(status_code=400, detail="expect json object")
        ctype = str(payload.get("content_type") or "")
        if ctype and ctype not in CONTENT_TYPES:
            raise HTTPException(status_code=400, detail=f"未知内容类型：{ctype}")
        forced = bool(payload.get("forced"))
        mode = str(payload.get("mode") or "")
        if mode not in MODES:
            raise HTTPException(status_code=400,
                                detail=f"未知模式：{mode}（可选 {', '.join(m or '默认' for m in MODES)}）")
        paths = payload.get("paths") or []
        if isinstance(paths, str):
            paths = [line.strip() for line in paths.splitlines() if line.strip()]
        scene_ids = payload.get("scene_ids") or []
        if isinstance(scene_ids, str):
            scene_ids = [x.strip() for x in scene_ids.replace(",", " ").split() if x.strip()]
        if mode == "assets" and not (scene_ids or paths):
            raise HTTPException(status_code=400, detail="补资料模式需要 scene_ids（或路径）")
        worker = _worker(request)
        created = skipped = 0
        note = "补资料（场景 id）" if mode == "assets" else "手动（场景 id）"
        path_note = "补资料（路径）" if mode == "assets" else "手动（路径）"
        if scene_ids:
            c, s = worker.enqueue_scene_ids([str(x) for x in scene_ids], content_type=ctype,
                                            kind="manual", note=note, forced=forced, mode=mode)
            created += c
            skipped += s
        if paths:
            c, s = worker.enqueue_paths([str(x) for x in paths], content_type=ctype,
                                        kind="manual", note=path_note, forced=forced, mode=mode)
            created += c
            skipped += s
        if not created and not skipped:
            raise HTTPException(status_code=400, detail="没有可入队的路径或场景 id")
        for path in paths[:5]:
            log.info("[scrape] 手动入队 %s%s", path, f"（mode={mode}）" if mode else "")
        return {"created": created, "skipped": skipped, "mode": mode}

    @router.get("/tasks/{task_id}/assets")
    async def task_assets(request: Request, task_id: int):
        """该任务场景的素材状态（列表行的徽标点开看详情时用）。"""
        settings, runtime = _guard(request)
        task = _store(request).get(task_id)
        if not task:
            raise HTTPException(status_code=404, detail="任务不存在")
        scene_id = str(task.get("scene_id") or "").strip()
        if not scene_id:
            raise HTTPException(status_code=400, detail="任务还没有定位到场景（没有 scene_id）")
        try:
            return await assets.inspect(runtime.stash, settings, scene_id)
        except Exception as exc:  # noqa: BLE001 —— Stash 出错不该 500
            raise HTTPException(status_code=502, detail=f"素材状态读取失败：{str(exc)[:200]}") from None

    @router.post("/assets/check")
    async def assets_check(request: Request):
        """批量素材检查：body `{scene_ids: [...]}`（最多 60 个，非数字忽略）。"""
        settings, runtime = _guard(request)
        try:
            payload = await request.json()
        except Exception:  # noqa: BLE001 —— 空 body 当没传
            payload = {}
        raw = payload.get("scene_ids") if isinstance(payload, dict) else None
        if isinstance(raw, str):
            raw = raw.replace(",", " ").split()
        ids: List[str] = []
        for item in raw or []:
            text = str(item).strip()
            if text.isdigit() and text not in ids:
                ids.append(text)
        if not ids:
            raise HTTPException(status_code=400, detail="缺少 scene_ids（数字场景 id 数组）")
        ids = ids[:MAX_CHECK_SCENES]
        items = await assets.inspect_many(runtime.stash, settings, ids)
        return {"items": items, "count": len(items), "limit": MAX_CHECK_SCENES}

    @router.post("/heal")
    async def heal(request: Request):
        """一键处理队列里的「高亮点」：素材有缺口的补资料 + 失败任务重试。

        body 可传 `{"dry_run": true}`：只回计划（哪些场景要补、几条失败要重试），
        不写台账。口径：

        - 素材：`done` / `skipped` 终态里已定位到场景的，逐条查雪碧图 / 预览 / ed2k，
          有缺口才排 `mode=assets` 任务（只补素材、不覆盖元数据）；已在队列里的按
          dedup 跳过（回 `duplicate_assets`）。
        - 失败：`failed` 一律普通重试（重跑完整刮削链），不顺带改强制标记。
        - 已刮过的 `skipped` 行**不做强制重刮**：它们本身没问题，硬重刮等于白跑一遍外网；
          真要重写，行内「强制重刮」还在。
        """
        settings, runtime = _guard(request)
        try:
            payload = await request.json()
        except Exception:  # noqa: BLE001 —— 空 body 当预览
            payload = {}
        dry_run = bool(payload.get("dry_run")) if isinstance(payload, dict) else False
        store = _store(request)
        worker = _worker(request)

        failed = store.failed_tasks(limit=MAX_HEAL_RETRY)
        retryable_skipped = store.skipped_retryable(limit=MAX_HEAL_RETRY)
        candidates = store.terminal_scene_ids(limit=MAX_HEAL_SCENES + 1)
        truncated = len(candidates) > MAX_HEAL_SCENES
        scene_ids = candidates[:MAX_HEAL_SCENES]

        missing: Dict[str, int] = {}
        sample: List[Dict[str, Any]] = []
        gaps: List[str] = []
        unchecked = 0
        inspected = await assets.inspect_many(runtime.stash, settings, scene_ids)
        for sid in scene_ids:
            info = inspected.get(sid) or {}
            if info.get("error"):
                unchecked += 1                # 单条查不到不判缺口（与列表徽标同口径）
                continue
            lacking = list(info.get("missing") or [])
            if not lacking:
                continue
            gaps.append(sid)
            for key in lacking:
                missing[key] = missing.get(key, 0) + 1
            if len(sample) < 10:
                sample.append({"scene_id": sid, "missing": lacking})

        result: Dict[str, Any] = {
            "dry_run": dry_run,
            "checked_scenes": len(scene_ids),
            "scenes_truncated": truncated,
            "unchecked_scenes": unchecked,
            "missing_scenes": len(gaps),
            "missing": missing,
            "failed_tasks": len(failed),
            "retryable_skipped": len(retryable_skipped),
            "sample": sample,
            "queued_assets": 0,
            "duplicate_assets": 0,
            "retried": 0,
            "retried_skipped": 0,
        }
        if dry_run:
            return result

        if gaps:
            created, skipped = worker.enqueue_scene_ids(
                gaps, kind="heal", note="一键补资料（队列高亮）", mode="assets")
            result["queued_assets"] = created
            result["duplicate_assets"] = skipped
        for task in failed:
            try:
                if store.retry(int(task["id"])) is not None:
                    result["retried"] += 1
            except ValueError as exc:
                log.info("[scrape] 一键处理跳过重试 task=%s：%s", task.get("id"), exc)
        # 指纹未命中 / 无指纹的跳过行：普通重试（不是强制重刮）；already_scraped 一律不动
        for task in retryable_skipped:
            try:
                if store.retry(int(task["id"])) is not None:
                    result["retried_skipped"] += 1
            except ValueError as exc:
                log.info("[scrape] 一键处理跳过重试 skipped task=%s：%s", task.get("id"), exc)
        log.info("[scrape] 一键处理：补资料入队 %d（重复 %d）、失败重试 %d、跳过重试 %d、缺口场景 %d",
                 result["queued_assets"], result["duplicate_assets"],
                 result["retried"], result["retried_skipped"], result["missing_scenes"])
        return result

    @router.post("/tasks/{task_id}/retry")
    async def retry(request: Request, task_id: int):
        """重试一个终态任务。

        body `{"forced": true}` = 强制重刮（绕过「已刮过」判据）；不传则保持原来的
        强制标记。只接受终态任务：对正在跑的任务重排会跟 worker 抢同一条。
        """
        _guard(request)
        store = _store(request)
        task = store.get(task_id)
        if not task:
            raise HTTPException(status_code=404, detail="任务不存在")
        if task["state"] not in FINAL_STATES:
            raise HTTPException(status_code=409, detail="任务还在队列里 / 正在跑，不能重试")
        try:
            payload = await request.json()
        except Exception:  # noqa: BLE001 —— 空 body 也算合法
            payload = {}
        forced = payload.get("forced") if isinstance(payload, dict) else None
        try:
            return store.retry(task_id, forced=None if forced is None else bool(forced))
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @router.post("/tasks/batch")
    async def batch(request: Request):
        """批量动作：`{"ids": [...], "action": "retry"|"force"|"skip"}`。

        非终态的 id 一律忽略（`ignored`），调用方不用自己筛。
        """
        _guard(request)
        payload = await request.json()
        if not isinstance(payload, dict):
            raise HTTPException(status_code=400, detail="expect json object")
        action = str(payload.get("action") or "")
        if action not in ("retry", "force", "skip"):
            raise HTTPException(status_code=400, detail=f"未知动作：{action or '（空）'}")
        try:
            ids = [int(x) for x in (payload.get("ids") or [])]
        except (TypeError, ValueError):
            raise HTTPException(status_code=400, detail="ids 必须是整数数组") from None
        store = _store(request)
        updated = ignored = 0
        for tid in ids:
            task = store.get(tid)
            if not task or task["state"] not in FINAL_STATES:
                ignored += 1
                continue
            try:
                if action == "skip":
                    store.skip(tid, "手动跳过")
                elif action == "force":
                    store.retry(tid, forced=True)
                else:
                    store.retry(tid)
            except ValueError as exc:
                log.info("[scrape] 批量 %s 跳过 task=%s：%s", action, tid, exc)
                ignored += 1
                continue
            updated += 1
        return {"updated": updated, "ignored": ignored}

    @router.post("/tasks/{task_id}/skip")
    async def skip(request: Request, task_id: int):
        _guard(request)
        store = _store(request)
        task = store.get(task_id)
        if not task:
            raise HTTPException(status_code=404, detail="任务不存在")
        if task["state"] not in FINAL_STATES:
            raise HTTPException(status_code=409, detail="任务还在进行中，不能标记跳过")
        try:
            task = store.skip(task_id)
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        if not task:
            raise HTTPException(status_code=404, detail="任务不存在")
        return task

    @router.post("/clear-finished")
    async def clear_finished(request: Request):
        """清理台账。body 可传 `{"states": ["done"]}`；不传则清 done + skipped（失败留着）。"""
        _guard(request)
        try:
            payload = await request.json()
        except Exception:  # noqa: BLE001 —— 空 body = 默认口径
            payload = {}
        states = payload.get("states") if isinstance(payload, dict) else None
        if states is not None and not isinstance(states, list):
            raise HTTPException(status_code=400, detail="states 必须是数组")
        try:
            removed = _store(request).clear_finished(states or DEFAULT_CLEAR_STATES)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from None
        return {"removed": removed}

    @router.post("/pause")
    async def pause(request: Request):
        _guard(request)
        _worker(request).pause()
        return {"paused": True}

    @router.post("/resume")
    async def resume(request: Request):
        _guard(request)
        _worker(request).resume()
        return {"paused": False}

    # ---------------------------------------------------------------- 源配置
    @router.get("/config")
    async def get_config(request: Request):
        settings, _runtime = _guard(request)
        return {
            "routes": load_routes(settings),
            "sources": [s.__dict__ for s in load_sources(settings)],
            "watch_dirs": settings.get("SCRAPE_WATCH_DIRS") or [],
            "min_size_mb": int(settings.get("SCRAPE_MIN_SIZE_MB") or 100),
            "backfill_limit": int(settings.get("SCRAPE_BACKFILL_LIMIT") or 200),
        }

    @router.put("/config")
    async def put_config(request: Request):
        settings, _runtime = _guard(request)
        payload = await request.json()
        if not isinstance(payload, dict):
            raise HTTPException(status_code=400, detail="expect json object")
        patch: Dict[str, Any] = {}
        try:
            if "sources" in payload:
                patch["SCRAPE_SOURCES"] = payload["sources"]
            if "routes" in payload:
                patch["SCRAPE_ROUTES"] = payload["routes"]
            if "watch_dirs" in payload:
                patch["SCRAPE_WATCH_DIRS"] = payload["watch_dirs"]
            routes = validate_routes(patch.get("SCRAPE_ROUTES", load_routes(settings)))
            sources = validate_sources(patch.get("SCRAPE_SOURCES",
                                                [s.__dict__ for s in load_sources(settings)]))
            cross_check(routes, sources)
            patch["SCRAPE_ROUTES"] = routes
            patch["SCRAPE_SOURCES"] = sources
            if "SCRAPE_WATCH_DIRS" in patch:
                patch["SCRAPE_WATCH_DIRS"] = validate_watch_dirs(patch["SCRAPE_WATCH_DIRS"])
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        touched = settings.update(patch)
        invalidate_boxes()
        try:
            from . import assets as scrape_assets
            scrape_assets.clear_cache()
        except Exception:  # noqa: BLE001
            pass
        return {"ok": True, "restart_required": touched,
                "routes": routes, "sources": sources}

    @router.post("/sources/probe")
    async def probe_sources(request: Request):
        settings, runtime = _guard(request)
        boxes = await stash_boxes(runtime.stash, force=True)
        proxy = str(settings.get("SCRAPE_PROXY") or "").strip()
        rows = []
        async with httpx.AsyncClient(timeout=httpx.Timeout(20.0, connect=10.0),
                                     proxy=proxy or None, verify=False,
                                     follow_redirects=True) as client:
            for src in load_sources(settings):
                key = boxes.get(src.normalized, "")
                row = {"id": src.id, "name": src.name, "endpoint": src.endpoint,
                       "key_ready": bool(key)}
                if not key:
                    row.update({"ok": False, "error": "Stash 里没有这个端点的 key", "ms": 0})
                    rows.append(row)
                    continue
                started = asyncio.get_event_loop().time()
                try:
                    resp = await client.post(src.endpoint, json={"query": "{ __typename }"},
                                             headers={"ApiKey": key})
                    ok = resp.status_code == 200 and "data" in (resp.json() or {})
                    row.update({"ok": ok, "ms": int((asyncio.get_event_loop().time() - started) * 1000),
                                "error": "" if ok else f"HTTP {resp.status_code}"})
                except Exception as exc:  # noqa: BLE001
                    row.update({"ok": False, "ms": int((asyncio.get_event_loop().time() - started) * 1000),
                                "error": str(exc)[:200]})
                rows.append(row)
        return {"sources": rows}

    # ---------------------------------------------------------------- 补刮
    @router.get("/backfill/preview")
    async def backfill_preview(request: Request, path: str = "", only_unscraped: int = 1,
                               limit: int = 0):
        settings, runtime = _guard(request)
        raw = str(path or "").strip()
        if not raw:
            raise HTTPException(status_code=400, detail="缺少 path")
        stash_path = to_stash_path(settings, raw)
        cap = int(limit or settings.get("SCRAPE_BACKFILL_LIMIT") or 200)
        cap = max(1, min(2000, cap))
        total, rows = await box.scenes_by_path_prefix(
            runtime.stash, stash_path, only_unscraped=bool(only_unscraped), limit=cap)
        return {"stash_path": stash_path, "total": total, "limit": cap,
                "sample": rows[:10], "count": len(rows)}

    @router.post("/backfill")
    async def backfill(request: Request):
        settings, runtime = _guard(request)
        payload = await request.json()
        if not isinstance(payload, dict):
            raise HTTPException(status_code=400, detail="expect json object")
        mode = str(payload.get("mode") or "")
        if mode not in MODES:
            raise HTTPException(status_code=400,
                                detail=f"未知模式：{mode}（可选 {', '.join(m or '默认' for m in MODES)}）")
        ctype = str(payload.get("content_type") or "")
        if ctype and ctype not in CONTENT_TYPES:
            raise HTTPException(status_code=400, detail=f"未知内容类型：{ctype}")
        # 补资料可以直接给 scene id 列表（不重新扫目录）
        given = payload.get("scene_ids") or []
        if isinstance(given, str):
            given = [x.strip() for x in given.replace(",", " ").split() if x.strip()]
        if given:
            ids = [str(x) for x in given]
            created, skipped = _worker(request).enqueue_scene_ids(
                ids, content_type=ctype, kind="backfill",
                note=("补资料（场景 id）" if mode == "assets" else "补刮（场景 id）"),
                forced=bool(payload.get("forced")), mode=mode)
            return {"created": created, "skipped": skipped, "total": len(ids),
                    "stash_path": "", "mode": mode,
                    "content_type": type_label(ctype or "western")}
        raw = str(payload.get("path") or "").strip()
        if not raw:
            raise HTTPException(status_code=400, detail="缺少 path（或 scene_ids）")
        stash_path = to_stash_path(settings, raw)
        cap = int(payload.get("limit") or settings.get("SCRAPE_BACKFILL_LIMIT") or 200)
        cap = max(1, min(2000, cap))
        total, rows = await box.scenes_by_path_prefix(
            runtime.stash, stash_path, only_unscraped=bool(payload.get("only_unscraped", True)),
            limit=cap)
        if not rows:
            return {"created": 0, "skipped": 0, "total": total, "stash_path": stash_path,
                    "mode": mode}
        created, skipped = _worker(request).enqueue_scene_ids(
            [r["id"] for r in rows], content_type=ctype, kind="backfill",
            source=stash_path, note=f"补刮 {stash_path}", forced=bool(payload.get("forced")),
            mode=mode)
        return {"created": created, "skipped": skipped, "total": total,
                "stash_path": stash_path, "mode": mode,
                "content_type": type_label(ctype or "western")}

    # ---------------------------------------------------------------- 通知
    @router.post("/notify/test")
    async def notify_test(request: Request):
        settings, _runtime = _guard(request)
        return await notify.send_test(settings)

    return router
