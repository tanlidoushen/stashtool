"""下载产物在 CD2 上的落点核对与目录遍历（从 `downloads/manager.py` 抽出）。

`DownloadManager` 负责状态机与调度；这里放**只看 client + task 行**的纯辅助：
- `same_name`：CD2 同名冲突改名 `xxx (1).mp4` 的前缀判据；
- `walk_files` / `tree_size`：递归列目录（有行数上限）；
- `landed_any` / `landed_loose`：目标目录里文件/目录是否完整落地的验收；
- `landed_115`：115 离线完成判据（目录核对为主，避免翻上万条离线列表）；
- `child_has_size`：按种子相对路径逐级核对最终文件字节数；
- `find_offline`：在 115 离线列表头部几页按 infoHash/名字找任务；
- `ensure_folder`：建目录的薄包装。

manager 仍保留同名方法做转发（外部测试会替换 `manager._ensure_folder` 等）。
"""
from __future__ import annotations

import json
from typing import Any, Dict, List, Optional

from .cd2 import CD2Error


def same_name(candidate: str, name: str) -> bool:
    """桶里的条目名 vs 本地文件名：CD2 同名冲突会改名成 `xxx (1).mp4`，所以前缀也算。"""
    if not candidate or not name:
        return False
    return candidate == name or candidate.startswith(name[:32])


def ensure_folder(client, path: str) -> None:
    client.ensure_folder(path)


def walk_files(client, base: str, *, max_rows: int = 2000) -> Optional[Dict[str, int]]:
    """递归列目录 → `{相对 base 的路径: 字节数}`；条目过多或出错返回 None。"""
    out: Dict[str, int] = {}
    seen = [0]

    def walk(folder: str, rel: str) -> None:
        rows = client.sub_files(folder)
        for row in rows:
            seen[0] += 1
            if seen[0] > max_rows:
                raise RuntimeError("目录条目过多")
            name = str(row.get("name") or "")
            child = f"{rel}/{name}" if rel else name
            if row.get("isDirectory"):
                walk(str(row.get("path") or f"{folder.rstrip('/')}/{name}"), child)
            else:
                out[child] = int(row.get("size") or 0)

    try:
        walk(base.rstrip("/") or "/", "")
    except (CD2Error, RuntimeError):
        return None
    return out


def tree_size(client, path: str, *, max_rows: int = 2000) -> int:
    """目录里文件字节数之和（递归全深度；超过 `max_rows` 条或出错返回 -1）。"""
    seen = [0]

    def walk(folder: str) -> int:
        rows = client.sub_files(folder)
        total = 0
        for row in rows:
            seen[0] += 1
            if seen[0] > max_rows:
                raise RuntimeError("目录条目过多")
            size = int(row.get("size") or 0)
            if row.get("isDirectory"):
                total += walk(str(row.get("path") or ""))
            else:
                total += size
        return total

    try:
        return walk(path)
    except (CD2Error, RuntimeError):
        return -1


def landed_any(client, folder: str, name: str,
               expect: int = 0) -> Optional[Dict[str, Any]]:
    """目标目录里 `name` 是否已经完整落地（复制/归档阶段的验收）。

    文件：字节数等于 `expect`（未知总量时只要 >0）；
    目录：有总量时把里面的文件大小加起来对总量，没有时只看目录存在。
    """
    row = client.find_child(folder, name)
    if row is None:
        return None
    if row.get("isDirectory"):
        if not expect:
            return row
        total = tree_size(client, str(row.get("path") or ""))
        if total != expect:
            return None
        row["total"] = total      # 目录条目自身的 size 是元数据，真实字节数要另算
        return row
    actual = int(row.get("size") or 0)
    if actual <= 0 or (expect and actual != expect):
        return None
    return row


def landed_loose(client, folder: str, name: str,
                 expect: int = 0) -> Optional[Dict[str, Any]]:
    """同名冲突后 CD2 会落成 `xxx (1).ext`：精确名没命中时在目录里按前缀 + 字节数找。"""
    landed = landed_any(client, folder, name, expect)
    if landed is not None:
        return landed
    try:
        rows = client.sub_files(folder)
    except CD2Error:
        return None
    for row in rows:
        candidate = str(row.get("name") or "")
        if candidate == name or not same_name(candidate, name):
            continue
        if row.get("isDirectory"):
            total = tree_size(client, str(row.get("path") or ""))
            if total < 0 or (expect and total != expect):
                continue
            row["total"] = total
            return row
        actual = int(row.get("size") or 0)
        if actual <= 0 or (expect and actual != expect):
            continue
        return row
    return None


def child_has_size(client, base: str, rel: str, size: int) -> bool:
    """按种子里的相对路径逐级下钻，核对最终文件字节数。"""
    parts = [part for part in str(rel or "").split("/") if part]
    if not parts:
        return True
    current = base.rstrip("/")
    try:
        for index, part in enumerate(parts):
            rows = client.sub_files(current)
            hit = next((row for row in rows if row.get("name") == part), None)
            if hit is None:
                return False
            current = str(hit.get("path") or (current + "/" + part))
            if index == len(parts) - 1:
                actual = int(hit.get("size") or 0)
                return actual > 0 and (not size or actual == size)
    except CD2Error:
        return False
    return False


def landed_115(client, task: Dict[str, Any], folder_fallback: str = "") -> Optional[Dict[str, Any]]:
    """落点目录核对：115 把产物下到 `<落点>/<dn 或 hash>`。

    - 单文件种子：文件存在且字节数等于种子体积才算完（`.clfstmp` 之类的中间态名字不会命中）；
    - 多文件种子：目录存在，且种子里列出的文件逐个比对大小（最多 40 个，避免大种子拖慢轮询）；
    - 没有文件清单（纯 hash 磁力）：用递归总量核对。
    """
    folder = task.get("folder_115") or folder_fallback
    tree = [row for row in json.loads(task.get("tree") or "[]") if row.get("path")]
    expect = int(task.get("size") or 0)
    if not expect:
        # 体积未知（纯 hash 磁力、离线列表里也查不到）时**不做目录判定**：
        # 115 一入队就会建同名目录并把先到的零碎文件填进去，只看「目录存在」会把
        # 还在下/刚开了个头的任务误判成完成（实测吃过一次：360 字节的字幕当完成）。
        return None
    candidates = {str(task.get("name") or "")} - {""}
    try:
        from .torrent import magnet_name
        candidates.add(magnet_name(task.get("magnet") or ""))
    except Exception:  # noqa: BLE001 —— 名字只是候选，取不到不影响
        pass
    try:
        rows = client.sub_files(folder)
    except CD2Error:
        return None
    target = next((row for row in rows if row.get("name") in candidates), None)
    if target is None:
        return None
    if not target.get("isDirectory"):
        actual = int(target.get("size") or 0)
        if actual <= 0 or actual != expect:
            return None
        return target
    if tree:
        base = str(target.get("path") or "")
        listing = walk_files(client, base)
        if listing is None:
            return None
        probe = tree if len(tree) <= 100 else tree[:100]
        for item in probe:
            rel = str(item.get("path") or "").strip("/")
            if not rel:
                continue
            actual = listing.get(rel)
            want = int(item.get("size") or 0)
            if not actual or (want and actual != want):
                return None
        total = sum(listing.values())
        if expect and total != expect:
            return None
        return target
    total = tree_size(client, str(target.get("path") or ""))
    return target if total >= 0 and total == expect else None


def find_offline(client, task: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """在 115 离线列表里按 infoHash 找任务（大小写都试；找不到再按名字）。

    ⚠️ `page` 是 **1 起**（传 0 等于第 1 页），只扫最前面几页（新任务都在这里），
    找不到就当作「列表里没有」，靠落点目录核对兜底。
    """
    account = json.loads(task.get("cd2_account") or "{}")
    if not account.get("cloudName"):
        account = client.offline_account(task.get("folder_115") or "/115")
    hash_text = str(task.get("info_hash") or "").lower()
    name = str(task.get("name") or "")
    for page in range(1, 4):
        result = client.list_offline(account["cloudName"], account["cloudAccountId"], page=page)
        result = result or {}
        files: List[Dict[str, Any]] = list(result.get("files") or [])
        for row in files:
            if hash_text and str(row.get("infoHash") or "").lower() == hash_text:
                return row
        for row in files:
            if name and str(row.get("name") or "") == name:
                return row
        if int(result.get("pageCount") or 0) <= page:
            break
    return None
