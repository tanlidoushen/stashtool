"""标签搜索 / 名字解析 / 收藏标签端点（docs/90 §6）。

前缀由父路由装配（`/admin/api/stashdb`），本文件只声明四个端点：

- `GET  /tag-search?q=&limit=`  本地中文/别名搜索 + 可选 stashdb 兜底
- `GET  /tags/resolve?names=a,b` 页面标签名 → 本地主名（别名反查）
- `GET  /fav-tags`、`POST /fav-tags`、`DELETE /fav-tags?id=`  收藏标签

约定：每个端点第一行 `guard(request)`；异常统一走 `error_response`（未配置/未授权回
200 + 固定 code，上游失败回 502），不要静默回空列表冒充「没有结果」。
"""
from __future__ import annotations

from typing import Any, Dict, List

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from .client import StashDBError
from .favtags import FavTagStore
from .guards import error_response, guard
from .runtime import of as runtime_of

router = APIRouter()


def _tag_index(request: Request):
    """取标签索引，并把当前 app 的本地 Stash 客户端注入进去。"""
    rt = runtime_of(request)
    index = rt.tags()
    # 本地 Stash 客户端挂在 app.state 上（Runtime 不持有），每请求注入一次
    index.bind_stash(getattr(request.app.state, "stash", None))
    return index


def _config_limit(settings) -> int:
    conf = settings.get("STASHDB_TAG_SEARCH") or {}
    if not isinstance(conf, dict):
        return 0
    try:
        return max(0, int(conf.get("limit") or 0))
    except (TypeError, ValueError):
        return 0


def _limit(settings, raw: Any) -> int:
    """查询串的 `limit` 覆盖配置默认值；非法值忽略，0 = 不限制。"""
    limit = _config_limit(settings)
    if raw is not None and str(raw).strip() != "":
        try:
            value = int(raw)
        except (TypeError, ValueError):
            return limit
        if value >= 0:
            return value
    return limit


def _local_enabled(settings) -> bool:
    return bool(str(settings.get("STASH_URL") or "").strip())


@router.get("/tag-search")
async def tag_search(request: Request) -> Any:
    guard(request)
    settings = request.app.state.settings
    q = (request.query_params.get("q") or "").strip()
    if not q:
        return {"enabled": True, "results": []}
    if not _local_enabled(settings):
        return {"enabled": False}
    limit = _limit(settings, request.query_params.get("limit"))
    try:
        return await _tag_index(request).search(q, limit)
    except StashDBError as exc:
        return error_response(exc)
    except Exception as exc:  # noqa: BLE001
        return error_response(exc)


@router.get("/tags/resolve")
async def tags_resolve(request: Request) -> Any:
    guard(request)
    settings = request.app.state.settings
    if not _local_enabled(settings):
        return {"enabled": False}
    raw = request.query_params.get("names") or ""
    names: List[str] = [part.strip() for part in raw.split(",") if part.strip()]
    try:
        return await _tag_index(request).resolve(names)
    except StashDBError as exc:
        return error_response(exc)
    except Exception as exc:  # noqa: BLE001
        return error_response(exc)


@router.get("/tags/by-ids")
async def tags_by_ids(request: Request) -> Any:
    """按 stashdb tag id 批量取展示名（语料组编辑器回显已选标签用）。"""
    guard(request)
    raw = request.query_params.get("ids") or ""
    ids = [part.strip() for part in raw.split(",") if part.strip()][:500]
    if not ids:
        return {"enabled": True, "results": []}
    index = _tag_index(request)
    try:
        rows = await index.info_many(ids)
    except StashDBError as exc:
        return error_response(exc)
    except Exception as exc:  # noqa: BLE001
        return error_response(exc)
    return {"enabled": _local_enabled(request.app.state.settings), "results": rows}


@router.get("/fav-tags")
async def fav_tags_list(request: Request) -> Any:
    guard(request)
    return {"tags": FavTagStore(runtime_of(request)).all()}


@router.post("/fav-tags")
async def fav_tags_add(request: Request) -> Any:
    guard(request)
    try:
        body: Dict[str, Any] = await request.json()
    except Exception:  # noqa: BLE001 —— 空 body/坏 JSON 都按「缺 id」处理
        body = {}
    if not isinstance(body, dict):
        body = {}
    tag_id = str(body.get("id") or "").strip()
    if not tag_id:
        return JSONResponse({"error": "missing_id", "detail": "id 必填"},
                            status_code=400)
    store = FavTagStore(runtime_of(request))
    try:
        tags = await store.add(tag_id, str(body.get("name") or ""))
    except OSError as exc:
        return JSONResponse({"error": "write_failed", "detail": str(exc)[:300]},
                            status_code=500)
    return {"tags": tags}


@router.delete("/fav-tags")
async def fav_tags_remove(request: Request) -> Any:
    guard(request)
    tag_id = (request.query_params.get("id") or "").strip()
    if not tag_id:
        return JSONResponse({"error": "missing_id", "detail": "id 必填"},
                            status_code=400)
    store = FavTagStore(runtime_of(request))
    try:
        tags = await store.remove(tag_id)
    except OSError as exc:
        return JSONResponse({"error": "write_failed", "detail": str(exc)[:300]},
                            status_code=500)
    return {"tags": tags}
