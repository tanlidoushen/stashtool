"""文件刮削（docs/96-文件刮削.md）。

`bind(settings, stash)` 返回进程级单例；两个 app（Emby / 管理面）共享同一个 worker 与台账。
"""
from __future__ import annotations

import logging
from typing import Optional, Tuple

from .api import build_scrape_router
from .gallery import GallerySyncer
from .store import ScrapeStore
from .worker import ScrapeWorker

log = logging.getLogger("stashtool.scrape")

_runtime: Optional["Runtime"] = None
_runtime_settings_id: Optional[int] = None


class Runtime:
    def __init__(self, settings, stash):
        self.settings = settings
        self.stash = stash
        self.store = ScrapeStore(settings)
        self.gallery = GallerySyncer(settings, stash)
        self.worker = ScrapeWorker(settings, stash, self.store, gallery=self.gallery)
        self._started = False

    async def start(self) -> None:
        if self._started:
            return
        self._started = True
        recovered = self.store.requeue_active()
        if recovered:
            log.warning("[scrape] 上次退出时有 %d 个任务未收尾，已放回队列", recovered)
        self.gallery.start()
        await self.worker.start()

    async def stop(self) -> None:
        if not self._started:
            return
        self._started = False
        await self.worker.stop()
        await self.gallery.stop()
        try:
            from . import checksums, tpdb_bio
            checksums.close_cd2_client()
            await tpdb_bio.aclose()
        except Exception:  # noqa: BLE001
            log.warning("[scrape] 关闭外部连接池失败", exc_info=True)
        self.store.close()


def bind(settings, stash=None) -> Runtime:
    global _runtime, _runtime_settings_id
    if _runtime is None or _runtime_settings_id != id(settings) or _runtime.stash is None:
        _runtime = Runtime(settings, stash)
        _runtime_settings_id = id(settings)
    return _runtime


def of(request) -> Runtime:
    runtime = getattr(request.app.state, "scrape", None)
    if runtime is None:
        raise RuntimeError("scrape runtime 未初始化")
    return runtime


def current() -> Optional[Runtime]:
    return _runtime


def enqueue_classified(bucket: str, names, *, content_type: str = "western",
                       note: str = "") -> Tuple[int, int]:
    """下载管理归类完成的回调：把搬进桶的文件登记进刮削队列。"""
    runtime = _runtime
    if runtime is None:
        return 0, 0
    if not runtime.settings.get("SCRAPE_ENABLED") or not runtime.settings.get("SCRAPE_AUTO_ON_CLASSIFY"):
        return 0, 0
    base = str(bucket or "").rstrip("/")
    rows = [f"{base}/{name}" for name in (names or []) if name]
    if not rows and base:
        return 0, 0
    try:
        return runtime.worker.enqueue_paths(rows, content_type=content_type,
                                           kind="downloads", source=base, note=note,
                                           batch_root=base)
    except Exception:  # noqa: BLE001 —— 刮削入队失败不能影响下载状态机
        log.exception("[scrape] 归类完成入队失败")
        return 0, 0


def enqueue_paths(paths, *, content_type: str = "western", kind: str = "downloads",
                  source: str = "", note: str = "", forced: bool = False,
                  batch_root: str = "") -> Tuple[int, int]:
    """通用入队（下载管理的 PikPak 归档：先入库/刮削，再搬桶）。

    刮削关掉时返回 (0, 0)，调用方据此决定「跳过入库直接搬」。
    """
    runtime = _runtime
    if runtime is None or not runtime.settings.get("SCRAPE_ENABLED"):
        return 0, 0
    try:
        return runtime.worker.enqueue_paths(list(paths or []), content_type=content_type,
                                           kind=kind, source=source, note=note,
                                           forced=forced, batch_root=batch_root)
    except Exception:  # noqa: BLE001
        log.exception("[scrape] 入队失败")
        return 0, 0


__all__ = ["Runtime", "bind", "of", "current", "enqueue_classified", "enqueue_paths",
           "settings_changed", "build_scrape_router"]

_DUPLICATE_KEYS = {"SCRAPE_DUPLICATE_EXCLUDE_PATHS", "SCRAPE_STASH_PREFIX",
                   "SCRAPE_DUPLICATE_DURATION_TOLERANCE_SEC",
                   "SCRAPE_DUPLICATE_TEMP_SEGMENTS",
                   "SCRAPE_DUPLICATE_COPY_NAME_PATTERN",
                   "VIDEO_EXTS"}


def settings_changed(settings, keys) -> None:
    """配置变更后失效相关缓存：素材检查缓存一律清，重复检测相关键变了才清重复缓存。

    否则改了排除路径/时长容差后，旧缓存（schema 未变、TTL 10 分钟）仍按旧口径给出
    「可清理成员」，可能把用户刚排除的路径当成可删副本。
    """
    changed = set(keys or [])
    if not changed:
        return
    try:
        from . import assets
        assets.clear_cache()
    except Exception:  # noqa: BLE001
        log.warning("[scrape] 清理素材缓存失败", exc_info=True)
    if not (changed & _DUPLICATE_KEYS):
        return
    try:
        from . import dedupe
        # 必须失效**注册表里那个单例**：新建实例只删磁盘缓存，旧 `_mem` 还会被
        # `_fresh_cache()` 优先命中（改排除路径后仍按旧口径给出「可清理」成员）
        dedupe.scanner(settings).invalidate()
    except Exception:  # noqa: BLE001
        log.warning("[scrape] 失效重复检测缓存失败", exc_info=True)
    try:
        from .api_dedupe import clear_similar_cache
        clear_similar_cache()
    except Exception:  # noqa: BLE001
        log.warning("[scrape] 清理近似重复缓存失败", exc_info=True)
