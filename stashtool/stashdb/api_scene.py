"""场景详情页端点（docs/90 §19.1）。

| GET /scene/{id}?refresh= | 单个场景详情（字段与中文标签由 `scene.py` 组装） |

薄壳：UUID 校验、错误形状照 §6.2（未配置/未授权 200 + `{error}`，上游失败 502，
场景不存在 404 `{error:"not_found"}`）。
"""
from __future__ import annotations

import logging
import re
from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from .client import StashDBError
from .guards import error_response, guard
from .runtime import of as runtime_of

log = logging.getLogger("stashtool.stashdb.api_scene")

router = APIRouter()

_UUID_RE = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")


@router.get("/scene/{sid}")
async def scene_detail(request: Request) -> Any:
    guard(request)
    sid = str(request.path_params.get("sid") or "").strip()
    if not _UUID_RE.match(sid):
        return JSONResponse({"error": "bad_request", "detail": "场景 id 必须是 StashDB 的 UUID"},
                            status_code=400)
    refresh = str(request.query_params.get("refresh") or "").lower() in ("1", "true", "yes")
    try:
        return await runtime_of(request).scene().detail(sid, refresh=refresh)
    except StashDBError as exc:
        if exc.code == "not_found":
            return JSONResponse({"error": "not_found", "detail": f"StashDB 上没有这个场景：{sid}"},
                                status_code=404)
        return error_response(exc)
    except Exception as exc:  # noqa: BLE001 —— 统一翻译成固定错误形状
        return error_response(exc)
