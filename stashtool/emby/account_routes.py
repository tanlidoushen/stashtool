"""Emby 系统 / 用户 / 视图与媒体库磁贴 helpers（从 `emby/router.py` 抽出）。

- `libraries(settings, request=None, include_hidden=False)` 仍是管理 API 与 Emby
  路由共用的库磁贴清单（公共模式按 `PUBLIC_HIDE_LIBRARIES` 藏库）；
- `_libraries/_library_id/_resolve_library_id` 解析库 id（Thru3D 32hex GUID 兼容）；
- `router` 挂 `/System/Info*`、`/Users/*`、`/UserViews`、`/Library/VirtualFolders`、
  `/Users/{user_id}/Items/Root`。列表(`/Items`)与条目详情仍留在 `router.py`。
"""
from __future__ import annotations

from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from .. import library_filters
from . import compat, dto
from .request_params import settings_of

router = APIRouter()


def libraries(settings, request: Optional[Request] = None,
              include_hidden: bool = False) -> List[Dict[str, Any]]:
    """当前生效的媒体库磁贴（纯函数版本，管理 API 也用它）。

    `include_hidden=True` 跳过公共模式的藏库过滤 —— 管理界面「公共模式」要能
    看到并取消隐藏那些当前被藏起来的库，否则一旦打开公共模式就再也点不到它们。
    """
    order = settings.get("LIBRARY_ORDER") or []
    tiles: Dict[str, Dict[str, Any]] = {
        "stash-scenes": {"id": "stash-scenes", "name": "场景", "collection_type": "movies"},
        "stash-performers": {"id": "stash-performers", "name": "演员", "collection_type": ""},
        "stash-studios": {"id": "stash-studios", "name": "工作室", "collection_type": ""},
        # 上游 sjp 对「合集」库回 CollectionType=movies（不是 boxsets）：
        # 网页端据此选 HomeVideosView，合集 tab 由 IncludeItemTypes=BoxSet 分流。
        "stash-groups": {"id": "stash-groups", "name": "合集", "collection_type": "movies"},
    }
    out: List[Dict[str, Any]] = []
    for lib_id in order:
        if lib_id.startswith("clib-"):
            lib = next((l for l in settings.get("CUSTOM_LIBRARIES") or []
                        if isinstance(l, dict) and l.get("id") == lib_id), None)
            if lib:
                out.append({"id": lib_id, "name": lib.get("name") or lib_id,
                            # 场景库/合集库都是「影片」型（CollectionType=movies）；
                            # 演员/工作室是磁贴型（与内置同名库一致）
                            "collection_type": "" if library_filters.mode_of(lib) in
                            {"performers", "studios"} else "movies"})
            continue
        if lib_id in tiles:
            out.append(tiles[lib_id])
        elif lib_id.startswith("tag-"):
            out.append({"id": lib_id, "name": lib_id.split("-", 1)[1],
                        "collection_type": "movies", "tag": True})
    return out if include_hidden else _apply_public_mode(settings, out)


def _public_mode(settings) -> bool:
    return bool(settings.get("PUBLIC_MODE"))


def _apply_public_mode(settings, tiles: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """公共模式：按清单藏库（对外展示时不想露的演员/标签库）。"""
    if not _public_mode(settings):
        return tiles
    hidden = {str(x) for x in (settings.get("PUBLIC_HIDE_LIBRARIES") or [])}
    return [t for t in tiles if t["id"] not in hidden]


def _libraries(request: Request) -> List[Dict[str, Any]]:
    return libraries(settings_of(request), request)


def _library_id(request: Request, lib_id: str) -> str:
    """可选：Thru3D 要求 32hex；其余客户端保持可读 id。"""
    if not settings_of(request).get("THRU3D_GUID_IDS"):
        return lib_id
    ua = request.headers.get("user-agent") or ""
    if "Dalvik" not in ua:
        return lib_id
    return dto.stable_guid(lib_id)


def _resolve_library_id(request: Request, value: str) -> str:
    if len(value) == 32 and all(c in "0123456789abcdef" for c in value):
        for lib in _libraries(request):
            if dto.stable_guid(lib["id"]) == value:
                return lib["id"]
    return value


# ------------------------------------------------------------------ system

@router.get("/System/Info/Public")
async def system_info_public(request: Request):
    settings = settings_of(request)
    return compat.public_info(
        str(settings.get("SERVER_NAME") or ""),
        str(settings.get("EMBY_REPORTED_VERSION") or ""),
        f"http://{request.url.hostname}:{request.url.port}",
    )


@router.get("/System/Info")
async def system_info(request: Request):
    settings = settings_of(request)
    return compat.system_info(
        str(settings.get("SERVER_NAME") or ""),
        str(settings.get("EMBY_REPORTED_VERSION") or ""),
        f"http://{request.url.hostname}:{request.url.port}",
        int(request.url.port or 8096),
        str(settings.config_dir),
    )


@router.get("/Users/Public")
async def users_public(request: Request):
    """Emby 18 属性 UserDto；强类型客户端缺 Policy/Configuration 会直接报连不上。

    `TEST_USER` 非空时多一张无密码用户卡（调试用，env 置空即关闭）。
    """
    users = [compat.user_dto()]
    if compat.TEST_USER:
        users.append(compat.test_user_dto())
    return users


@router.post("/Users/AuthenticateByName")
async def authenticate_by_name(request: Request):
    settings = settings_of(request)
    # Emby 网页端发的是 form-urlencoded（`Username=…&Pw=…`），第三方客户端发 JSON，
    # 两种都要吃；只按 JSON 解析会让网页端登录永远 401。
    from urllib.parse import parse_qs
    body: Dict[str, Any] = {}
    ctype = (request.headers.get("content-type") or "").lower()
    raw = await request.body()
    try:
        if "application/json" in ctype:
            body = await request.json()
        elif raw:
            body = {k: v[0] for k, v in parse_qs(raw.decode("utf-8", "replace")).items()}
    except Exception:
        body = {}
    user = str(body.get("Username") or body.get("username") or "")
    password = str(body.get("Pw") or body.get("Password") or body.get("password") or "")
    # 调试账号：用户名 == TEST_USER 且密码为空 → 直接发 token
    if compat.is_test_login(user, password):
        return {
            "User": compat.test_user_dto(),
            "AccessToken": settings.get("ACCESS_TOKEN"),
            "ServerId": settings.get("SERVER_ID"),
            "SessionInfo": {"Id": "session-1",
                            "DeviceName": body.get("Device") or "stashtool",
                            "Client": body.get("Client") or "",
                            "ApplicationVersion": body.get("Version") or ""},
        }
    expected_user = str(settings.get("SJS_USER") or "")
    expected_pw = str(settings.get("SJS_PASSWORD") or "")
    if user and expected_user and user != expected_user:
        return JSONResponse({"error": "Invalid username"}, status_code=401)
    if expected_pw and password != expected_pw:
        return JSONResponse({"error": "Invalid password"}, status_code=401)
    token = settings.get("ACCESS_TOKEN")
    return {
        "User": compat.user_dto(user or expected_user),
        "AccessToken": token,
        "ServerId": settings.get("SERVER_ID"),
        "SessionInfo": {"Id": "session-1",
                        "DeviceName": body.get("Device") or "stashtool",
                        "Client": body.get("Client") or "",
                        "ApplicationVersion": body.get("Version") or ""},
    }


@router.get("/Users/Me")
async def users_me(request: Request):
    return compat.user_dto()


@router.get("/Users")
async def users_list(request: Request):
    return await users_public(request)


@router.get("/Users/Query")
async def users_query(request: Request):
    items = [compat.user_dto()]
    return {"Items": items, "TotalRecordCount": len(items)}


# 必须注册在 /Users/Public、/Users/Me、/Users/Query 之后：路径参数会把它们吃掉
@router.get("/Users/{user_id}")
async def user_by_id(user_id: str, request: Request):
    """单用户（`GET /Users/{id}`）。

    缺这条会落 catch-all 回 `{Items:[],TotalRecordCount:0}`，而网页端的
    `playaccessvalidation` 每次播放前都 `getCurrentUser().then(u => u.Policy.EnableMediaPlayback)`，
    `Policy` 为 undefined → TypeError → playbackmanager 把没有 errorCode 的异常统一显示成
    `PlaybackErrorNoCompatibleStream`（「没有兼容的流」）。apiclient 还会把这个坏对象缓存 60s。
    """
    if compat.TEST_USER and user_id == compat.test_user_id():
        return compat.test_user_dto()
    return compat.user_dto()


@router.get("/Users/{user_id}/Policy")
async def user_policy(user_id: str, request: Request):
    return compat.policy()


# ------------------------------------------------------------------ views

@router.get("/Users/{user_id}/Views")
async def user_views(user_id: str, request: Request):
    from . import library_cards

    settings = settings_of(request)
    items = [compat.folder_dto(_library_id(request, lib["id"]), lib["name"],
                               lib.get("collection_type") or "movies",
                               image_tag=library_cards.cover_image_tag(settings, lib["id"]))
             for lib in _libraries(request)]
    return {"Items": items, "TotalRecordCount": len(items)}


@router.get("/UserViews")
async def user_views_alt(request: Request):
    return await user_views("user-1", request)


@router.get("/Library/VirtualFolders")
async def library_virtual_folders(request: Request):
    """`GET /Library/VirtualFolders` —— 上游 sjp 形状：**裸数组**（不是 `{Items}`）。

    网页端「设置 → 媒体库」页、Infuse 的库目录都读它；回 `{Items:[]}` 会让这些页面
    整块空掉（上游 sjp 每个库带 Locations，Infuse 会跳过没有路径的库）。
    """
    return [{"Name": lib["name"],
             "Locations": [f"/stash/{lib['id']}"],
             "CollectionType": lib.get("collection_type") or "movies",
             "ItemId": _library_id(request, lib["id"])}
            for lib in _libraries(request)]


@router.get("/Users/{user_id}/Items/Root")
async def items_root(user_id: str, request: Request):
    """首页根条目：Folder 型 BaseItemDto（不是 CollectionFolder）。

    ChildCount/UnplayedItemCount = 库数量（上游 sjp 实测 10 个磁贴）。
    """
    return compat.root_item_dto(len(_libraries(request)))
