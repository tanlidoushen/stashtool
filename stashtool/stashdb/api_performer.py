"""演员详情页端点（docs/90 §13.2）。

| GET /performer/{id}                     | 详情（含中文标签）                       |
| GET /performer/{id}/scenes?page&per_page&studios=&tags=&tagmod=&local= | 出演场景（`sort: DATE DESC`，可选标签筛选 / 本地库筛选 none-hide-only） |
| GET /performer/{id}/pairings?page&per_page&q&gender&sort&dir= | 场景搭档 + 共同作品数 |

薄壳：参数校验（UUID / 白名单）在端点里做，业务与缓存全在 `performer.py`。
错误形状照 §6.2：未配置/未授权 200 + `{error}`，上游失败 502，演员不存在 404 `{error:"not_found"}`。
"""
from __future__ import annotations

import logging
import re
from typing import Any, List

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from .client import StashDBError
from .guards import error_response, guard
from . import tpdb as tpdb_mod
from .queries import DEFAULT_TAG_MODIFIER, normalize_tag_modifier
from .runtime import of as runtime_of

log = logging.getLogger("stashtool.stashdb.api_performer")

router = APIRouter()

# stash-box 的 id 是 UUID；只放行这个形态（拼进上游变量前先挡住脏输入）。
_UUID_RE = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")
# 筛选「标签组」= 「⚙ 语料」配置里的组 key（不直接把 150 个 tag id 塞进 URL）
_GROUP_KEY_RE = re.compile(r"^[A-Za-z0-9_.-]{1,48}$")

_MAX_STUDIOS = 30
_MAX_TAGS = 30


def _bad_request(detail: str) -> JSONResponse:
    return JSONResponse({"error": "bad_request", "detail": detail}, status_code=400)


def _not_found(pid: str) -> JSONResponse:
    return JSONResponse({"error": "not_found", "detail": f"StashDB 上没有这个演员：{pid}"},
                        status_code=404)


def _pid(request: Request) -> str:
    return str(request.path_params.get("pid") or "").strip()


def _csv_ids(raw: str, label: str) -> List[str]:
    """`a,b` → id 列表：逐项校验 UUID、去重、上限 30；非法直接 400（不静默丢弃）。"""
    ids: List[str] = []
    for chunk in str(raw or "").split(","):
        value = chunk.strip()
        if not value:
            continue
        if not _UUID_RE.match(value):
            raise ValueError(f"{label} 里不是合法的 StashDB UUID：{value[:40]}")
        if value.lower() in {item.lower() for item in ids}:
            continue
        ids.append(value)
    if len(ids) > _MAX_STUDIOS:
        raise ValueError(f"{label} 最多 {_MAX_STUDIOS} 个")
    return ids


@router.get("/performer/{pid}")
async def performer_detail(request: Request) -> Any:
    guard(request)
    pid = _pid(request)
    if not _UUID_RE.match(pid):
        return _bad_request("演员 id 必须是 StashDB 的 UUID")
    refresh = str(request.query_params.get("refresh") or "").lower() in ("1", "true", "yes")
    try:
        return await runtime_of(request).performer().detail(pid, refresh=refresh)
    except StashDBError as exc:
        if exc.code == "not_found":
            return _not_found(pid)
        return error_response(exc)
    except Exception as exc:  # noqa: BLE001 —— 统一翻译成固定错误形状
        return error_response(exc)


@router.post("/performer/{pid}/favorite")
async def performer_favorite(request: Request) -> Any:
    """收藏/取消收藏演员（docs/90 §13；用 API Key 的账号身份写上游）。"""
    guard(request)
    pid = _pid(request)
    if not _UUID_RE.match(pid):
        return _bad_request("演员 id 必须是 StashDB 的 UUID")
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001
        return _bad_request("需要 JSON：{favorite: true|false}")
    if not isinstance(body, dict) or not isinstance(body.get("favorite"), bool):
        return _bad_request("favorite 必须是布尔值（true=收藏，false=取消收藏）")
    try:
        result = await runtime_of(request).performer().set_favorite(pid, body["favorite"])
    except StashDBError as exc:
        if exc.code == "not_found":
            return _not_found(pid)
        return error_response(exc)
    except Exception as exc:  # noqa: BLE001
        return error_response(exc)
    return {"ok": True, **result}


@router.get("/performer/{pid}/scenes")
async def performer_scenes(request: Request) -> Any:
    guard(request)
    pid = _pid(request)
    if not _UUID_RE.match(pid):
        return _bad_request("演员 id 必须是 StashDB 的 UUID")
    params = request.query_params
    try:
        studios = _csv_ids(params.get("studios") or "", "studios")
        tags = _csv_ids(params.get("tags") or "", "tags")
    except ValueError as exc:
        return _bad_request(str(exc))
    try:
        tag_modifier = normalize_tag_modifier(
            params.get("tagmod") or params.get("tag_modifier") or DEFAULT_TAG_MODIFIER)
    except ValueError as exc:
        return _bad_request(str(exc) + "（ALL / OR（别名 ANY）/ EXCLUDE）")
    tag_group = str(params.get("tag_group") or params.get("tagGroup") or "").strip()
    if tag_group and not _GROUP_KEY_RE.match(tag_group):
        return _bad_request("tag_group 非法（应是语料组 key，仅字母数字 / _ - .）")
    if tag_modifier == "EXCLUDE" and not tags and not tag_group:
        return _bad_request("tagmod=EXCLUDE 但没有给 tags：会变成「不过滤」")
    refresh = str(params.get("refresh") or "").lower() in ("1", "true", "yes")
    parent = str(params.get("parent") or "").strip()
    if parent and not _UUID_RE.match(parent):
        return _bad_request("parent 必须是 StashDB 的 UUID（父工作室/网络）")
    local_mode = str(params.get("local") or params.get("local_filter") or "").lower()
    if local_mode in ("hide", "only"):
        # 本地索引的 Stash 客户端靠端点注入（与 `api_local.refresh_scenes` 同一做法）：
        # 不注入时 `_sync_all` 会抛「客户端未注入」，本地库筛选会静默退化成空集。
        try:
            runtime_of(request).local().set_stash(getattr(request.app.state, "stash", None))
        except Exception as exc:  # noqa: BLE001 —— 注入失败只是本地筛选不可用
            log.warning("[stashdb] 演员页本地索引注入失败：%s", exc)
    try:
        return await runtime_of(request).performer().scenes(
            pid, params.get("page"), params.get("per_page"), studios,
            tags, tag_modifier,
            params.get("sort") or "", params.get("dir") or params.get("direction") or "",
            params.get("date_from") or 0, params.get("date_to") or 0, parent,
            refresh=refresh,
            local_filter=local_mode,
            tag_group=tag_group)
    except StashDBError as exc:
        if exc.code == "not_found":
            return _not_found(pid)
        return error_response(exc)
    except Exception as exc:  # noqa: BLE001
        return error_response(exc)


@router.get("/performer/{pid}/tpdb")
async def performer_tpdb(request: Request) -> Any:
    """演员页「TPDB 场景」页签（docs/90 §34）。

    本地 Stash 里按 stash_id 找到演员 → 取身上的 theporndb 链接 → TPDB API 拉这个演员的场景。
    没映射/没链接不算错误（200 + `linked:false` + `reason`），前端给一句人话提示；
    API Key 缺失也是 200 + `error:"tpdb_key_missing"`（同「未配置」的既有口径）。

    查询参数：`page / per_page / refresh` + 筛选 `q / sites / tags / tagmod /
    date_from / date_to / local(hide|only)` + 排序 `sort(default|date|duration|title) / dir(ASC|DESC)`。
    带任何条件时后端先拉全量再本地过滤（TPDB 上游没有筛选参数），见 `tpdb.py` 模块说明。
    """
    guard(request)
    pid = _pid(request)
    if not _UUID_RE.match(pid):
        return _bad_request("演员 id 必须是 StashDB 的 UUID")
    params = request.query_params
    refresh = str(params.get("refresh") or "").lower() in ("1", "true", "yes")

    sort = str(params.get("sort") or "").strip().lower()
    if sort and sort not in tpdb_mod.SORTS:
        return _bad_request(f"sort 只能是 {' / '.join(tpdb_mod.SORTS)}")
    direction = str(params.get("dir") or params.get("direction") or "").strip().upper()
    if direction and direction not in ("ASC", "DESC"):
        return _bad_request("dir 只能是 ASC / DESC")
    local_mode = str(params.get("local") or params.get("local_filter") or "").strip().lower()
    if local_mode and local_mode not in ("none", "hide", "only"):
        return _bad_request("local 只能是 none / hide / only")
    try:
        tag_modifier = normalize_tag_modifier(
            params.get("tagmod") or params.get("tag_modifier") or DEFAULT_TAG_MODIFIER)
    except ValueError as exc:
        return _bad_request(str(exc) + "（ALL / OR（别名 ANY）/ EXCLUDE）")

    service = runtime_of(request).tpdb()
    # 本地 Stash 客户端与本地索引一样靠端点注入（`app.state.stash`）
    service.set_stash(getattr(request.app.state, "stash", None))
    try:
        return await service.scenes(
            pid, params.get("page"), params.get("per_page"), refresh=refresh,
            query=params.get("q") or "",
            sites=params.get("sites") or "",
            tags=params.get("tags") or "",
            tag_modifier=tag_modifier,
            date_from=params.get("date_from") or 0,
            date_to=params.get("date_to") or 0,
            sort=sort,
            direction=direction,
            local=local_mode,
            facets=str(params.get("facets") or "").lower() in ("1", "true", "yes"),
        )
    except StashDBError as exc:
        if exc.code == "tpdb_key_missing":
            return JSONResponse({"error": exc.code, "detail": exc.detail}, status_code=200)
        return error_response(exc)
    except Exception as exc:  # noqa: BLE001
        return error_response(exc)


@router.get("/performer/{pid}/tpdb/facets")
async def performer_tpdb_facets(request: Request) -> Any:
    """筛选面板的候选项（站点 / 标签 + 总条数）：后台预取全量时调一次。"""
    guard(request)
    pid = _pid(request)
    if not _UUID_RE.match(pid):
        return _bad_request("演员 id 必须是 StashDB 的 UUID")
    refresh = str(request.query_params.get("refresh") or "").lower() in ("1", "true", "yes")
    service = runtime_of(request).tpdb()
    service.set_stash(getattr(request.app.state, "stash", None))
    try:
        return await service.all_scenes(pid, refresh=refresh)
    except StashDBError as exc:
        if exc.code == "tpdb_key_missing":
            return JSONResponse({"error": exc.code, "detail": exc.detail}, status_code=200)
        return error_response(exc)
    except Exception as exc:  # noqa: BLE001
        return error_response(exc)


@router.get("/performer/{pid}/pairings")
async def performer_pairings(request: Request) -> Any:
    guard(request)
    pid = _pid(request)
    if not _UUID_RE.match(pid):
        return _bad_request("演员 id 必须是 StashDB 的 UUID")
    params = request.query_params
    refresh = str(params.get("refresh") or "").lower() in ("1", "true", "yes")
    try:
        return await runtime_of(request).performer().pairings(
            pid,
            params.get("page"),
            params.get("per_page"),
            params.get("q") or "",
            params.get("gender") or "",
            params.get("sort") or "",
            params.get("dir") or params.get("direction") or "",
            refresh=refresh,
        )
    except StashDBError as exc:
        if exc.code == "not_found":
            return _not_found(pid)
        return error_response(exc)
    except Exception as exc:  # noqa: BLE001
        return error_response(exc)
