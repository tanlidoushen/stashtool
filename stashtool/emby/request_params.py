"""Emby 端点共用的请求参数 helper（一份实现；别再按文件复制 `_settings` / `_paging`）。

- `settings_of` / `stash_of`：从 `request.app.state` 取 Settings / StashClient（容错缺省）；
- `query_int`：按候选参数名取整数（大小写两种拼写都认），非法/缺省回默认值；
- `paging`：Emby 的 Limit/StartIndex → `(limit, start)`，limit 夹在 1..max_limit。
"""
from __future__ import annotations

from typing import Any, Tuple

from fastapi import Request


def settings_of(request: Request, default: Any = None) -> Any:
    return getattr(request.app.state, "settings", default)


def stash_of(request: Request, default: Any = None) -> Any:
    return getattr(request.app.state, "stash", default)


def query_int(request: Request, *names: str, default: int = 0) -> int:
    """候选名里第一个非空查询参数转 int；非法值跳过，都没有/都不合法回 default。"""
    for name in names:
        raw = request.query_params.get(name)
        if raw in (None, ""):
            continue
        try:
            return int(raw)
        except (TypeError, ValueError):
            continue
    return default


def paging(request: Request, default_limit: int = 60, *,
           max_limit: int = 500) -> Tuple[int, int]:
    """`(limit, start)`：Limit 缺省 default_limit 并夹在 1..max_limit；StartIndex ≥ 0。"""
    limit = query_int(request, "Limit", "limit", default=default_limit)
    start = query_int(request, "StartIndex", "startIndex", default=0)
    return max(1, min(limit, max_limit)), max(0, start)
