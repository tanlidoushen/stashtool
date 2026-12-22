"""下载台账：SQLite（`{config}/downloads/downloads.db`）。

为什么用 SQLite 而不是 JSON：轮询每 30 秒写一次进度，JSON 全量重写会互相踩；
SQLite 一条 UPDATE 就够，还能顺手留下事件流水给界面展示。

并发口径：进程里只有一个调度循环 + 若干 HTTP 请求，每次操作自己开连接
（WAL + busy_timeout），不维护长连接，也没必要加锁。
"""
from __future__ import annotations

import json
import os
import sqlite3
import time
from contextlib import contextmanager
from typing import Any, Dict, Iterable, List, Optional

SCHEMA_VERSION = 1

# 状态机（manager.py 按这些值分派）
QUEUED = "queued"            # 已入库，待提交 115
DOWNLOADING = "downloading"  # 已提交云端，等下载完成
COPYING = "copying"          # 云端已就位，正在复制到本地盘
CLASSIFYING = "classifying"  # 已落本地，正在把 115 中转站的文件搬进归类桶
UPLOADING = "uploading"      # 本地已就位，正在复制到 115 归档目录（归类关闭时的旧路径）
DONE = "done"
FAILED = "failed"
CANCELLED = "cancelled"

ACTIVE_STATES = (QUEUED, DOWNLOADING, COPYING, CLASSIFYING, UPLOADING)

_FIELDS = ("info_hash", "name", "magnet", "size", "source", "source_ref", "state",
           "backend", "route_backend", "fallback_115_error_at",
           "folder_115", "folder_pikpak", "local_dir", "upload_dir",
           "path_115", "path_pikpak", "local_path", "progress", "detail", "error",
           "created_at", "updated_at", "submitted_115_at", "submitted_pikpak_at",
           "finished_at", "next_check_at", "checks", "hot", "stage",
           "stage_started_at", "pikpak_task_id", "pikpak_error_at", "cd2_account", "tree",
           "classify_class", "classify_path", "classify_count", "classify_base",
           "classify_items", "archive_items", "ingest_task_id", "scan_job_id", "stash_scene_id")


class Task(dict):
    """一行任务。dict 子类，方便直接丢给 JSON 响应。"""

    @property
    def id(self) -> int:
        return int(self.get("id") or 0)

    def field(self, key: str, default: Any = "") -> Any:
        value = self.get(key)
        return default if value is None else value


class DownloadStore:
    def __init__(self, config_dir: str):
        self.dir = os.path.join(config_dir, "downloads")
        os.makedirs(self.dir, exist_ok=True)
        self.path = os.path.join(self.dir, "downloads.db")
        self._init()

    # ---------------------------------------------------------------- 基础
    @contextmanager
    def _conn(self):
        conn = sqlite3.connect(self.path, timeout=15)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA busy_timeout=15000")
            yield conn
            conn.commit()
        finally:
            conn.close()

    def _init(self) -> None:
        with self._conn() as conn:
            conn.executescript("""
                CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT);
                CREATE TABLE IF NOT EXISTS tasks (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    info_hash TEXT NOT NULL,
                    name TEXT NOT NULL DEFAULT '',
                    magnet TEXT NOT NULL DEFAULT '',
                    size INTEGER NOT NULL DEFAULT 0,
                    source TEXT NOT NULL DEFAULT '',
                    source_ref TEXT NOT NULL DEFAULT '',
                    state TEXT NOT NULL DEFAULT 'queued',
                    backend TEXT NOT NULL DEFAULT '',
                    route_backend TEXT NOT NULL DEFAULT '',
                    fallback_115_error_at INTEGER NOT NULL DEFAULT 0,
                    folder_115 TEXT NOT NULL DEFAULT '',
                    folder_pikpak TEXT NOT NULL DEFAULT '',
                    local_dir TEXT NOT NULL DEFAULT '',
                    upload_dir TEXT NOT NULL DEFAULT '',
                    path_115 TEXT NOT NULL DEFAULT '',
                    path_pikpak TEXT NOT NULL DEFAULT '',
                    local_path TEXT NOT NULL DEFAULT '',
                    progress REAL NOT NULL DEFAULT 0,
                    detail TEXT NOT NULL DEFAULT '',
                    error TEXT NOT NULL DEFAULT '',
                    created_at INTEGER NOT NULL DEFAULT 0,
                    updated_at INTEGER NOT NULL DEFAULT 0,
                    submitted_115_at INTEGER NOT NULL DEFAULT 0,
                    submitted_pikpak_at INTEGER NOT NULL DEFAULT 0,
                    finished_at INTEGER NOT NULL DEFAULT 0,
                    next_check_at INTEGER NOT NULL DEFAULT 0,
                    checks INTEGER NOT NULL DEFAULT 0,
                    hot INTEGER NOT NULL DEFAULT 1,
                    stage TEXT NOT NULL DEFAULT '',
                    stage_started_at INTEGER NOT NULL DEFAULT 0,
                    pikpak_task_id TEXT NOT NULL DEFAULT '',
                    pikpak_error_at INTEGER NOT NULL DEFAULT 0,
                    cd2_account TEXT NOT NULL DEFAULT '',
                    tree TEXT NOT NULL DEFAULT '',
                    classify_class TEXT NOT NULL DEFAULT '',
                    classify_path TEXT NOT NULL DEFAULT '',
                    classify_count INTEGER NOT NULL DEFAULT 0,
                    classify_base INTEGER NOT NULL DEFAULT 0,
                    classify_items TEXT NOT NULL DEFAULT '',
                    archive_items TEXT NOT NULL DEFAULT '',
                    ingest_task_id INTEGER NOT NULL DEFAULT 0,
                    scan_job_id TEXT NOT NULL DEFAULT '',
                    stash_scene_id TEXT NOT NULL DEFAULT ''
                );
                CREATE INDEX IF NOT EXISTS idx_tasks_state ON tasks(state, next_check_at);
                CREATE INDEX IF NOT EXISTS idx_tasks_hash ON tasks(info_hash);
                CREATE TABLE IF NOT EXISTS events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    task_id INTEGER NOT NULL,
                    at INTEGER NOT NULL,
                    kind TEXT NOT NULL DEFAULT '',
                    message TEXT NOT NULL DEFAULT ''
                );
                CREATE INDEX IF NOT EXISTS idx_events_task ON events(task_id, id);
                -- 磁力台账：每解析出一个 magnet 就记一条（infoHash 唯一），
                -- 任务记录被清理后这份仍在，用来回答「这个种子以前下过没」。
                CREATE TABLE IF NOT EXISTS magnets (
                    info_hash TEXT PRIMARY KEY,
                    name TEXT NOT NULL DEFAULT '',
                    magnet TEXT NOT NULL DEFAULT '',
                    size INTEGER NOT NULL DEFAULT 0,
                    source TEXT NOT NULL DEFAULT '',
                    source_ref TEXT NOT NULL DEFAULT '',
                    task_id INTEGER NOT NULL DEFAULT 0,
                    first_seen INTEGER NOT NULL DEFAULT 0,
                    last_seen INTEGER NOT NULL DEFAULT 0,
                    times_seen INTEGER NOT NULL DEFAULT 1
                );
                CREATE INDEX IF NOT EXISTS idx_magnets_seen ON magnets(last_seen DESC);
            """)
            # 老库补列：CREATE TABLE IF NOT EXISTS 不会给已有表加字段，只能 ALTER。
            existing = {row["name"] for row in conn.execute("PRAGMA table_info(tasks)")}
            for column, ddl in (("classify_class", "TEXT NOT NULL DEFAULT ''"),
                                ("classify_path", "TEXT NOT NULL DEFAULT ''"),
                                ("classify_count", "INTEGER NOT NULL DEFAULT 0"),
                                ("classify_base", "INTEGER NOT NULL DEFAULT 0"),
                                ("classify_items", "TEXT NOT NULL DEFAULT ''"),
                                ("archive_items", "TEXT NOT NULL DEFAULT ''"),
                                ("pikpak_error_at", "INTEGER NOT NULL DEFAULT 0"),
                                ("route_backend", "TEXT NOT NULL DEFAULT ''"),
                                ("fallback_115_error_at", "INTEGER NOT NULL DEFAULT 0"),
                                ("ingest_task_id", "INTEGER NOT NULL DEFAULT 0"),
                                ("scan_job_id", "TEXT NOT NULL DEFAULT ''"),
                                ("stash_scene_id", "TEXT NOT NULL DEFAULT ''")):
                if column not in existing:
                    conn.execute(f"ALTER TABLE tasks ADD COLUMN {column} {ddl}")
            # 同一 infoHash 只允许一条活跃任务：先查后插在并发/重启时会有窗口，
            # 这条部分唯一索引兜底（老库里已有重复时建不上，忽略即可）。
            try:
                conn.execute("DROP INDEX IF EXISTS idx_tasks_active_hash")
                conn.execute(
                    "CREATE UNIQUE INDEX IF NOT EXISTS idx_tasks_active_hash ON tasks(info_hash)"
                    " WHERE state IN ('queued','downloading','copying','classifying','uploading')")
            except sqlite3.IntegrityError:
                pass
            conn.execute("INSERT OR IGNORE INTO meta(key, value) VALUES('schema', ?)",
                         (str(SCHEMA_VERSION),))

    # ---------------------------------------------------------------- 写
    def create(self, *, info_hash: str, name: str, magnet: str, size: int = 0,
               source: str = "", source_ref: str = "", folder_115: str = "",
               folder_pikpak: str = "", local_dir: str = "",
               upload_dir: str = "", tree: Optional[Iterable[Dict[str, Any]]] = None) -> Task:
        now = int(time.time())
        try:
            with self._conn() as conn:
                cur = conn.execute(
                    "INSERT INTO tasks(info_hash, name, magnet, size, source, source_ref, state,"
                    " folder_115, folder_pikpak, local_dir, upload_dir, created_at, updated_at,"
                    " next_check_at, tree) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (info_hash, name, magnet, int(size or 0), source, source_ref, QUEUED,
                     folder_115, folder_pikpak, local_dir, upload_dir, now, now, now,
                     json.dumps(list(tree or []), ensure_ascii=False)))
                task_id = int(cur.lastrowid)
        except sqlite3.IntegrityError:
            # 同一 infoHash 已有活跃任务（并发提交/重启后重放）：复用那一条
            existing = self.by_hash(info_hash)
            if existing is None:
                raise
            return existing
        self.event(task_id, "create", f"{name or info_hash} 入库（{source or '手动'}）")
        self.record_magnet(info_hash=info_hash, name=name, magnet=magnet, size=size,
                           source=source, source_ref=source_ref, task_id=task_id)
        created = self.get(task_id)
        if created is None:  # 理论上不可能：插入后立刻读
            raise RuntimeError(f"任务 {task_id} 写入后读不到")
        return created

    def update(self, task_id: int, **fields: Any) -> Optional[Task]:
        patch = {key: value for key, value in fields.items() if key in _FIELDS}
        if not patch:
            return self.get(task_id)
        patch.setdefault("updated_at", int(time.time()))
        assignments = ", ".join(f"{key}=?" for key in patch)
        with self._conn() as conn:
            conn.execute(f"UPDATE tasks SET {assignments} WHERE id=?",
                         (*patch.values(), int(task_id)))
        return self.get(task_id)

    def claim(self, task_id: int, expect: str, **fields: Any) -> bool:
        """状态迁移的原子占位：只有当前状态等于 `expect` 才改，返回是否抢到。

        调度循环和手动「核对」可能同时跑到同一个任务（还有热重载重启那一刻），
        靠这一步把「提交 115 / 开始复制 / 开始归档」做成只发生一次。
        """
        return self.claim_any(task_id, (expect,), **fields)

    def claim_any(self, task_id: int, expects: Iterable[str], **fields: Any) -> bool:
        """同 `claim`，但允许一组期望状态（收尾/失败这类终态迁移用）。

        撞部分唯一索引（同 infoHash 已有活跃任务）时返回 False，由调用方翻译成 409。
        """
        expected = list(expects)
        if not expected:
            return False
        patch = {key: value for key, value in fields.items() if key in _FIELDS}
        patch.setdefault("updated_at", int(time.time()))
        assignments = ", ".join(f"{key}=?" for key in patch)
        marks = ",".join("?" for _ in expected)
        with self._conn() as conn:
            try:
                cur = conn.execute(
                    f"UPDATE tasks SET {assignments} WHERE id=? AND state IN ({marks})",
                    (*patch.values(), int(task_id), *expected))
            except sqlite3.IntegrityError:
                return False
            return cur.rowcount == 1

    def touch(self, task_id: int, *, next_check_at: int, checks: Optional[int] = None,
              progress: Optional[float] = None, detail: Optional[str] = None) -> None:
        fields: Dict[str, Any] = {"next_check_at": int(next_check_at),
                                  "updated_at": int(time.time())}
        if checks is not None:
            fields["checks"] = int(checks)
        if progress is not None:
            fields["progress"] = float(progress)
        if detail is not None:
            fields["detail"] = detail
        self.update(task_id, **fields)

    def record_magnet(self, *, info_hash: str, name: str = "", magnet: str = "", size: int = 0,
                      source: str = "", source_ref: str = "", task_id: int = 0) -> None:
        """把「解析出来的磁力」记进台账（infoHash 唯一，重复出现只更新/计数）。

        任务表会被「清理已完成」清掉，这份记录不会——用来回答「这个种子以前解析/下过没」。
        """
        hash_text = (info_hash or "").strip().lower()
        if not hash_text:
            return
        now = int(time.time())
        with self._conn() as conn:
            conn.execute(
                "INSERT INTO magnets(info_hash, name, magnet, size, source, source_ref, task_id,"
                " first_seen, last_seen, times_seen) VALUES(?,?,?,?,?,?,?,?,?,1)"
                " ON CONFLICT(info_hash) DO UPDATE SET"
                "   last_seen=excluded.last_seen,"
                "   times_seen=magnets.times_seen+1,"
                "   name=CASE WHEN magnets.name='' THEN excluded.name ELSE magnets.name END,"
                "   magnet=CASE WHEN magnets.magnet='' THEN excluded.magnet ELSE magnets.magnet END,"
                "   size=CASE WHEN magnets.size=0 THEN excluded.size ELSE magnets.size END,"
                "   task_id=excluded.task_id",
                (hash_text, name or "", magnet or "", int(size or 0), source or "",
                 source_ref or "", int(task_id or 0), now, now))

    def magnet_by_source(self, source: str, source_ref: str) -> Optional[Dict[str, Any]]:
        """按「来源 + 来源内 id」查已解析过的磁力（PornoLab 的 tid → magnet 缓存）。"""
        if not source or not source_ref:
            return None
        with self._conn() as conn:
            row = conn.execute(
                "SELECT * FROM magnets WHERE source=? AND source_ref=?"
                " ORDER BY last_seen DESC LIMIT 1", (str(source), str(source_ref))).fetchone()
        return dict(row) if row else None

    def magnets(self, limit: int = 100, q: str = "") -> List[Dict[str, Any]]:
        sql = "SELECT * FROM magnets"
        params: List[Any] = []
        if q:
            sql += " WHERE info_hash LIKE ? OR name LIKE ?"
            like = f"%{q}%"
            params.extend([like, like])
        sql += " ORDER BY last_seen DESC LIMIT ?"
        params.append(max(1, min(int(limit), 500)))
        with self._conn() as conn:
            rows = conn.execute(sql, params).fetchall()
        return [dict(row) for row in rows]

    def event(self, task_id: int, kind: str, message: str = "") -> None:
        with self._conn() as conn:
            conn.execute("INSERT INTO events(task_id, at, kind, message) VALUES(?,?,?,?)",
                         (int(task_id), int(time.time()), kind, message[:500]))

    def delete(self, task_id: int) -> None:
        with self._conn() as conn:
            conn.execute("DELETE FROM tasks WHERE id=?", (int(task_id),))
            conn.execute("DELETE FROM events WHERE task_id=?", (int(task_id),))

    def prune_events(self, keep_per_task: int = 60) -> None:
        """每个任务只留最近 N 条事件（调度循环偶尔调一次）。"""
        with self._conn() as conn:
            conn.execute(
                "DELETE FROM events WHERE id NOT IN ("
                "  SELECT id FROM events e2 WHERE e2.task_id=events.task_id"
                "  ORDER BY id DESC LIMIT ?)", (int(keep_per_task),))

    # ---------------------------------------------------------------- 读
    def get(self, task_id: int) -> Optional[Task]:
        with self._conn() as conn:
            row = conn.execute("SELECT * FROM tasks WHERE id=?", (int(task_id),)).fetchone()
        return Task(dict(row)) if row else None

    def by_hash(self, info_hash: str, states: Iterable[str] = ACTIVE_STATES) -> Optional[Task]:
        marks = ",".join("?" for _ in states)
        with self._conn() as conn:
            row = conn.execute(
                f"SELECT * FROM tasks WHERE info_hash=? AND state IN ({marks})"
                " ORDER BY id DESC LIMIT 1", (info_hash, *states)).fetchone()
        return Task(dict(row)) if row else None

    def due(self, now: Optional[int] = None) -> List[Task]:
        """到了该核对时间的活跃任务（调度循环每轮取一次）。"""
        stamp = int(now if now is not None else time.time())
        marks = ",".join("?" for _ in ACTIVE_STATES)
        with self._conn() as conn:
            rows = conn.execute(
                f"SELECT * FROM tasks WHERE state IN ({marks}) AND next_check_at<=?"
                " ORDER BY next_check_at ASC LIMIT 20", (*ACTIVE_STATES, stamp)).fetchall()
        return [Task(dict(row)) for row in rows]

    def list(self, *, states: Optional[Iterable[str]] = None, limit: int = 100,
             offset: int = 0) -> List[Task]:
        sql = "SELECT * FROM tasks"
        params: List[Any] = []
        if states:
            marks = ",".join("?" for _ in states)
            sql += f" WHERE state IN ({marks})"
            params.extend(states)
        sql += " ORDER BY id DESC LIMIT ? OFFSET ?"
        params.extend([max(1, min(int(limit), 500)), max(0, int(offset))])
        with self._conn() as conn:
            rows = conn.execute(sql, params).fetchall()
        return [Task(dict(row)) for row in rows]

    def count(self, *, states: Optional[Iterable[str]] = None) -> int:
        """列表同口径的总条数（分页用）。"""
        sql = "SELECT COUNT(*) FROM tasks"
        params: List[Any] = []
        if states:
            marks = ",".join("?" for _ in states)
            sql += f" WHERE state IN ({marks})"
            params.extend(states)
        with self._conn() as conn:
            return int(conn.execute(sql, params).fetchone()[0])

    def events(self, task_id: int, limit: int = 40, order: str = "desc") -> List[Dict[str, Any]]:
        """事件流水。`order`：`desc`（默认，新→旧，向后兼容）/ `asc`（旧→新，时间正序）。

        注意 `limit` 在排序**之后**生效：`desc+limit` = 最近 N 条，`asc+limit` = 最早 N 条。
        界面要「最近 N 条按时间正序展示」时用 desc 取回再翻转（前端 Downloads.vue 就是这么做）。
        """
        direction = "ASC" if str(order or "").lower() == "asc" else "DESC"
        with self._conn() as conn:
            rows = conn.execute(
                f"SELECT id, at, kind, message FROM events WHERE task_id=?"
                f" ORDER BY id {direction} LIMIT ?",
                (int(task_id), max(1, min(int(limit), 200)))).fetchall()
        return [dict(row) for row in rows]

    def stats(self) -> Dict[str, Any]:
        with self._conn() as conn:
            rows = conn.execute("SELECT state, COUNT(*) AS n FROM tasks GROUP BY state").fetchall()
            total = conn.execute("SELECT COUNT(*) FROM tasks").fetchone()[0]
            magnets = conn.execute("SELECT COUNT(*) FROM magnets").fetchone()[0]
        by_state = {row["state"]: int(row["n"]) for row in rows}
        return {"total": int(total), "by_state": by_state,
                "magnets": int(magnets),
                "active": sum(by_state.get(state, 0) for state in ACTIVE_STATES)}
