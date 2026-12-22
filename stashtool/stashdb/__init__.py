"""StashDB 本地化：把 stashdb-proxy 的浏览能力在 stashtool 内原生实现。

设计见 `docs/90-StashDB本地化.md`。对外只暴露三个入口：

- `build_stashdb_router()`：管理面 `/admin/api/stashdb/*` 路由；
- `runtime_for(settings)`：进程内单例运行时（会话、缓存、索引、语料）；
- `StashDBError`：统一错误类型（`code` 是 `not_configured|not_authorized|upstream_failed|…`）。

本包**只服务管理面**：Emby 协议面不注册这些路由。
"""
from __future__ import annotations

from .api import build_stashdb_router
from .client import StashDBError, StashDBSession
from .runtime import Runtime, bind, runtime_for

__all__ = [
    "build_stashdb_router",
    "StashDBError",
    "StashDBSession",
    "Runtime",
    "bind",
    "runtime_for",
]
