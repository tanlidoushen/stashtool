"""重复文件的**真删除**（docs/96 §16.5）。

判据与分组仍然在 `dedupe.py`（只读）；这里只管「把某一组成员落到磁盘上删掉」：

1. `plan()` 是纯函数：从缓存里的组算出「打算删哪些成员 + 每条的阻塞原因」，
   门禁直接调它，不碰 Stash。
2. `execute()` 才写：调 Stash 的 `deleteFiles`（**同时删 DB 记录与物理文件**，
   走 Stash 自己挂的 /netdisk 挂载，所以 115 与本地盘一个口径）。

为什么不用 CD2 删：Stash 的 `deleteFiles` 已经把「删文件」和「删文件记录」做成一个事务
（失败回滚），而 CD2 只删物理文件、会在库里留下指向不存在路径的记录。代价是 Stash
**不允许删场景的 primary 文件**（`cannot delete primary file …`）——所以删之前若撞上这条，
先把 `primary_file_id` 换到同场景里「这次不删」的另一份文件上（`sceneUpdate`），再删。
`sceneUpdate` 只在有接替者时才调；找不到接替者就如实报错，不做半截操作。
"""
from __future__ import annotations

import asyncio
import logging
from typing import Any, Dict, Iterable, List, Optional, Tuple

from ..stash.client import StashError

log = logging.getLogger("stashtool.scrape.dedupe_delete")

# 单次请求最多删多少个文件：批量按钮一按，别把成千上万条塞进一个事务
MAX_TARGETS = 50

DELETE_FILES = "mutation($ids: [ID!]!) { deleteFiles(ids: $ids) }"
SET_PRIMARY = ("mutation($id: ID!, $file: ID!) "
               "{ sceneUpdate(input: {id: $id, primary_file_id: $file}) { id } }")
SCENE_FILES = "query($id: ID!) { findScene(id: $id) { id files { id path } } }"


def _key(member: Dict[str, Any]) -> Tuple[str, str]:
    return str(member.get("scene_id") or ""), str(member.get("path") or "")


def _cd2(settings, path: str) -> str:
    """Stash 视角路径 → CD2 视角（校验码库的主键是这个形式）；转不了回空串。"""
    if settings is None or not path:
        return ""
    try:
        from .sources import to_cd2_path
        return str(to_cd2_path(settings, path) or "")
    except Exception:  # noqa: BLE001 —— 路径换算失败不该让删除挂掉
        return ""


def _transfer_target(group: Dict[str, Any], item: Dict[str, Any],
                     deleting: set) -> Dict[str, Any]:
    """删掉这一份之后，校验码该转给谁：优先保留项，其次同场景里这次不删的同内容成员。

    「同内容」仍用 `evidence()` 判（plan 已经对保留项过过同一道闸，这里只防呆）。
    找不到就回空 dict —— 宁可不转，也不把 ed2k 挂到另一份文件头上。
    """
    keep = group.get("keep") or {}
    keep_id = str(keep.get("file_id") or "")
    if keep_id and keep_id not in deleting and evidence(keep, item) \
            and _key(keep) != _key(item):
        return keep
    fallback: Dict[str, Any] = {}
    for member in group.get("members") or []:
        file_id = str(member.get("file_id") or "")
        if not file_id or file_id in deleting or _key(member) == _key(item):
            continue
        if not evidence(member, item):
            continue
        if str(member.get("scene_id") or "") == str(item.get("scene_id") or ""):
            return member
        fallback = fallback or member
    return fallback


def _transfer_checksums(settings, group: Dict[str, Any], item: Dict[str, Any],
                        deleting: set) -> Dict[str, Any]:
    """把被删文件那条校验码记录（ed2k/sha1/…）转挂到留下来的那份上。

    为什么在删除之后做：`deleteFiles` 只删 Stash 记录与物理文件，不碰我们自己的
    校验码库；不转挂的话，那条已经算过一遍的 ed2k（整读文件才算得出来，115 上一份
    往往没采过）就跟着记录一起变成死路径，留下来的那份永远缺 ed2k / ed2k 链接。
    失败只记日志，绝不影响「已经删成功」这个事实。
    """
    if settings is None:
        return {}
    # plan 的 item 只带定位字段（scene_id/path/file_id），哈希在缓存组成员里：
    # 先按 key 把成员找回来，否则 evidence() 会拿不到 oshash 而判「不同内容」。
    member = next((row for row in (group.get("members") or [])
                   if _key(row) == _key(item)), None) or item
    target = _transfer_target(group, member, deleting)
    if not target:
        return {}
    src = _cd2(settings, str(item.get("path") or ""))
    dst = _cd2(settings, str(target.get("path") or ""))
    if not src or not dst or src == dst:
        return {}
    try:
        from .checksums import transfer_checksums
        moved = transfer_checksums(
            settings, src, dst,
            scene_id=str(target.get("scene_id") or item.get("scene_id") or ""),
            file_size=int(target.get("size") or item.get("size") or 0))
    except Exception as exc:  # noqa: BLE001 —— 转挂失败不影响删除结果
        log.warning("[scrape] 校验码转挂失败 %s → %s：%s", src, dst, exc)
        return {}
    if not moved.get("moved"):
        return {}
    log.info("[scrape] 校验码已转到保留项 %s → %s（%s）", src, dst,
             ",".join(moved.get("fields") or []) or "整行")
    if moved.get("conflicts"):
        log.warning("[scrape] 校验码转挂有冲突（保留项自己的值优先，没覆盖）：%s → %s 字段 %s",
                    src, dst, ",".join(moved["conflicts"]))
    return moved


def evidence(keep: Dict[str, Any], member: Dict[str, Any]) -> str:
    """两份文件「是同一份内容」的证据：`checksum` 强于 `oshash`，空串 = 证据不足。

    oshash 只覆盖首尾 64KB + 文件大小，同大小同首尾、中间不同也能撞上，所以它只是
    兜底证据；组内成员本来就是按这两级判据聚起来的，这里重算一遍是为了「不信任缓存里
    的结论」——缓存过期、组被忽略、手工改了 key 都会被这道闸拦住。
    """
    for name in ("ed2k", "sha1", "md5"):
        left = str(keep.get(name) or "").strip().lower()
        right = str(member.get(name) or "").strip().lower()
        if left and right and left == right:
            return "checksum"
    left = str(keep.get("oshash") or "").strip().lower()
    right = str(member.get("oshash") or "").strip().lower()
    if left and right and left == right:
        return "oshash"
    return ""


def plan(group: Dict[str, Any], targets: Optional[Iterable[Dict[str, Any]]] = None,
         *, limit: int = MAX_TARGETS) -> Dict[str, Any]:
    """算出「要删哪些成员」，逐条给结论。**不调 Stash、不写盘。**

    `targets=None` = 组内全部「非保留」成员；否则只处理给到的
    `[{scene_id, path}]`（行内单删）。成员一律按 (scene_id, path) 在缓存组里重查，
    客户端传来的 id/path 只当定位用，不当事实。
    """
    keep = group.get("keep") or {}
    members = list(group.get("members") or [])
    keep_key = _key(keep)
    by_key = {_key(member): member for member in members}

    rows: List[Tuple[str, str]] = []
    for row in (targets if targets is not None else members):
        key = _key(row or {})
        if key in rows:
            continue
        rows.append(key)
    if targets is None:
        rows = [key for key in rows if key != keep_key]

    # 每个场景这一批要删几份：用来判断「删完还剩不剩文件」
    per_scene: Dict[str, int] = {}
    for scene_id, _path in rows:
        per_scene[scene_id] = per_scene.get(scene_id, 0) + 1

    items: List[Dict[str, Any]] = []
    blocked: List[Dict[str, Any]] = []
    reclaim = 0
    batch = rows[:max(1, int(limit or MAX_TARGETS))]
    for scene_id, path in batch:
        member = by_key.get((scene_id, path))
        base = {"scene_id": scene_id, "path": path}
        if member is None:
            blocked.append({**base, "error": "该文件不在这个重复组里（缓存可能已过期，刷新后重试）"})
            continue
        if (scene_id, path) == keep_key:
            blocked.append({**base, "error": "这是建议保留的那一份，不删"})
            continue
        kind = evidence(keep, member)
        if not kind:
            blocked.append({**base, "error": "与保留项没有一致的 oshash/ed2k/sha1/md5，不敢删"})
            continue
        file_id = str(member.get("file_id") or "")
        if not file_id:
            blocked.append({**base, "error": "缓存里没有这个文件的 id（重新扫描后再试）"})
            continue
        total = int(member.get("scene_file_count") or 0)
        if total <= 0:
            # 老缓存没有场景文件数：至少要求组内该场景有别的成员留下
            same = sum(1 for other in members if _key(other)[0] == scene_id)
            total = max(same, per_scene.get(scene_id, 1))
        if total - per_scene.get(scene_id, 1) < 1:
            blocked.append({**base, "error": "该场景删掉这份就没有文件了：先在 Stash 里合并或删除场景"})
            continue
        size = int(member.get("size") or 0)
        items.append({**base, "file_id": file_id, "size": size, "evidence": kind,
                      "width": int(member.get("width") or 0),
                      "height": int(member.get("height") or 0)})
        reclaim += size

    return {
        "key": str(group.get("key") or ""),
        "keep": {"scene_id": str(keep.get("scene_id") or ""),
                 "path": str(keep.get("path") or ""),
                 "file_id": str(keep.get("file_id") or "")},
        "items": items,
        "blocked": blocked,
        "reclaim_bytes": reclaim,
        "requested": len(rows),
        "limit": MAX_TARGETS,
        "truncated": len(rows) > len(batch),
    }


async def _verify_oshash(settings, group: Dict[str, Any],
                         items: List[Dict[str, Any]]) -> Dict[str, Dict[str, str]]:
    """对「只有 oshash 证据」的成员做一次 115 整文件 sha1/md5 复核。

    oshash 只覆盖首尾 64KB + 大小，同大小同首尾、中间不同也会撞上；真要删之前再去 115
    要一次 `fileHashes`（不读文件内容，一个目录只列一次）。回 `{file_id: verdict}`：
    `{"evidence": "checksum"}` = 复核一致，可以删；否则带 `code`（`hash_conflict` /
    `size_mismatch` / `oshash_unverified`）与给人的 `error`。
    """
    if not items:
        return {}
    if settings is None or not str(settings.get("CD2_GRPC") or "").strip():
        # 与 dedupe._lookup_hashes 同口径：没配 CD2 就别去连（门禁/本机 dev 会白等超时）
        return {item["file_id"]: {"code": "oshash_unverified",
                                  "error": "没配 CloudDrive2（CD2_GRPC），做不了 115 复核：只有 oshash 证据"}
                for item in items}
    keep = group.get("keep") or {}
    try:
        from .checksums import lookup_hashes
        from .sources import to_cd2_path
    except Exception as exc:  # noqa: BLE001 —— 复核模块坏了就当复核不可用
        log.warning("[scrape] 115 复核：模块加载失败：%s", exc)
        return {item["file_id"]: {"code": "oshash_unverified",
                                  "error": "115 复核不可用（模块加载失败），只有 oshash 证据"}
                for item in items}
    keep_cd2 = str(to_cd2_path(settings, str(keep.get("path") or "")) or "")
    wanted: List[str] = []
    pairs: Dict[str, str] = {}
    for item in items:
        cd2 = str(to_cd2_path(settings, str(item.get("path") or "")) or "")
        if cd2:
            pairs[item["file_id"]] = cd2
            wanted.append(cd2)
    if keep_cd2:
        wanted.append(keep_cd2)
    if not wanted or not keep_cd2:
        return {item["file_id"]: {"code": "oshash_unverified",
                                  "error": "路径换算不出 CD2 路径，无法做 115 复核（只有 oshash 证据）"}
                for item in items}
    try:
        rows = await asyncio.to_thread(lookup_hashes, settings, wanted)
    except Exception as exc:  # noqa: BLE001 —— 115 不通就退回「只有 oshash」
        log.warning("[scrape] 115 复核查询失败：%s", exc)
        rows = {}
    keep_row = rows.get(keep_cd2) or {}
    out: Dict[str, Dict[str, str]] = {}
    for item in items:
        row = rows.get(pairs.get(item["file_id"], "")) or {}
        if not row:
            out[item["file_id"]] = {"code": "oshash_unverified",
                                    "error": "115 取不到这个文件的 sha1/md5（本地盘文件不提供 fileHashes），只有 oshash 证据"}
            continue
        size = int(row.get("size") or 0)
        if size and int(item.get("size") or 0) and size != int(item.get("size") or 0):
            out[item["file_id"]] = {"code": "size_mismatch",
                                    "error": f"115 侧大小 {size} 与库里的 {item.get('size')} 不符，已跳过"}
            continue
        conflict = ""
        matched = False
        for name in ("sha1", "md5"):
            mine = str(row.get(name) or "").strip().lower()
            if not mine:
                continue
            theirs = str(keep_row.get(name) or keep.get(name) or "").strip().lower()
            if theirs and mine != theirs:
                conflict = name
                break
            if theirs:
                matched = True
        if conflict:
            out[item["file_id"]] = {"code": "hash_conflict",
                                    "error": f"115 的 {conflict} 与保留项不一致：不是同一份文件，已跳过"
                                             "（建议重新扫描把这组拆开）"}
        elif matched:
            out[item["file_id"]] = {"evidence": "checksum"}
        else:
            out[item["file_id"]] = {"code": "oshash_unverified",
                                    "error": "115 侧没有可比对的 sha1/md5，只有 oshash 证据"}
    return out


async def _scene_file_ids(stash, scene_id: str) -> List[Dict[str, str]]:
    data = await stash.query(SCENE_FILES, {"id": str(scene_id)})
    rows = ((data or {}).get("findScene") or {}).get("files") or []
    return [{"id": str(row.get("id") or ""), "path": str(row.get("path") or "")}
            for row in rows if row.get("id")]


async def _successor(stash, group: Dict[str, Any], item: Dict[str, Any],
                     deleting: set) -> str:
    """给「primary 被拦下」的那一份找接替者：优先保留项，其次同场景其它不删的成员。

    只在真的撞上 `cannot delete primary file` 时才调用（正常路径不额外查 Stash）。
    """
    keep = group.get("keep") or {}
    keep_id = str(keep.get("file_id") or "")
    if str(keep.get("scene_id") or "") == str(item.get("scene_id") or "") \
            and keep_id and keep_id not in deleting:
        return keep_id
    for member in group.get("members") or []:
        if _key(member)[0] != str(item.get("scene_id") or ""):
            continue
        file_id = str(member.get("file_id") or "")
        if file_id and file_id not in deleting:
            return file_id
    # 组里没有别的成员（场景还有别的文件但不在这组）：问 Stash 要一份
    for row in await _scene_file_ids(stash, str(item.get("scene_id") or "")):
        if row["id"] not in deleting:
            return row["id"]
    return ""


async def execute(stash, group: Dict[str, Any], plan_result: Dict[str, Any], *,
                  settings=None, force_oshash: bool = False) -> Dict[str, Any]:
    """按 `plan()` 的结果逐条删。**每条独立成败**，一条失败不拖累整批。

    `settings` 给了就先对「只有 oshash 证据」的成员做一次 115 整文件 sha1 复核：
    一致才算 `checksum` 证据，冲突直接跳过；复核拿不到哈希时默认**不删**，
    除非调用方显式 `force_oshash=True`（页面上是第二次确认）。

    每删成功一条，还会把该文件在校验码库里的那条记录（`ed2k/sha1/…`）转挂到留下来的
    那份上（`_transfer_checksums`），返回 `checksums: [{from, to, fields}]`。
    """
    items = list(plan_result.get("items") or [])
    failed: List[Dict[str, Any]] = list(plan_result.get("blocked") or [])
    only_oshash = [item for item in items if item.get("evidence") != "checksum"]
    verdicts: Dict[str, Dict[str, str]] = {}
    if settings is not None and only_oshash:
        verdicts = await _verify_oshash(settings, group, only_oshash)

    deleting = {str(item["file_id"]) for item in items}
    deleted: List[Dict[str, Any]] = []
    transferred: List[Dict[str, Any]] = []
    reclaim = 0
    for item in items:
        file_id = str(item["file_id"])
        base = {"scene_id": item["scene_id"], "path": item["path"], "file_id": file_id}
        verdict = verdicts.get(file_id) or {}
        evidence = item.get("evidence") or ""
        if verdict.get("code"):
            if verdict["code"] != "oshash_unverified" or not force_oshash:
                failed.append({**base, "code": verdict["code"],
                               "error": verdict.get("error") or "115 复核未通过"})
                continue
            evidence = "oshash"
        elif verdict.get("evidence"):
            evidence = verdict["evidence"]
        flipped = ""
        try:
            try:
                await stash.query(DELETE_FILES, {"ids": [file_id]})
            except StashError as exc:
                if "primary" not in str(exc).lower():
                    raise
                successor = await _successor(stash, group, item, deleting)
                if not successor:
                    raise StashError("这份是场景的 primary 文件，且场景里没有别的文件能接替："
                                     "请先在 Stash 里合并或删除场景") from exc
                await stash.query(SET_PRIMARY, {"id": str(item["scene_id"]), "file": successor})
                flipped = successor
                await stash.query(DELETE_FILES, {"ids": [file_id]})
        except StashError as exc:
            log.warning("[scrape] 重复文件删除失败 %s：%s", item.get("path"), exc)
            failed.append({**base, "error": str(exc)[:300]})
            continue
        except Exception as exc:  # noqa: BLE001 —— 网络/超时等：如实记下，别中断整批
            log.warning("[scrape] 重复文件删除异常 %s：%s", item.get("path"), exc)
            failed.append({**base, "error": str(exc)[:300]})
            continue
        reclaim += int(item.get("size") or 0)
        # 删成功才转校验码：那条 ed2k 是按被删文件算出来的，转给留下来的那份
        # （通常 115 侧没采过 ed2k），否则记录跟着死路径一起废掉。
        moved = _transfer_checksums(settings, group, item, deleting)
        row = {**base, "size": int(item.get("size") or 0),
               "evidence": evidence, "primary_flipped": flipped}
        if moved:
            row["checksums"] = moved
            transferred.append(moved)
        deleted.append(row)
        log.info("[scrape] 已删除重复文件 场景 %s：%s（%s）%s", item["scene_id"], item["path"],
                 evidence, f"，primary 已换到 {flipped}" if flipped else "")
    return {"deleted": deleted, "failed": failed, "reclaim_bytes": reclaim,
            "checksums": transferred}
