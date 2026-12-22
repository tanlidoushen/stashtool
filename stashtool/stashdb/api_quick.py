"""`/quick-tags` 端点（docs/90 §6、§7.8）。

只是 `QuickTagStore` 的薄壳：`guard` 鉴权 → 读 body → 错误翻译。
同步/调度/语料读写全在 `quicktags.py`；`/window` 的 `localKey` 分支由
`window.WindowService._local_window` 转发到 `QuickTagStore.local_window`（同一份实现）。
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
    """读 JSON body：空 body / 坏 JSON 都当空对象（端点自己补默认值）。"""
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001
        return {}
    return body if isinstance(body, dict) else {}


def _bad_request(detail: str) -> JSONResponse:
    """参数非法 → 400（未知 key 不能落进 502「上游失败」，否则前端会去重试）。"""
    return JSONResponse({"ok": False, "error": "bad_request", "detail": detail[:300]},
                        status_code=400)


@router.get("/quick-tags")
async def quick_tags(request: Request) -> Any:
    """各快捷标签的语料状态（不含数据本体）。"""
    guard(request)
    rt = runtime_of(request)
    try:
        return rt.quick().status()
    except Exception as exc:  # noqa: BLE001 —— 统一翻译成固定错误形状
        return error_response(exc)


@router.post("/quick-tags/settings")
async def quick_tags_settings(request: Request) -> Any:
    """全局：定时抓取开关 + 默认周期 + 磁盘上限（`STASHDB_QUICK_*`）。"""
    guard(request)
    rt = runtime_of(request)
    body = await _body(request)
    try:
        return rt.quick().patch_settings(body)
    except ValueError as exc:
        return _bad_request(str(exc))
    except Exception as exc:  # noqa: BLE001
        return error_response(exc)


@router.post("/quick-tags")
async def quick_tags_add(request: Request) -> Any:
    """新增一条语料：`{tagIds[]（兼容 tagId）, tagMatch, name, label?, schedule?, syncCron?, reconcileCron?, maxItems?}`。"""
    guard(request)
    rt = runtime_of(request)
    body = await _body(request)
    try:
        return rt.quick().add_tag(body)
    except ValueError as exc:
        return _bad_request(str(exc))
    except Exception as exc:  # noqa: BLE001
        return error_response(exc)


@router.patch("/quick-tags/{key}")
async def quick_tags_patch(request: Request, key: str) -> Any:
    """改周期 / 暂停恢复 / 一次性⇄定时（`{syncCron?, reconcileCron?, maxItems?, schedule?, enabled?, label?, tagIds?, tagMatch?}`）。"""
    guard(request)
    rt = runtime_of(request)
    body = await _body(request)
    try:
        return rt.quick().patch_tag(key, body)
    except ValueError as exc:
        return _bad_request(str(exc))
    except Exception as exc:  # noqa: BLE001
        return error_response(exc)


@router.delete("/quick-tags/{key}")
async def quick_tags_delete(request: Request, key: str, purge: int = 0) -> Any:
    """删除语料；`purge=1` 连 jsonl/meta 一起删（腾磁盘）。"""
    guard(request)
    rt = runtime_of(request)
    try:
        return await rt.quick().delete_tag(key, purge=bool(purge))
    except ValueError as exc:
        return _bad_request(str(exc))
    except Exception as exc:  # noqa: BLE001
        return error_response(exc)


@router.post("/quick-tags/{key}/cancel")
async def quick_tags_cancel(request: Request, key: str) -> Any:
    """取消进行中的抓取：清 `.tmp`，保留上一份可用语料。"""
    guard(request)
    rt = runtime_of(request)
    try:
        return await rt.quick().cancel(key)
    except ValueError as exc:
        return _bad_request(str(exc))
    except Exception as exc:  # noqa: BLE001
        return error_response(exc)


@router.post("/quick-tags/sync")
async def quick_tags_sync(request: Request) -> Any:
    """触发一次同步（后台跑，立即返回）；`full=true` 强制全量重抓重写。"""
    guard(request)
    rt = runtime_of(request)
    body = await _body(request)
    key = str(body.get("key") or request.query_params.get("key") or "").strip()
    if not key:
        return _bad_request("缺少 key")
    raw_full = body.get("full")
    if raw_full is None:
        raw_full = request.query_params.get("full") in ("1", "true", "yes", "on")
    try:
        return await rt.quick().sync(key, full=bool(raw_full), background=True)
    except ValueError as exc:      # 未知 key / 参数非法
        return _bad_request(str(exc))
    except Exception as exc:  # noqa: BLE001
        return error_response(exc)
