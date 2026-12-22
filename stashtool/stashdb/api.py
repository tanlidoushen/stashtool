"""管理面 `/admin/api/stashdb/*` 路由装配。

本文件只做三件事：装配子路由、`/config`、认证相关端点。
各功能端点在自己的 `api_*.py` 里（见 docs/90 §10 的文件所有权）。
"""
from __future__ import annotations

import logging
from typing import Any, Dict

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from . import (api_assets, api_local, api_performer, api_quick, api_scene,
               api_search, api_studio, api_tags, api_window)
from .client import StashDBError
from .guards import error_response, guard
from .runtime import of as runtime_of

log = logging.getLogger("stashtool.stashdb.api")


def build_stashdb_router() -> APIRouter:
    router = APIRouter(prefix="/admin/api/stashdb")

    @router.get("/config")
    async def config(request: Request) -> Dict[str, Any]:
        settings = guard(request)
        rt = runtime_of(request)
        tag_search = settings.get("STASHDB_TAG_SEARCH") or {}
        links = settings.get("STASHDB_SEARCH_LINKS") or {}
        quick = settings.get("STASHDB_QUICK_TAGS") or []
        return {
            "enabled": rt.session.enabled(),
            "base": rt.session.base,
            "imageBase": "/admin/api/stashdb",
            "loggedIn": rt.session.logged_in(),
            "auth": "apikey",
            "keySet": bool(rt.session.api_key),
            "localMatch": bool(settings.get("STASHDB_LOCAL_MATCH")),
            "playerUrl": settings.get("STASHDB_PLAYER_URL") or settings.get("STASH_URL") or "",
            "perPage": int(settings.get("STASHDB_DEFAULT_PER_PAGE") or 40),
            "tagSearch": {
                "cloudFallback": bool(tag_search.get("cloudFallback", False)),
                "limit": int(tag_search.get("limit", 0) or 0),
            },
            "search": {
                "magnetUrl": str(links.get("magnetUrl") or ""),
                "globalSearchUrl": str(links.get("globalSearchUrl") or ""),
            },
            "quickTags": [
                {"key": q.get("key"), "name": q.get("name") or q.get("key"),
                 "label": q.get("label") or q.get("name") or q.get("key")}
                for q in quick if q.get("enabled", True)
            ],
            # 公共模式图片遮罩（docs/90 §26）：与 Emby 网页端同一个开关口径
            "publicMask": bool(settings.get("PUBLIC_MODE")) and settings.get("PUBLIC_IMAGE_MASK") is not False,
            "proxy": bool(settings.get("STASHDB_PROXY")),
            "refreshMinutes": int(settings.get("STASHDB_REFRESH_MINUTES") or 60),
        }

    @router.get("/display")
    async def display(request: Request) -> Dict[str, Any]:
        """公共模式遮罩开关（前端每 15 秒对一次；只回一个布尔，不碰上游）。"""
        settings = guard(request)
        return {"publicMask": bool(settings.get("PUBLIC_MODE"))
                and settings.get("PUBLIC_IMAGE_MASK") is not False}

    @router.get("/auth-status")
    async def auth_status(request: Request) -> Dict[str, Any]:
        guard(request)
        return runtime_of(request).session.status()

    @router.post("/auth/verify")
    async def auth_verify(request: Request) -> Any:
        """保存/校验 API Key（前端「保存并验证」与「验证已保存的 Key」共用）。

        请求体可带 `{apiKey}`：新 Key 先落盘再验证；不带就用配置里的。
        """
        guard(request)
        rt = runtime_of(request)
        settings = request.app.state.settings
        body: Dict[str, Any] = {}
        try:
            body = await request.json()
        except Exception:  # noqa: BLE001 —— 允许空 body
            body = {}
        if not isinstance(body, dict):
            body = {}
        key = str(body.get("apiKey") or body.get("api_key") or "").strip()
        if key:
            locked = settings.env_locked_keys(["STASHDB_API_KEY"])
            if locked:
                return {"ok": False, "error": "env_locked",
                        "detail": "STASHDB_API_KEY 由环境变量提供，请在 compose/.env 里改。"}
            try:
                settings.update({"STASHDB_API_KEY": key})
            except ValueError as exc:
                return {"ok": False, "error": "bad_request", "detail": str(exc)}
        try:
            account = await rt.session.verify()
        except StashDBError as exc:
            if exc.code in ("not_configured", "not_authorized"):
                return {"ok": False, "loggedIn": False, "error": exc.code,
                        "detail": exc.detail, "status": rt.session.status()}
            return JSONResponse({"ok": False, "error": exc.code, "detail": exc.detail},
                                status_code=502)
        except Exception as exc:  # noqa: BLE001
            return JSONResponse({"ok": False, "error": "upstream_failed",
                                 "detail": str(exc)[:300]}, status_code=502)
        return {"ok": True, "loggedIn": True, "me": account, "status": rt.session.status()}

    # 兼容旧前端/旧文档的路径：语义与 /auth/verify 相同
    @router.post("/auth/login")
    async def auth_login(request: Request) -> Any:
        guard(request)
        return await auth_verify(request)


    @router.post("/cache/clear")
    async def cache_clear(request: Request) -> Dict[str, Any]:
        guard(request)
        kind = (request.query_params.get("kind") or "all").lower()
        if kind not in {"images", "windows", "performer", "quick", "all"}:
            return {"ok": False, "error": "bad kind"}
        rt = runtime_of(request)
        quick_count = None
        if kind in ("quick", "all"):
            # 语料清空必须先停在跑的同步、清内存快照（只删文件会让内存读缺失偏移）
            try:
                quick_count = int((await rt.quick().clear_corpus()).get("quick") or 0)
            except Exception:  # noqa: BLE001 —— 快捷标签服务不可用时退回直接删目录
                log.warning("stashdb clear: 快捷标签服务清理失败", exc_info=True)
                quick_count = int(rt.store.clear("quick").get("quick") or 0)
        if kind == "quick":
            cleared = {"quick": quick_count}
        else:
            cleared = rt.store.clear(kind)
            if quick_count is not None:
                cleared["quick"] = quick_count
        if kind in ("windows", "performer", "all"):
            try:
                rt.window().invalidate()
            except Exception:  # noqa: BLE001 —— 窗口服务未就绪时忽略
                pass
            for name in ("performer", "studio", "scene", "tpdb"):   # 演员/工作室/场景详情都是派生缓存
                try:
                    getattr(rt, name)().invalidate()
                except Exception:  # noqa: BLE001
                    pass
        log.info("stashdb 缓存已清理：%s %s", kind, cleared)
        return {"ok": True, "cleared": cleared}

    router.include_router(api_window.router)
    router.include_router(api_assets.router)
    router.include_router(api_tags.router)
    router.include_router(api_search.router)
    router.include_router(api_local.router)
    router.include_router(api_quick.router)
    router.include_router(api_performer.router)
    router.include_router(api_scene.router)
    router.include_router(api_studio.router)
    return router
