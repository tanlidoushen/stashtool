"""在库索引：stashdb 场景 id → 本地 Stash 场景 id。

移植自 Go 侧 `stashdb-proxy/main.go` 的 `sceneIndex`（`syncAll` / `ensureFresh` /
`forceRefresh` / `resolve`）。一次全量拉取本地库的所有 `stash_ids`，只认
`endpoint` 含 `stashdb.org` 的条目，之后按 O(1) 反查「这个 stashdb 场景在不在本地库」。

三个必须守住的点：

1. **必须绕过公共模式**：`StashClient.query()` 会在公共模式请求里给 `findScenes`
   塞排除条件，不绕过的话索引只有子集，「在库」角标会大面积缺失。
2. **失败保留旧索引**：本地 Stash 抖一下不该让整页「在库」标记消失，也不该把
   旧映射清空；失败后 60 秒内不再重试，避免每个请求都去打一次全库。
3. **单飞 + TTL**：并发请求只允许一个去拉全量，其余等它；TTL 取
   `STASHDB_REFRESH_MINUTES`（默认 60）。
4. **刮削写库要增量并入**（`note_scene`）：「隐藏已在库」靠这份索引，等 60 分钟的 TTL
   过期再同步，刚入库的场景在浏览页里还会当成「不在库」显示（实测反馈「经常漏」）。
   `note_scene` 只改内存映射、不触发全量查询；索引还没建过时不半建（否则半份索引会让
   隐藏漏掉其它场景），交给下一次 `ensure_fresh()`。
"""
from __future__ import annotations

import asyncio
import logging
import time
from typing import Any, Dict, Optional

from ..emby.public_filter import public_bypass

log = logging.getLogger("stashtool.stashdb.local_index")

# 全量拉取：per_page=-1 一次拿完（28k 场景约 3s）。
SYNC_QUERY = (
    "query { findScenes(scene_filter: {}, filter: {per_page: -1}) "
    "{ scenes { id stash_ids { endpoint stash_id } } } }"
)
SYNC_TIMEOUT = 120.0          # 秒：全库查询的上限（Go 侧 http.Client 同值）
DEFAULT_REFRESH_MINUTES = 60
FAIL_RETRY_SECONDS = 60       # 刷新失败后的冷却时间

# 只认这个 endpoint；stash-box 实例地址可能带路径（如 https://stashdb.org/graphql），
# 所以用「包含」而不是相等，与 Go 侧 `strings.Contains` 同口径（大小写不敏感更稳）。
_STASHDB_HOST = "stashdb.org"


def _is_stashdb_endpoint(endpoint: Any) -> bool:
    return _STASHDB_HOST in str(endpoint or "").casefold()


class SceneIndex:
    """本地场景索引。由 `Runtime.local()` 懒加载，端点里用 `set_stash()` 注入客户端。"""

    def __init__(self, runtime, stash=None):
        self.runtime = runtime
        self._stash = stash
        self._by_id: Dict[str, str] = {}
        self._synced = False
        self._last_at = 0.0
        self._retry_at = 0.0        # 失败冷却（不参与 TTL 判定）
        self._lock: Optional[asyncio.Lock] = None
        self._lock_loop: Optional[int] = None

    # ---------------------------------------------------------------- 依赖
    @property
    def settings(self):
        return self.runtime.settings

    def set_stash(self, stash) -> None:
        """注入本地 Stash 客户端（`request.app.state.stash`）。

        客户端在 Runtime 之外，端点在每次调用前传进来；换实例不需要清索引
        （同一个 Stash 库，映射仍然有效）。
        """
        self._stash = stash

    @property
    def enabled(self) -> bool:
        """`STASHDB_LOCAL_MATCH` 关掉时整个「在库」能力静默退出。"""
        return bool(self.settings.get("STASHDB_LOCAL_MATCH"))

    @property
    def refresh_minutes(self) -> int:
        try:
            minutes = int(self.settings.get("STASHDB_REFRESH_MINUTES") or 0)
        except (TypeError, ValueError):
            minutes = 0
        return minutes if minutes > 0 else DEFAULT_REFRESH_MINUTES

    def _lock_obj(self) -> asyncio.Lock:
        """锁要绑当前事件循环（dev 热重载/测试会换 loop，复用旧锁会 NotImplementedError）。"""
        loop = asyncio.get_running_loop()
        if self._lock is None or self._lock_loop != id(loop):
            self._lock = asyncio.Lock()
            self._lock_loop = id(loop)
        return self._lock

    # ---------------------------------------------------------------- 状态
    def _fresh(self) -> bool:
        return (self._synced
                and self._last_at > 0
                and (time.time() - self._last_at) < self.refresh_minutes * 60)

    def count(self) -> int:
        return len(self._by_id)

    @property
    def ready(self) -> bool:
        """是否有一份全量映射（哪怕已过 TTL）。没建过时增量写入没有意义，调用方别白查一次。"""
        return self._synced

    def invalidate(self) -> None:
        """丢掉索引，下次 `ensure_fresh()` 必须重新拉。"""
        self._by_id = {}
        self._synced = False
        self._last_at = 0.0
        self._retry_at = 0.0

    # ---------------------------------------------------------------- 刷新
    async def ensure_fresh(self) -> bool:
        """确保索引可用（TTL 内直接返回）。返回「现在是否有可用索引」。

        失败不清空、不抛出：保留上一份映射并记日志，冷却期内不重复打全库。
        返回 False 只出现在「从未成功拉过」或「本地 Stash 客户端没注入」时，
        端点据此回 `{error: "scene index unavailable"}`。
        """
        if not self.enabled:
            return False
        if self._fresh():
            return True
        if self._synced and time.time() < self._retry_at:
            return True          # 冷却中：继续用旧索引，别每个请求都重试
        async with self._lock_obj():
            # 双检：等锁期间别的请求可能已经刷新完
            if self._fresh():
                return True
            if self._synced and time.time() < self._retry_at:
                return True
            try:
                await self._sync_all()
            except Exception as exc:  # noqa: BLE001 —— 本地库不可用不该让端点 500
                self._retry_at = time.time() + FAIL_RETRY_SECONDS
                log.warning("[stashdb] 本地场景索引刷新失败（沿用 %d 条旧映射，%d 秒后重试）：%s",
                            len(self._by_id), FAIL_RETRY_SECONDS, exc)
            return self._synced

    async def force_refresh(self) -> int:
        """忽略 TTL 强制重建，返回映射条数（任务栏「刷新本地」用）。"""
        async with self._lock_obj():
            await self._sync_all()
            return len(self._by_id)

    async def _sync_all(self) -> None:
        """拉全量场景 → 建 stashdb 场景 id → 本地 id 映射。"""
        stash = self._stash
        if stash is None:
            raise RuntimeError("本地 Stash 客户端未注入（端点未调用 set_stash）")
        # 公共模式会改写 findScenes 的过滤条件：这里必须取全库口径。
        with public_bypass():
            data = await asyncio.wait_for(stash.query(SYNC_QUERY), timeout=SYNC_TIMEOUT)
        scenes = ((data or {}).get("findScenes") or {}).get("scenes") or []
        by_id: Dict[str, str] = {}
        for scene in scenes:
            if not isinstance(scene, dict):
                continue
            local_id = str(scene.get("id") or "").strip()
            if not local_id:
                continue
            for stash_id in scene.get("stash_ids") or []:
                if not isinstance(stash_id, dict):
                    continue
                if not _is_stashdb_endpoint(stash_id.get("endpoint")):
                    continue
                remote_id = str(stash_id.get("stash_id") or "").strip()
                if not remote_id:
                    continue
                # 重复映射（同一 stashdb 场景被两部本地片认定）保留先出现的，与 Go 一致
                by_id.setdefault(remote_id, local_id)
        self._by_id = by_id
        self._synced = True
        self._last_at = time.time()
        self._retry_at = 0.0
        log.info("[stashdb] 本地场景索引已刷新：%d 条 stashdb 映射（共 %d 部场景）",
                 len(by_id), len(scenes))

    # ---------------------------------------------------------------- 增量
    def note_scene(self, local_id: Any, stash_ids: Any) -> int:
        """把一条场景的 stashdb 映射并进索引（刮削写库后调用），返回新增的映射数。

        只认 stashdb.org 端点（与全量同步同口径）。**索引还没建过时直接返回 0**：
        这时建一份「只有这一条」的半份索引，会让「隐藏已在库」漏掉其它所有场景；
        首次请求本来就会走 `ensure_fresh()` 建全量，漏不掉这一条。
        「先到先得」与 `_sync_all` 一致：同一个 stashdb 场景已被别的本地片占用时不覆盖。
        """
        if not self.enabled or not self._synced:
            return 0
        lid = str(local_id or "").strip()
        if not lid:
            return 0
        added = 0
        for stash_id in stash_ids or []:
            if not isinstance(stash_id, dict):
                continue
            if not _is_stashdb_endpoint(stash_id.get("endpoint")):
                continue
            remote_id = str(stash_id.get("stash_id") or "").strip()
            if not remote_id:
                continue
            known = self._by_id.get(remote_id)
            if known is None:
                self._by_id[remote_id] = lid
                added += 1
            elif known == lid:
                continue              # 已经是这条场景的映射
            # 别的本地片先占用：与全量同步一样保留先出现的
        return added

    # ---------------------------------------------------------------- 查询
    def resolve(self, stashdb_id: Any) -> Optional[str]:
        """stashdb 场景 id → 本地场景 id；未命中 / 未开启本地比对 → None。"""
        if not self.enabled:
            return None
        key = str(stashdb_id or "").strip()
        if not key:
            return None
        return self._by_id.get(key)

    def play_url(self, local_id: Any) -> str:
        """本地播放地址：`STASHDB_PLAYER_URL`（空则用 `STASH_URL`）+ `/scenes/{id}`。"""
        lid = str(local_id or "").strip()
        if not lid:
            return ""
        base = (str(self.settings.get("STASHDB_PLAYER_URL") or "").strip()
                or str(self.settings.get("STASH_URL") or "").strip())
        if not base:
            return ""            # 两个地址都空：不给前端拼一个相对路径的坏链接
        return base.rstrip("/") + "/scenes/" + lid
