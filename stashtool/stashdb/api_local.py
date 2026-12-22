"""管理面「在库」端点：本地场景索引的刷新与批量解析。

契约见 docs/90 §6：

- `POST /refresh-scenes` → `{ok, count}`；`STASHDB_LOCAL_MATCH` 关掉时 `{enabled:false}`
- `POST /resolve-scenes`（`{ids:[stashdb 场景 id]}`）→
  `{results:[{id, found, localId?, url?}]}`；去重、保持请求顺序、空数组回 `{results:[]}`；
  索引不可用回 `{error:"scene index unavailable"}`

本地 Stash 客户端不在 Runtime 上（在 `request.app.state.stash`），所以每个端点
都要先 `set_stash()` 再让索引干活。
"""
from __future__ import annotations

import logging
from typing import Any, Dict, List

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from .guards import guard
from .runtime import of as runtime_of

log = logging.getLogger("stashtool.stashdb.api")

router = APIRouter()

UNAVAILABLE = {"error": "scene index unavailable"}


def _index(request: Request):
    """取进程内索引并注入当前 app 的本地 Stash 客户端。"""
    index = runtime_of(request).local()
    index.set_stash(getattr(request.app.state, "stash", None))
    return index


@router.post("/refresh-scenes")
async def refresh_scenes(request: Request) -> Dict[str, Any]:
    """强制重建本地场景索引（忽略 TTL），返回映射条数。"""
    settings = guard(request)
    if not settings.get("STASHDB_LOCAL_MATCH"):
        return {"enabled": False}
    try:
        count = await _index(request).force_refresh()
    except Exception as exc:  # noqa: BLE001 —— 形状固定，前端按 ok=false 提示
        log.warning("[stashdb] 本地场景索引刷新失败：%s", exc)
        return {"ok": False, "error": "scene index unavailable"}
    return {"ok": True, "count": count}


@router.post("/resolve-scenes")
async def resolve_scenes(request: Request) -> Any:
    """批量解析 stashdb 场景 id → 本地场景 id / 播放地址。"""
    settings = guard(request)
    if not settings.get("STASHDB_LOCAL_MATCH"):
        # 与 Go 侧同口径：前端拿到 enabled:false 就静默跳过「在库」逻辑。
        return {"enabled": False}
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001 —— 坏 body 明确报错，不当成空查询
        return JSONResponse({"error": "bad json"}, status_code=400)
    if not isinstance(body, dict):
        return JSONResponse({"error": "bad json"}, status_code=400)

    raw = body.get("ids")
    ids: List[str] = []
    seen = set()
    if isinstance(raw, list):
        for item in raw:
            if not isinstance(item, str):
                continue
            value = item.strip()
            if not value or value in seen:
                continue
            seen.add(value)
            ids.append(value)
    if not ids:
        # 空数组（或全被去重成空）直接回空结果，不去碰索引
        return {"results": []}

    index = _index(request)
    if not await index.ensure_fresh():
        return UNAVAILABLE

    results: List[Dict[str, Any]] = []
    for stashdb_id in ids:
        local_id = index.resolve(stashdb_id)
        row: Dict[str, Any] = {"id": stashdb_id, "found": bool(local_id)}
        if local_id:
            row["localId"] = local_id
            url = index.play_url(local_id)
            if url:
                row["url"] = url
        results.append(row)
    return {"results": results}
