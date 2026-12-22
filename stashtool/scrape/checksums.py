"""校验码采集：ed2k / sha1 / md5 / oshash / phash → SQLite（docs/96 §12.4）。

数据表与现役 `stash-webhook-scanner` 的 `app/data/checksums.db` **完全同构**
（表名 `file_checksums`、同一组列），所以那份库直接复制过来就能继续追加，
两份代码的查询口径（按 cd2_path / scene_id / 哈希查）也一致。

成本拆分（实测，见 stash-webhook 的 DESIGN-checksums）：
- oshash / phash：Stash 场景里已有，零成本；
- sha1 / md5：CD2 `GetSubFiles` 的 `fileHashes`（1=md5 2=sha1），零成本；
- **ed2k 必须整流读一遍文件**（分块 MD4），走 CD2 下载直链，28~80MB/s；
  所以它按 `SCRAPE_ED2K_MAX_MB` 设上限，且内容指纹一致时复用旧值不重算。
"""
from __future__ import annotations

import asyncio
import logging
import os
import sqlite3
import threading
import time
from typing import Any, Dict, List, Optional, Tuple

import httpx

from ..media_rules import setting_bool
from .ed2k import Ed2kHash

log = logging.getLogger("stashtool.scrape.checksums")

SCENE_CHECKSUM_QUERY = """
query SceneChecksum($id: ID!) {
  findScene(id: $id) {
    id title code
    files { path size duration fingerprints { type value } }
    tags { name aliases }
    stash_ids { endpoint stash_id }
  }
}
"""

# 与 stash-webhook-scanner 的 app/db.py 逐列一致（多机互相取数不用改 SQL）
SCHEMA = """
CREATE TABLE IF NOT EXISTS file_checksums (
  cd2_path       TEXT PRIMARY KEY,
  stash_scene_id TEXT,
  file_size      INTEGER,
  ed2k           TEXT,
  sha1           TEXT,
  md5            TEXT,
  oshash         TEXT,
  phash          TEXT,
  code           TEXT,
  title          TEXT,
  region         TEXT,
  stash_ids      TEXT,
  source         TEXT,
  calculated_at  TEXT,
  updated_at     TEXT
);
CREATE INDEX IF NOT EXISTS idx_file_checksums_scene ON file_checksums(stash_scene_id);
CREATE INDEX IF NOT EXISTS idx_file_checksums_ed2k  ON file_checksums(ed2k);
CREATE INDEX IF NOT EXISTS idx_file_checksums_sha1  ON file_checksums(sha1);
"""

_EXTRA_COLUMNS = {"title": "TEXT", "region": "TEXT"}

UPSERT_SQL = """
INSERT INTO file_checksums
  (cd2_path, stash_scene_id, file_size, ed2k, sha1, md5, oshash, phash,
   code, title, region, stash_ids, source, calculated_at, updated_at)
VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
ON CONFLICT(cd2_path) DO UPDATE SET
  -- 空 scene_id 不覆盖已有归属：并行算 ed2k 的 `ed2k_only` 落库时场景还没定位到，
  -- 覆盖写入会把已经挂好的场景号清成空串（之后任务跳过就再也补不回来）
  stash_scene_id=COALESCE(NULLIF(excluded.stash_scene_id,''), file_checksums.stash_scene_id),
  file_size=COALESCE(excluded.file_size, file_checksums.file_size),
  ed2k=COALESCE(excluded.ed2k, file_checksums.ed2k),
  sha1=COALESCE(excluded.sha1, file_checksums.sha1),
  md5=COALESCE(excluded.md5, file_checksums.md5),
  oshash=COALESCE(excluded.oshash, file_checksums.oshash),
  phash=COALESCE(excluded.phash, file_checksums.phash),
  code=COALESCE(excluded.code, file_checksums.code),
  title=COALESCE(excluded.title, file_checksums.title),
  region=COALESCE(excluded.region, file_checksums.region),
  stash_ids=COALESCE(excluded.stash_ids, file_checksums.stash_ids),
  source=excluded.source,
  calculated_at=COALESCE(file_checksums.calculated_at, excluded.calculated_at),
  updated_at=excluded.updated_at
"""


def ed2k_link(cd2_path: str, file_size: int, ed2k: str) -> str:
    """拼 115 认可的 ed2k 链接：文件名用原名（含空格/Unicode 别动），大小用真实字节数。"""
    name = str(cd2_path or "").rsplit("/", 1)[-1]
    if not name or not ed2k:
        return ""
    return f"ed2k://|file|{name}|{int(file_size or 0)}|{ed2k}|/"


class ChecksumStore:
    """校验码库（`config/checksums/checksums.db`）。同步 SQLite，调用方用 to_thread。"""

    def __init__(self, settings):
        base = os.path.join(str(settings.config_dir), "checksums")
        os.makedirs(base, exist_ok=True)
        self.path = os.path.join(base, "checksums.db")
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(self.path, check_same_thread=False, timeout=15)
        self._conn.row_factory = sqlite3.Row
        with self._lock:
            try:
                self._conn.execute("PRAGMA journal_mode=WAL")
                self._conn.execute("PRAGMA busy_timeout=8000")
            except sqlite3.Error:
                pass
            self._conn.executescript(SCHEMA)
            self._migrate()
            self._conn.commit()

    def _migrate(self) -> None:
        cols = {row[1] for row in self._conn.execute("PRAGMA table_info(file_checksums)")}
        for name, typ in _EXTRA_COLUMNS.items():
            if name not in cols:
                self._conn.execute(f"ALTER TABLE file_checksums ADD COLUMN {name} {typ}")

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    # ---------------------------------------------------------------- write
    def upsert(self, cd2_path: str, scene_id: str, file_size: int,
               checksums: Dict[str, Any], *, source: str = "stash-scrape") -> None:
        import json

        row = self.get_by_cd2_path(cd2_path) or {}
        calculated = row.get("calculated_at") or time.strftime("%Y-%m-%d %H:%M:%S")
        stash_ids = checksums.get("stash_ids")
        with self._lock:
            self._conn.execute(UPSERT_SQL, (
                cd2_path, str(scene_id or ""), int(file_size or 0),
                checksums.get("ed2k") or None, checksums.get("sha1") or None,
                checksums.get("md5") or None, checksums.get("oshash") or None,
                checksums.get("phash") or None, checksums.get("code") or None,
                checksums.get("title") or None, checksums.get("region") or None,
                json.dumps(stash_ids, ensure_ascii=False) if stash_ids else None,
                source, calculated, time.strftime("%Y-%m-%d %H:%M:%S")))
            self._conn.commit()

    # ---------------------------------------------------------------- read
    def _one(self, sql: str, value: Any) -> Optional[Dict[str, Any]]:
        with self._lock:
            row = self._conn.execute(sql, (value,)).fetchone()
        return dict(row) if row else None

    def get_by_cd2_path(self, cd2_path: str) -> Optional[Dict[str, Any]]:
        return self._one("SELECT * FROM file_checksums WHERE cd2_path = ?", cd2_path)

    def get_by_scene(self, scene_id: str) -> Optional[Dict[str, Any]]:
        return self._one("SELECT * FROM file_checksums WHERE stash_scene_id = ?", str(scene_id))

    def get_by_hash(self, kind: str, value: str) -> Optional[Dict[str, Any]]:
        if kind not in ("ed2k", "sha1", "md5", "oshash", "phash"):
            return None
        return self._one(f"SELECT * FROM file_checksums WHERE {kind} = ?", value)

    def attach_scene(self, cd2_path: str, scene_id: str) -> bool:
        """把一条「按路径落的」记录挂到场景上（`stash_scene_id` 为空才写）。

        并行算 ed2k 的 `ed2k_only` 落库时场景还没定位到，`stash_scene_id` 写的是空串；
        任务若在指纹阶段跳过，`collect()` 不会再跑，这条记录就一直挂不上场景。
        """
        path = str(cd2_path or "").strip()
        sid = str(scene_id or "").strip()
        if not path or not sid:
            return False
        with self._lock:
            cur = self._conn.execute(
                "UPDATE file_checksums SET stash_scene_id=?, updated_at=?"
                " WHERE cd2_path=? AND (stash_scene_id IS NULL OR stash_scene_id='')",
                (sid, time.strftime("%Y-%m-%d %H:%M:%S"), path))
            self._conn.commit()
            return cur.rowcount > 0

    def relink(self, old_path: str, new_path: str, *, scene_id: str = "",
               file_size: int = 0, source: str = "") -> bool:
        """把一条记录的路径改挂到新路径（PikPak 本地副本 → 115 归类桶）。

        ed2k 是按文件内容算的，搬家后**不重算**，只把主键换掉。目标路径已经有记录时
        两边合并：ed2k/sha1/md5/oshash 缺的从旧行补，然后删掉旧行。
        「缺」按 NULL 或空串算（NULLIF）——老库里有空串占位，只用 COALESCE 会被空串挡住。
        """
        old_path = str(old_path or "").strip()
        new_path = str(new_path or "").strip()
        if not old_path or not new_path or old_path == new_path:
            return False
        old = self.get_by_cd2_path(old_path)
        if not old:
            return False
        now = time.strftime("%Y-%m-%d %H:%M:%S")
        new = self.get_by_cd2_path(new_path)
        with self._lock:
            if new:
                self._conn.execute(
                    "UPDATE file_checksums SET"
                    "  stash_scene_id=COALESCE(NULLIF(stash_scene_id,''), ?, stash_scene_id),"
                    "  file_size=COALESCE(NULLIF(file_size,0), ?),"
                    "  ed2k=COALESCE(NULLIF(ed2k,''), ?), sha1=COALESCE(NULLIF(sha1,''), ?),"
                    "  md5=COALESCE(NULLIF(md5,''), ?),"
                    "  oshash=COALESCE(NULLIF(oshash,''), ?), phash=COALESCE(NULLIF(phash,''), ?),"
                    "  code=COALESCE(NULLIF(code,''), ?), title=COALESCE(NULLIF(title,''), ?),"
                    "  region=COALESCE(NULLIF(region,''), ?),"
                    "  stash_ids=COALESCE(NULLIF(stash_ids,''), ?), updated_at=?"
                    " WHERE cd2_path=?",
                    (str(scene_id or ""), int(file_size or 0), old.get("ed2k"), old.get("sha1"),
                     old.get("md5"), old.get("oshash"), old.get("phash"), old.get("code"),
                     old.get("title"), old.get("region"), old.get("stash_ids"), now, new_path))
                self._conn.execute("DELETE FROM file_checksums WHERE cd2_path=?", (old_path,))
            else:
                self._conn.execute(
                    "UPDATE file_checksums SET cd2_path=?,"
                    "  stash_scene_id=COALESCE(NULLIF(?, ''), stash_scene_id),"
                    "  file_size=COALESCE(NULLIF(?, 0), file_size),"
                    "  source=CASE WHEN ?<>'' THEN ? ELSE source END,"
                    "  updated_at=? WHERE cd2_path=?",
                    (new_path, str(scene_id or ""), int(file_size or 0),
                     str(source or ""), str(source or ""), now, old_path))
            self._conn.commit()
        return True

    # 一条记录里跟「这份内容」相关的字段：转挂/合并时一并带过去
    MERGE_FIELDS = ("ed2k", "sha1", "md5", "oshash", "phash",
                    "code", "title", "region", "stash_ids")

    def transfer(self, old_path: str, new_path: str, *, scene_id: str = "",
                 file_size: int = 0, source: str = "dedupe-delete") -> Dict[str, Any]:
        """删掉旧文件后，把它那条记录并到「保留项」上（ed2k 不重算）。

        与 `relink` 同一套合并动作（保留项已有的值优先，缺的从旧行补、旧行删掉），
        区别只是返回搬了哪些字段，好让接口/日志说清「这条 ed2k 转给了谁」。
        取不到旧行（本来就没采过校验码）时回 `moved=False`，不报错。
        """
        old_path = str(old_path or "").strip()
        new_path = str(new_path or "").strip()
        out: Dict[str, Any] = {"from": old_path, "to": new_path, "moved": False,
                               "fields": [], "conflicts": []}
        if not old_path or not new_path or old_path == new_path:
            return out
        old = self.get_by_cd2_path(old_path)
        if not old:
            return out
        new = self.get_by_cd2_path(new_path) or {}
        fields: List[str] = []
        conflicts: List[str] = []
        for key in self.MERGE_FIELDS:
            mine = str(old.get(key) or "").strip()
            theirs = str(new.get(key) or "").strip()
            if not mine:
                continue
            if not theirs:
                fields.append(key)
            elif mine.lower() != theirs.lower() and key in ("ed2k", "sha1", "md5"):
                conflicts.append(key)          # 两份都算过但值不同：别覆盖，交给人看
        if not self.relink(old_path, new_path, scene_id=str(scene_id or ""),
                           file_size=int(file_size or 0), source=str(source or "")):
            return out
        out["moved"] = True
        out["fields"] = fields
        out["conflicts"] = conflicts
        return out

    def set_hashes(self, cd2_path: str, *, sha1: str = "", md5: str = "") -> bool:
        """补 sha1/md5（CD2 `GetSubFiles` 零成本哈希），不动 ed2k。"""
        if not cd2_path:
            return False
        with self._lock:
            cur = self._conn.execute(
                "UPDATE file_checksums SET"
                "  sha1=COALESCE(NULLIF(?, ''), sha1), md5=COALESCE(NULLIF(?, ''), md5),"
                "  updated_at=? WHERE cd2_path=?",
                (str(sha1 or ""), str(md5 or ""), time.strftime("%Y-%m-%d %H:%M:%S"),
                 str(cd2_path)))
            self._conn.commit()
            return cur.rowcount == 1

    def stats(self) -> Dict[str, int]:
        with self._lock:
            row = self._conn.execute(
                "SELECT COUNT(*) AS n,"
                " SUM(ed2k IS NOT NULL AND ed2k <> '') AS ed2k,"
                " SUM(sha1 IS NOT NULL AND sha1 <> '') AS sha1"
                " FROM file_checksums").fetchone()
        return {"rows": int(row["n"] or 0), "ed2k": int(row["ed2k"] or 0),
                "sha1": int(row["sha1"] or 0)}


# ── 采集 ────────────────────────────────────────────────────


_CD2_CLIENT = None
_CD2_KEY: Any = None


def _cd2_client(settings, *, timeout: float = 90.0):
    """进程级复用的 CD2 客户端（配置变化时关旧 channel 重建，避免每次调用泄漏 channel）。"""
    global _CD2_CLIENT, _CD2_KEY
    from ..downloads.cd2 import CD2Client
    address = str(settings.get("CD2_GRPC") or "127.0.0.1:19798")
    token = str(settings.get("CD2_TOKEN") or "")
    key = (address, token)
    if _CD2_CLIENT is None or _CD2_KEY != key:
        if _CD2_CLIENT is not None:
            _CD2_CLIENT.close()
        _CD2_CLIENT = CD2Client(address, token, timeout=timeout)
        _CD2_KEY = key
    return _CD2_CLIENT


def close_cd2_client() -> None:
    """关掉校验码模块复用的 CD2 客户端（刮削运行时停止时调用）。"""
    global _CD2_CLIENT, _CD2_KEY
    client, _CD2_CLIENT, _CD2_KEY = _CD2_CLIENT, None, None
    if client is not None:
        client.close()


def _relay_url(settings, url_path: str) -> str:
    """把 CD2 的下载模板拼成真链接（{SCHEME}/{HOST}/{PREVIEW} 三个占位符）。"""
    server = str(settings.get("CD2_GRPC") or "127.0.0.1:19798").strip()
    host = server.split("://")[-1].split("/")[0]
    return ("http://" + host + url_path
            .replace("{SCHEME}", "http").replace("{HOST}", host)
            .replace("{PREVIEW}", "false"))


async def _stream_ed2k(url: str, *, timeout: float) -> Optional[tuple]:
    """流式读 URL 算 ed2k，返回 (读到字节数, hex)；失败返回 None。"""
    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(timeout, connect=20.0),
                                     follow_redirects=True) as client:
            hasher = Ed2kHash()
            size = 0
            async with client.stream("GET", url) as resp:
                resp.raise_for_status()
                async for chunk in resp.aiter_bytes():
                    if chunk:
                        hasher.update(chunk)
                        size += len(chunk)
            return size, hasher.hexdigest()
    except Exception as exc:  # noqa: BLE001 —— 采集失败不阻塞刮削
        log.warning("[scrape] ed2k 流式计算失败（%s）：%s", str(url)[:100], exc)
        return None


def _region(scene: Dict[str, Any], settings=None) -> str:
    from .sources import tags_say_type
    names: list[str] = []
    for tag in scene.get("tags") or []:
        names.append(str(tag.get("name") or ""))
        names.extend(str(a) for a in (tag.get("aliases") or []))
    kind = tags_say_type(names, settings)
    if kind == "jav":
        return "JAV"
    if kind == "western":
        return "Non-JAV"
    return "JAV" if scene.get("code") else ""


async def collect(stash, settings, scene_id: str, *, cd2_path: str = "",
                  store: Optional[ChecksumStore] = None,
                  progress=None, precomputed_ed2k: str = "",
                  skip_ed2k: bool = False) -> Dict[str, Any]:
    """采集一个场景主文件的校验码并落库；返回 {cd2_path, checksums, ed2k_link, ...}。

    `progress(message)` 用来写事件流水（UI 的「详情」里能看到每一步）。
    `precomputed_ed2k` 是刮削任务里并行算好的 ed2k（`ed2k_only`）：给了就不再整读一遍文件，
    其余指纹照常从场景 / CD2 取。**没有 scene_id 的调用方**（下载归档段）用 `ed2k_only`。
    `skip_ed2k=True`：并行那一路已经试过（超时/失败），本次不再从头整读一遍（双倍耗时）。
    """
    def note(message: str) -> None:
        if progress:
            progress(message)

    own_store = store is None
    store = store or ChecksumStore(settings)
    try:
        data = await stash.query(SCENE_CHECKSUM_QUERY, {"id": str(scene_id)})
        scene = (data or {}).get("findScene")
        if not scene:
            return {"error": "scene not found"}
        files = scene.get("files") or []
        if not files:
            return {"error": "no files"}
        target = files[0]
        for row in files:
            if cd2_path and _to_cd2(settings, str(row.get("path") or "")) == cd2_path:
                target = row
                break
        stash_path = str(target.get("path") or "")
        file_size = int(target.get("size") or 0)
        target_cd2 = cd2_path or _to_cd2(settings, stash_path)
        if not target_cd2:
            return {"error": "no cd2 path"}

        checksums: Dict[str, Any] = {}
        for fp in (target.get("fingerprints") or []):
            kind = str(fp.get("type") or "").lower()
            value = str(fp.get("value") or "")
            if not value:
                continue
            if kind in ("md5", "oshash", "phash"):
                checksums[kind] = value
        checksums["code"] = str(scene.get("code") or "")
        checksums["title"] = str(scene.get("title") or "")
        checksums["region"] = _region(scene, settings)
        checksums["stash_ids"] = scene.get("stash_ids") or []

        # ── CD2 直取 sha1 / md5（零成本） ──
        try:
            cd2 = _cd2_client(settings)
            row = await asyncio.to_thread(cd2.find_child,
                                          "/".join(target_cd2.split("/")[:-1]) or "/",
                                          target_cd2.rsplit("/", 1)[-1])
            hashes = (row or {}).get("hashes") or {}
            if hashes.get(2) or hashes.get("2"):
                checksums["sha1"] = hashes.get(2) or hashes.get("2")
            if not checksums.get("md5") and (hashes.get(1) or hashes.get("1")):
                checksums["md5"] = hashes.get(1) or hashes.get("1")
        except Exception as exc:  # noqa: BLE001
            log.warning("[scrape] 校验码：CD2 哈希直取失败 %s：%s", target_cd2, exc)

        ed2k_enabled = setting_bool(settings, "SCRAPE_ED2K_ENABLED", True)
        # ── ed2k（唯一要整读文件的一步；内容指纹一致或已并行算好就复用） ──
        existing = store.get_by_cd2_path(target_cd2) or {}
        if precomputed_ed2k:
            # 刮削任务开始时就在后台并行算好了（docs/96 §12.2），这里直接落库
            checksums["ed2k"] = str(precomputed_ed2k)
            note("校验码：ed2k 用并行任务的结果（未重复整读）")
        elif existing.get("ed2k") and _same_content(existing, checksums):
            checksums["ed2k"] = existing["ed2k"]
            note("校验码：ed2k 命中缓存（内容指纹一致）")
        if not checksums.get("ed2k") and not ed2k_enabled:
            note("校验码：ed2k 已关闭（SCRAPE_ED2K_ENABLED），只采其它指纹")
        elif not checksums.get("ed2k") and skip_ed2k:
            # 并行那一路已经试过（超时/失败）：这里再整读一遍就是双倍耗时，留给补资料/重试
            note("校验码：ed2k 跳过（并行计算未完成，本次不重复整读）")
        elif not checksums.get("ed2k"):
            max_mb = int(settings.get("SCRAPE_ED2K_MAX_MB") or 0)
            limit = max_mb * 1024 * 1024
            if limit and file_size > limit:
                note(f"校验码：文件 {file_size} 字节超过上限（{max_mb}MB），跳过 ed2k")
            else:
                timeout = float(settings.get("SCRAPE_ED2K_TIMEOUT") or 1200)
                url = await asyncio.to_thread(_resolve_download_url, settings, target_cd2)
                if not url:
                    note("校验码：CD2 没给下载地址，ed2k 跳过")
                else:
                    note(f"校验码：开始算 ed2k（{file_size / 1048576:.0f}MB）…")
                    result = await _stream_ed2k(url, timeout=timeout)
                    if not result:
                        note("校验码：ed2k 计算失败（留空，不阻塞）")
                    elif file_size and int(result[0]) != file_size:
                        note(f"校验码：ed2k 读到的字节数 {result[0]} 与库内 {file_size} 不符，丢弃")
                    else:
                        checksums["ed2k"] = result[1]
                        note(f"校验码：ed2k 完成 {result[1][:16]}…")

        await asyncio.to_thread(store.upsert, target_cd2, str(scene_id), file_size,
                                checksums, source="stash-scrape")
        summary = {
            "cd2_path": target_cd2,
            "file_size": file_size,
            "checksums": {k: v for k, v in checksums.items() if v and k != "stash_ids"},
            "ed2k_link": ed2k_link(target_cd2, file_size, checksums.get("ed2k") or ""),
        }
        note("校验码：" + " ".join(
            f"{k}={'✓' if summary['checksums'].get(k) else '—'}"
            for k in ("ed2k", "sha1", "md5", "oshash", "phash")))
        return summary
    finally:
        if own_store:
            store.close()


async def ed2k_only(settings, cd2_path: str, *, expected_size: int = 0,
                    store: Optional[ChecksumStore] = None,
                    progress=None, timeout: Optional[float] = None,
                    on_size=None) -> Dict[str, Any]:
    """只算 ed2k —— 不需要场景，刮削任务一开始就能跑（docs/96 §12.2 的并行那一路）。

    与 `collect` 的分工：`collect` 要场景（拿 oshash/phash/sha1/code/title），只能等定位
    到场景之后；ed2k 是唯一要整读文件的一步，只认 cd2 路径 + 直链，所以可以提前、并行。
    算完按 `cd2_path` upsert（只写 ed2k / file_size，其余列由 `collect` 后补）。

    命中判据：同路径已有 ed2k 且字节数一致（`size` 未知时不比对）。
    超过 `SCRAPE_ED2K_MAX_MB` 直接 skipped，不整读。
    `expected_size=0` 时先问 CD2 要一次真实大小（不读内容）——否则上限判据会被绕过。
    `on_size(size)`：拿到大小后回调，worker 据此放宽等待超时（大文件耗时与体积成正比）。

    返回 `{cd2_path, file_size, ed2k, ed2k_link, skipped, error}`；`error` 只描述原因，
    不抛给调用方（刮削侧记事件，下载侧据此判失败）。
    """
    def note(message: str) -> None:
        if progress:
            progress(message)

    def report_size(value: int) -> None:
        if on_size is None:
            return
        try:
            on_size(int(value or 0))
        except Exception:  # noqa: BLE001 —— 回调失败不影响计算
            pass

    own_store = store is None
    store = store or ChecksumStore(settings)
    try:
        existing = await asyncio.to_thread(store.get_by_cd2_path, cd2_path) or {}
        known_size = int(existing.get("file_size") or 0)
        size = int(expected_size or 0)
        if not size:
            # 刮削任务台账没有 size 列：向 CD2 要一次（列目录取元数据，不读文件内容）
            try:
                cd2 = _cd2_client(settings)
                parent, _, fname = str(cd2_path).rpartition("/")
                row = await asyncio.to_thread(cd2.find_child, parent or "/", fname)
                size = int((row or {}).get("size") or 0)
            except Exception as exc:  # noqa: BLE001 —— 取不到大小就退回「未知」老口径
                log.debug("[scrape] ed2k 取文件大小失败 %s：%s", cd2_path, exc)
                size = 0
        if not setting_bool(settings, "SCRAPE_ED2K_ENABLED", True):
            note("校验码：ed2k 已关闭（SCRAPE_ED2K_ENABLED）")
            return {"cd2_path": cd2_path, "file_size": size, "ed2k": "",
                    "ed2k_link": "", "skipped": True, "error": ""}
        if size:
            report_size(size)
        if existing.get("ed2k") and (not size or known_size == size):
            note(f"校验码：ed2k 命中缓存（{str(existing['ed2k'])[:16]}…）")
            return {"cd2_path": cd2_path, "file_size": known_size or size,
                    "ed2k": str(existing["ed2k"]),
                    "ed2k_link": ed2k_link(cd2_path, known_size or size, str(existing["ed2k"])),
                    "skipped": False, "error": ""}
        max_mb = int(settings.get("SCRAPE_ED2K_MAX_MB") or 0)
        if max_mb and size and size > max_mb * 1024 * 1024:
            note(f"校验码：文件 {size} 字节超过上限（{max_mb}MB），跳过 ed2k")
            return {"cd2_path": cd2_path, "file_size": size, "ed2k": "",
                    "ed2k_link": "", "skipped": True, "error": ""}
        url = await asyncio.to_thread(_resolve_download_url, settings, cd2_path)
        if not url:
            return {"cd2_path": cd2_path, "file_size": size, "ed2k": "",
                    "ed2k_link": "", "skipped": False, "error": "CD2 没给下载地址"}
        wait = float(timeout if timeout is not None
                     else (settings.get("SCRAPE_ED2K_TIMEOUT") or 1200))
        if size:
            # 超时下限按 10MB/s 估算（38GB 在 FUSE 速度下要 20+ 分钟，1200s 会白算一半）
            wait = max(wait, size / (10 * 1024 * 1024) + 60)
        size_hint = f"{size / 1048576:.0f}MB" if size else "字节数未知"
        note(f"校验码：开始算 ed2k（{size_hint}，与刮削并行）…")
        result = await _stream_ed2k(url, timeout=wait)
        if not result:
            return {"cd2_path": cd2_path, "file_size": size, "ed2k": "",
                    "ed2k_link": "", "skipped": False, "error": "ed2k 计算失败（超时或读取中断）"}
        actual, digest = int(result[0]), str(result[1])
        if size and actual != size:
            return {"cd2_path": cd2_path, "file_size": actual, "ed2k": "", "ed2k_link": "",
                    "skipped": False,
                    "error": f"ed2k 读到的字节数 {actual} 与已知 {size} 不符"}
        await asyncio.to_thread(store.upsert, cd2_path, "", actual,
                                {"ed2k": digest}, source="stash-scrape-ed2k")
        note(f"校验码：ed2k 完成 {digest[:16]}…")
        return {"cd2_path": cd2_path, "file_size": actual, "ed2k": digest,
                "ed2k_link": ed2k_link(cd2_path, actual, digest),
                "skipped": False, "error": ""}
    except Exception as exc:  # noqa: BLE001 —— 采集失败不阻塞刮削主流程
        log.warning("[scrape] ed2k 并行计算异常 %s：%s", cd2_path, exc)
        return {"cd2_path": cd2_path, "file_size": int(expected_size or 0), "ed2k": "",
                "ed2k_link": "", "skipped": False, "error": str(exc)[:160]}
    finally:
        if own_store:
            store.close()


def _to_cd2(settings, stash_path: str) -> str:
    from .sources import to_cd2_path
    return to_cd2_path(settings, stash_path)


def _same_content(existing: Dict[str, Any], checksums: Dict[str, Any]) -> bool:
    """ed2k 复用判据：sha1 / oshash / md5 任一与旧行一致 = 文件没变。"""
    for key in ("sha1", "oshash", "md5"):
        old = existing.get(key)
        new = checksums.get(key)
        if old and new and str(old).lower() == str(new).lower():
            return True
    return False


def lookup_hashes(settings, cd2_paths, *, workers: int = 6,
                  timeout: float = 45.0) -> Dict[str, Dict[str, Any]]:
    """115 侧的整文件 sha1/md5（CD2 `GetSubFiles` 的 fileHashes），不读文件内容。

    用途：重复检测复核——`oshash` 只覆盖首尾 64KB，整文件 sha1 才能证明「这就是同一份文件」。
    按父目录合批（一个目录只列一次），单批失败只丢那批、不抛给调用方。
    返回 `{cd2_path: {"sha1": …, "md5": …, "size": …}}`（键与传入路径逐字一致）。
    """
    by_dir: Dict[str, List[Tuple[str, str]]] = {}
    for raw in cd2_paths or []:
        path = str(raw or "").strip()
        if "/" not in path:
            continue
        directory, _, name = path.rpartition("/")
        by_dir.setdefault(directory or "/", []).append((name, path))
    if not by_dir:
        return {}
    try:
        client = _cd2_client(settings, timeout=timeout)
    except Exception as exc:  # noqa: BLE001 —— 查不到就退回只靠 oshash，不阻塞扫描
        log.warning("[scrape] 115 校验码：CD2 客户端不可用：%s", exc)
        return {}

    out: Dict[str, Dict[str, Any]] = {}

    def one(item):
        directory, targets = item
        wanted = {name.lower(): full for name, full in targets}
        try:
            rows = client.sub_files(directory)
        except Exception as exc:  # noqa: BLE001
            log.warning("[scrape] 115 校验码：列目录失败 %s：%s", directory, exc)
            return
        for row in rows or []:
            name = str(row.get("name") or "")
            full = wanted.get(name.lower())
            if not full or row.get("isDirectory"):
                continue
            hashes = row.get("hashes") or {}
            sha1 = str(hashes.get(2) or hashes.get("2") or "")
            md5 = str(hashes.get(1) or hashes.get("1") or "")
            if not sha1 and not md5:
                continue
            out[full] = {"sha1": sha1, "md5": md5, "size": int(row.get("size") or 0)}

    from concurrent.futures import ThreadPoolExecutor
    with ThreadPoolExecutor(max_workers=max(1, int(workers))) as pool:
        list(pool.map(one, list(by_dir.items())))
    return out

def relink_path(settings, old_path: str, new_path: str, *, scene_id: str = "",
                file_size: int = 0) -> bool:
    """把校验码记录从本地副本改挂到 115 路径（ed2k 不重算）。"""
    store = ChecksumStore(settings)
    try:
        return store.relink(str(old_path or ""), str(new_path or ""),
                            scene_id=str(scene_id or ""), file_size=int(file_size or 0),
                            source="downloads-move")
    finally:
        store.close()


def transfer_checksums(settings, old_cd2: str, new_cd2: str, *, scene_id: str = "",
                       file_size: int = 0, source: str = "dedupe-delete") -> Dict[str, Any]:
    """删重复文件后：把旧路径那条校验码（ed2k/…）转挂到保留项，旧行删掉。

    返回 `{from, to, moved, fields}`；旧路径本来没有记录时 `moved=False`（不算错）。
    """
    store = ChecksumStore(settings)
    try:
        return store.transfer(str(old_cd2 or ""), str(new_cd2 or ""),
                              scene_id=str(scene_id or ""), file_size=int(file_size or 0),
                              source=str(source or "dedupe-delete"))
    finally:
        store.close()


def fill_hashes(settings, cd2_path: str, *, sha1: str = "", md5: str = "") -> bool:
    """给已有记录补 sha1/md5（CD2 哈希，零成本）。"""
    store = ChecksumStore(settings)
    try:
        return store.set_hashes(str(cd2_path or ""), sha1=str(sha1 or ""), md5=str(md5 or ""))
    finally:
        store.close()


def row_of(settings, cd2_path: str) -> Dict[str, Any]:
    """按 CD2 路径读一条校验码记录（没有就回空 dict）。"""
    store = ChecksumStore(settings)
    try:
        return store.get_by_cd2_path(str(cd2_path or "")) or {}
    finally:
        store.close()


def _resolve_download_url(settings, cd2_path: str) -> str:
    """优先 CD2 转发链接（同机回环稳定），拿不到再退回 115 CDN 直链。"""
    try:
        cd2 = _cd2_client(settings)
        info = cd2.download_url(cd2_path)
    except Exception as exc:  # noqa: BLE001
        log.warning("[scrape] 校验码：取下载地址失败 %s：%s", cd2_path, exc)
        return ""
    relay = str(info.get("downloadUrlPath") or "")
    if relay:
        return _relay_url(settings, relay)
    return str(info.get("directUrl") or "")
