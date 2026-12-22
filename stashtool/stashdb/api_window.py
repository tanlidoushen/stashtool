"""`/window`、`/prefetch` 端点（docs/90 §6.1/§6.2）。

只是 WindowService 的薄壳：`guard` 鉴权 → body 透传 → 错误翻译。
过滤/排序/分页/缓存全在 `window.py`，这里不写业务逻辑（B6 的本地面板复用同一份）。
"""
from __future__ import annotations

import logging
from typing import Any, Dict

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from .guards import error_response, guard
from .runtime import of as runtime_of

log = logging.getLogger("stashtool.stashdb.api")

router = APIRouter()


async def _body(request: Request) -> Dict[str, Any]:
    """读 JSON body：空 body/坏 JSON 都当空对象（端点自己补默认值）。"""
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001
        return {}
    return body if isinstance(body, dict) else {}


def _bad_request(exc: ValueError) -> JSONResponse:
    """参数非法 → 400（不能落进 502「上游失败」，否则前端会去重试）。"""
    return JSONResponse({"error": "bad_request", "detail": str(exc)[:300]}, status_code=400)


@router.post("/window")
async def window(request: Request) -> Any:
    guard(request)
    rt = runtime_of(request)
    body = await _body(request)
    try:
        return await rt.window().query(body)
    except ValueError as exc:
        return _bad_request(exc)
    except Exception as exc:  # noqa: BLE001 —— 统一翻译成固定错误形状
        return error_response(exc)


@router.post("/prefetch")
async def prefetch(request: Request) -> Any:
    guard(request)
    rt = runtime_of(request)
    body = await _body(request)
    try:
        return await rt.window().prefetch(body)
    except ValueError as exc:
        return _bad_request(exc)
    except Exception as exc:  # noqa: BLE001
        return error_response(exc)
