"""下载管理里偏「文件/归档/扫描」的独立操作（从 `downloads/manager.py` 抽出）。

这些函数只看 client / stash / settings，不持 manager 的调度状态：
- `archive_items` / `archive_dir_items` / `archive_is_dir`：多文件种子归档台账与目录枚举；
- `submit_basic_scan` / `job_status`：基础入库扫描与任务状态查询；
- `to_stash_path`：CD2 路径 → Stash 路径（复用刮削源的前缀换算）；
- `next_cron`：cron 表达式算下次时间（非法/缺失回 8 小时）。

manager 保留同名方法做薄转发（兼容测试替换与旧调用）。
"""
from __future__ import annotations

import asyncio
import json
import logging
import time
from typing import Any, Dict, List, Optional

from . import classify
from .cd2 import CD2Error

log = logging.getLogger("stashtool.downloads")


def archive_items(task: Dict[str, Any]) -> List[Dict[str, Any]]:
    """读 `archive_items`（多文件归档段的逐项台账：本地路径 / 桶内落地名 / 校验码 / 场景）。"""
    try:
        rows = json.loads(task.get("archive_items") or "[]")
    except (TypeError, ValueError):
        rows = []
    return [row for row in rows if isinstance(row, dict) and row.get("name")]


async def archive_is_dir(client, task: Dict[str, Any], local_path: str) -> bool:
    """本地副本是不是「目录」（多文件种子）。看已有清单 → 文件清单 → CD2 实条目。"""
    if archive_items(task):
        return True
    name = str(local_path or "").rstrip("/").rsplit("/", 1)[-1]
    if not name:
        return False
    try:
        tree = json.loads(task.get("tree") or "[]")
    except (TypeError, ValueError):
        tree = []
    if len(tree) > 1:
        return True
    folder = str(local_path or "").rstrip("/").rsplit("/", 1)[0]
    try:
        row = await asyncio.to_thread(client.find_child, folder or "/", name)
    except (CD2Error, AttributeError):
        return len(tree) > 1
    return bool(row and row.get("isDirectory"))


def archive_dir_items(client, local_path: str, settings) -> List[Dict[str, Any]]:
    """列本地副本目录的直接子项（一项一条）；子目录整包复制、不单独入刮削。"""
    rows = client.sub_files(local_path)
    items: List[Dict[str, Any]] = []
    for row in rows or []:
        name = str(row.get("name") or "").strip()
        if not name:
            continue
        is_dir = bool(row.get("isDirectory"))
        items.append({
            "name": name,
            "local": str(row.get("path") or f"{local_path.rstrip('/')}/{name}"),
            "size": int(row.get("size") or 0),
            "is_dir": is_dir,
            "video": (not is_dir) and classify.is_video(name, settings),
            "bucket_name": "",
            "sha1": "",
            "md5": "",
            "ingest_id": 0,
            "scene_id": "",
        })
    return items


async def submit_basic_scan(stash, stash_path) -> str:
    """基础入库扫描：不 rescan、不生成预览/雪碧图/phash，只为让 Stash 见到新路径。

    `stash_path` 可以是单个路径，也可以是一批（多文件整包归档后一次扫全部桶内路径）。
    """
    paths = [stash_path] if isinstance(stash_path, str) else list(stash_path or [])
    scan_input = {
        "paths": [path for path in paths if path],
        "rescan": False,
        "scanGenerateCovers": False,
        "scanGeneratePreviews": False,
        "scanGenerateImagePreviews": False,
        "scanGenerateSprites": False,
        "scanGeneratePhashes": False,
        "scanGenerateThumbnails": False,
        "scanGenerateClipPreviews": False,
    }
    data = await stash.query(
        "mutation($input: ScanMetadataInput!) { metadataScan(input: $input) }",
        {"input": scan_input})
    return str(((data or {}).get("metadataScan")) or "")


async def job_status(stash, job_id: str) -> str:
    """扫描任务状态（与 scrape worker 同款查法：jobQueue → findJob）。"""
    queue = (await stash.query("{ jobQueue { id status } }", {})).get("jobQueue") or []
    row = next((j for j in queue if str(j.get("id")) == str(job_id)), None)
    if row:
        return str(row.get("status") or "")
    data = await stash.query(
        "query($id: ID!) { findJob(input: {id: $id}) { status } }", {"id": job_id})
    job = (data or {}).get("findJob")
    if not job:
        return "FORGOTTEN"
    return str(job.get("status") or "")


def to_stash_path(settings, cd2_path: str, runtime=None) -> str:
    """CD2 路径 → Stash 路径（与刮削队列同一套前缀换算）。"""
    active = getattr(runtime, "settings", None) or settings
    try:
        from ..scrape.sources import to_stash_path as convert
        return convert(active, cd2_path)
    except Exception:  # noqa: BLE001
        return str(cd2_path or "")


def next_cron(expression: str, after: int) -> int:
    """按 cron 表达式算下一次核对时刻；表达式非法时退回 8 小时。"""
    expression = (expression or "").strip()
    if expression:
        try:
            from croniter import croniter
            import datetime
            base = datetime.datetime.fromtimestamp(after)
            return int(croniter(expression, base).get_next(datetime.datetime).timestamp())
        except Exception as exc:  # noqa: BLE001
            log.warning("[downloads] cron 表达式不可用（%s）：%s", expression, exc)
    return after + 8 * 3600
