"""`/admin/api/scrape/duplicates**`：重复文件建议 + 手动清理 + Stash 自带近似查重。

前端：`admin-ui/src/pages/ScrapeDuplicates.vue`（完整页）、
`admin-ui/src/components/ScrapeQueueCard.vue`（刮削队列行上的徽标 + 详情块）。
判据与评分在 `dedupe.py`；这里只做鉴权、缓存命中、分页、忽略清单读写。
**写操作只有一条**：`POST /duplicates/delete`（docs/96 §16.5），先 `plan()` 复核
「是不是同一份内容」，再调 Stash 的 `deleteFiles`（同时删记录与物理文件）。
`GET /duplicates/similar` 是 Stash 自带 `findDuplicateScenes`（phash 近似重复），
只展示、跳 Stash 人工合并，不提供删除。
"""
from __future__ import annotations

import logging
import re
from typing import Any, Dict, List, Tuple

from fastapi import APIRouter, HTTPException, Request

from ..emby.auth import check_admin
from . import dedupe, dedupe_delete

log = logging.getLogger("stashtool.scrape.api_dedupe")

router = APIRouter(prefix="/admin/api/scrape")


def _int(value: Any, default: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _float(value: Any, default: float = 0.0) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _guard(request: Request):
    """与 api.py 同一口径：鉴权 → 取 runtime（没有就 503）→ 拿到扫描器。

    不在模块导入期抓 runtime：app.state 是启动后才有的。
    """
    settings = request.app.state.settings
    check_admin(request, settings)
    runtime = getattr(request.app.state, "scrape", None)
    if runtime is None:
        raise HTTPException(status_code=503, detail="刮削运行时未初始化")
    return settings, dedupe.scanner(settings, getattr(runtime, "stash", None))


@router.get("/duplicates")
async def duplicates(request: Request, page: int = 1, page_size: int = 20,
                     ignored: int = 0, refresh: int = 0):
    """重复文件建议。**GET 不再触发全库扫描**（过期只标 `stale`）；只有首次没有缓存时
    才扫一轮。要强制重扫用 `POST /duplicates/scan` 或 `?refresh=1`。"""
    _settings, scan = _guard(request)
    return await scan.report(refresh=bool(refresh), ignored=bool(ignored),
                             page=page, page_size=page_size)


@router.get("/duplicates/map")
async def duplicates_map(request: Request, scene_ids: str = "") -> Dict[str, Any]:
    """队列页用：只读缓存回答「这批场景里哪些有重复文件」。

    与 `GET /duplicates` 的区别是**不触发扫描**（队列 5–20 秒轮询一次，
    真扫要查上万个场景）。缓存缺失/过期时回 `cached:false` 或 `stale:true`，
    由前端提示去「重复文件」页手动扫一次。
    """
    _settings, scan = _guard(request)
    ids = [item for item in re.split(r"[,\s]+", str(scene_ids or "")) if item]
    return await scan.map_for_scenes_async(ids)


@router.post("/duplicates/scan")
async def duplicates_scan(request: Request) -> Dict[str, Any]:
    _settings, scan = _guard(request)
    payload = await scan.scan(force=True)
    return scan.stats_for(payload)


# ── 近似重复（Stash 自带 phash 查重） ────────────────────────────
# 与上面的「字节级重复」是两件事：dHash/phash 相同说明是**同一段影片**（不同分辨率/不同
# 压制/不同语言版本都会命中），不是同一份文件。所以这里只做展示 + 跳 Stash 人工合并，
# 一律不提供删除入口（删哪个版本是用户自己的判断）。
SIMILAR_QUERY = """
query($distance: Int, $duration_diff: Float) {
  findDuplicateScenes(distance: $distance, duration_diff: $duration_diff) {
    id title organized
    studio { id name }
    performers { id }
    files { path size duration width height }
  }
}
"""
_SIMILAR_CACHE: Dict[str, Any] = {}     # key `dist:diff` → {ts, groups}
_SIMILAR_TTL = 300.0
_SIMILAR_CACHE_MAX = 8


def clear_similar_cache() -> None:
    """配置变更（前缀/时长容差等）后丢弃近似重复缓存。"""
    _SIMILAR_CACHE.clear()


@router.get("/duplicates/similar")
async def duplicates_similar(request: Request, distance: int = 0,
                             duration_diff: float = -1, page: int = 1,
                             page_size: int = 20, refresh: int = 0) -> Dict[str, Any]:
    """Stash 自带 `findDuplicateScenes`：按 phash 汉明距离分组（只读，不删不合并）。"""
    import time as _time

    _settings, _scan = _guard(request)
    stash = getattr(request.app.state.scrape, "stash", None)
    if stash is None:
        raise HTTPException(status_code=503, detail="刮削运行时缺少 stash 客户端")
    dist = max(0, min(int(distance or 0), 32))
    diff = float(duration_diff if duration_diff is not None else -1)
    key = f"{dist}:{diff}"
    prefixes = dedupe.exclude_prefixes(_settings)
    now = _time.time()
    entry = _SIMILAR_CACHE.get(key) or {}
    expired = (now - _float(entry.get("ts"))) > _SIMILAR_TTL
    if refresh or not entry or expired:
        data = await stash.query(SIMILAR_QUERY, {"distance": dist, "duration_diff": diff})
        raw = (data or {}).get("findDuplicateScenes") or []
        groups: List[Dict[str, Any]] = []
        for row in raw:
            scenes: List[Dict[str, Any]] = []
            for scene in row or []:
                files = scene.get("files") or []
                primary = files[0] if files else {}
                path = str(primary.get("path") or "")
                if path and any(path == p or path.startswith(p + "/") for p in prefixes):
                    continue                     # 排除路径：这条场景不参与近似重复
                scenes.append({
                    "id": str(scene.get("id") or ""),
                    "title": str(scene.get("title") or ""),
                    "organized": bool(scene.get("organized")),
                    "studio": str((scene.get("studio") or {}).get("name") or ""),
                    "performers": len(scene.get("performers") or []),
                    "path": path,
                    "size": _int(primary.get("size")),
                    "duration": _float(primary.get("duration")),
                    "width": _int(primary.get("width")),
                    "height": _int(primary.get("height")),
                })
            if len(scenes) < 2:
                continue
            reclaim = sum(scene["size"] for scene in scenes[1:])
            groups.append({"key": "phash-" + "-".join(sorted(s["id"] for s in scenes)),
                           "scenes": scenes, "reclaim_bytes": reclaim})
        groups.sort(key=lambda g: -_int(g.get("reclaim_bytes")))
        if len(_SIMILAR_CACHE) >= _SIMILAR_CACHE_MAX and key not in _SIMILAR_CACHE:
            oldest = min(_SIMILAR_CACHE, key=lambda k: _float(_SIMILAR_CACHE[k].get("ts")))
            _SIMILAR_CACHE.pop(oldest, None)
        _SIMILAR_CACHE[key] = {"ts": now, "groups": groups}
    groups = (_SIMILAR_CACHE.get(key) or {}).get("groups") or []
    size = max(1, min(200, int(page_size or 20)))
    page = max(1, int(page or 1))
    pages = max(1, (len(groups) + size - 1) // size)
    start = (page - 1) * size
    return {
        "distance": dist, "duration_diff": diff,
        "total": len(groups), "page": page, "page_size": size, "pages": pages,
        "groups": groups[start:start + size],
        "exclude_paths": prefixes,
        "note": "phash 相同 = 同一段影片（不同分辨率/压制也算），不是同一份文件；不提供删除入口",
    }


@router.post("/duplicates/ignore")
async def duplicates_ignore(request: Request) -> Dict[str, Any]:
    settings, scan = _guard(request)
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001 —— 空 body / 非 JSON 都按参数错误回
        raise HTTPException(status_code=400, detail="expect json object")
    if not isinstance(body, dict):
        raise HTTPException(status_code=400, detail="expect json object")
    key = str(body.get("key") or "").strip()
    if not key:
        raise HTTPException(status_code=400, detail="key 不能为空")
    wanted = bool(body.get("ignored"))
    # cache 里只存分组；ignored 是 view() 读清单时现算的，所以改完文件立刻生效
    result = scan.ignore(key, wanted)
    log.info("[scrape] 重复检测忽略清单更新：%s -> %s", key, wanted)
    return result


# 一键清理单次最多碰多少个组：每组最多 MAX_TARGETS(50) 条，都给满也能在几十秒内跑完，
# 剩下的回 `groups_pending` 让用户再点一次（不把一次 HTTP 请求拖成十分钟）
MAX_GROUPS_PER_CALL = 100


@router.post("/duplicates/delete-all")
async def duplicates_delete_all(request: Request) -> Dict[str, Any]:
    """一键清理：**所有未忽略组**里的「可清理」成员全部删掉（真删文件）。

    body：`{dry_run?, force_oshash?, max_groups?}`
    - 忽略清单里的组不动（「已忽略」就是用户自己的表态）。
    - 每组仍逐条过 `plan()` 的三道闸（非保留 / 同内容证据 / 删完场景还剩文件），
      过不了的进 `failed`，一条都不会被硬删。
    - `dry_run=true` 只汇总计划（页面先看一眼条数再确认），不发任何 RPC。
    - 只有 oshash 证据的成员照样先做 115 复核；复核取不到哈希时默认跳过，
      `force_oshash=true`（页面二次确认）才删。
    """
    settings, scan = _guard(request)
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001 —— 空 body 允许（等于用默认参数）
        body = {}
    if body is None:
        body = {}
    if not isinstance(body, dict):
        raise HTTPException(status_code=400, detail="expect json object")
    dry_run = bool(body.get("dry_run"))
    force_oshash = bool(body.get("force_oshash"))
    try:
        limit = int(body.get("max_groups") or MAX_GROUPS_PER_CALL)
    except (TypeError, ValueError):
        raise HTTPException(status_code=400, detail="max_groups 必须是整数")
    limit = max(1, min(limit, MAX_GROUPS_PER_CALL))

    payload = await scan.ensure()
    # 缓存里的组不带 ignored 标记（view()/map_for_scenes 读清单时现算），所以这里自己查一遍忽略清单
    ignored_keys = scan.ignored_keys()
    groups = [row for row in (payload.get("groups") or [])
              if not row.get("ignored") and str(row.get("key")) not in ignored_keys]
    batch = groups[:limit]
    pending = max(0, len(groups) - len(batch))

    # 「疑似」组（只有大小+时长证据）不参与一键清理：它们连 115 复核都没过，删了就是盲删。
    # 这种组在页面上标着「待确认」，等人补校验码或自己去核，不进自动化通道。
    weak = [str(group.get("key")) for group in batch
            if str(group.get("confidence") or "strong") != "strong"]
    plans: List[Tuple[Dict[str, Any], Dict[str, Any]]] = []
    for group in batch:
        if str(group.get("confidence") or "strong") != "strong":
            continue
        plan = dedupe_delete.plan(group)
        plans.append((group, plan))
    cleanable = [(group, plan) for group, plan in plans if plan["items"]]
    truncated = [str(group.get("key")) for group, plan in cleanable if plan.get("truncated")]

    if dry_run:
        return {
            "ok": True, "dry_run": True,
            "groups": len(batch), "groups_pending": pending,
            "groups_to_clean": len(cleanable),
            "weak_groups": weak,
            "items": [item for _group, plan in cleanable for item in plan["items"]],
            "blocked": [row for _group, plan in plans for row in plan["blocked"]],
            "reclaim_bytes": sum(plan["reclaim_bytes"] for _group, plan in cleanable),
            "truncated_groups": truncated,
            "stats": None,
        }

    stash = getattr(request.app.state.scrape, "stash", None)
    if stash is None:
        raise HTTPException(status_code=503, detail="刮削运行时缺少 stash 客户端")

    deleted: List[Dict[str, Any]] = []
    failed: List[Dict[str, Any]] = []
    checksums: List[Dict[str, Any]] = []
    cleaned: List[Dict[str, Any]] = []
    reclaim = 0
    for group, plan in cleanable:
        result = await dedupe_delete.execute(stash, group, plan, settings=settings,
                                             force_oshash=force_oshash)
        deleted.extend(result["deleted"])
        failed.extend(result["failed"])
        checksums.extend(result.get("checksums") or [])
        reclaim += int(result["reclaim_bytes"] or 0)
        if result["deleted"]:
            cleaned.append({"key": str(group.get("key") or ""),
                            "group": group, "deleted": result["deleted"],
                            "reclaim_bytes": result["reclaim_bytes"]})

    stats = await scan.refresh_after_delete(bool(deleted))
    log.info("[scrape] 一键清理重复文件：%d 组里删 %d 条（%s）、失败 %d 条%s", len(cleanable),
             len(deleted), dedupe.human_size(reclaim), len(failed),
             "" if stats else "（没有实际删除，缓存未刷新）")
    return {
        "ok": bool(deleted) and not failed,
        "dry_run": False,
        "groups": len(batch),
        "groups_cleaned": len(cleaned),
        "groups_to_clean": len(cleanable),
        "groups_pending": pending,
        "weak_groups": weak,
        "deleted": deleted,
        "failed": failed,
        "checksums": checksums,
        "reclaim_bytes": reclaim,
        "truncated_groups": truncated,
        "stats": stats,
    }


def _targets(raw: Any) -> Any:
    """只认 `[{scene_id, path}]`；没给就回 None（= 整个组的可清理成员）。"""
    if not isinstance(raw, list):
        return None
    rows: List[Dict[str, str]] = []
    for item in raw:
        if not isinstance(item, dict):
            raise HTTPException(status_code=400, detail="targets 里每项必须是对象")
        path = str(item.get("path") or "").strip()
        scene_id = str(item.get("scene_id") or "").strip()
        if not path or not scene_id:
            raise HTTPException(status_code=400, detail="targets 每项需要 scene_id 与 path")
        rows.append({"scene_id": scene_id, "path": path})
    return rows


@router.post("/duplicates/delete")
async def duplicates_delete(request: Request) -> Dict[str, Any]:
    """删掉重复组里的「可清理」成员（**真删文件**，docs/96 §16.5）。

    body：`{key, targets?: [{scene_id, path}], dry_run?: bool}`
    - 不带 `targets` = 整个组的可清理成员；带了就只删这几条（行内删）。
    - 要删的成员一律在**缓存组里按 (scene_id, path) 重查**：客户端传的东西只用来定位，
      是不是「非保留」「同一份内容」由服务端重新判。
    - `dry_run=true` 只回计划（页面预览 / 门禁用），不动文件。
    """
    settings, scan = _guard(request)
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001 —— 空 body / 非 JSON 都按参数错误回
        raise HTTPException(status_code=400, detail="expect json object")
    if not isinstance(body, dict):
        raise HTTPException(status_code=400, detail="expect json object")
    key = str(body.get("key") or "").strip()
    if not key:
        raise HTTPException(status_code=400, detail="key 不能为空")
    targets = _targets(body.get("targets"))
    dry_run = bool(body.get("dry_run"))
    force_oshash = bool(body.get("force_oshash"))

    try:
        group = await scan.find_group(key)
    except KeyError:
        raise HTTPException(status_code=404, detail="这个重复组已经不存在（可能已清理），请刷新")

    plan = dedupe_delete.plan(group, targets)
    if dry_run:
        return {"ok": True, "dry_run": True, **plan}
    if not plan["items"]:
        return {"ok": False, "dry_run": False, "deleted": [], "failed": plan["blocked"],
                "reclaim_bytes": 0, "plan": plan, "stats": None}

    stash = getattr(request.app.state.scrape, "stash", None)
    if stash is None:
        raise HTTPException(status_code=503, detail="刮削运行时缺少 stash 客户端")
    result = await dedupe_delete.execute(stash, group, plan, settings=settings,
                                         force_oshash=force_oshash)

    stats = await scan.refresh_after_delete(bool(result["deleted"]))
    log.info("[scrape] 重复文件删除：组 %s 删 %d 条（%s）、失败 %d 条%s", key,
             len(result["deleted"]), dedupe.human_size(result["reclaim_bytes"]),
             len(result["failed"]), "" if stats else "（缓存未刷新）")
    return {"ok": bool(result["deleted"]) and not result["failed"],
            "dry_run": False,
            "deleted": result["deleted"],
            "failed": result["failed"],
            "checksums": result.get("checksums") or [],
            "reclaim_bytes": result["reclaim_bytes"],
            "plan": plan,
            "stats": stats}
