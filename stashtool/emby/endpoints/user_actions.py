"""M3+ 用户动作回写：收藏、已看/未看、收藏列表、删除联动。

- 收藏：场景/合集 → 打 `FAVORITE_TAG` 标签；演员/片商 → Stash 原生 `favorite` 布尔
- 已看/未看：`sceneAddPlay` / `sceneDeletePlay` + 播放位置归零
- 收藏列表：`GET /Users/{uid}/FavoriteItems`（按标签查场景）
- 删除联动：`POST /Items/{id}/Delete` → 转发给 stash-webhook-scanner（软删 + TG 确认），
  成功回 204（Emby 的删除成功语义）；`SCANNER_URL` 留空时回 501，绝不自己去删 Stash 数据

依赖：`stash/tags.py`（get_or_create_tag）、`mapping/image_policy.py`、`mapping/scene.py`。
权威实现：vendor/sjp/patches/emby_compat.py 与 sjp endpoints/user_actions.py，
本文件只换依赖（stashtool 的 settings / stash_query），业务逻辑保持一致。
"""
from __future__ import annotations

import logging
from typing import Any, Dict, Optional

import httpx
from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, Response
from .. import entity_ids
from ..request_params import paging, settings_of

from .. import runtime
from ..mapping import genre as genre_map
from .. import compat as emby_compat
from ..mapping.scene import format_jellyfin_item, is_scene_favorite
from ..runtime import stash_query

log = logging.getLogger("stashtool.emby.actions")

try:  # 共享标签工具（首选）
    from ...stash.tags import get_or_create_tag  # noqa: F401
except Exception:  # noqa: BLE001
    # `stash/tags.py` 里写的是 `from ..runtime import stash_query`，会解析成不存在的
    # stashtool.runtime（该文件不在本任务可改范围）。给一份等价兜底：
    # 按名查标签（大小写不敏感）→ 没有就创建。等 tags.py 修好后自动失效。
    _tag_cache: Dict[str, str] = {}

    async def get_or_create_tag(tag_name: str):  # type: ignore[misc]
        if not tag_name:
            return None
        key = tag_name.strip().lower()
        if key in _tag_cache:
            return _tag_cache[key]
        try:
            res = await stash_query(
                "query FindTags($q: String!) { findTags(filter: {q: $q, per_page: 50}) "
                "{ tags { id name } } }", {"q": tag_name})
            tags = ((res.get("data") or {}).get("findTags") or {}).get("tags") or []
            for tag in tags:
                if (tag.get("name") or "").strip().lower() == key:
                    _tag_cache[key] = tag["id"]
                    return tag["id"]
            res = await stash_query(
                "mutation TagCreate($input: TagCreateInput!) { tagCreate(input: $input) "
                "{ id name } }", {"input": {"name": tag_name}})
            tag = ((res.get("data") or {}) or {}).get("tagCreate")
            if tag:
                _tag_cache[key] = tag["id"]
                log.info("创建标签 %s (id=%s)", tag_name, tag["id"])
                return tag["id"]
        except Exception as exc:  # noqa: BLE001 —— 标签失败不该让端点 500
            log.error("取/建标签 %s 失败: %s", tag_name, exc)
        return None

router = APIRouter()

# 与 router.SCENE_FIELDS 逐字一致：format_jellyfin_item 依赖 updated_at（图片版本）、
# paths.preview（章节/缩略图）等字段，少一个就会静默丢信息。
_SCENE_FIELDS = (
    "id title code date details play_count resume_time last_played_at "
    "files { path basename duration size video_codec audio_codec width height frame_rate bit_rate } "
    "studio { id name tags { name id } parent_studio { id name tags { name id } } } "
    "tags { name id } performers { name id image_path gender birthdate } "
    "captions { language_code caption_type } created_at updated_at "
    "url urls stash_ids { endpoint stash_id } paths { preview }"
)


# Resume / Latest 用 sjp 同款**轻量**字段包：不带 created_at / updated_at / 标签 id。
# 少了 updated_at → ImageTag 版本是 md5('')（上游 sjp 实测 `p29751-d41d8cd9` 那种）；
# 少了标签 id → GenreItems 为空；少了 created_at → 不出现 DateCreated。
# 这不是偷懒，是与上游 sjp 逐键对齐的硬要求。
_LIGHT_SCENE_FIELDS = (
    "id title code date details play_count resume_time last_played_at "
    "files { path basename duration size video_codec audio_codec width height frame_rate bit_rate } "
    "studio { id name tags { name id } parent_studio { id name tags { name id } } } "
    "tags { name } performers { name id image_path } "
    "captions { language_code caption_type } stash_ids { stash_id }"
)


# ------------------------------------------------------------------ helpers

async def _warm_genre() -> None:
    """刷新「哪些标签算 Genre」快照（format_jellyfin_item 同步读它）。

    与 router._items 一致：快照失败只记 debug，不能让列表端点挂掉。
    """
    try:
        await genre_map.genre_allowed_names()
    except Exception as exc:  # noqa: BLE001
        log.debug("genre snapshot failed: %s", exc)


def _empty_items() -> JSONResponse:
    return JSONResponse({"Items": [], "TotalRecordCount": 0, "StartIndex": 0})


async def _tag_id_by_name(name: str) -> Optional[str]:
    """只读查标签 id（收藏列表是 GET，不能顺手创建标签）。"""
    if not name:
        return None
    try:
        return await entity_ids.resolve_entity_id(
            entity_ids.envelope_query(stash_query), "tag", name, cached=False)
    except Exception as exc:  # noqa: BLE001
        log.error("查标签 %s 失败: %s", name, exc)
        return None


def _scene_filter_for_parent(parent_id: str) -> Dict[str, Any]:
    """ParentId → scene_filter 片段（只覆盖列表里真的会出现的容器类型）。"""
    if not parent_id:
        return {}
    if parent_id.startswith(("performer-", "person-")):
        return {"performers": {"value": [parent_id.split("-", 1)[1]], "modifier": "INCLUDES"}}
    if parent_id.startswith("studio-"):
        return {"studios": {"value": [parent_id.split("-", 1)[1]], "modifier": "INCLUDES"}}
    if parent_id.startswith("group-"):
        return {"groups": {"value": [parent_id.split("-", 1)[1]], "modifier": "INCLUDES"}}
    if parent_id.startswith("tagitem-"):
        return {"tags": {"value": [parent_id.split("-", 1)[1]], "modifier": "INCLUDES"}}
    return {}


# ------------------------------------------------------------------ 收藏列表

@router.get("/Users/{user_id}/FavoriteItems")
async def endpoint_user_favorites(user_id: str, request: Request):
    """`GET /Users/{user_id}/FavoriteItems` — 带 FAVORITE_TAG 的场景。"""
    await _warm_genre()
    if not runtime.FAVORITE_TAG:
        return _empty_items()
    tag_id = await _tag_id_by_name(runtime.FAVORITE_TAG)
    if not tag_id:
        return _empty_items()
    limit, start = paging(request, default_limit=100)
    q = (
        "query FindFavorites($tag_ids: [ID!], $per_page: Int!, $page: Int) {"
        "  findScenes("
        "    scene_filter: {tags: {value: $tag_ids, modifier: INCLUDES}},"
        "    filter: {per_page: $per_page, page: $page, sort: \"updated_at\", direction: DESC}"
        "  ) {"
        f"    count scenes {{ {_SCENE_FIELDS} }}"
        "  }"
        "}"
    )
    try:
        res = await stash_query(q, {"tag_ids": [tag_id], "per_page": limit,
                                    "page": start // limit + 1})
    except Exception as exc:  # noqa: BLE001 —— 列表失败回空，不让客户端崩
        log.error("取收藏列表失败: %s", exc)
        return _empty_items()
    payload = (res.get("data") or {}).get("findScenes") or {}
    scenes = payload.get("scenes") or []
    items = [format_jellyfin_item(s) for s in scenes]
    return JSONResponse({"Items": items,
                         "TotalRecordCount": int(payload.get("count") or len(items)),
                         "StartIndex": start})


# ------------------------------------------------------------------ 收藏开关

def _extract_performer_id(item_id: str) -> str:
    """客户端可能发三种演员 id：performer-<n>、person-<n>、person-performer-<n>（Swiftfin）。"""
    if item_id.startswith("person-performer-"):
        return item_id[len("person-performer-"):]
    if item_id.startswith("performer-"):
        return item_id[len("performer-"):]
    return item_id[len("person-"):]


async def _toggle_scene_favorite(item_id: str, add: bool) -> bool:
    """场景收藏 = FAVORITE_TAG 标签增删。

    写完后读回标签核对，Upstream 写失败（GraphQL 报错被吞、标签没落库）时返回 False，
    调用方据此回 500，绝不假装成功。
    """
    raw_id = item_id.split("-", 1)[1]
    tag_id = await get_or_create_tag(runtime.FAVORITE_TAG)
    if not tag_id:
        log.warning("收藏失败 %s：Stash 里取不到标签 %s", item_id, runtime.FAVORITE_TAG)
        return False
    try:
        res = await stash_query(
            "query($id: ID!) { findScene(id: $id) { id tags { id } } }", {"id": raw_id})
        scene = (res.get("data") or {}).get("findScene")
        if not scene:
            log.warning("收藏失败 %s：Stash 里没有这个场景", item_id)
            return False
        others = [t["id"] for t in scene.get("tags") or [] if t["id"] != tag_id]
        target = others + ([tag_id] if add else [])
        upd = await stash_query(
            "mutation($input: SceneUpdateInput!) { sceneUpdate(input: $input) { id tags { id } } }",
            {"input": {"id": raw_id, "tag_ids": target}})
        after = (upd.get("data") or {}).get("sceneUpdate") or {}
        if not after.get("id"):
            return False
        has = any(t["id"] == tag_id for t in after.get("tags") or [])
        if has != add:
            log.warning("收藏写回不一致 %s：期望 %s，实际 %s", item_id, add, has)
            return False
    except Exception as exc:  # noqa: BLE001
        log.error("收藏 %s 失败: %s", item_id, exc)
        return False
    log.info("%s 场景 %s", "★ 收藏" if add else "☆ 取消收藏", item_id)
    return True


async def _toggle_group_favorite(item_id: str, add: bool) -> bool:
    """合集收藏 = FAVORITE_TAG 标签增删（Stash 0.32 用 groupUpdate，movieUpdate 已移除）。"""
    raw_id = item_id.split("-", 1)[1]
    tag_id = await get_or_create_tag(runtime.FAVORITE_TAG)
    if not tag_id:
        log.warning("收藏失败 %s：Stash 里取不到标签 %s", item_id, runtime.FAVORITE_TAG)
        return False
    try:
        res = await stash_query(
            "query($id: ID!) { findGroup(id: $id) { id tags { id } } }", {"id": raw_id})
        group = (res.get("data") or {}).get("findGroup")
        if not group:
            log.warning("收藏失败 %s：Stash 里没有这个合集", item_id)
            return False
        others = [t["id"] for t in group.get("tags") or [] if t["id"] != tag_id]
        target = others + ([tag_id] if add else [])
        upd = await stash_query(
            "mutation($input: GroupUpdateInput!) { groupUpdate(input: $input) { id tags { id } } }",
            {"input": {"id": raw_id, "tag_ids": target}})
        after = (upd.get("data") or {}).get("groupUpdate") or {}
        if not after.get("id"):
            return False
        has = any(t["id"] == tag_id for t in after.get("tags") or [])
        if has != add:
            log.warning("收藏写回不一致 %s：期望 %s，实际 %s", item_id, add, has)
            return False
    except Exception as exc:  # noqa: BLE001
        log.error("收藏 %s 失败: %s", item_id, exc)
        return False
    log.info("%s 合集 %s", "★ 收藏" if add else "☆ 取消收藏", item_id)
    return True


async def _toggle_performer_favorite(item_id: str, add: bool) -> bool:
    """演员收藏 = Stash 原生 favorite 布尔；以 mutation 返回值为准。"""
    pid = _extract_performer_id(item_id)
    try:
        res = await stash_query(
            "mutation($input: PerformerUpdateInput!) { "
            "performerUpdate(input: $input) { id favorite } }",
            {"input": {"id": pid, "favorite": add}})
        after = (res.get("data") or {}).get("performerUpdate") or {}
        if not after.get("id"):
            return False
        if bool(after.get("favorite")) != add:
            log.warning("演员收藏写回不一致 %s：期望 %s，实际 %s", item_id, add, after.get("favorite"))
            return False
    except Exception as exc:  # noqa: BLE001
        log.error("收藏演员 %s 失败: %s", item_id, exc)
        return False
    log.info("%s 演员 %s", "★ 收藏" if add else "☆ 取消收藏", item_id)
    return True


async def _toggle_studio_favorite(item_id: str, add: bool) -> bool:
    """片商收藏 = Stash 原生 favorite 布尔。"""
    sid = item_id.split("-", 1)[1]
    try:
        res = await stash_query(
            "mutation($input: StudioUpdateInput!) { "
            "studioUpdate(input: $input) { id favorite } }",
            {"input": {"id": sid, "favorite": add}})
        after = (res.get("data") or {}).get("studioUpdate") or {}
        if not after.get("id"):
            return False
        if bool(after.get("favorite")) != add:
            log.warning("片商收藏写回不一致 %s：期望 %s，实际 %s", item_id, add, after.get("favorite"))
            return False
    except Exception as exc:  # noqa: BLE001
        log.error("收藏片商 %s 失败: %s", item_id, exc)
        return False
    log.info("%s 片商 %s", "★ 收藏" if add else "☆ 取消收藏", item_id)
    return True


async def _toggle_favorite(item_id: str, add: bool) -> Optional[bool]:
    """按 id 前缀分派收藏写入；不认识的类型返回 None（调用方回 400）。"""
    if item_id.startswith("scene-"):
        return await _toggle_scene_favorite(item_id, add)
    if item_id.startswith("group-"):
        return await _toggle_group_favorite(item_id, add)
    if item_id.startswith(("performer-", "person-")):
        return await _toggle_performer_favorite(item_id, add)
    if item_id.startswith("studio-"):
        return await _toggle_studio_favorite(item_id, add)
    return None


async def _favorite_toggle(request: Request, add: bool) -> Response:
    item_id = request.path_params.get("item_id", "")
    ok = await _toggle_favorite(item_id, add)
    if ok is None:
        return JSONResponse({"error": "unsupported item type"}, status_code=400)
    if not ok:
        # 上游真的没写成功：500 + 明确错误，不给客户端「已收藏」的假象
        return JSONResponse({"error": "favorite toggle failed"}, status_code=500)
    return JSONResponse({})


@router.post("/Users/{user_id}/FavoriteItems/{item_id}")
@router.post("/UserFavoriteItems/{item_id}")
async def endpoint_user_item_favorite(item_id: str, request: Request, user_id: str = ""):
    """收藏条目（Emby：POST FavoriteItems/{id} 或 UserFavoriteItems/{id}）。"""
    return await _favorite_toggle(request, add=True)


@router.delete("/Users/{user_id}/FavoriteItems/{item_id}")
@router.post("/Users/{user_id}/FavoriteItems/{item_id}/Delete")
@router.delete("/Users/{user_id}/FavoriteItems/{item_id}/Delete")
@router.delete("/UserFavoriteItems/{item_id}")
@router.post("/UserFavoriteItems/{item_id}/Delete")
@router.delete("/UserFavoriteItems/{item_id}/Delete")
async def endpoint_user_item_unfavorite(item_id: str, request: Request, user_id: str = ""):
    """取消收藏（DELETE 同路径，或 POST .../Delete）。"""
    return await _favorite_toggle(request, add=False)


# ------------------------------------------------------------------ 已看 / 未看

async def _scene_user_data(item_id: str) -> Dict[str, Any]:
    """读回场景播放状态，拼 Emby UserItemDataDto 形状。

    读失败时退回「刚写完的假设值」，但只用于响应体，不影响写入判定。
    """
    if item_id.startswith("scene-"):
        try:
            res = await stash_query(
                "query($id: ID!) { findScene(id: $id) { "
                "play_count resume_time last_played_at tags { name } } }",
                {"id": item_id.split("-", 1)[1]})
            scene = (res.get("data") or {}).get("findScene")
            if scene is not None:
                play_count = int(scene.get("play_count") or 0)
                resume = float(scene.get("resume_time") or 0)
                return {
                    "PlaybackPositionTicks": int(resume * 10_000_000),
                    "PlayCount": play_count,
                    "IsFavorite": is_scene_favorite(scene),
                    "Played": play_count > 0,
                    "LastPlayedDate": scene.get("last_played_at"),
                    "Key": item_id,
                    "ItemId": item_id,
                    "ServerId": runtime.SERVER_ID,
                }
        except Exception as exc:  # noqa: BLE001
            log.debug("读回 %s 播放状态失败: %s", item_id, exc)
    return {"PlaybackPositionTicks": 0, "PlayCount": 0, "IsFavorite": False,
            "Played": False, "Key": item_id, "ItemId": item_id,
            "ServerId": runtime.SERVER_ID}


async def _mark_played(request: Request) -> Response:
    item_id = request.path_params.get("item_id", "")
    if not item_id.startswith("scene-"):
        # 非场景条目没有播放历史可写，回个成功形状（客户端只关心 2xx）
        return JSONResponse({"PlayCount": 1, "Played": True, "IsFavorite": False,
                             "PlaybackPositionTicks": 0, "Key": item_id, "ItemId": item_id})
    raw_id = item_id.split("-", 1)[1]
    try:
        res = await stash_query(
            "mutation($id: ID!) { sceneAddPlay(id: $id) { count } }", {"id": raw_id})
        count = ((res.get("data") or {}).get("sceneAddPlay") or {}).get("count")
        if count is None:
            log.warning("标记已看失败 %s: %s", item_id, res)
            return JSONResponse({"error": "sceneAddPlay failed"}, status_code=500)
        log.info("▶ 标记已看：%s（play_count=%s）", item_id, count)
    except Exception as exc:  # noqa: BLE001
        log.error("标记已看 %s 失败: %s", item_id, exc)
        return JSONResponse({"error": "sceneAddPlay failed"}, status_code=500)
    return JSONResponse(await _scene_user_data(item_id))


async def _mark_unplayed(request: Request) -> Response:
    item_id = request.path_params.get("item_id", "")
    if not item_id.startswith("scene-"):
        return JSONResponse({"PlayCount": 0, "Played": False, "IsFavorite": False,
                             "PlaybackPositionTicks": 0, "Key": item_id, "ItemId": item_id})
    raw_id = item_id.split("-", 1)[1]
    try:
        # sceneDeletePlay 一次删一条历史，循环到清零（上限防呆，避免上游行为异常时空转）
        q = "mutation($id: ID!) { sceneDeletePlay(id: $id) { count } }"
        for _ in range(1000):
            res = await stash_query(q, {"id": raw_id})
            count = ((res.get("data") or {}).get("sceneDeletePlay") or {}).get("count")
            if not count:
                break
        # 播放位置归零：否则「继续观看」里还挂着这个场景
        await stash_query(
            "mutation($id: ID!, $resume: Float) { sceneSaveActivity(id: $id, resume_time: $resume) }",
            {"id": raw_id, "resume": 0})
        log.info("⏮ 标记未看：%s", item_id)
    except Exception as exc:  # noqa: BLE001
        log.error("标记未看 %s 失败: %s", item_id, exc)
        return JSONResponse({"error": "sceneDeletePlay failed"}, status_code=500)
    return JSONResponse(await _scene_user_data(item_id))


@router.post("/Users/{user_id}/PlayedItems/{item_id}")
@router.post("/UserPlayedItems/{item_id}")
@router.post("/Users/{user_id}/PlayingItems/{item_id}")
async def endpoint_user_played_items(item_id: str, request: Request, user_id: str = ""):
    """标记已看（POST PlayedItems / UserPlayedItems / PlayingItems）。"""
    return await _mark_played(request)


@router.delete("/Users/{user_id}/PlayedItems/{item_id}")
@router.post("/Users/{user_id}/PlayedItems/{item_id}/Delete")
@router.delete("/Users/{user_id}/PlayedItems/{item_id}/Delete")
@router.delete("/UserPlayedItems/{item_id}")
@router.post("/UserPlayedItems/{item_id}/Delete")
@router.delete("/UserPlayedItems/{item_id}/Delete")
@router.post("/Users/{user_id}/UnplayedItems/{item_id}")
@router.delete("/Users/{user_id}/UnplayedItems/{item_id}")
@router.delete("/Users/{user_id}/PlayingItems/{item_id}")
async def endpoint_user_unplayed_items(item_id: str, request: Request, user_id: str = ""):
    """标记未看（DELETE PlayedItems / POST UnplayedItems / DELETE PlayingItems）。"""
    return await _mark_unplayed(request)


# ------------------------------------------------------------------ 评分（空壳）

@router.post("/Users/{user_id}/Items/{item_id}/Rating")
@router.delete("/Users/{user_id}/Items/{item_id}/Rating")
@router.post("/Users/{user_id}/Items/{item_id}/Rating/Delete")
@router.delete("/Users/{user_id}/Items/{item_id}/Rating/Delete")
async def endpoint_user_item_rating(item_id: str, request: Request, user_id: str = ""):
    """评分——照 sjp：接受写入但不落库（Stash 的 rating100 刻度不同，未做映射）。"""
    return JSONResponse({})


# ------------------------------------------------------------------ 删除联动

@router.post("/Items/{item_id}/Delete")
@router.post("/Users/{user_id}/Items/{item_id}/Delete")
async def endpoint_delete_item(item_id: str, request: Request, user_id: str = ""):
    """Yamby `POST /Items/{scene-id}/Delete` → stash-webhook-scanner 软删 + TG 确认。

    - 非 scene- 前缀（播放列表等）→ 404
    - `SCANNER_URL` 未配置 → 501 `{"error": "delete disabled"}`（**绝不**直接删 Stash 数据）
    - scanner 回 200 且 body.status == "ok" → 204；其余（含异常）→ 500
    """
    if not item_id.startswith("scene-"):
        log.warning("删除联动：非场景条目 %s，忽略", item_id)
        return JSONResponse({"error": "only scenes can be deleted"}, status_code=404)

    settings = request.app.state.settings
    scanner = str(settings.get("SCANNER_URL") or "").strip().rstrip("/")
    if not scanner:
        log.info("删除联动：SCANNER_URL 未配置，拒绝删除 %s", item_id)
        return JSONResponse({"error": "delete disabled"}, status_code=501)

    raw_id = item_id.split("-", 1)[1]
    try:
        scene_id = int(raw_id)
    except (TypeError, ValueError):
        return JSONResponse({"error": "bad scene id"}, status_code=400)

    log.info("删除联动：%s → scanner 软删", item_id)
    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(15.0)) as client:
            resp = await client.post(f"{scanner}/api/delete_scene", json={"scene_id": scene_id})
        if resp.status_code == 200:
            body = resp.json()
            if isinstance(body, dict) and body.get("status") == "ok":
                log.info("删除联动：%s 软删成功（TG=%s）", item_id, body.get("tg_notified"))
                return Response(status_code=204)
            log.warning("删除联动：scanner 返回失败 %s", body)
            return JSONResponse({"error": "delete failed"}, status_code=500)
        log.warning("删除联动：scanner HTTP %s %s", resp.status_code, resp.text[:200])
        return JSONResponse({"error": "delete failed"}, status_code=500)
    except Exception as exc:  # noqa: BLE001
        log.error("删除联动：scanner 请求异常 %s", exc)
        return JSONResponse({"error": "delete failed"}, status_code=500)


# ------------------------------------------------------------------ 继续观看

@router.get("/Users/{user_id}/Items/Resume")
@router.get("/UserItems/Resume")
async def endpoint_user_items_resume(request: Request, user_id: str = ""):
    """`GET .../Items/Resume` — resume_time > 0 的场景，按最后播放时间倒序。"""
    await _warm_genre()
    limit, start = paging(request, default_limit=24)
    fetch = min(start + limit * 3, 200)
    # 看完的（≥90%）不进「继续观看」：Stash 播完仍保留 resume_time
    complete_ratio = 0.90
    q = (
        "query FindResume($per_page: Int!) {"
        "  findScenes("
        "    scene_filter: {resume_time: {value: 0, modifier: GREATER_THAN}},"
        "    filter: {per_page: $per_page, sort: \"last_played_at\", direction: DESC}"
        "  ) {"
        f"    count scenes {{ {_LIGHT_SCENE_FIELDS} }}"
        "  }"
        "}"
    )
    try:
        res = await stash_query(q, {"per_page": fetch})
    except Exception as exc:  # noqa: BLE001 —— 拿不到就空，不让首页崩
        log.error("取继续观看失败: %s", exc)
        return _empty_items()
    scenes = ((res.get("data") or {}).get("findScenes") or {}).get("scenes") or []

    def _in_progress(scene: Dict[str, Any]) -> bool:
        resume = float(scene.get("resume_time") or 0)
        if resume <= 0:
            return False
        files = scene.get("files") or []
        duration = float((files[0].get("duration") if files else 0) or 0)
        if duration <= 0:
            return True  # 时长未知时保留，宁可多显示
        return resume < duration * complete_ratio

    picked = [s for s in scenes if _in_progress(s)][start:start + limit]
    crop = list(getattr(runtime, "POSTER_CROP_TAGS", []) or [])
    items = [emby_compat.apply_scene_aspect(format_jellyfin_item(s), s, crop) for s in picked]
    return JSONResponse({"Items": items, "TotalRecordCount": len(items), "StartIndex": start})


# ------------------------------------------------------------------ 最新添加

@router.get("/Users/{user_id}/Items/Latest")
@router.get("/UserItems/Latest")
@router.get("/Items/Latest")
async def endpoint_user_items_latest(request: Request, user_id: str = ""):
    """`GET .../Items/Latest` — 按 created_at 倒序；Emby 这里返回**裸数组**（不是 QueryResult）。

    演员 / 工作室 / 合集是「磁贴型」库：最新轨要出 **BoxSet**（演员本人、片商、合集），
    不是这些容器里的场景。上游 sjp 同样如此（`?ParentId=<演员库>` 回 BoxSet 数组）。
    """
    await _warm_genre()
    limit, start = paging(request, default_limit=16)
    parent_id = (request.query_params.get("ParentId")
                 or request.query_params.get("parentId") or "")
    if parent_id:
        from ..router import _CONTAINER_LIBS, _folders, _resolve_library_id

        parent_id = _resolve_library_id(request, parent_id)
        if parent_id in _CONTAINER_LIBS:
            res = await _folders(request, parent_id, limit, start, "",
                                 sort="created_at", direction="DESC")
            return JSONResponse(res.get("Items") or [])
    flt: Dict[str, Any] = {"per_page": min(start + limit, 200), "sort": "created_at",
                           "direction": "DESC"}
    variables: Dict[str, Any] = {"filter": flt}
    scope = _scene_filter_for_parent(parent_id)
    if scope:
        variables["scene_filter"] = scope
    q = (
        "query FindLatest($filter: FindFilterType, $scene_filter: SceneFilterType) {"
        "  findScenes(filter: $filter, scene_filter: $scene_filter) {"
        f"    scenes {{ {_LIGHT_SCENE_FIELDS} }}"
        "  }"
        "}"
    )
    try:
        res = await stash_query(q, variables)
    except Exception as exc:  # noqa: BLE001
        log.error("取最新条目失败: %s", exc)
        return JSONResponse([])
    scenes = ((res.get("data") or {}).get("findScenes") or {}).get("scenes") or []
    parent_for_item = parent_id or "stash-scenes"
    crop = list(getattr(runtime, "POSTER_CROP_TAGS", []) or [])
    items = [emby_compat.apply_scene_aspect(format_jellyfin_item(s, parent_id=parent_for_item), s, crop)
             for s in scenes[start:start + limit]]
    return JSONResponse(items)
