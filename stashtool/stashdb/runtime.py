"""进程内运行时：一处持有会话/存储/各服务的单例。

两个 app（Emby 面 / 管理面）共享同一个 Settings，所以运行时也必须是进程级单例——
否则会跑两份登录循环、两份窗口缓存。
"""
from __future__ import annotations

import asyncio
import logging
from typing import Any, Optional

from .client import StashDBSession
from .store import Store

log = logging.getLogger("stashtool.stashdb")

# 发现流预热检查间隔：缓存未过期时 warm_feed 只是一次读盘，过期才真回源。
FEED_WARM_INTERVAL = 15 * 60

_runtime: Optional["Runtime"] = None
_runtime_settings_id: Optional[int] = None


class Runtime:
    def __init__(self, settings):
        self.settings = settings
        self.store = Store(settings)
        self.session = StashDBSession(settings, self.store)
        self._window = None
        self._assets = None
        self._tags = None
        self._local = None
        self._quick = None
        self._performer = None
        self._studio = None
        self._scene = None
        self._tpdb = None
        self._started = False
        self._warm_task = None

    # ---------------------------------------------------------------- 服务
    # 懒加载：各服务模块由不同批次实现，运行时只在真正用到时导入，
    # 缺模块时错误信息落在调用点（而不是启动即崩）。

    def window(self):
        if self._window is None:
            from .window import WindowService
            self._window = WindowService(self)
        return self._window

    def assets(self):
        if self._assets is None:
            from .assets import AssetCache
            self._assets = AssetCache(self)
        return self._assets

    def tags(self):
        if self._tags is None:
            from .tags import TagIndex
            self._tags = TagIndex(self)
        return self._tags

    def local(self):
        if self._local is None:
            from .local_index import SceneIndex
            self._local = SceneIndex(self)
        return self._local

    def quick(self):
        if self._quick is None:
            from .quicktags import QuickTagStore
            self._quick = QuickTagStore(self)
        return self._quick

    def performer(self):
        """演员详情页（docs/90 §13）：详情/出演场景/场景搭档 + 进程内 TTL 缓存。"""
        if self._performer is None:
            from .performer import PerformerService
            self._performer = PerformerService(self)
        return self._performer

    def scene(self):
        """场景详情页（docs/90 §19）：`findScene` 一次取全 + 进程内 TTL 缓存。"""
        if self._scene is None:
            from .scene import SceneService
            self._scene = SceneService(self)

        return self._scene

    def studio(self):
        """工作室详情页（docs/90 §14）：详情/场景/演员/子工作室 + 进程内 TTL 缓存。"""
        if self._studio is None:
            from .studio import StudioService
            self._studio = StudioService(self)
        return self._studio

    def tpdb(self):
        """演员页「TPDB 场景」页签（docs/90 §34）：链接解析 + 场景 + 在库比对。"""
        if self._tpdb is None:
            from .tpdb import TpdbService
            self._tpdb = TpdbService(self)
        return self._tpdb

    # ---------------------------------------------------------------- 生命周期
    async def start(self) -> None:
        if self._started:
            return
        self._started = True
        removed = self.store.cleanup_tmp()
        if removed:
            log.info("[stashdb] 清理 %d 个残留临时文件", removed)
        await self.session.start()
        try:
            await self.quick().start()
        except Exception as exc:  # noqa: BLE001 —— 语料不可用不该影响浏览
            log.warning("[stashdb] 快捷标签调度器未启动：%s", exc)
        try:
            self._warm_task = asyncio.create_task(self._warm_feeds_loop(),
                                                  name="stashdb-warm-feeds")
        except RuntimeError:
            self._warm_task = None   # 没有运行中的事件循环（测试里同步调用）就跳过

    async def _warm_feeds_loop(self) -> None:
        """发现流预热（docs/90 §35）：等 API Key 可用后把 TRENDING / CREATED_AT 的
        250 条窗口放热（首次冷启热门约 20s，用户打开就该直接出片），之后每 15 分钟
        检查一次（缓存 TTL 由 STASHDB_WINDOW_TTL_HOURS 决定，过期才回源）。"""
        try:
            while self._started and not self.session.enabled():
                await asyncio.sleep(3.0)
            if not self._started:
                return
            await asyncio.sleep(3.0)     # 让启动时的密钥校验先跑完
            first = True
            while self._started:
                for sort_field in ("TRENDING", "CREATED_AT"):
                    if not self._started:
                        return
                    try:
                        await self.window().warm_feed(sort_field)
                    except asyncio.CancelledError:
                        raise
                    except Exception as exc:  # noqa: BLE001 —— 预热失败不影响正常浏览
                        log.info("[stashdb] 发现流预热 %s 失败：%s", sort_field, exc)
                if first:
                    log.info("[stashdb] 发现流预热完成（TRENDING / CREATED_AT）")
                    first = False
                await asyncio.sleep(FEED_WARM_INTERVAL)
        except asyncio.CancelledError:
            raise

    async def stop(self) -> None:
        try:
            warm = self._warm_task
            if warm is not None:
                warm.cancel()
                try:
                    await warm
                except (asyncio.CancelledError, Exception):  # noqa: BLE001
                    pass
                self._warm_task = None
        except Exception:  # noqa: BLE001
            pass
        try:
            quick = self._quick
            if quick is not None:
                await quick.stop()
        except Exception:  # noqa: BLE001
            pass
        try:
            from . import tpdb as tpdb_mod
            await tpdb_mod.aclose()
        except Exception:  # noqa: BLE001
            pass
        try:
            if self._pornolab is not None:
                await self._pornolab.aclose()
        except Exception:  # noqa: BLE001
            pass
        await self.session.stop()
        self._started = False


def bind(settings) -> Runtime:
    """取（或建）进程级运行时。同一个 Settings 只对应一个实例。"""
    global _runtime, _runtime_settings_id
    key = id(settings)
    if _runtime is None or _runtime_settings_id != key:
        _runtime = Runtime(settings)
        _runtime_settings_id = key
    return _runtime


def runtime_for(settings) -> Runtime:
    return bind(settings)


def of(request) -> Runtime:
    """FastAPI 请求里取运行时（app.state 上挂的就是这个单例）。"""
    runtime = getattr(request.app.state, "stashdb", None)
    if runtime is None:
        runtime = bind(request.app.state.settings)
    return runtime


def peek() -> Any:
    return _runtime
