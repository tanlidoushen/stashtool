"""媒体库「文件夹」视图：按 Stash 场景的真实文件路径现建目录树。

Emby 的「文件夹」是**按磁盘目录浏览**（8096 官方实例实测）：
客户端发 `IncludeItemTypes=…,Folder` + `SortBy=IsFolder,Filename` 且**不带**
`Recursive=true`，拿到的是一层目录（`Type=Folder`，带 `PrimaryImageItemId`），
点进去再用 `ParentId=<目录id>` 继续。

Stash 没有目录概念，上游 sjp（旧 sjp）对这套请求恒回 0 条 —— 文件夹 tab 永远是空的。
这里按 `scene.files[].path` 建树：

- 目录 id = `folder-<base64url(库id \\x00 绝对路径)>`，自解释、重启后不用查表；
- 目录列表用路径子串查 Stash（`scene_filter: {path: {value, modifier: INCLUDES}}`）
  再在 Python 侧按前缀精确过滤（INCLUDES 是子串，`目录01` 会顺带命中 `目录010`）；
- 全量扫描 28k 场景约 2.5 秒，按查询键缓存 10 分钟，并发单飞；
- 单链目录（只有一个子目录、自己没文件，如 `/netdisk/CloudDrive/115/新式毛片/MDCX`）
  合并成一条、名字取链路末段 —— 否则「文件夹」头几层全是只有一个条目的过路目录；
- 面包屑需要的父子关系按「用户实际翻到的层级」记在 `PARENTS` 里（合并过的层级不算父级）。
"""

from __future__ import annotations

import asyncio
import base64
import os
import time
from typing import Any, Dict, List, Optional, Tuple

FOLDER_PREFIX = "folder-"
CACHE_TTL_SECONDS = 600.0
# 路径联想（admin API）会按用户输入的前缀各建一个键，键数量随打字增长；
# 每次写入前清掉过期项并给总条数封顶，避免长跑后把整棵目录树缓存几十份。
CACHE_LIMIT = 64

# key -> (expires_at, [(scene_id, path), ...])
_CACHE: Dict[str, Tuple[float, List[Tuple[str, str]]]] = {}
_LOCKS: Dict[str, asyncio.Lock] = {}
# folder_id -> 父级 id（库 id 或上层目录 id）：面包屑用
PARENTS: Dict[str, str] = {}


# ------------------------------------------------------------------ id 编解码

def folder_id(library_id: str, path: str) -> str:
    raw = base64.urlsafe_b64encode(f"{library_id}\x00{path}".encode("utf-8")).decode("ascii")
    return FOLDER_PREFIX + raw.rstrip("=")


def is_folder_id(item_id: str) -> bool:
    return str(item_id or "").startswith(FOLDER_PREFIX)


def decode(item_id: str) -> Optional[Tuple[str, str]]:
    """`folder-…` → (库 id, 绝对路径)；不是目录 id 时回 None。"""
    if not is_folder_id(item_id):
        return None
    raw = item_id[len(FOLDER_PREFIX):]
    raw += "=" * (-len(raw) % 4)
    try:
        text = base64.urlsafe_b64decode(raw.encode("ascii")).decode("utf-8")
    except Exception:
        return None
    lib, _, path = text.partition("\x00")
    return lib, path


def folder_name(path: str) -> str:
    return os.path.basename(str(path).rstrip("/")) or str(path)


# ------------------------------------------------------------------ 扫描 + 缓存

def _lock_for(key: str) -> asyncio.Lock:
    lock = _LOCKS.get(key)
    if lock is None:
        lock = asyncio.Lock()
        _LOCKS[key] = lock
    return lock


async def scan(stash, key: str, *, scope: Optional[Dict[str, Any]] = None,
               path_prefix: str = "") -> List[Tuple[str, str]]:
    """`[(scene_id, path)]`。scope 与 path_prefix 二选一，结果按 key 缓存。"""
    cached = _CACHE.get(key)
    if cached and cached[0] > time.monotonic():
        return cached[1]
    async with _lock_for(key):
        cached = _CACHE.get(key)
        if cached and cached[0] > time.monotonic():
            return cached[1]
        scene_filter: Dict[str, Any] = {}
        if scope:
            scene_filter.update(scope)
        if path_prefix:
            scene_filter["path"] = {"value": path_prefix, "modifier": "INCLUDES"}
        variables: Dict[str, Any] = {"filter": {"per_page": -1}}
        if scene_filter:
            variables["scene_filter"] = scene_filter
        data = await stash.query(
            "query($filter: FindFilterType, $scene_filter: SceneFilterType) {"
            "  findScenes(filter: $filter, scene_filter: $scene_filter) {"
            "    scenes { id files { path } } } }", variables)
        rows: List[Tuple[str, str]] = []
        for scene in ((data.get("findScenes") or {}).get("scenes") or []):
            for f in (scene.get("files") or []):
                p = f.get("path")
                if p:
                    rows.append((str(scene.get("id")), p))
        rows.sort(key=lambda r: r[1].lower())
        _prune()
        _CACHE[key] = (time.monotonic() + CACHE_TTL_SECONDS, rows)
        return rows


def _prune() -> None:
    """丢掉过期缓存项；仍超限时按到期时间从早到晚砍到 `CACHE_LIMIT`。"""
    now = time.monotonic()
    for stale in [k for k, (expires, _rows) in list(_CACHE.items()) if expires <= now]:
        _CACHE.pop(stale, None)
        _LOCKS.pop(stale, None)
    overflow = len(_CACHE) - CACHE_LIMIT
    if overflow > 0:
        for key, _value in sorted(_CACHE.items(), key=lambda kv: kv[1][0])[:overflow]:
            _CACHE.pop(key, None)
            _LOCKS.pop(key, None)


def invalidate() -> None:
    _CACHE.clear()
    PARENTS.clear()


# ------------------------------------------------------------------ 目录视图

def _split(rows: List[Tuple[str, str]], base: str) -> Tuple[Dict[str, Dict[str, Any]],
                                                           List[Tuple[str, str, str]]]:
    """`base` 下的直接子目录 + 直接文件。

    dirs[name] = {path, files(递归文件数)}；files = [(scene_id, 文件名, 全路径)]。
    """
    base = (base or "").rstrip("/")
    prefix = base + "/" if base else "/"
    dirs: Dict[str, Dict[str, Any]] = {}
    files: List[Tuple[str, str, str]] = []
    for sid, path in rows:
        if base:
            if not path.startswith(prefix):
                continue
            rel = path[len(prefix):]
        else:
            if not path.startswith("/"):
                continue
            rel = path[1:]
        if not rel:
            continue
        head, sep, _tail = rel.partition("/")
        if sep:
            node = dirs.get(head)
            if node is None:
                node = {"path": prefix + head, "files": 0}
                dirs[head] = node
            node["files"] += 1
        else:
            files.append((sid, rel, path))
    return dirs, files


def common_dir(rows: List[Tuple[str, str]]) -> str:
    dirs = [os.path.dirname(p) for _, p in rows if p]
    if not dirs:
        return ""
    try:
        common = os.path.commonpath(dirs)
    except ValueError:  # 不同盘符 / 斜杠混用
        return ""
    return "" if common == "/" else common


def listing(rows: List[Tuple[str, str]], base: Optional[str] = None) -> Dict[str, Any]:
    """目录列表：base 为空时用整棵树的公共前缀当根。"""
    root = common_dir(rows) if base is None else base
    dirs, files = _split(rows, root)
    out: List[Dict[str, Any]] = []
    for node in dirs.values():
        path, count = node["path"], node["files"]
        # 单链下钻：只有一个子目录且自己没有文件 → 合并成一条
        for _ in range(12):
            sub_dirs, sub_files = _split(rows, path)
            if sub_files or len(sub_dirs) != 1:
                break
            only = next(iter(sub_dirs.values()))
            path, count = only["path"], only["files"]
        out.append({"name": folder_name(path), "path": path, "count": count})
    # 折叠后同名（`新欧美/归类后` 与 `新日本/归类后` 都会折成「归类后」）→ 这一层不折叠，
    # 否则列表里出现两条同名目录，用户分不清。
    if len({d["name"] for d in out}) != len(out):
        out = [{"name": name, "path": node["path"], "count": node["files"]}
               for name, node in dirs.items()]
    out.sort(key=lambda d: d["name"].lower())
    files.sort(key=lambda f: f[1].lower())
    return {"root": root, "dirs": out, "files": files}


def subtree(rows: List[Tuple[str, str]], path: str) -> List[Tuple[str, str]]:
    """某目录（含子目录）下的 `[(scene_id, path)]`，按路径排序、按场景去重。"""
    base = str(path or "").rstrip("/")
    prefix = base + "/"
    seen: set = set()
    out: List[Tuple[str, str]] = []
    for sid, p in rows:
        if not (p == base or p.startswith(prefix)):
            continue
        if sid in seen:
            continue
        seen.add(sid)
        out.append((sid, p))
    return out


def cover_scene(rows: List[Tuple[str, str]], path: str) -> Optional[str]:
    """目录封面：取该目录（含子目录）里第一张场景，给 `PrimaryImageItemId` 用。"""
    for sid, _p in subtree(rows, path):
        return sid
    return None
