"""演员 / 工作室名称搜索端点（筛选面板的实体选择器，docs/90 §20）。

| GET /entity-search?type=performer|studio&q=&limit= | 按名字搜演员/工作室；q 是 UUID 或详情页链接时按 id 反查 |

为什么单独一个端点：浏览页的「演员 / 工作室」条件原来是两个 UUID 输入框（用户要先去详情页
复制 ID），演员页的工作室筛选原来是一屏几百个 chip。两处都需要「输入名字 → 选中」这一种交互，
上游 `searchPerformers` / `searchStudio` 正好提供（部署版实测可用，见 docs/90 §20）。
"""
from __future__ import annotations

import logging
import re
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from . import labels, queries
from .client import StashDBError
from .guards import error_response, guard
from .runtime import of as runtime_of

log = logging.getLogger("stashtool.stashdb.api_search")

router = APIRouter()

_UUID_RE = re.compile(r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}")
_KINDS = ("performer", "studio")
_MAX_TERM = 80
_MAX_LIMIT = 30


def _bad_request(detail: str) -> JSONResponse:
    return JSONResponse({"error": "bad_request", "detail": detail}, status_code=400)


def _limit(raw: Any) -> int:
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return 12
    return max(1, min(_MAX_LIMIT, value))


def _performer_row(item: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    if not item or not item.get("id"):
        return None
    gender = item.get("gender") or ""
    images = item.get("images") or []
    return {
        "id": item.get("id"),
        "name": item.get("name") or "",
        "gender": gender,
        "genderIcon": labels.gender_icon(gender),
        "genderLabel": labels.gender_label(gender),
        "sceneCount": int(item.get("scene_count") or 0),
        "imageId": (images[0] or {}).get("id") if images else "",
    }


def _studio_row(item: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    if not item or not item.get("id"):
        return None
    parent = item.get("parent") or {}
    return {
        "id": item.get("id"),
        "name": item.get("name") or "",
        "parentId": parent.get("id") or "",
        "parentName": parent.get("name") or "",
        "aliases": [alias for alias in (item.get("aliases") or []) if alias],
    }


@router.get("/entity-search")
async def entity_search(request: Request) -> Any:
    """演员/工作室搜索：名字（≥1 字符）或 UUID/详情页链接，两种输入都收。"""
    guard(request)
    params = request.query_params
    kind = (params.get("type") or "performer").strip().lower()
    if kind not in _KINDS:
        return _bad_request("type 只能是 performer / studio")
    raw = (params.get("q") or "").strip()
    term = raw[:_MAX_TERM]
    if not term:
        return {"type": kind, "term": "", "results": []}
    limit = _limit(params.get("limit"))
    session = runtime_of(request).session
    uuid_match = _UUID_RE.search(term)
    results: List[Dict[str, Any]] = []
    try:
        if uuid_match:
            # 粘贴的是详情页链接 / 裸 UUID：按 id 精确反查（名字由上游给，芯片不会只剩 8 位 id）
            target_id = uuid_match.group(0)
            if kind == "performer":
                data = await session.graphql(queries.build_find_performer_by_id_query(),
                                             {"id": target_id})
                row = _performer_row(data.get("findPerformer"))
            else:
                data = await session.graphql(queries.build_find_studio_by_id_query(),
                                             {"id": target_id})
                row = _studio_row(data.get("findStudio"))
            if row:
                results = [row]
        elif kind == "performer":
            data = await session.graphql(queries.build_search_performers_query(),
                                         {"term": term, "limit": limit})
            payload = data.get("searchPerformers") or {}
            for item in payload.get("performers") or []:
                row = _performer_row(item)
                if row:
                    results.append(row)
        else:
            data = await session.graphql(queries.build_search_studios_query(),
                                         {"term": term, "limit": limit})
            for item in data.get("searchStudio") or []:
                row = _studio_row(item)
                if row:
                    results.append(row)
    except StashDBError as exc:
        return error_response(exc)
    except Exception as exc:  # noqa: BLE001 —— 统一翻译成固定错误形状
        log.warning("entity-search 失败：%s", exc)
        return error_response(exc)
    return {"type": kind, "term": term, "results": results}
