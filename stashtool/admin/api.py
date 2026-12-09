"""管理 API（`/admin/api/**`）。

- 配置读写走 schema 校验；password 字段默认打码，`reveal=1` 才给明文。
- 所有危险动作写一条 `admin audit` 日志。
"""
from __future__ import annotations

import json
import logging
import os
import time

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse, Response

from .. import __version__
from ..emby.auth import check_admin
from ..emby import bridge_store, custom_store
from ..emby.router import _IMAGE_CACHE, libraries
from ..settings import GROUPS, Settings

log = logging.getLogger("stashtool.admin")

# 功能清单 = 核心对「这个工具能做什么」的唯一声明。
# 与前端的关系走契约：status=ready 的项必须给出 `route`（前端 routes.meta.js 里的路由 name），
# 门禁 scripts/check_ui_coverage.py 会双向校验。
FEATURES = [
    {"id": "emby-gateway", "name": "Emby 网关", "status": "ready", "route": "gateway"},
    {"id": "diagnostics", "name": "诊断", "status": "ready", "route": "diagnostics"},
]


def build_admin_router() -> APIRouter:
    router = APIRouter(prefix="/admin/api")

    def _guard(request: Request) -> Settings:
        settings = request.app.state.settings
        check_admin(request, settings)
        return settings

    @router.get("/status")
    async def status(request: Request):
        settings = _guard(request)
        stash = request.app.state.stash
        version = await stash.version()
        stats = {}
        if version:
            try:
                stats = await stash.stats()
            except Exception as exc:  # 连不上不该让状态页挂掉
                log.warning("stats failed: %s", exc)
        return {
            "app": "stashtool",
            "version": __version__,
            "uptime_seconds": int(time.time() - request.app.state.started_at),
            "config_path": settings.path,
            "stash": {"url": settings.get("STASH_URL"), "version": version,
                      "connected": bool(version), "stats": stats},
            "emby": {"version": settings.get("EMBY_REPORTED_VERSION"),
                     "server_name": settings.get("SERVER_NAME"),
                     "token_set": bool(settings.get("ACCESS_TOKEN"))},
            # 公共模式下管理界面要遮蔽统计与库名（前端展示层用）
            "public_mode": bool(settings.get("PUBLIC_MODE")),
            "counters": {"image_cache_entries": len(_IMAGE_CACHE)},
            "features": FEATURES,
        }

    @router.get("/settings/schema")
    async def schema(request: Request):
        _guard(request)
        return Settings.schema()

    @router.get("/settings")
    async def get_settings(request: Request):
        settings = _guard(request)
        reveal = request.query_params.get("reveal") in {"1", "true"}
        data = settings.as_dict(include_secrets=reveal)
        # 被环境变量覆盖的键：前端可据此把字段标成只读，避免「改了不生效」
        data["locked_by_env"] = settings.env_locked_keys()
        return data

    @router.patch("/settings")
    async def patch_settings(request: Request):
        settings = _guard(request)
        try:
            patch = await request.json()
        except Exception:
            raise HTTPException(status_code=400, detail="expect json object")
        if not isinstance(patch, dict):
            raise HTTPException(status_code=400, detail="expect json object")
        locked = settings.env_locked_keys(patch.keys())
        if locked:
            # 不写盘：避免留下「已保存但永远读不到」的配置值
            raise HTTPException(
                status_code=409,
                detail=("以下配置由环境变量提供，优先级高于 config.json，"
                        "在管理界面修改不会生效：%s。请在 compose / .env 中修改，"
                        "或移除对应环境变量后再用管理界面配置。" % "、".join(locked)),
            )
        try:
            touched = settings.update(patch)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        restart = sorted(k for k, v in touched.items() if v)
        log.info("admin settings update: %s (restart: %s)", sorted(touched), restart)
        return {"ok": True, "restart_required": restart,
                "settings": settings.as_dict(include_secrets=False)}

    @router.post("/actions/test-stash")
    async def test_stash(request: Request):
        settings = _guard(request)
        stash = request.app.state.stash
        try:
            version = await stash.version()
            stats = await stash.stats() if version else {}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}
        return {"ok": bool(version), "version": version, "stats": stats,
                "url": settings.get("STASH_URL")}

    @router.post("/actions/clear-image-cache")
    async def clear_image_cache(request: Request):
        _guard(request)
        cleared = len(_IMAGE_CACHE)
        _IMAGE_CACHE.clear()
        log.info("admin cleared image cache (%d entries)", cleared)
        return {"ok": True, "cleared": cleared}

    # ---------------------------------------------------------------- 注入脚本
    @router.get("/scripts")
    async def scripts_get(request: Request):
        """自定义 CSS/JS 条目（与 /Plugins/{id}/Configuration 同一份存储）。"""
        settings = _guard(request)
        return custom_store.load(settings.config_dir)

    @router.put("/scripts")
    async def scripts_put(request: Request):
        """整体替换存储（网页端编辑器保存用）。"""
        settings = _guard(request)
        try:
            body = await request.json()
        except Exception:
            raise HTTPException(status_code=400, detail="expect json object")
        if not isinstance(body, dict):
            raise HTTPException(status_code=400, detail="expect json object")
        saved = custom_store.save(settings.config_dir, body)
        log.info("admin scripts saved: %d js / %d css",
                 len(saved["customjs"]), len(saved["customcss"]))
        return {"ok": True, **saved}

    # ---------------------------------------------------------------- 数据桥
    @router.get("/bridges")
    async def bridges_get(request: Request):
        """一体化数据桥配置；旧连接参数只在首次读取时自动导入。"""
        settings = _guard(request)
        bridge_store.ensure(settings)
        reveal = request.query_params.get("reveal") in {"1", "true"}
        return {"bridges": bridge_store.load(settings.config_dir, mask=not reveal)}

    @router.put("/bridges")
    async def bridges_put(request: Request):
        settings = _guard(request)
        bridge_store.ensure(settings)
        try:
            body = await request.json()
        except Exception:
            raise HTTPException(status_code=400, detail="expect json object")
        saved = bridge_store.save(settings.config_dir, body)
        log.info("admin bridges saved: %s", [b.get("id") for b in saved])
        return {"ok": True, "bridges": bridge_store.masked(saved)}

    # ---------------------------------------------------------------- 库封面
    @router.get("/covers")
    async def covers_list(request: Request):
        settings = _guard(request)
        from ..emby import cover_gen, library_cards

        local_dir = library_cards._local_covers_dir(settings)
        shared_dir = library_cards._config_covers_dir(settings)

        def _scan(directory: str) -> list:
            out = []
            if os.path.isdir(directory):
                for name in sorted(os.listdir(directory)):
                    if not name.lower().endswith(".png"):
                        continue
                    path = os.path.join(directory, name)
                    try:
                        out.append({"id": name[:-4], "size": os.path.getsize(path),
                                    "mtime": int(os.path.getmtime(path))})
                    except OSError:
                        continue
            return out

        rows = []
        stash = request.app.state.stash
        for lib in libraries(settings):
            lib_id = str(lib.get("id") or "")
            if not lib_id:
                continue
            path = library_cards.cover_path(settings, lib_id)
            source = ""
            if path:
                source = "local" if path.startswith(local_dir) else "shared"
            subtitle = await library_cards.subtitle_info(stash, settings, lib_id)
            rows.append({
                "id": lib_id, "name": lib.get("name") or lib_id,
                "has_cover": bool(path), "source": source,
                "size": os.path.getsize(path) if path else 0,
                "mtime": int(os.path.getmtime(path)) if path else 0,
                "preview": f"/admin/api/covers/{lib_id}/preview?t={int(time.time())}",
                **subtitle,
            })
        return {"dir": shared_dir, "local_dir": local_dir,
                "files": _scan(local_dir) + _scan(shared_dir),
                "libraries": rows,
                "ffmpeg": cover_gen.ffmpeg_available(),
                "renderer": "animated_4 · 320x180 · 8s/24fps · APNG 128 色 bayer",
                "cached": len(library_cards._CARD_CACHE)}

    @router.get("/covers/{item_id}/preview")
    async def covers_preview(item_id: str, request: Request):
        """管理界面预览：直接回现存封面字节（没有就 404，不触发生成）。"""
        settings = _guard(request)
        from ..emby import library_cards

        path = library_cards.cover_path(settings, item_id)
        if not path:
            raise HTTPException(status_code=404, detail="no cover")
        with open(path, "rb") as fh:
            body = fh.read()
        ctype = "image/apng" if body[:8].startswith(b"\x89PNG") else "image/png"
        return Response(content=body, media_type=ctype,
                        headers={"Cache-Control": "no-cache"})

    @router.post("/covers/refresh")
    async def covers_refresh(request: Request):
        """丢掉内存里的封面缓存（预生成文件换了以后立刻生效）。"""
        _guard(request)
        from ..emby import library_cards
        cleared = len(library_cards._CARD_CACHE)
        library_cards._CARD_CACHE.clear()
        log.info("admin cleared library card cache (%d entries)", cleared)
        return {"ok": True, "cleared": cleared}

    @router.post("/covers/generate")
    async def covers_generate(request: Request):
        """生成库封面（涵盖 = 全部；`{"id": "stash-scenes"}` = 单个）。

        参数与 sjp 离线生成器一致，生成结果落 `{config}/covers-local/{id}.png`
        （共享目录 covers 是 sjp cron 的产物，只读）。
        """
        settings = _guard(request)
        from ..emby import library_cards

        try:
            body = await request.json()
        except Exception:
            body = {}
        if not isinstance(body, dict):
            body = {}
        target = str(body.get("id") or "").strip()
        ids = [target] if target else [str(lib.get("id")) for lib in libraries(settings)
                                       if lib.get("id")]
        results = []
        for lib_id in ids:
            started = time.time()
            try:
                data = await library_cards.generate_cover_for(request, lib_id)
            except Exception as exc:  # noqa: BLE001 —— 单个库失败不打断整批
                results.append({"id": lib_id, "ok": False, "error": str(exc)[:200]})
                continue
            if not data:
                results.append({"id": lib_id, "ok": False,
                                "error": "素材不足（有效截图 < 2 张）"})
                continue
            path = library_cards.save_cover(settings, lib_id, data)
            library_cards._CARD_CACHE.pop(lib_id, None)
            results.append({"id": lib_id, "ok": bool(path), "size": len(data),
                            "seconds": round(time.time() - started, 1),
                            "path": path or ""})
        ok = sum(1 for r in results if r.get("ok"))
        log.info("admin generate covers: %s/%s ok", ok, len(results))
        return {"ok": ok > 0, "done": ok, "total": len(results), "results": results}

    @router.get("/backup")
    async def backup(request: Request):
        """导出配置与数据桥（含密钥）为 JSON 附件 —— 换机器/回滚用。"""
        settings = _guard(request)
        bridge_store.ensure(settings)
        payload = {
            "app": "stashtool",
            "version": __version__,
            "exported_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
            "settings": settings.as_dict(include_secrets=True),
            "bridges": bridge_store.load(settings.config_dir),
        }
        body = json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8")
        name = "stashtool-backup-%s.json" % time.strftime("%Y%m%d-%H%M%S")
        log.info("admin backup exported (%d bytes)", len(body))
        return Response(content=body, media_type="application/json",
                        headers={"Content-Disposition": f'attachment; filename="{name}"'})

    @router.post("/restore")
    async def restore(request: Request):
        """恢复备份中的 settings，并在带有 bridges 时整体恢复数据桥。"""
        settings = _guard(request)
        try:
            body = await request.json()
        except Exception:
            raise HTTPException(status_code=400, detail="expect json object")
        if not isinstance(body, dict):
            raise HTTPException(status_code=400, detail="expect json object")
        has_bridges = "bridges" in body
        bridge_rows = body.get("bridges")
        if has_bridges and not isinstance(bridge_rows, list):
            raise HTTPException(status_code=400, detail="bridges: expect list")
        patch_data = (body.get("settings") if "settings" in body else
                      {k: v for k, v in body.items() if k != "bridges"})
        if not isinstance(patch_data, dict):
            raise HTTPException(status_code=400, detail="expect json object")
        locked = settings.env_locked_keys(patch_data.keys())
        if locked:
            # 恢复文件里若带了被环境变量覆盖的键，跳过而不是静默写入无效值
            patch_data = {k: v for k, v in patch_data.items() if k not in locked}
            log.info("admin config restore skipped env-locked keys: %s", locked)
        try:
            touched = settings.update(patch_data)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        saved_bridges = (bridge_store.save(settings.config_dir, {"bridges": bridge_rows})
                         if has_bridges else None)
        restart = sorted(k for k, v in touched.items() if v)
        log.info("admin config restored: %d keys / %s bridges (restart: %s)",
                 len(touched), len(saved_bridges) if saved_bridges is not None else "unchanged",
                 restart)
        result = {"ok": True, "restored": len(touched), "restart_required": restart,
                  "skipped_env_locked": locked,
                  "settings": settings.as_dict(include_secrets=False)}
        if saved_bridges is not None:
            result["bridges_restored"] = len(saved_bridges)
        return result

    @router.get("/logs")
    async def logs(request: Request, lines: int = 200):
        _guard(request)
        settings = request.app.state.settings
        path = os.path.join(settings.config_dir, "logs", "stashtool.log")
        if not os.path.exists(path):
            return {"path": path, "lines": []}
        with open(path, "r", encoding="utf-8", errors="replace") as fh:
            tail = fh.readlines()[-max(1, min(lines, 5000)):]
        return {"path": path, "lines": [ln.rstrip("\n") for ln in tail]}

    @router.get("/libraries")
    async def libraries_now(request: Request):
        settings = _guard(request)
        # ?all=1：连公共模式藏起来的库一起回（公共模式页要能取消隐藏）
        reveal = request.query_params.get("all") in {"1", "true"}
        items = libraries(settings, include_hidden=reveal)
        return {"items": items, "total": len(items)}

    @router.get("/library-catalog")
    async def library_catalog(request: Request):
        """可选的媒体库全集（排序编辑器用）：内建 + 自定义库。"""
        settings = _guard(request)
        catalog = [
            {"id": "stash-scenes", "name": "场景", "kind": "builtin"},
            {"id": "stash-performers", "name": "演员", "kind": "builtin"},
            {"id": "stash-studios", "name": "工作室", "kind": "builtin"},
            {"id": "stash-groups", "name": "合集", "kind": "builtin"},
        ]
        for lib in settings.get("CUSTOM_LIBRARIES") or []:
            if isinstance(lib, dict) and lib.get("id"):
                catalog.append({"id": lib["id"], "name": lib.get("name") or lib["id"],
                                "kind": "custom"})
        order = settings.get("LIBRARY_ORDER") or []
        return {"items": catalog, "order": order}

    @router.get("/tags")
    async def tags_search(request: Request, q: str = "", limit: int = 20):
        """标签名联想（公共模式屏蔽标签用）：按名称模糊搜，带影片数。"""
        _guard(request)
        stash = request.app.state.stash
        try:
            size = max(1, min(50, int(limit)))
        except (TypeError, ValueError):
            size = 20
        data = await stash.query(
            "query($f: FindFilterType) { findTags(filter: $f) {"
            " tags { id name scene_count } } }",
            {"f": {"q": q, "per_page": size, "sort": "scenes_count", "direction": "DESC"}})
        items = [
            {"name": t.get("name") or "", "id": t.get("id"),
             "scene_count": int(t.get("scene_count") or 0)}
            for t in ((data.get("findTags") or {}).get("tags") or [])
        ]
        return {"items": items, "total": len(items)}

    @router.get("/public-ban")
    async def public_ban(request: Request):
        """公共模式屏蔽标签的实时状态（标签 → 影片数、未找到的标签名）。"""
        settings = _guard(request)
        stash = request.app.state.stash
        from ..emby import public_filter

        names = public_filter.ban_names(settings, active_only=False)
        if names:
            await public_filter.ensure(
                settings, stash, names=names,
                force=request.query_params.get("refresh") in {"1", "true"})
        state = public_filter.snapshot()
        return {"enabled": bool(settings.get("PUBLIC_MODE")),
                "tags": list(names),            # 配置里的标签名（不管模式开关）
                "hide_no_image": public_filter.hide_no_image(settings, active_only=False),
                "resolved": state["tags"],      # Stash 侧解析结果（名字/id/影片数）
                "missing": state["missing"],
                "scene_count": state["scene_count"],
                "resolved_at": state["resolved_at"]}

    @router.post("/diagnostics/run")
    async def diagnostics_run(request: Request):
        """端点体检：直接走内部逻辑（不经 HTTP），只回答「现在能不能用」。"""
        settings = _guard(request)
        stash = request.app.state.stash
        checks = []

        try:
            version = await stash.version()
            checks.append({"name": "Stash 连通", "ok": bool(version), "detail": version or ""})
        except Exception as exc:
            checks.append({"name": "Stash 连通", "ok": False, "detail": str(exc)})

        try:
            data = await stash.query("{ findScenes(filter: {per_page: 1}) { count } }")
            count = int((data.get("findScenes") or {}).get("count") or 0)
            checks.append({"name": "场景查询", "ok": count > 0, "detail": f"{count} 个场景"})
        except Exception as exc:
            checks.append({"name": "场景查询", "ok": False, "detail": str(exc)})

        try:
            data = await stash.query(
                "{ findScenes(filter: {per_page: 1, sort: \"created_at\", direction: DESC}) "
                "{ scenes { id } } }")
            first = ((data.get("findScenes") or {}).get("scenes") or [{}])[0]
            sid = first.get("id")
            image = await stash.fetch_image(f"/scene/{sid}/screenshot") if sid else None
            checks.append({"name": "图片取回", "ok": bool(image),
                           "detail": f"scene {sid}" if image else "拿不到截图"})
        except Exception as exc:
            checks.append({"name": "图片取回", "ok": False, "detail": str(exc)})

        checks.append({"name": "客户端 Token", "ok": bool(settings.get("ACCESS_TOKEN")),
                       "detail": "已设置"})
        checks.append({"name": "客户端账号", "ok": bool(settings.get("SJS_USER")),
                       "detail": str(settings.get("SJS_USER") or "未设置")})
        return {"ok": all(c["ok"] for c in checks), "checks": checks}

    return router
