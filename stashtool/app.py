"""FastAPI 入口：Emby 协议面 + 管理 API + 管理前端。

**两个端口，两种职责**（照 sjp 的 UI_PORT / EMBY_WEB_PORT 分法）：
- `PORT`（默认 8096）= Emby 兼容端口，只出 `/emby/**`，给客户端用；
- `ADMIN_PORT`（默认 8097）= 管理界面，只出 `/admin` 与 `/admin/api`。
两者相同（或 ADMIN_PORT=0）时退回单端口模式，等于旧行为。

同一进程里跑两个 uvicorn server（共享同一个 Settings / StashClient），
所以图片缓存、脚本存储这些进程内状态只有一份。
"""
from __future__ import annotations

import logging
import time
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Optional

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles

from . import __version__
from .admin.api import build_admin_router
from .emby.auth import require_client_auth
from .emby.middleware import EmbyPathMiddleware
from .emby.router import router as emby_router
from .logging_setup import setup_logging
from .settings import Settings
from .stash import StashClient, bind

log = logging.getLogger("stashtool")

WEBUI_DIR = Path(__file__).parent / "webui"

# 进程内共享的核心（两个端口拿到同一份）
_settings: Optional[Settings] = None
_stash: Optional[StashClient] = None


def _core(settings: Optional[Settings] = None,
          stash: Optional[StashClient] = None) -> tuple[Settings, StashClient]:
    """取（或建）本进程唯一的 Settings + StashClient。"""
    global _settings, _stash
    if settings is not None:
        _settings = settings
    if stash is not None:
        _stash = stash
    if _settings is None:
        _settings = Settings()
        setup_logging(_settings)
    if _stash is None:
        _stash = bind(StashClient(_settings))
    from .emby import runtime as emby_runtime
    emby_runtime.bind(_settings)
    return _settings, _stash


def create_app(mode: str = "all", settings: Optional[Settings] = None,
               stash: Optional[StashClient] = None) -> FastAPI:
    """`mode`: `all`（单端口）/ `emby`（只协议面）/ `admin`（只管理界面）。"""
    core_settings, core_stash = _core(settings, stash)
    settings, stash = core_settings, core_stash

    @asynccontextmanager
    async def lifespan(app_obj: FastAPI):
        # StashDB 会话续期 + 快捷标签调度器：两端口各一个 app，但运行时是进程级单例，
        # start/stop 幂等（见 stashtool/stashdb/runtime.py）。
        runtime = getattr(app_obj.state, "stashdb", None)
        if runtime is not None:
            try:
                await runtime.start()
            except Exception as exc:  # noqa: BLE001 —— 登录失败不该让管理界面起不来
                log.warning("stashdb 运行时启动失败：%s", exc)
        # 下载调度（docs/95）：磁力 → 115 离线 → PikPak 兜底 → 本地/115 复制
        downloads = getattr(app_obj.state, "downloads", None)
        if downloads is not None:
            try:
                await downloads.start()
            except Exception as exc:  # noqa: BLE001
                log.warning("下载调度启动失败：%s", exc)
        # 文件刮削（docs/96）：扫描入库 → 指纹匹配 → 多源合并 → 写回
        scrape = getattr(app_obj.state, "scrape", None)
        if scrape is not None:
            try:
                await scrape.start()
            except Exception as exc:  # noqa: BLE001
                log.warning("刮削 worker 启动失败：%s", exc)
        try:
            yield
        finally:
            if scrape is not None:
                try:
                    await scrape.stop()
                except Exception:  # noqa: BLE001
                    pass
            if downloads is not None:
                try:
                    await downloads.stop()
                except Exception:  # noqa: BLE001
                    pass
            if runtime is not None:
                try:
                    await runtime.stop()
                except Exception:  # noqa: BLE001
                    pass

    app = FastAPI(title="stashtool", version=__version__, docs_url=None, redoc_url=None,
                  lifespan=lifespan)
    app.state.settings = settings
    app.state.stash = stash
    app.state.started_at = time.time()
    app.state.mode = mode

    async def emby_auth(request: Request) -> None:
        require_client_auth(request, settings)

    if mode in ("all", "admin"):
        app.include_router(build_admin_router())

        # ---- 下载管理（docs/95）：调度器是进程级单例，只在管理面注册
        from .downloads import bind as bind_downloads, build_downloads_router
        app.state.downloads = bind_downloads(settings)
        app.include_router(build_downloads_router())

        # ---- 文件刮削（docs/96）：worker 是进程级单例
        from .scrape import bind as bind_scrape, build_scrape_router
        app.state.scrape = bind_scrape(settings, stash)
        app.include_router(build_scrape_router())
        # 重复文件（docs/96 §14）：独立子路由，前缀同为 /admin/api/scrape（路径不重名即可）
        from .scrape.api_dedupe import router as dedupe_router
        app.include_router(dedupe_router)

        # ---- StashDB 浏览（docs/90）：只在管理面注册，Emby 面由下面的 404 分支挡住
        from .stashdb import bind as bind_stashdb, build_stashdb_router
        app.state.stashdb = bind_stashdb(settings)
        app.include_router(build_stashdb_router())

        # ---- admin SPA（注册在 emby 路由之前：emby 的 catch-all 会吃掉 /admin）
        if WEBUI_DIR.exists():
            app.mount("/admin/assets", StaticFiles(directory=WEBUI_DIR / "assets"),
                      name="admin-assets")

            @app.get("/admin/manifest.webmanifest")
            async def admin_manifest():
                path = WEBUI_DIR / "manifest.webmanifest"
                if not path.exists():
                    raise HTTPException(status_code=404, detail="manifest not built")
                return FileResponse(path, media_type="application/manifest+json")

            @app.get("/admin/icon-{size}.png")
            async def admin_icon(size: str):
                path = WEBUI_DIR / f"icon-{size}.png"
                if not path.exists():
                    raise HTTPException(status_code=404, detail="icon not built")
                return FileResponse(path, media_type="image/png")

            @app.get("/admin/sw.js")
            async def admin_sw():
                path = WEBUI_DIR / "sw.js"
                if not path.exists():
                    raise HTTPException(status_code=404, detail="sw not built")
                return FileResponse(path, media_type="text/javascript",
                                    headers={"Cache-Control": "no-cache",
                                             "Service-Worker-Allowed": "/admin/"})

        @app.get("/admin")
        @app.get("/admin/{rest:path}")
        async def admin_spa(rest: str = ""):
            index = WEBUI_DIR / "index.html"
            if not index.exists():
                raise HTTPException(status_code=404, detail="admin ui not built")
            return FileResponse(index)

    if mode == "emby":
        # 端口分离的意义就在这：管理界面不该在客户端端口上可达
        @app.get("/admin")
        @app.get("/admin/{rest:path}")
        async def admin_not_here(rest: str = ""):
            return JSONResponse(
                {"error": "admin ui is on another port"},
                status_code=404,
                headers={"X-StashTool-Admin-Port": str(settings.get("ADMIN_PORT") or "")})

    @app.get("/")
    async def index_route(request: Request):
        # 上游 sjp 的根路径是 302 → /emby/web/index.html；这里同样直接把人送进网页端
        # （浏览器书签只记端口时不会停在 JSON 上）。
        # 管理端口同理 302 → /admin，健康信息留在 /health 给门禁/脚本用。
        if mode in ("all", "emby"):
            return RedirectResponse("/web/index.html", status_code=302)
        return RedirectResponse("/admin", status_code=302)

    @app.get("/health")
    async def health_route():
        payload = {"app": "stashtool", "version": __version__,
                   "emby": "/emby/System/Info/Public"}
        if mode in ("all", "admin"):
            payload["admin"] = "/admin"
        if mode in ("all", "emby"):
            payload["emby_port"] = settings.get("PORT")
        if mode in ("all", "admin"):
            payload["admin_port"] = settings.get("ADMIN_PORT")
        return JSONResponse(payload)

    if mode in ("all", "emby"):
        # 协议面最后注册（含 fallback）
        app.include_router(emby_router, dependencies=[Depends(emby_auth)])
        # 路由注册完成后把模板交给中间件做大小写映射（必须摊平 _IncludedRouter）
        app.add_middleware(EmbyPathMiddleware, routes=list(emby_router.routes))
        # 公共模式标签屏蔽（外层：路径级 404 + JSON 响应过滤；查询层排除在 StashClient 里）
        from .emby.public_filter import PublicBanMiddleware
        app.add_middleware(PublicBanMiddleware, settings=settings, stash=stash)
    return app


# 单端口/兼容入口（uvicorn stashtool.app:app 与测试用）
app = create_app()


def _port(settings: Settings, key: str, default: int) -> int:
    try:
        return int(settings.get(key) or default)
    except (TypeError, ValueError):
        return default


def _supervise() -> None:
    """开发模式热重载：父进程盯着源码目录，一变就重启子进程。

    uvicorn 自带的 --reload 只支持「一个 app 一个端口」，双端口要两个 server，
    所以这里自己看门：子进程跑真正的双 server，父进程只负责在改动后重启它。
    """
    import os
    import subprocess
    import sys

    from watchfiles import watch

    watch_dir = os.environ.get("STASHTOOL_WATCH_DIR") or os.path.dirname(os.path.abspath(__file__))
    env = {**os.environ, "STASHTOOL_RELOAD_CHILD": "1"}
    log.info("热重载监督启动，盯 %s", watch_dir)
    while True:
        proc = subprocess.Popen([sys.executable, "-m", "stashtool"], env=env)
        changed = next(watch(watch_dir, stop_event=None))
        log.info("检测到改动 %s，重启", changed)
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()


def main() -> None:
    import asyncio
    import os

    import uvicorn

    if os.environ.get("STASHTOOL_RELOAD") == "1" and not os.environ.get("STASHTOOL_RELOAD_CHILD"):
        _supervise()
        return

    settings, stash = _core()
    emby_port = _port(settings, "PORT", 8096)
    admin_port = _port(settings, "ADMIN_PORT", 8097)

    servers: list[tuple[str, FastAPI, int]] = []
    if not admin_port or admin_port == emby_port:
        log.info("单端口模式：Emby + 管理界面都在 %s", emby_port)
        servers.append(("all", create_app("all", settings, stash), emby_port))
    else:
        log.info("双端口模式：Emby %s / 管理界面 %s", emby_port, admin_port)
        servers.append(("emby", create_app("emby", settings, stash), emby_port))
        servers.append(("admin", create_app("admin", settings, stash), admin_port))

    if len(servers) == 1:
        uvicorn.run(servers[0][1], host="0.0.0.0", port=servers[0][2], log_level="info")
        return

    async def serve_one(name: str, app, port: int) -> None:
        try:
            await uvicorn.Server(uvicorn.Config(app, host="0.0.0.0", port=port,
                                                log_level="info")).serve()
        except (SystemExit, OSError) as exc:
            # 端口起不来只影响这一面，不能把另一面一起带走
            log.error("端口 %s（%s）启动失败：%s", port, name, exc)

    async def serve() -> None:
        await asyncio.gather(*(serve_one(name, app, port) for name, app, port in servers))

    try:
        asyncio.run(serve())
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
