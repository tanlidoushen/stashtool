"""Emby 播放进度回写 → Stash（照 Stash 官方网页播放器语义）。

权威参考：Stash v0.32.0 `ui/v2.5/src/components/ScenePlayer/track-activity.ts`
+ `ScenePlayer.tsx`（v0.32.0 与线上一致，见 `internal/api/resolver_mutation_scene.go`）：

- `sceneSaveActivity(id, resume_time, playDuration)`
  · `resume_time` **覆盖写**当前位置（秒）；`percentCompleted >= 98` 时写 0 清续播位
  · `playDuration` 在 DB 侧**累加**（`play_duration + ?`），客户端只发本段实际播放秒数
- `sceneAddPlay(id)` 单独计播放次数：累计实际播放时长达到时长的
  `minimumPlayPercent`（官方默认 0）时计一次，每次播放只计一次

Emby 客户端只上报 `PositionTicks`，没有「实际播放秒数」这个字段：这里按同一会话两次
上报的墙钟差估算 `playDuration` 增量（单次封顶 `PLAY_DURATION_MAX_DELTA_SECONDS`，防
客户端挂起/离线后一口气补报撑爆时长）；暂停（`EventName=pause` 或 `IsPaused=true`）
期间不计。位置直接用 `PositionTicks / 1e7`；98% 清续播位与 Stash 官方一致。

设置：`PLAY_TRACK_ACTIVITY`（默认开，关掉=回到纯 204 空壳）、
`PLAY_MINIMUM_PERCENT`（默认 0，对应 Stash 的 `ui.minimumPlayPercent`）。
"""
from __future__ import annotations

import logging
import time
from typing import Any, Dict, Optional, Tuple

from fastapi import APIRouter, Request
from fastapi.responses import Response
from ..request_params import settings_of

from ..runtime import stash_query

log = logging.getLogger("stashtool.emby.progress")

router = APIRouter()

TICKS_PER_SECOND = 10_000_000.0

# Stash 官方 track-activity.ts 的常量
RESUME_CLEAR_PERCENT = 98.0
DEFAULT_MINIMUM_PLAY_PERCENT = 0.0

# 服务端估算 playDuration 的单次上限（Emby 网页端固定 10s 上报一次）
PLAY_DURATION_MAX_DELTA_SECONDS = 60.0

# 客户端崩溃没发 Stopped 时，会话状态最多保留这么久
_SESSION_TTL_SECONDS = 12 * 3600

# Emby 网页端在纯界面状态变更时也会发 Progress；这些事件只累计时长不立即写库
_QUIET_EVENTS = frozenset({
    "volumechange", "subtitletrackchange", "audiotrackchange",
    "subtitleoffsetchange", "playbackratechange", "repeatmodechange",
    "shufflemodechange", "sleeptimerchange", "shufflechange",
    "playlistitemadd", "playlistitemremove", "playlistitemmove",
    "controllerconnected",
})

_SAVE_ACTIVITY = (
    "mutation($id: ID!, $resume_time: Float, $playDuration: Float) { "
    "sceneSaveActivity(id: $id, resume_time: $resume_time, playDuration: $playDuration) }"
)
_ADD_PLAY = "mutation($id: ID!) { sceneAddPlay(id: $id) { count } }"
_SCENE_DURATION = "query($id: ID!) { findScene(id: $id) { files { duration } } }"

_SESSIONS: Dict[str, Dict[str, Any]] = {}
_DURATIONS: Dict[str, float] = {}


def _now() -> float:
    return time.time()


def reset_sessions() -> None:
    """测试用：清空会话与时长缓存。"""
    _SESSIONS.clear()
    _DURATIONS.clear()


async def _read_json(request: Request) -> Dict[str, Any]:
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001 —— 空体/坏体按空对象处理，客户端只要 204
        return {}
    return body if isinstance(body, dict) else {}


def _float(value: Any) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return 0.0


def _ticks_to_seconds(value: Any) -> float:
    ticks = _float(value)
    return ticks / TICKS_PER_SECOND if ticks > 0 else 0.0


def _play_state(body: Dict[str, Any]) -> Dict[str, Any]:
    state = body.get("PlayState")
    return state if isinstance(state, dict) else {}


def _position_and_duration(body: Dict[str, Any]) -> Tuple[float, float, bool]:
    """取 (位置秒, 时长秒, 是否带位置)。顶层字段优先，其次 PlayState / NowPlayingItem。"""
    play_state = _play_state(body)
    position_ticks = body.get("PositionTicks")
    if position_ticks is None:
        position_ticks = play_state.get("PositionTicks")
    runtime_ticks = body.get("RunTimeTicks")
    if runtime_ticks is None:
        now_playing = body.get("NowPlayingItem")
        if isinstance(now_playing, dict):
            runtime_ticks = now_playing.get("RunTimeTicks")
    if runtime_ticks is None:
        runtime_ticks = play_state.get("RunTimeTicks")
    return (max(0.0, _ticks_to_seconds(position_ticks)),
            max(0.0, _ticks_to_seconds(runtime_ticks)),
            position_ticks is not None)


def _is_paused(body: Dict[str, Any]) -> bool:
    event_name = str(body.get("EventName") or "").strip().lower()
    if event_name == "pause":
        return True
    if event_name == "unpause":
        return False
    if "IsPaused" in body:
        return bool(body.get("IsPaused"))
    return bool(_play_state(body).get("IsPaused"))


def _play_session_key(body: Dict[str, Any], item_id: str) -> str:
    sid = (body.get("PlaySessionId") or body.get("SessionId")
           or _play_state(body).get("PlaySessionId") or "")
    return f"{str(sid).strip()}|{item_id}"


def _purge_expired(now: float) -> None:
    stale = [k for k, s in _SESSIONS.items()
             if now - float(s.get("last_seen") or 0) > _SESSION_TTL_SECONDS]
    for key in stale:
        _SESSIONS.pop(key, None)


def _find_session(item_id: str, body: Dict[str, Any]) -> Optional[Tuple[str, Dict[str, Any]]]:
    key = _play_session_key(body, item_id)
    state = _SESSIONS.get(key)
    if state is not None:
        return key, state
    # 客户端偶尔漏带 PlaySessionId：退回该条目最新的会话
    candidates = [(k, s) for k, s in _SESSIONS.items() if k.endswith("|" + item_id)]
    if not candidates:
        return None
    return max(candidates, key=lambda pair: float(pair[1].get("last_seen") or 0))


def _new_session(item_id: str, now: float, body: Dict[str, Any],
                 duration: float, position: float) -> Dict[str, Any]:
    return {
        "item_id": item_id,
        "last_seen": now,
        "last_wall": now,
        "paused": _is_paused(body),
        "played": 0.0,
        "pending": 0.0,
        "counted": False,
        "duration": duration,
        "saved_position": None,
        "last_position": position,
    }


def _consume_delta(state: Dict[str, Any], body: Dict[str, Any], now: float) -> float:
    """按上一次上报到现在的墙钟差估算本段实际播放秒数；暂停区间不计。"""
    prev_wall = float(state.get("last_wall") or now)
    delta = 0.0
    if not bool(state.get("paused")):
        delta = max(0.0, now - prev_wall)
        if delta > PLAY_DURATION_MAX_DELTA_SECONDS:
            delta = PLAY_DURATION_MAX_DELTA_SECONDS
    state["last_wall"] = now
    state["paused"] = _is_paused(body)
    if delta > 0:
        state["played"] = float(state.get("played") or 0.0) + delta
    return delta


def _minimum_play_percent(settings) -> float:
    raw = DEFAULT_MINIMUM_PLAY_PERCENT
    if settings is not None:
        try:
            raw = float(settings.get("PLAY_MINIMUM_PERCENT"))
        except (TypeError, ValueError):
            raw = DEFAULT_MINIMUM_PLAY_PERCENT
    return max(0.0, min(100.0, raw))


def _threshold_met(played: float, duration: float, min_percent: float) -> bool:
    if played <= 0:
        return False
    if duration > 0:
        return played * 100.0 / duration >= min_percent
    # 时长未知时官方 percentPlayed 视为无穷大（100/0），达到任意门槛
    return True


def _resume_position(position: float, duration: float) -> float:
    if duration > 0 and position * 100.0 / duration >= RESUME_CLEAR_PERCENT:
        return 0.0
    return position


async def _resolve_duration(raw_id: str, state: Dict[str, Any], reported: float) -> float:
    if reported > 0:
        state["duration"] = reported
        return reported
    duration = float(state.get("duration") or 0.0)
    if duration > 0:
        return duration
    duration = _DURATIONS.get(raw_id, 0.0)
    if duration <= 0:
        try:
            res = await stash_query(_SCENE_DURATION, {"id": raw_id})
            files = ((res.get("data") or {}).get("findScene") or {}).get("files") or []
            duration = _float((files[0] or {}).get("duration")) if files else 0.0
        except Exception as exc:  # noqa: BLE001 —— 拿不到时长不影响保存位置
            log.debug("查场景时长失败 %s: %s", raw_id, exc)
            duration = 0.0
        if duration > 0:
            if len(_DURATIONS) > 10000:
                _DURATIONS.clear()
            _DURATIONS[raw_id] = duration
    if duration > 0:
        state["duration"] = duration
    return duration


async def _save_activity(raw_id: str, resume: float, delta: float) -> None:
    try:
        res = await stash_query(_SAVE_ACTIVITY, {
            "id": raw_id, "resume_time": resume, "playDuration": delta,
        })
        if (res.get("data") or {}).get("sceneSaveActivity") is False:
            log.warning("保存进度失败 %s: %s", raw_id, res)
    except Exception as exc:  # noqa: BLE001 —— 客户端只要 204，写失败只记日志
        log.error("保存进度 %s 失败: %s", raw_id, exc)


async def _add_play(raw_id: str, state: Dict[str, Any]) -> None:
    try:
        res = await stash_query(_ADD_PLAY, {"id": raw_id})
        count = ((res.get("data") or {}).get("sceneAddPlay") or {}).get("count")
        if count is None:
            log.warning("计播放失败 %s: %s", raw_id, res)
            return
        log.info("▶ 计一次播放：scene-%s（累计播放 %.0fs，play_count=%s）",
                 raw_id, float(state.get("played") or 0.0), count)
    except Exception as exc:  # noqa: BLE001
        log.error("计播放 %s 失败: %s", raw_id, exc)


async def _flush(raw_id: str, state: Dict[str, Any], position: float,
                 kind: str, settings) -> None:
    played_total = float(state.get("played") or 0.0)
    pending = float(state.get("pending") or 0.0)
    if played_total <= 0:
        if kind == "stopped" and position > 0:
            # 没收到起播/进度（例如中途接入）：仍保存当前位置，避免丢续播位
            duration = await _resolve_duration(raw_id, state, 0.0)
            resume = _resume_position(position, duration)
            await _save_activity(raw_id, resume, 0.0)
            log.info("⏸ 保存续播位：scene-%s @ %.1fs（无播放时长记录）", raw_id, resume)
        return

    duration = await _resolve_duration(raw_id, state, 0.0)
    if not state.get("counted"):
        minimum = _minimum_play_percent(settings)
        if _threshold_met(played_total, duration, minimum):
            state["counted"] = True
            await _add_play(raw_id, state)

    resume = _resume_position(position, duration)
    await _save_activity(raw_id, resume, pending)
    state["pending"] = 0.0
    state["saved_position"] = position
    log.debug("⏸ 保存进度：scene-%s @ %.1fs（+%.1fs，累计 %.1fs，续播位 %.1fs）",
              raw_id, position, pending, played_total, resume)


async def _handle(request: Request, kind: str) -> Response:
    settings = settings_of(request)
    tracking = True if settings is None else bool(settings.get("PLAY_TRACK_ACTIVITY"))
    if not tracking:
        if kind == "stopped":
            body = await _read_json(request)
            item_id = str(body.get("ItemId") or "")
            if item_id.startswith("scene-"):
                pair = _find_session(item_id, body)
                if pair:
                    _SESSIONS.pop(pair[0], None)
        return Response(status_code=204)

    body = await _read_json(request)
    item_id = str(body.get("ItemId") or "")
    if not item_id.startswith("scene-"):
        return Response(status_code=204)
    raw_id = item_id.split("-", 1)[1]
    if not raw_id:
        return Response(status_code=204)

    now = _now()
    _purge_expired(now)
    position, reported_duration, has_position = _position_and_duration(body)

    if kind == "playing":
        key = _play_session_key(body, item_id)
        _SESSIONS[key] = _new_session(item_id, now, body, reported_duration, position)
        return Response(status_code=204)

    pair = _find_session(item_id, body)
    if pair is None:
        key = _play_session_key(body, item_id)
        state = _new_session(item_id, now, body, reported_duration, position)
        _SESSIONS[key] = state
    else:
        key, state = pair
        state["last_seen"] = now
        if reported_duration > 0 and not state.get("duration"):
            state["duration"] = reported_duration
        if has_position:
            state["last_position"] = position
        delta = _consume_delta(state, body, now)
        state["pending"] = float(state.get("pending") or 0.0) + delta

    if kind == "stopped":
        _SESSIONS.pop(key, None)

    event_name = str(body.get("EventName") or "").strip().lower()
    if kind != "stopped" and event_name in _QUIET_EVENTS:
        return Response(status_code=204)

    if kind == "stopped" and not has_position:
        # Stopped 漏带 PositionTicks 时沿用最后一次位置，别把续播位误清 0
        position = float(state.get("last_position") or 0.0)

    await _flush(raw_id, state, position, kind, settings)
    return Response(status_code=204)


@router.post("/Sessions/Playing")
async def sessions_playing_start(request: Request) -> Response:
    """Emby 起播上报：建立该次播放会话（不写库，等进度/暂停/停止时再写）。"""
    return await _handle(request, "playing")


@router.post("/Sessions/Playing/Progress")
async def sessions_playing_progress(request: Request) -> Response:
    """Emby 播放进度上报（10s 一次 / 暂停 / 拖动）：写续播位 + 累加播放时长。"""
    return await _handle(request, "progress")


@router.post("/Sessions/Playing/Stopped")
async def sessions_playing_stopped(request: Request) -> Response:
    """Emby 停止上报：收尾写入并清掉会话。"""
    return await _handle(request, "stopped")


@router.get("/Sessions/Playing/Ping")
@router.post("/Sessions/Playing/Ping")
async def sessions_playing_ping(request: Request) -> Response:
    """会话保活（Emby 部分客户端会打），无需写库。"""
    return Response(status_code=204)
