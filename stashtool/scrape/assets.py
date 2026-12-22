"""素材状态与「补资料」：雪碧图 / 预览 / ed2k（docs/96 §12–§13）。

三条判据都照生产口径（`stash-webhook-scanner` 的 `/sprite` 命令 + `extras.marker_previews_missing`）：

- **雪碧图**：拉 `paths.vtt`，按 WEBVTT 时间轴算帧数与**首两帧间隔**；帧数 ≥ 2 且间隔落在
  7000–13000ms（标准 ~10s，±3s 容差）才算正常。没有 vtt = 未生成（异常）。
  `paths.sprite` 单独探一次（HTTP 200/206），探测失败记 unknown，**不定罪**
  （容器网络抖一下就把好场景判成坏场景，反而是噪音）。判据阈值在设置页：
  `SCRAPE_SPRITE_MIN_FRAMES` / `SCRAPE_SPRITE_INTERVAL_MIN_MS` / `_MAX_MS`。
- **预览**：`/scene/{id}/preview`（`video/mp4`）+ `/scene/{id}/webp`（`image/webp`），
  两者都拿得到才算齐全。注意 `/scene/{id}/sprite` 这条路径是 404，雪碧图必须用
  `paths.sprite` 给的完整 URL（实测场景 29762）。
- **ed2k**：只查校验码库（`ChecksumStore`）。**检查接口里绝不现算**——一次 ed2k 要整流读
  一遍云盘文件（4GB ≈ 1–2 分钟），查一条状态不该付这个代价。

`repair()` 只补缺的那几样：雪碧图/预览走 `metadataGenerate`（`sprites/previews/imagePreviews`，
`overwrite: false`），ed2k 走 `checksums.collect`（受 `SCRAPE_ED2K_MAX_MB` 约束）。
任何一步失败只写进 `actions`/`error`，不抛异常——补资料是附加活，不能把任务判失败。

不新增重启类设置键：超时沿用 `SCRAPE_SCAN_TIMEOUT`（上限 15 分钟），ed2k 上限沿用 `SCRAPE_ED2K_MAX_MB`。
"""
from __future__ import annotations

import asyncio
import logging
import re
import time
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Tuple
from urllib.parse import urlparse

import httpx

from ..media_rules import setting_int
from . import checksums

log = logging.getLogger("stashtool.scrape.assets")

# ── 判据常量（模块顶部集中，别散到各处） ──────────────────────
SPRITE_INTERVAL_TARGET_MS = 10000          # Stash 默认 ~10s 一帧
SPRITE_INTERVAL_MIN_MS = 7000              # 容差 ±3s
SPRITE_INTERVAL_MAX_MS = 13000
SPRITE_MIN_FRAMES = 2                      # 只有 1 帧没法做拖动预览
DEFAULT_TTL_SECONDS = 180                  # inspect_many 进程内缓存
DEFAULT_CONCURRENCY = 6
REPAIR_MAX_WAIT_SECONDS = 900              # metadataGenerate 最长等 15 分钟
VTT_TIMEOUT_SECONDS = 20.0
PROBE_LIMIT = 4096

MISSING_SPRITE = "sprite"
MISSING_PREVIEW_MP4 = "preview_mp4"
MISSING_PREVIEW_WEBP = "preview_webp"
MISSING_ED2K = "ed2k"

SCENE_ASSETS_QUERY = """
query SceneAssets($id: ID!) {
  findScene(id: $id) {
    id title
    paths { vtt sprite screenshot preview webp }
    files { size path fingerprints { type value } }
  }
}
"""

GENERATE_ASSETS = "mutation($input: GenerateMetadataInput!) { metadataGenerate(input: $input) }"
JOB_QUEUE = "{ jobQueue { id status progress description } }"
FIND_JOB = "query($id: ID!) { findJob(input: {id: $id}) { status } }"

_TIME_RE = re.compile(r"(\d+):(\d+):(\d+)\.(\d+)\s+-->")
_FINGERPRINT_KINDS = ("oshash", "sha1", "md5")

# 进程内 TTL 缓存：键只有 scene_id。改名 / 清理台账 / 补资料入队都不会让它失效错乱，
# 唯一的影响是「刚补完的素材最多 ttl 秒内仍显示旧状态」——补资料成功后 UI 会主动重查，
# 而 repair() 走的是不带缓存的 inspect()。
_CACHE: Dict[str, Tuple[float, Dict[str, Any]]] = {}


# ── 小工具 ────────────────────────────────────────────────────


def _url_path(url: str) -> str:
    """`paths.*` 给的是完整 URL，`StashClient.probe` 要的是路径（它自己拼 base）。"""
    raw = str(url or "").strip()
    if not raw:
        return ""
    if raw.startswith("http://") or raw.startswith("https://"):
        parts = urlparse(raw)
        return parts.path + (f"?{parts.query}" if parts.query else "")
    return raw


def _ms(parts: Sequence[str]) -> int:
    frac = str(parts[3] or "0")
    frac = (frac + "000")[:3]          # ".924"→924、".05"→050
    return (int(parts[0]) * 3600 + int(parts[1]) * 60 + int(parts[2])) * 1000 + int(frac)


def _now() -> int:
    return int(time.time())


async def _fetch_text(stash, url: str) -> Optional[str]:
    """拉 VTT 文本。门禁里 monkeypatch 这个函数（离线不联网）。

    一律走 `stash.base` + 路径：`paths.vtt` 给的是 Stash 的外部访问地址（可能写的是
    另一个主机名），容器里能通的是 `STASH_URL`，两者取同一个 base 才不会拉空。
    """
    raw = str(url or "").strip()
    if not raw:
        return None
    rel = _url_path(raw)
    base = str(getattr(stash, "base", "") or "").rstrip("/")
    target = f"{base}{rel}" if base and rel else raw
    settings = getattr(stash, "settings", None)
    verify = bool(settings.get("STASH_VERIFY_TLS")) if settings is not None else False
    headers = {}
    try:
        api_key = settings.get("STASH_API_KEY") if settings is not None else ""
        if api_key:
            headers["ApiKey"] = str(api_key)
    except Exception:  # noqa: BLE001 —— 假 settings 没有这个键也不该炸
        headers = {}
    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(VTT_TIMEOUT_SECONDS),
                                     verify=verify, follow_redirects=True) as client:
            resp = await client.get(target, headers=headers)
        if resp.status_code >= 400:
            log.warning("[scrape] 拉 vtt 失败 %s：HTTP %s", target, resp.status_code)
            return None
        return resp.text
    except Exception as exc:  # noqa: BLE001
        log.warning("[scrape] 拉 vtt 失败 %s：%s", target, exc)
        return None


async def _probe(stash, path: str, expect: str) -> Optional[bool]:
    """探测某个产物：True=在，False=明确不在，None=探测失败（unknown，不定罪）。"""
    rel = _url_path(path)
    if not rel:
        return False
    info = await stash.probe(rel, limit=PROBE_LIMIT)
    if not info:
        return None
    status = int(info.get("status") or 0)
    if status == 0 or status >= 400:
        return False
    ctype = str(info.get("content_type") or "").lower()
    if not ctype:
        return None                    # 200 但没给类型 → 认不出，别定罪
    return expect in ctype


# ── 单场景检查 ────────────────────────────────────────────────


async def _sprite_state(stash, paths: Dict[str, Any], settings=None) -> Dict[str, Any]:
    vtt_url = str((paths or {}).get("vtt") or "")
    sprite_url = str((paths or {}).get("sprite") or "")
    min_frames = setting_int(settings, "SCRAPE_SPRITE_MIN_FRAMES", SPRITE_MIN_FRAMES, 1, 999)
    min_ms = setting_int(settings, "SCRAPE_SPRITE_INTERVAL_MIN_MS",
                         SPRITE_INTERVAL_MIN_MS, 0, 3_600_000)
    max_ms = setting_int(settings, "SCRAPE_SPRITE_INTERVAL_MAX_MS",
                         SPRITE_INTERVAL_MAX_MS, 0, 3_600_000)
    if max_ms < min_ms:
        max_ms = min_ms

    frames = 0
    interval: Optional[int] = None
    reason = ""
    text: Optional[str] = None
    if not vtt_url:
        reason = "no_vtt"              # 未生成：Stash 还没跑过 sprites 生成
    else:
        text = await _fetch_text(stash, vtt_url)
        if text is None:
            reason = "vtt_unreadable"
        else:
            times = _TIME_RE.findall(text)
            frames = len(times)
            if frames < min_frames:
                reason = "too_few_frames"
            else:
                interval = _ms(times[1]) - _ms(times[0])
                if not (min_ms <= interval <= max_ms):
                    reason = "interval_out_of_range"
                else:
                    reason = "ok"

    image = await _probe(stash, sprite_url, "image") if sprite_url else False
    ok = reason == "ok"
    if ok and image is False:
        # 时间轴正常但图片取不到：播放端还是拖不动，算异常（探测失败 None 不算）
        ok = False
        reason = "image_missing"

    return {"ok": ok, "reason": reason, "frames": frames, "interval_ms": interval,
            "vtt": vtt_url, "image": image}


async def _preview_state(stash, scene_id: str) -> Dict[str, Any]:
    mp4 = await _probe(stash, f"/scene/{scene_id}/preview", "video/mp4")
    webp = await _probe(stash, f"/scene/{scene_id}/webp", "image/webp")
    return {"mp4": mp4, "webp": webp, "ok": mp4 is True and webp is True}


def _ed2k_state(settings, scene: Dict[str, Any], scene_id: str) -> Dict[str, Any]:
    """只查库（不现算）。依次按 scene_id、文件路径、指纹（oshash/sha1/md5）反查。

    ⚠️ 按路径这一步不能省：刮削任务并行算的 ed2k 是 `ed2k_only` 落的库，那时场景还没
    定位到，`stash_scene_id` 是空串；任务要是「指纹未命中」跳过，`collect()` 不会再跑，
    这条记录永远挂不上场景，也没有 oshash/sha1 可反查 —— 不按路径查就会一直报「ed2k 缺」。
    """
    row: Optional[Dict[str, Any]] = None
    store = None
    try:
        store = checksums.ChecksumStore(settings)
        row = store.get_by_scene(str(scene_id))
        if not (row or {}).get("ed2k"):
            for item in (scene.get("files") or []):
                cd2 = checksums._to_cd2(settings, str(item.get("path") or ""))
                if not cd2:
                    continue
                candidate = store.get_by_cd2_path(cd2)
                if (candidate or {}).get("ed2k"):
                    row = candidate
                    break
        if not (row or {}).get("ed2k"):
            fingerprints = []
            for item in (scene.get("files") or []):
                fingerprints.extend(item.get("fingerprints") or [])
            for kind in _FINGERPRINT_KINDS:
                value = next((str(fp.get("value") or "") for fp in fingerprints
                              if str(fp.get("type") or "").lower() == kind), "")
                if not value:
                    continue
                candidate = store.get_by_hash(kind, value)
                if (candidate or {}).get("ed2k"):
                    row = candidate
                    break
    except Exception as exc:  # noqa: BLE001 —— 库坏了不该让整个检查失败
        log.warning("[scrape] 查 ed2k 失败 scene=%s：%s", scene_id, exc)
        row = None
    finally:
        if store is not None:
            try:
                store.close()
            except Exception:  # noqa: BLE001
                pass

    value = str((row or {}).get("ed2k") or "")
    if not value:
        return {"present": False, "value": "", "link": ""}
    row = row or {}
    link = checksums.ed2k_link(str(row.get("cd2_path") or ""),
                               int(row.get("file_size") or 0), value)
    return {"present": True, "value": value, "link": link}


async def inspect(stash, settings, scene_id) -> Dict[str, Any]:
    """一个场景的素材状态。形状固定（UI 与 api 都按这个读，别加/改键）。"""
    sid = str(scene_id).strip()
    data = await stash.query(SCENE_ASSETS_QUERY, {"id": sid})
    scene = (data or {}).get("findScene")
    if not scene:
        raise RuntimeError(f"场景不存在：{sid}")

    paths = scene.get("paths") or {}
    sprite, preview = await asyncio.gather(
        _sprite_state(stash, paths, settings), _preview_state(stash, scene.get("id") or sid))
    ed2k = _ed2k_state(settings, scene, sid)

    missing: List[str] = []
    if not sprite.get("ok"):
        missing.append(MISSING_SPRITE)
    if preview.get("mp4") is False:
        missing.append(MISSING_PREVIEW_MP4)
    if preview.get("webp") is False:
        missing.append(MISSING_PREVIEW_WEBP)
    if not ed2k.get("present"):
        missing.append(MISSING_ED2K)

    return {"scene_id": sid, "sprite": sprite, "preview": preview, "ed2k": ed2k,
            "missing": missing, "checked_at": _now()}


async def inspect_many(stash, settings, scene_ids: Iterable[Any], *,
                       concurrency: int = DEFAULT_CONCURRENCY,
                       ttl: int = DEFAULT_TTL_SECONDS) -> Dict[str, Dict[str, Any]]:
    """批量检查（列表页用）。TTL 缓存 + 单条失败不拖垮整批（回 `{scene_id, error}`）。"""
    ids: List[str] = []
    for raw in scene_ids or []:
        sid = str(raw).strip()
        # Stash 的场景 id 恒为整数；非数字（空串 / 误传路径 / None）直接丢，别拿去打 Stash
        if sid.isdigit() and sid not in ids:
            ids.append(sid)
    if not ids:
        return {}

    now = time.time()
    result: Dict[str, Dict[str, Any]] = {}
    todo: List[str] = []
    for sid in ids:
        hit = _CACHE.get(sid)
        if hit and hit[0] > now and hit[1].get("scene_id") == sid:
            result[sid] = dict(hit[1])
        else:
            todo.append(sid)

    if todo:
        sem = asyncio.Semaphore(max(1, int(concurrency)))

        async def one(sid: str) -> Tuple[str, Dict[str, Any], bool]:
            async with sem:
                try:
                    payload = await inspect(stash, settings, sid)
                    return sid, payload, True
                except Exception as exc:  # noqa: BLE001 —— 单条失败只污染自己
                    log.warning("[scrape] 素材检查失败 scene=%s：%s", sid, exc)
                    return sid, {"scene_id": sid, "error": str(exc)[:200]}, False

        for sid, payload, ok in await asyncio.gather(*(one(sid) for sid in todo)):
            result[sid] = payload
            if ok:
                _CACHE[sid] = (now + max(0, int(ttl)), payload)

    return result


def clear_cache() -> None:
    """清空 TTL 缓存（测试 / 设置变更后手动失效用）。"""
    _CACHE.clear()


# ── 补资料 ────────────────────────────────────────────────────


def _wait_seconds(settings) -> float:
    raw = float(settings.get("SCRAPE_SCAN_TIMEOUT") or 1800)
    return max(1.0, min(raw, REPAIR_MAX_WAIT_SECONDS))


async def _job_status(stash, job_id: str) -> str:
    queue = (await stash.query(JOB_QUEUE, {})).get("jobQueue") or []
    row = next((j for j in queue if str(j.get("id")) == str(job_id)), None)
    if row:
        return str(row.get("status") or "")
    data = await stash.query(FIND_JOB, {"id": job_id})
    job = (data or {}).get("findJob")
    if not job:
        return "FORGOTTEN"             # 队列里没有且查不到 = 早就跑完并被回收
    return str(job.get("status") or "")


async def _wait_job(stash, job_id: str, timeout: float) -> str:
    deadline = time.time() + max(1.0, timeout)
    while time.time() < deadline:
        status = await _job_status(stash, job_id)
        if status in ("FINISHED", "FAILED", "CANCELLED", "FORGOTTEN"):
            return status
        await asyncio.sleep(1.0)
    return "TIMEOUT"


async def _generate(stash, scene_id: str, *, sprites: bool = True,
                    previews: bool = True) -> str:
    data = await stash.query(GENERATE_ASSETS, {"input": {
        "sceneIDs": [str(scene_id)],
        "sprites": sprites,
        "previews": previews,
        "imagePreviews": previews,
        "overwrite": False,
    }})
    return str((data or {}).get("metadataGenerate") or "")


async def repair(settings, stash, scene_id, *,
                 progress: Optional[Callable[[str], None]] = None) -> Dict[str, Any]:
    """按缺口补素材。先检查，有缺口才动手；任何一步失败只记 `actions`/`error`，不抛。"""
    def note(message: str) -> None:
        if progress:
            try:
                progress(message)
            except Exception:  # noqa: BLE001 —— 事件写失败不影响补资料
                log.warning("[scrape] 补资料 progress 回调失败：%s", message)

    out: Dict[str, Any] = {"before": None, "after": None, "actions": [], "error": ""}
    sid = str(scene_id).strip()

    try:
        before = await inspect(stash, settings, sid)
    except Exception as exc:  # noqa: BLE001
        out["error"] = f"检查失败：{exc}"
        out["actions"].append(f"检查失败：{str(exc)[:200]}")
        return out
    out["before"] = before
    missing = list(before.get("missing") or [])
    if not missing:
        note("补资料：素材齐全，无需处理")
        out["after"] = before
        return out
    note("补资料：缺 " + " / ".join(missing))

    need_generate = any(item in (MISSING_SPRITE, MISSING_PREVIEW_MP4, MISSING_PREVIEW_WEBP)
                        for item in missing)
    need_ed2k = MISSING_ED2K in missing

    async def run_generate() -> None:
        try:
            job_id = await _generate(stash, sid)
            if not job_id:
                out["actions"].append("生成雪碧图/预览：Stash 没有返回任务 id")
                out["error"] = out["error"] or "metadataGenerate 没有返回任务 id"
            else:
                out["actions"].append(f"生成雪碧图/预览：提交 job {job_id}")
                note(f"补资料：提交生成任务 {job_id}")
                status = await _wait_job(stash, job_id, _wait_seconds(settings))
                out["actions"].append(f"生成雪碧图/预览：job {job_id} → {status}")
                note(f"补资料：生成任务 {status}")
                if status not in ("FINISHED", "FORGOTTEN"):
                    out["error"] = out["error"] or f"生成任务未完成（{status}）"
        except Exception as exc:  # noqa: BLE001
            out["actions"].append(f"生成雪碧图/预览失败：{str(exc)[:200]}")
            out["error"] = out["error"] or str(exc)[:200]

    async def run_ed2k() -> None:
        try:
            summary = await checksums.collect(stash, settings, sid, progress=progress)
            if not isinstance(summary, dict):
                summary = {}
            if summary.get("error"):
                out["actions"].append(f"采集 ed2k：失败（{summary['error']}）")
                out["error"] = out["error"] or str(summary["error"])[:200]
            else:
                value = str((summary.get("checksums") or {}).get("ed2k") or "")
                out["actions"].append("采集 ed2k：" + (f"完成 {value[:16]}…" if value
                                                     else "未拿到（体积上限 / 取不到直链）"))
        except Exception as exc:  # noqa: BLE001
            out["actions"].append(f"采集 ed2k 失败：{str(exc)[:200]}")
            out["error"] = out["error"] or str(exc)[:200]

    # 生成（等 Stash job，最长 15 分钟）与 ed2k（整读文件）互不依赖：并发跑，耗时为 max 而非 sum
    jobs = []
    if need_generate:
        jobs.append(run_generate())
    if need_ed2k:
        jobs.append(run_ed2k())
    if jobs:
        await asyncio.gather(*jobs)

    try:
        out["after"] = await inspect(stash, settings, sid)
        _CACHE.pop(sid, None)           # 刚补过，列表页该看到新状态
    except Exception as exc:  # noqa: BLE001
        out["after"] = None
        out["error"] = out["error"] or f"复查失败：{str(exc)[:200]}"

    after_missing = (out["after"] or {}).get("missing") or []
    if out["after"] and not after_missing:
        note("补资料：素材齐全")
    elif out["after"]:
        note("补资料：仍缺 " + " / ".join(after_missing))
    return out
