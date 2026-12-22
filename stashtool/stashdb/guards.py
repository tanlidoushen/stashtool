"""路由共用件：鉴权、错误形状。子路由都从这里取，避免互相 import 成环。"""
from __future__ import annotations

import logging
from typing import Any, Dict

from fastapi import Request
from fastapi.responses import JSONResponse

from ..emby.auth import check_admin
from .client import StashDBError

log = logging.getLogger("stashtool.stashdb.api")


def guard(request: Request, *, allow_query: bool = False):
    """校验管理面 token（`ADMIN_AUTH_ENABLED` 关闭时免校验），返回 Settings。

    `allow_query=True` 只给 `<img>` / 直链下载这类带不了自定义请求头的端点用。
    """
    settings = request.app.state.settings
    check_admin(request, settings, allow_query=allow_query)
    return settings


def api_key(request: Request) -> str:
    """给 <img> 用的 token（图片请求带不了自定义头，只能走查询串）。"""
    return (request.query_params.get("api_key")
            or request.headers.get("X-Admin-Token")
            or "")


def error_response(exc: Exception) -> JSONResponse:
    """把内部错误翻译成固定形状：200+固定 code（未配置/未授权）或 502（上游失败）。

    未配置/未授权返回 200 是有意的：前端据此显示「去登录」而不是「0 条结果」。
    """
    if isinstance(exc, StashDBError):
        if exc.code in ("not_configured", "not_authorized"):
            return JSONResponse({"error": exc.code, "detail": exc.detail}, status_code=200)
        return JSONResponse({"error": exc.code, "detail": exc.detail}, status_code=502)
    log.exception("stashdb 未捕获错误")
    return JSONResponse({"error": "upstream_failed", "detail": str(exc)[:300]}, status_code=502)
