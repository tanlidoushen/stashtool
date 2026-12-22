"""工作室详情页端点（docs/90 §14）。

| GET /studio/{id}                                   | 详情（含作品数/子工作室数/演员数）      |
| GET /studio/{id}/scenes?page&per_page&scope=all|self&tags&tagmod&sort&dir&date_from&date_to | 场景（all 含子工作室） |
| GET /studio/{id}/performers?page&per_page&q&gender&sort&dir= | 演员                     |
| GET /studio/{id}/substudios?page&per_page&q&sort&dir=  | 子工作室                          |

薄壳：参数校验与错误形状同演员页（§13.2），业务在 `studio.py`。
"""
from __future__ import annotations

import logging
import re
from typing import Any, List

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from . import queries
from .client import StashDBError
from .guards import error_response, guard
from .runtime import of as runtime_of

log = logging.getLogger("stashtool.stashdb.api_studio")

router = APIRouter()

_UUID_RE = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")

_MAX_TAGS = 30
# 筛选「标签组」= 「⚙ 语料」配置里的组 key（150 个 tag id 不走 URL）
_GROUP_KEY_RE = re.compile(r"^[A-Za-z0-9_.-]{1,48}$")


def _csv_ids(raw: str, label: str) -> List[str]:
    """`a,b` → id 列表：逐项校验 UUID、去重、上限 30；非法直接 400（不静默丢弃）。"""
    ids: List[str] = []
    seen = set()
    for chunk in str(raw or "").split(","):
        value = chunk.strip()
        if not value:
            continue
        if not _UUID_RE.match(value):
            raise ValueError(f"{label} 里不是合法的 StashDB UUID：{value[:40]}")
        if value.lower() in seen:
            continue
        seen.add(value.lower())
        ids.append(value)
    if len(ids) > _MAX_TAGS:
        raise ValueError(f"{label} 最多 {_MAX_TAGS} 个")
    return ids


def _bad_request(detail: str) -> JSONResponse:
    return JSONResponse({"error": "bad_request", "detail": detail}, status_code=400)


def _not_found(sid: str) -> JSONResponse:
    return JSONResponse({"error": "not_found", "detail": f"StashDB 上没有这个工作室：{sid}"},
                        status_code=404)


def _sid(request: Request) -> str:
    return str(request.path_params.get("sid") or "").strip()


def _truthy(raw: Any) -> bool:
    return str(raw or "").strip().lower() in ("1", "true", "yes")


@router.get("/studio/{sid}")
async def studio_detail(request: Request) -> Any:
    guard(request)
    sid = _sid(request)
    if not _UUID_RE.match(sid):
        return _bad_request("工作室 id 必须是 StashDB 的 UUID")
    try:
        return await runtime_of(request).studio().detail(sid, refresh=_truthy(request.query_params.get("refresh")))
    except StashDBError as exc:
        if exc.code == "not_found":
            return _not_found(sid)
        return error_response(exc)
    except Exception as exc:  # noqa: BLE001
        return error_response(exc)


@router.get("/studio/{sid}/scenes")
async def studio_scenes(request: Request) -> Any:
    guard(request)
    sid = _sid(request)
    if not _UUID_RE.match(sid):
        return _bad_request("工作室 id 必须是 StashDB 的 UUID")
    params = request.query_params
    try:
        tags = _csv_ids(params.get("tags") or "", "tags")
        tag_modifier = queries.normalize_tag_modifier(
            params.get("tagmod") or params.get("tag_modifier") or queries.DEFAULT_TAG_MODIFIER)
    except ValueError as exc:
        return _bad_request(str(exc))
    tag_group = str(params.get("tag_group") or params.get("tagGroup") or "").strip()
    if tag_group and not _GROUP_KEY_RE.match(tag_group):
        return _bad_request("tag_group 非法（应是语料组 key，仅字母数字 / _ - .）")
    try:
        return await runtime_of(request).studio().scenes(
            sid,
            page=params.get("page"),
            per_page=params.get("per_page"),
            scope=params.get("scope") or "all",
            tags=tags,
            tag_modifier=tag_modifier,
            sort=params.get("sort") or "",
            direction=params.get("dir") or params.get("direction") or "",
            date_from=params.get("date_from") or 0,
            date_to=params.get("date_to") or 0,
            refresh=_truthy(params.get("refresh")),
            tag_group=tag_group,
        )
    except StashDBError as exc:
        if exc.code == "not_found":
            return _not_found(sid)
        return error_response(exc)
    except Exception as exc:  # noqa: BLE001
        return error_response(exc)


@router.get("/studio/{sid}/performers")
async def studio_performers(request: Request) -> Any:
    guard(request)
    sid = _sid(request)
    if not _UUID_RE.match(sid):
        return _bad_request("工作室 id 必须是 StashDB 的 UUID")
    params = request.query_params
    try:
        return await runtime_of(request).studio().performers(
            sid,
            params.get("page"),
            params.get("per_page"),
            params.get("q") or "",
            params.get("gender") or "",
            params.get("sort") or "",
            params.get("dir") or params.get("direction") or "",
            refresh=_truthy(params.get("refresh")),
        )
    except StashDBError as exc:
        if exc.code == "not_found":
            return _not_found(sid)
        return error_response(exc)
    except Exception as exc:  # noqa: BLE001
        return error_response(exc)


@router.get("/studio/{sid}/substudios")
async def studio_substudios(request: Request) -> Any:
    guard(request)
    sid = _sid(request)
    if not _UUID_RE.match(sid):
        return _bad_request("工作室 id 必须是 StashDB 的 UUID")
    params = request.query_params
    try:
        return await runtime_of(request).studio().substudios(
            sid,
            params.get("page"),
            params.get("per_page"),
            params.get("q") or "",
            params.get("sort") or "",
            params.get("dir") or params.get("direction") or "",
            refresh=_truthy(params.get("refresh")),
        )
    except StashDBError as exc:
        if exc.code == "not_found":
            return _not_found(sid)
        return error_response(exc)
    except Exception as exc:  # noqa: BLE001
        return error_response(exc)
