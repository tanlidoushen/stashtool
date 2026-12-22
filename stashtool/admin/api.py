"""管理 API（`/admin/api/**`）。

- 配置读写走 schema 校验；password 字段默认打码，`reveal=1` 才给明文。
- 所有危险动作写一条 `admin audit` 日志。
"""
from __future__ import annotations

import json
import logging
import os
import time
from typing import Any, Dict

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse, Response

from .. import __version__
from .. import library_filters, library_paths
from ..emby.auth import check_admin
from ..emby import bridge_store, custom_store
from ..emby.router import _IMAGE_CACHE, _filter_resolver, libraries
from ..settings import GROUPS, Settings

log = logging.getLogger("stashtool.admin")


def _apply_settings_update(settings: Settings, patch: Dict[str, Any], *, tag: str) -> Dict[str, Any]:
    """落盘配置并处理共用的后效（刮削缓存失效）；patch 与 restore 走同一条路。"""
    touched = settings.update(patch)
    if any(str(k).startswith("SCRAPE_") for k in patch):
        try:
            from ..scrape import settings_changed
            settings_changed(settings, patch.keys())
        except Exception:  # noqa: BLE001 —— 失效缓存失败不该让保存报错
            log.warning("admin %s: scrape 缓存失效失败", tag, exc_info=True)
    return touched


async def _saved_filter_count(stash, mode: str, filter_dict: Dict[str, Any],
                              samples: int = 0) -> Dict[str, Any]:
    """自定义库筛选条件 → 实时命中数（+样例名）。同时充当「条件是否被 Stash 接受」的闸门。

    翻译由 `library_filters.to_graphql` 做，**必须带解析回调**：老配置和手填的标签/演员
    只有名字没有 id，不解析就会被翻成 `tags: {value: []}`，而 Stash 对空 id 列表等于
    「不过滤」——试算会显示整个库的条数（曾经踩过：命中数永远是 28109）。
    """
    spec = library_filters.MODES[mode]
    try:
        translated = await library_filters.to_graphql(
            filter_dict, mode, _filter_resolver(stash))
    except ValueError as exc:
        return {"count": None, "samples": [], "translated": {}, "error": str(exc)}
    size = max(1, int(samples or 1))
    # Scene 没有 name 字段（用 title），其余实体都是 name
    name_field = "title" if mode == "scenes" else "name"
    args = "filter: {per_page: %d}" % size
    decl = ""
    variables: Dict[str, Any] = {}
    if translated:
        args = f"{spec['filter_arg']}: $flt, " + args
        decl = f"($flt: {spec['filter_var']})"
        variables["flt"] = translated
    try:
        data = await stash.query(
            f"query{decl} {{ {spec['finder']}({args}) {{ count "
            f"{spec['plural']} {{ id {name_field} }} }} }}", variables)
    except Exception as exc:  # noqa: BLE001 —— 条件不合法时把 Stash 的原话带回去
        return {"count": None, "samples": [], "translated": translated, "error": str(exc)}
    payload = (data or {}).get(spec["finder"]) or {}
    return {"count": int(payload.get("count") or 0),
            "samples": [row.get(name_field) or str(row.get("id"))
                        for row in payload.get(spec["plural"]) or []],
            "translated": translated,
            "error": ""}

# 功能清单 = 核心对「这个工具能做什么」的唯一声明。
# 与前端的关系走契约：status=ready 的项必须给出 `route`（前端 routes.meta.js 里的路由 name），
# 门禁 scripts/check_ui_coverage.py 会双向校验。
FEATURES = [
    {"id": "emby-gateway", "name": "Emby 网关", "status": "ready", "route": "gateway"},
    {"id": "stashdb", "name": "StashDB 浏览", "status": "ready", "route": "stashdb"},
    {"id": "downloads", "name": "下载管理", "status": "ready", "route": "downloads"},
    {"id": "scrape", "name": "文件刮削", "status": "ready", "route": "scrape"},
    {"id": "diagnostics", "name": "诊断", "status": "ready", "route": "diagnostics"},
    {"id": "stream-link", "name": "直链加速", "status": "ready", "route": "stream-link"},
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
            touched = _apply_settings_update(settings, patch, tag="settings")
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
            touched = _apply_settings_update(settings, patch_data, tag="restore")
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
                                "kind": "custom", "mode": library_filters.mode_of(lib)})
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

    @router.get("/library-paths/suggest")
    async def library_path_suggest(request: Request, q: str = "", limit: int = 30):
        """路径联想（自定义库「按文件路径」用）：返回已输入目录的直接子目录。

        目录从 **Stash 场景的 `files[].path`** 反推（`scene_filter.path INCLUDES`
        由 Stash 侧过滤，不在本地扫全库）：`findFolders` 里存的是文件夹表，
        旧挂载点（`/netdisk/CloudDrive/p115dav/…`）的残留条目会让联想给出
        根本没有影片的路径，所以以场景路径为准。
        """
        _guard(request)
        stash = request.app.state.stash
        from ..emby.util import folder_tree

        try:
            size = max(1, min(100, int(limit)))
        except (TypeError, ValueError):
            size = 30
        prefix = (q or "").strip()
        if not prefix.startswith("/") or len(prefix) < 2:
            # 没输入到绝对路径就先不联想：空库全量目录既慢又没法挑
            return {"items": [], "total": 0, "prefix": prefix}
        prefix = prefix.rstrip("/")
        try:
            rows = await folder_tree.scan(stash, f"admin:suggest:{prefix}", path_prefix=prefix)
        except Exception as exc:  # noqa: BLE001 —— 联想失败不该让表单报错
            log.debug("path suggest scan failed: %s", exc)
            return {"items": [], "total": 0, "prefix": prefix}
        rows = [(sid, path) for sid, path in rows
                if path == prefix or path.startswith(prefix + "/")]
        counts: dict = {}
        seen: dict = {}   # 同一场景多文件只算一部
        for sid, path in rows:
            rel = path[len(prefix):].lstrip("/")
            head, sep, _tail = rel.partition("/")
            target = prefix + "/" + head if sep else prefix
            bucket = seen.setdefault(target, set())
            if sid in bucket:
                continue
            bucket.add(sid)
            counts[target] = counts.get(target, 0) + 1
        items = [{"path": path, "count": count} for path, count in counts.items()]
        items.sort(key=lambda item: item["path"])
        return {"items": items[:size], "total": len(items), "prefix": prefix}

    @router.get("/library-path/preview")
    async def library_path_preview(request: Request, paths: str = ""):
        """按文件路径圈库前的试算：命中多少部影片 + 一条示例路径。"""
        _guard(request)
        stash = request.app.state.stash
        try:
            criterion = library_paths.criterion(paths)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        if not criterion:
            return {"count": 0, "sample": "", "regex": ""}
        pattern = criterion["path"]["value"]
        query = ("query($pathre: String!) { findScenes("
                 "scene_filter: {path: {value: $pathre, modifier: MATCHES_REGEX}},"
                 ' filter: {per_page: 1, sort: "created_at", direction: DESC})'
                 " { count scenes { id files { path } } } }")
        try:
            data = await stash.query(query, {"pathre": pattern})
        except Exception as exc:  # noqa: BLE001 —— 试算失败要能读出原因
            raise HTTPException(status_code=502, detail=f"Stash 查询失败：{exc}") from exc
        payload = data.get("findScenes") or {}
        sample = ""
        for scene in payload.get("scenes") or []:
            for f in scene.get("files") or []:
                sample = str(f.get("path") or "")
                if sample:
                    break
            if sample:
                break
        return {"count": int(payload.get("count") or 0), "sample": sample,
                "regex": pattern}

    @router.get("/saved-filters")
    async def saved_filters(request: Request, counts: str = ""):
        """Stash 的「已保存筛选器」清单（自定义库一键导入的数据源）。

        每个条目带上我们这边的映射：`library_mode` 为 None 表示这种 FilterMode
        没有对应的 Emby 库形态（图片/图库/标记/标签），导入时会被跳过；
        `imported` 列出已经由它生成的媒体库，`count` 是实时命中数（同时充当
        条件校验：翻译不过去或被 Stash 拒绝时给 `error`，而不是静默导入一个空库）。
        """
        settings = _guard(request)
        stash = request.app.state.stash
        want_counts = str(counts).lower() in {"1", "true", "yes"}
        try:
            data = await stash.query(
                "{ findSavedFilters { id name mode find_filter { q page per_page sort direction }"
                " object_filter ui_options } }")
        except Exception as exc:  # noqa: BLE001 —— 连不上 Stash 也要给出可读原因
            raise HTTPException(status_code=502, detail=f"读取 Stash 已保存筛选器失败：{exc}") from exc
        existing: dict = {}
        for lib in settings.get("CUSTOM_LIBRARIES") or []:
            if isinstance(lib, dict) and lib.get("source"):
                existing.setdefault(str(lib["source"]), []).append(
                    {"id": lib.get("id"), "name": lib.get("name")})
        rows = []
        for raw in (data.get("findSavedFilters") or []):
            stash_mode = str(raw.get("mode") or "").upper()
            mode = library_filters.STASH_MODE_TO_MODE.get(stash_mode)
            find = raw.get("find_filter") or {}
            try:
                library_filter = library_filters.normalise(raw.get("object_filter") or {})
            except ValueError as exc:
                library_filter = {}
                rows.append({"id": raw.get("id"), "name": raw.get("name"),
                             "mode": stash_mode, "library_mode": mode,
                             "supported": False, "reason": str(exc),
                             "filter": {}, "find": {}, "summary": [],
                             "imported": existing.get(str(raw.get("id")), []),
                             "sort_only": False, "count": None})
                continue
            entry = {
                "id": raw.get("id"),
                "name": raw.get("name"),
                "mode": stash_mode,
                "library_mode": mode,
                "supported": bool(mode),
                "reason": "" if mode else f"{stash_mode} 筛选器没有对应的 Emby 媒体库形态",
                "filter": library_filter,
                "find": {k: v for k, v in
                         (("sort", find.get("sort")), ("direction", find.get("direction")))
                         if v},
                "summary": library_filters.label_lines(library_filter, mode or "scenes"),
                "sort_only": not library_filter,
                "imported": existing.get(str(raw.get("id")), []),
                "count": None,
            }
            if want_counts and mode:
                entry.update(await _saved_filter_count(stash, mode, library_filter))
            rows.append(entry)
        return {"items": rows, "total": len(rows),
                "supported_modes": list(library_filters.MODES)}

    @router.post("/saved-filters/import")
    async def saved_filters_import(request: Request):
        """把已保存筛选器一键加成自定义媒体库（body: {"ids": [...]} / {"all": true}）。

        - 同一条筛选器重复导入会跳过（配置里记了 `source`）；
        - 重名自动加 `(2)`、`(3)`（名称唯一由 settings 校验兜底）；
        - 先用实时计数验证筛选条件，Stash 拒绝的一律不落配置，并在 `skipped` 里给原因。
        """
        settings = _guard(request)
        stash = request.app.state.stash
        try:
            body = await request.json()
        except Exception:  # noqa: BLE001
            body = {}
        ids = [str(i) for i in (body.get("ids") or [])]
        import_all = bool(body.get("all"))
        try:
            data = await stash.query(
                "{ findSavedFilters { id name mode find_filter { sort direction } object_filter } }")
        except Exception as exc:  # noqa: BLE001
            raise HTTPException(status_code=502, detail=f"读取 Stash 已保存筛选器失败：{exc}") from exc
        current = [dict(lib) for lib in (settings.get("CUSTOM_LIBRARIES") or [])
                   if isinstance(lib, dict)]
        sources = {str(lib.get("source") or "") for lib in current if lib.get("source")}
        created, skipped = [], []
        for raw in (data.get("findSavedFilters") or []):
            if not import_all and str(raw.get("id")) not in ids:
                continue
            name = str(raw.get("name") or "").strip() or f"筛选器 {raw.get('id')}"
            stash_mode = str(raw.get("mode") or "").upper()
            mode = library_filters.STASH_MODE_TO_MODE.get(stash_mode)
            if not mode:
                skipped.append({"id": raw.get("id"), "name": name,
                                "reason": f"{stash_mode} 筛选器没有对应的媒体库形态"})
                continue
            if str(raw.get("id")) in sources:
                skipped.append({"id": raw.get("id"), "name": name, "reason": "已导入过"})
                continue
            try:
                library_filter = library_filters.normalise(raw.get("object_filter") or {})
            except ValueError as exc:
                skipped.append({"id": raw.get("id"), "name": name, "reason": str(exc)})
                continue
            probe = await _saved_filter_count(stash, mode, library_filter)
            if probe.get("error"):
                skipped.append({"id": raw.get("id"), "name": name,
                                "reason": f"Stash 不接受该条件：{probe['error']}"})
                continue
            find = {k: v for k, v in
                    (("sort", (raw.get("find_filter") or {}).get("sort")),
                     ("direction", (raw.get("find_filter") or {}).get("direction")))
                    if v}
            try:
                spec = library_filters.create_library(
                    {"name": name, "mode": mode, "filter": library_filter,
                     "source": str(raw.get("id")), "find": find}, current)
            except ValueError as exc:
                skipped.append({"id": raw.get("id"), "name": name, "reason": str(exc)})
                continue
            current.append(spec)
            sources.add(str(raw.get("id")))
            created.append({"id": spec["id"], "name": spec["name"], "mode": mode,
                            "count": probe.get("count"), "saved_filter": str(raw.get("id"))})
        if created:
            try:
                settings.update({"CUSTOM_LIBRARIES": current})
            except ValueError as exc:  # noqa: BLE001 —— 校验失败要能回显
                raise HTTPException(status_code=400, detail=str(exc)) from exc
        log.info("admin audit: saved-filter import created=%d skipped=%d",
                 len(created), len(skipped))
        return {"created": created, "skipped": skipped,
                "libraries": settings.get("CUSTOM_LIBRARIES") or []}

    @router.post("/library-filter/preview")
    async def library_filter_preview(request: Request):
        """筛选条件试算（自定义库编辑器用）：返回命中数 + 3 条样例 + 翻译后的条件。"""
        _guard(request)
        stash = request.app.state.stash
        try:
            body = await request.json()
        except Exception:  # noqa: BLE001
            body = {}
        mode = str(body.get("mode") or "scenes").lower()
        if mode not in library_filters.MODES:
            raise HTTPException(status_code=400, detail=f"未知库类型：{mode}")
        try:
            library_filter = library_filters.normalise(body.get("filter") or {})
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        result = await _saved_filter_count(stash, mode, library_filter, samples=3)
        result.update({"mode": mode,
                       "summary": library_filters.label_lines(library_filter, mode)})
        return result

    @router.get("/lookup")
    async def lookup(request: Request, kind: str = "tag", q: str = "", limit: int = 20):
        """条件编辑器里的实体联想：标签/演员/工作室/合集（按名字模糊搜）。"""
        _guard(request)
        stash = request.app.state.stash
        spec = {
            "tag": ("findTags", "tags", "tag_filter", "scene_count"),
            "performer": ("findPerformers", "performers", "performer_filter", "scene_count"),
            "studio": ("findStudios", "studios", "studio_filter", "scene_count"),
            "movie": ("findMovies", "movies", "movie_filter", "scene_count"),
            "group": ("findGroups", "groups", "group_filter", "scene_count"),
        }.get(kind)
        if not spec:
            raise HTTPException(status_code=400, detail=f"未知实体类型：{kind}")
        finder, plural, _arg, count_field = spec
        try:
            size = max(1, min(50, int(limit)))
        except (TypeError, ValueError):
            size = 20
        sort = {"tag": "scenes_count", "performer": "scenes_count",
                "studio": "scenes_count", "movie": "name", "group": "name"}.get(kind, "name")
        try:
            data = await stash.query(
                f"query($f: FindFilterType) {{ {finder}(filter: $f) {{ {plural} "
                f"{{ id name {count_field} }} }} }}",
                {"f": {"q": q, "per_page": size, "sort": sort, "direction": "DESC"}})
        except Exception as exc:  # noqa: BLE001
            raise HTTPException(status_code=502, detail=f"Stash 查询失败：{exc}") from exc
        items = [{"id": str(row.get("id")), "name": row.get("name") or "",
                  "count": int(row.get(count_field) or 0)}
                 for row in ((data or {}).get(finder) or {}).get(plural) or []]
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

    @router.get("/stream-link")
    async def stream_link_state(request: Request):
        """直链加速：当前模式、缓存条目数、配置是否齐全（不含密钥明文）。"""
        settings = _guard(request)
        from ..emby import stream_link
        mode = stream_link.mode_of(settings)
        rules = settings.get("STREAM_PATH_MAP") or []
        bases = stream_link.cd2_bases(settings, request)
        return {
            "mode": mode,
            "modes": [{"value": m, "label": stream_link.MODE_LABELS[m]}
                      for m in stream_link.MODES],
            "cache": stream_link.cache_stats(),
            "bases": bases,
            "host": stream_link.request_host(request),
            "mixed_content": {"value": stream_link.mixed_policy(settings),
                              "label": stream_link.MIXED_LABELS[stream_link.mixed_policy(settings)]},
            "configured": {
                "alist_url": bool(str(settings.get("ALIST_URL") or "").strip()),
                "alist_token": bool(str(settings.get("ALIST_TOKEN") or "").strip()),
                "cd2_url": str(settings.get("CD2_URL") or "").strip(),
                "cd2_url_http": str(settings.get("CD2_URL_HTTP") or "").strip(),
            },
            "rules": len(rules) if isinstance(rules, list) else 0,
        }

    @router.get("/stream-link/test")
    async def stream_link_test(request: Request, scene: str = "", path: str = "",
                               scheme: str = ""):
        """试算一条直链：给 scene id 或文件路径，返回映射结果与两种协议各自会拿到的地址。"""
        settings = _guard(request)
        from ..emby import stream_link
        stash = request.app.state.stash
        mode = stream_link.mode_of(settings)
        if not scene and not path:
            raise HTTPException(status_code=400, detail="需要 scene 或 path 参数")
        if not path:
            raw = scene.split("-", 1)[1] if scene.startswith("scene-") else scene
            files = await stream_link.fetch_scene_files(stash, raw)
            if len(files) != 1:
                return {"ok": False, "mode": mode,
                        "reason": f"这个条目有 {len(files)} 个文件，直链只处理单文件"}
            path = str(files[0]["path"])
        mapped = stream_link.map_path(path, stream_link.rules_of(settings), mode) \
            if mode in ("alist", "cd2") else None
        info = {"ok": False, "mode": mode, "path": path, "mapped": mapped or "",
                "rules": stream_link.rules_of(settings)}
        if mode not in ("alist", "cd2"):
            info["reason"] = "当前模式不用自己算直链"
            return info
        if mode == "cd2":
            if not mapped:
                info["reason"] = "没有匹配的路径映射规则"
                return info
            targets = stream_link.cd2_targets(settings, mapped, request)
            info["urls"] = {key: (value.get("url") or "") for key, value in targets.items()}
            want = scheme.lower() if scheme.lower() in ("http", "https") \
                else stream_link.page_scheme(request)
            chosen = targets[want]
            info.update({key: value for key, value in chosen.items() if key != "bases"})
            info["scheme"] = want
            info["url"] = chosen.get("url") or ""
            info["ok"] = bool(info["url"])
            if not info["url"]:
                info["reason"] = chosen.get("reason") or "还没配 CloudDrive2 地址"
            return info
        url, detail = (await stream_link.alist_direct(settings, request, mapped)) if mapped \
            else ("", {"reason": "没有匹配的路径映射规则"})
        info.update(detail)
        info["ok"] = bool(url)
        return info

    @router.get("/stream-link/probe")
    async def stream_link_probe(request: Request, scene: str = "", path: str = ""):
        """逐条探测 CD2 基址（服务器侧 Range 0-0）：哪个地址填错了/不通一眼看到。"""
        settings = _guard(request)
        from ..emby import stream_link
        stash = request.app.state.stash
        if not path and scene:
            raw = scene.split("-", 1)[1] if scene.startswith("scene-") else scene
            try:
                files = await stream_link.fetch_scene_files(stash, raw)
            except Exception as exc:  # noqa: BLE001
                raise HTTPException(status_code=400, detail=f"查 Stash 路径失败：{exc}")
            if not files:
                raise HTTPException(status_code=400, detail="这个条目没有文件路径")
            path = str(files[0]["path"])
        mapped = stream_link.map_path(path, stream_link.rules_of(settings), "cd2") if path else ""
        return {"mapped": mapped or "",
                "results": await stream_link.probe_bases(settings, mapped or "", request)}

    @router.post("/stream-link/clear-cache")
    async def stream_link_clear_cache(request: Request):
        """清空 Alist 直链缓存（换盘/改映射后想立刻生效时用）。"""
        _guard(request)
        from ..emby import stream_link
        removed = stream_link.clear_cache()
        log.info("admin audit: 清空直链缓存 %s 条", removed)
        return {"removed": removed, "cache": stream_link.cache_stats()}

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
