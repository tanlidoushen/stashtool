"""刮削台账（SQLite）：批次 / 任务 / 事件流水 + 原子状态迁移。

为什么不是内存队列：现役 stash-webhook 的队列在内存里，`_pipeline_running` 卡死过一次
（8 天静默），重启即丢任务。这里落盘 + `claim` 原子占位，进程重启后接着跑。
"""
from __future__ import annotations

import json
import os
import sqlite3
import threading
import time
from typing import Any, Dict, List, Optional, Sequence, Tuple

ACTIVE_STATES = ("queued", "scanning", "resolving", "scraping", "writing")
FINAL_STATES = ("done", "skipped", "failed")
ALL_STATES = ACTIVE_STATES + FINAL_STATES

# 「需处理」聚合：失败 + 需要人管的跳过。**`already_scraped` / 手动跳过 / 明确不适用的跳过
# （not_video / too_small / JAV 未接入）不算**——那不是待办，只是终态，算进来会把计数撑到 300+。
ATTENTION_SKIP_EXCLUDE = ("already_scraped", "manual", "not_video", "too_small",
                          "jav_not_implemented", "jav_route_empty")
# 「一键补资料/重刮」可以普通重试的跳过：当时没命中，源恢复/补指纹后可能命中（已刮过的不碰）
RETRYABLE_SKIP_REASONS = ("fingerprint_miss", "no_fingerprint")
# 清理台账的默认口径：只删「干完了」的两种，失败留着当待办
DEFAULT_CLEAR_STATES = ("done", "skipped")

SCHEMA = """
CREATE TABLE IF NOT EXISTS batches (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  kind TEXT NOT NULL DEFAULT '',
  source TEXT NOT NULL DEFAULT '',
  content_type TEXT NOT NULL DEFAULT '',
  root TEXT NOT NULL DEFAULT '',
  note TEXT NOT NULL DEFAULT '',
  created_at INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS tasks (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  batch_id INTEGER NOT NULL DEFAULT 0,
  path TEXT NOT NULL,
  cd2_path TEXT NOT NULL DEFAULT '',
  scene_id TEXT NOT NULL DEFAULT '',
  job_id TEXT NOT NULL DEFAULT '',
  content_type TEXT NOT NULL DEFAULT '',
  state TEXT NOT NULL DEFAULT 'queued',
  stage TEXT NOT NULL DEFAULT '',
  attempts INTEGER NOT NULL DEFAULT 0,
  errors INTEGER NOT NULL DEFAULT 0,
  available_at INTEGER NOT NULL DEFAULT 0,
  forced INTEGER NOT NULL DEFAULT 0,
  mode TEXT NOT NULL DEFAULT '',
  hits TEXT NOT NULL DEFAULT '{}',
  sources TEXT NOT NULL DEFAULT '[]',
  elapsed REAL NOT NULL DEFAULT 0,
  error TEXT NOT NULL DEFAULT '',
  detail TEXT NOT NULL DEFAULT '',
  reason TEXT NOT NULL DEFAULT '',
  dedup_key TEXT NOT NULL,
  created_at INTEGER NOT NULL,
  started_at INTEGER NOT NULL DEFAULT 0,
  finished_at INTEGER NOT NULL DEFAULT 0,
  next_check_at INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS events (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  task_id INTEGER NOT NULL,
  at INTEGER NOT NULL,
  kind TEXT NOT NULL DEFAULT '',
  message TEXT NOT NULL DEFAULT ''
);
CREATE UNIQUE INDEX IF NOT EXISTS ux_tasks_active ON tasks(dedup_key)
  WHERE state IN ('queued', 'scanning', 'resolving', 'scraping', 'writing');
CREATE INDEX IF NOT EXISTS ix_tasks_state ON tasks(state, id);
CREATE INDEX IF NOT EXISTS ix_events_task ON events(task_id, id);
-- 监控目录已见路径：独立于任务台账，清理已完成任务后仍不会重复入队
CREATE TABLE IF NOT EXISTS watch_seen (
  path TEXT PRIMARY KEY,
  at INTEGER NOT NULL DEFAULT 0
);
"""


class ScrapeStore:
    def __init__(self, settings):
        self.settings = settings
        base = os.path.join(str(settings.config_dir), "scrape")
        os.makedirs(base, exist_ok=True)
        self.path = os.path.join(base, "scrape.db")
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(self.path, check_same_thread=False, timeout=10)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA busy_timeout=5000")
        with self._lock:
            self._conn.executescript(SCHEMA)
            self._migrate()
            self._conn.commit()

    def _migrate(self) -> None:
        cols = {row[1] for row in self._conn.execute("PRAGMA table_info(tasks)").fetchall()}
        if "job_id" not in cols:
            self._conn.execute("ALTER TABLE tasks ADD COLUMN job_id TEXT NOT NULL DEFAULT ''")
        # reason：跳过的「机器可读原因」（already_scraped / fingerprint_miss …）。
        # detail 是给人看的一句话，UI 要按原因给不同的下一步动作，所以单列存。
        if "reason" not in cols:
            self._conn.execute("ALTER TABLE tasks ADD COLUMN reason TEXT NOT NULL DEFAULT ''")
        # mode：'' = 全流程；'metadata' = 只刮元数据（跳过 v2 附加活）；
        # 'assets' = 补资料（只补雪碧图/预览/ed2k，由 worker 走 assets.repair）。
        if "mode" not in cols:
            self._conn.execute("ALTER TABLE tasks ADD COLUMN mode TEXT NOT NULL DEFAULT ''")
        # attempts 是「被领取运行了几次」（含重启续跑，只做展示）；
        # errors 是「真正的失败次数」（重试上限只看它，进程重启不消耗重试预算）。
        if "errors" not in cols:
            self._conn.execute("ALTER TABLE tasks ADD COLUMN errors INTEGER NOT NULL DEFAULT 0")
        # 失败后延后再取（退避不占住 worker 线程）；0 = 立即可取。
        if "available_at" not in cols:
            self._conn.execute("ALTER TABLE tasks ADD COLUMN available_at INTEGER NOT NULL DEFAULT 0")

    # -- row helpers
    @staticmethod
    def _row(row: Optional[sqlite3.Row]) -> Optional[Dict[str, Any]]:
        if row is None:
            return None
        data = dict(row)
        try:
            data["hits"] = json.loads(data.get("hits") or "{}")
        except Exception:
            data["hits"] = {}
        try:
            data["sources"] = json.loads(data.get("sources") or "[]")
        except Exception:
            data["sources"] = []
        data["forced"] = bool(data.get("forced"))
        data["mode"] = str(data.get("mode") or "")
        # 「补资料」任务的动作清单（生成 job / 采集 ed2k …）旧版本曾写进 sources；那一列在界面上
        # 是「命中源」，长文本会越过列宽压到「耗时」列。这里统一不外露，动作明细照旧在事件流水里。
        if data["mode"] == "assets":
            data["sources"] = []
        return data

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    # -- batches
    def create_batch(self, *, kind: str, source: str, content_type: str,
                     root: str = "", note: str = "") -> int:
        now = int(time.time())
        with self._lock:
            cur = self._conn.execute(
                "INSERT INTO batches(kind, source, content_type, root, note, created_at)"
                " VALUES(?,?,?,?,?,?)",
                (kind, source, content_type, root, note, now))
            self._conn.commit()
            return int(cur.lastrowid or 0)

    # -- enqueue
    def enqueue(self, rows: Sequence[Dict[str, Any]]) -> Tuple[int, int]:
        """rows: [{path, cd2_path?, content_type, forced?, mode?, dedup_key, batch_id?}]。

        返回 (新增, 因活跃任务重复而跳过)。同一 `dedup_key` 只允许一条活跃任务
        （部分唯一索引保证；并发入队不会双开）。`mode` 原样落库；`dedup_key` 也原样用
        ——补资料任务的 `assets:` 前缀由调用方（api / worker）决定，**这里不改写**。
        """
        now = int(time.time())
        created = skipped = 0
        with self._lock:
            for row in rows:
                key = str(row.get("dedup_key") or row.get("path") or "")
                if not key:
                    continue
                try:
                    self._conn.execute(
                        "INSERT INTO tasks(batch_id, path, cd2_path, scene_id, content_type,"
                        " state, stage, forced, mode, dedup_key, created_at)"
                        " VALUES(?,?,?,?,?, 'queued', 'queued', ?, ?, ?, ?)",
                        (int(row.get("batch_id") or 0), row["path"], row.get("cd2_path") or "",
                         str(row.get("scene_id") or ""), row.get("content_type") or "",
                         1 if row.get("forced") else 0, str(row.get("mode") or ""), key, now))
                    created += 1
                except sqlite3.IntegrityError:
                    skipped += 1
            self._conn.commit()
        return created, skipped

    # -- claim / update
    def claim_next(self) -> Optional[Dict[str, Any]]:
        now = int(time.time())
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM tasks WHERE state='queued' AND available_at<=? ORDER BY id LIMIT 1",
                (now,)).fetchone()
            if row is None:
                return None
            cur = self._conn.execute(
                "UPDATE tasks SET state='scanning', stage='scan', started_at=?, available_at=0,"
                " attempts=attempts+1, error='', detail=''"
                " WHERE id=? AND state='queued'", (now, row["id"]))
            self._conn.commit()
            if cur.rowcount != 1:
                return None
            return self._row(self._conn.execute(
                "SELECT * FROM tasks WHERE id=?", (row["id"],)).fetchone())

    def set_state(self, task_id: int, state: str, *, stage: str = "", detail: str = "",
                  error: str = "", scene_id: Optional[str] = None,
                  content_type: Optional[str] = None,
                  available_at: Optional[int] = None) -> None:
        fields = ["state=?", "stage=?"]
        values: List[Any] = [state, stage or state]
        if detail:
            fields.append("detail=?")
            values.append(detail)
        if error:
            fields.append("error=?")
            values.append(error)
        if scene_id is not None:
            fields.append("scene_id=?")
            values.append(str(scene_id))
        if content_type is not None:
            fields.append("content_type=?")
            values.append(content_type)
        if available_at is not None:
            fields.append("available_at=?")
            values.append(int(available_at))
        if state in FINAL_STATES:
            fields.append("finished_at=?")
            values.append(int(time.time()))
        values.append(int(task_id))
        with self._lock:
            self._conn.execute(f"UPDATE tasks SET {', '.join(fields)} WHERE id=?", values)
            self._conn.commit()

    def note_error(self, task_id: int) -> int:
        """记一次真正的失败（errors+1），返回最新次数。重试上限只看它，不看 attempts。"""
        with self._lock:
            self._conn.execute(
                "UPDATE tasks SET errors=COALESCE(errors,0)+1 WHERE id=?", (int(task_id),))
            self._conn.commit()
            row = self._conn.execute(
                "SELECT errors FROM tasks WHERE id=?", (int(task_id),)).fetchone()
            return int(row[0]) if row else 0

    def batch_kind(self, batch_id: int) -> str:
        """批次的触发来源（downloads / backfill / manual / watch / heal）。"""
        with self._lock:
            row = self._conn.execute(
                "SELECT kind FROM batches WHERE id=?", (int(batch_id or 0),)).fetchone()
            return str(row["kind"] or "") if row else ""

    def finish(self, task_id: int, state: str, *, detail: str = "", error: str = "",
               hits: Optional[Dict[str, str]] = None, sources: Optional[List[str]] = None,
               elapsed: float = 0.0, reason: str = "") -> None:
        fields = ["state=?", "detail=?", "error=?", "finished_at=?", "elapsed=?", "available_at=0"]
        values: List[Any] = [state, detail, error, int(time.time()), float(elapsed or 0)]
        if state in ("done", "skipped"):
            fields.append("errors=0")
        if reason:
            fields.append("reason=?")
            values.append(str(reason))
        if hits is not None:
            fields.append("hits=?")
            values.append(json.dumps(hits, ensure_ascii=False))
        if sources is not None:
            fields.append("sources=?")
            values.append(json.dumps(sources, ensure_ascii=False))
        values.append(int(task_id))
        with self._lock:
            self._conn.execute(f"UPDATE tasks SET {', '.join(fields)} WHERE id=?", values)
            self._conn.commit()

    def set_job(self, task_id: int, job_id: str) -> None:
        with self._lock:
            self._conn.execute("UPDATE tasks SET job_id=? WHERE id=?", (str(job_id), int(task_id)))
            self._conn.commit()

    def event(self, task_id: int, kind: str, message: str) -> None:
        with self._lock:
            self._conn.execute("INSERT INTO events(task_id, at, kind, message) VALUES(?,?,?,?)",
                               (int(task_id), int(time.time()), kind, str(message)[:2000]))
            self._conn.commit()

    def requeue_active(self) -> int:
        """进程重启/热重载后把「半路中断」的任务放回队列（worker 是单例，不会双跑）。"""
        marks = ",".join("?" * len(("scanning", "resolving", "scraping", "writing")))
        with self._lock:
            cur = self._conn.execute(
                f"UPDATE tasks SET state='queued', stage='queued', started_at=0, available_at=0"
                f" WHERE state IN ({marks})", ("scanning", "resolving", "scraping", "writing"))
            self._conn.commit()
            return int(cur.rowcount or 0)

    # -- reads
    def get(self, task_id: int) -> Optional[Dict[str, Any]]:
        with self._lock:
            row = self._conn.execute("SELECT * FROM tasks WHERE id=?", (int(task_id),)).fetchone()
            return self._row(row)

    def find_by_path(self, path: str) -> Optional[Dict[str, Any]]:
        """按 Stash 路径找最近一条任务（下载管理的 PikPak 归档要靠它盯进度）。"""
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM tasks WHERE path=? ORDER BY id DESC LIMIT 1",
                (str(path or ""),)).fetchone()
            return self._row(row)

    def failed_tasks(self, limit: int = 200) -> List[Dict[str, Any]]:
        """待处理的失败任务（「一键补资料/重刮」只重试这些，不碰已刮过的跳过行）。"""
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM tasks WHERE state='failed' ORDER BY id DESC LIMIT ?",
                (int(limit),)).fetchall()
            return [row for row in (self._row(r) for r in rows) if row is not None]

    def terminal_scene_ids(self, *, states: Sequence[str] = ("done", "skipped"),
                           limit: int = 500) -> List[str]:
        """终态里已定位到场景的 scene_id（去重，最近的任务优先）。

        「一键补资料」要跨整本台账查素材，不能只看当前页；同一场景可能有多条任务
        （补刮 / 补资料 / 强制重刮），这里按场景去重只回 id。
        """
        marks = [str(s) for s in states]
        if not marks:
            return []
        placeholders = ",".join("?" * len(marks))
        with self._lock:
            rows = self._conn.execute(
                "SELECT scene_id, MAX(id) AS last FROM tasks"
                f" WHERE state IN ({placeholders}) AND scene_id<>''"
                " GROUP BY scene_id ORDER BY last DESC LIMIT ?",
                (*marks, int(limit))).fetchall()
        out: List[str] = []
        for row in rows:
            sid = str(row["scene_id"] or "").strip()
            if sid.isdigit() and sid not in out:
                out.append(sid)
        return out

    def events(self, task_id: int, limit: int = 200) -> List[Dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM events WHERE task_id=? ORDER BY id DESC LIMIT ?",
                (int(task_id), int(limit))).fetchall()
            return [dict(r) for r in reversed(rows)]

    @staticmethod
    def _state_where(state: str) -> Tuple[str, List[Any]]:
        """把筛选口径翻成 SQL 片段。聚合口径：active（含排队）/ working（不含排队）/ attention（失败+跳过）。"""
        if state == "active":
            return f"WHERE state IN ({','.join('?' * len(ACTIVE_STATES))})", list(ACTIVE_STATES)
        if state == "working":
            working = ("scanning", "resolving", "scraping", "writing")
            return f"WHERE state IN ({','.join('?' * len(working))})", list(working)
        if state == "attention":
            marks = ",".join("?" * len(ATTENTION_SKIP_EXCLUDE))
            return (f"WHERE state='failed' OR (state='skipped' AND COALESCE(reason,'')"
                    f" NOT IN ({marks}))", list(ATTENTION_SKIP_EXCLUDE))
        if state:
            return "WHERE state=?", [state]
        return "", []

    def list_tasks(self, *, state: str = "", limit: int = 50, offset: int = 0) -> List[Dict[str, Any]]:
        where, values = self._state_where(state)
        sql = f"SELECT * FROM tasks {where} ORDER BY id DESC LIMIT ? OFFSET ?"
        values.extend([int(limit), int(offset)])
        with self._lock:
            rows = self._conn.execute(sql, values).fetchall()
            return [row for row in (self._row(r) for r in rows) if row is not None]

    def count_tasks(self, *, state: str = "") -> int:
        """列表同口径的总条数（分页用）。"""
        where, values = self._state_where(state)
        sql = f"SELECT COUNT(*) FROM tasks {where}"
        with self._lock:
            row = self._conn.execute(sql, values).fetchone()
            return int(row[0]) if row else 0

    def stats(self) -> Dict[str, Any]:
        with self._lock:
            rows = self._conn.execute("SELECT state, COUNT(*) AS n FROM tasks GROUP BY state").fetchall()
            by_state = {r["state"]: int(r["n"]) for r in rows}
            active = sum(by_state.get(s, 0) for s in ACTIVE_STATES)
            where, values = self._state_where("attention")
            attention = int(self._conn.execute(
                f"SELECT COUNT(*) FROM tasks {where}", values).fetchone()[0])
            return {"by_state": by_state, "active": active,
                    "queued": by_state.get("queued", 0),
                    "done": by_state.get("done", 0),
                    "failed": by_state.get("failed", 0),
                    "skipped": by_state.get("skipped", 0),
                    "attention": attention,
                    "total": sum(by_state.values())}

    def skipped_retryable(self, limit: int = 200) -> List[Dict[str, Any]]:
        """skipped 里「当时没命中」的那些（可普通重试；already_scraped 不算）。"""
        marks = ",".join("?" * len(RETRYABLE_SKIP_REASONS))
        with self._lock:
            rows = self._conn.execute(
                f"SELECT * FROM tasks WHERE state='skipped' AND reason IN ({marks})"
                " ORDER BY id DESC LIMIT ?",
                (*RETRYABLE_SKIP_REASONS, int(limit))).fetchall()
            return [row for row in (self._row(r) for r in rows) if row is not None]

    def position(self, task_id: int) -> int:
        """排队位置（1 = 下一个；非 queued 返回 0）。"""
        task = self.get(task_id)
        if not task or task.get("state") != "queued":
            return 0
        with self._lock:
            row = self._conn.execute(
                "SELECT COUNT(*) AS n FROM tasks WHERE state='queued' AND id<=?",
                (int(task_id),)).fetchone()
            return int(row["n"]) if row else 0

    def exists_active(self, dedup_key: str) -> bool:
        marks = ",".join("?" * len(ACTIVE_STATES))
        with self._lock:
            row = self._conn.execute(
                f"SELECT 1 FROM tasks WHERE dedup_key=? AND state IN ({marks}) LIMIT 1",
                (dedup_key, *ACTIVE_STATES)).fetchone()
            return row is not None

    # -- actions
    def retry(self, task_id: int, *, forced: Optional[bool] = None,
              max_attempts: int = 3) -> Optional[Dict[str, Any]]:
        """把终态任务放回队列。

        `forced`：None = 保持原来的强制标记；True = 强制重刮（绕过「已刮过」判据整条绕过）；
        False = 清掉强制标记（按普通重试跑）。跳过（skipped）的任务只有带 forced
        才有意义——否则 worker 一进去又被同一个判据判跳过。

        只允许终态（FINAL_STATES）重试；同一 `dedup_key` 已有活跃任务时唯一索引冲突，
        回滚并抛 `ValueError`（由 API 翻译成 409），不能把库改成一半。
        """
        task = self.get(task_id)
        if not task:
            return None
        if task.get("state") not in FINAL_STATES:
            raise ValueError(f"任务当前状态（{task.get('state')}）不能重试：只有终态任务可以重试")
        fields = ["state='queued'", "stage='queued'", "error=''", "detail=''", "reason=''",
                  "attempts=0", "errors=0", "available_at=0",
                  "finished_at=0", "started_at=0", "elapsed=0",
                  "job_id=''", "hits='{}'", "sources='[]'"]
        values: List[Any] = []
        if forced is not None:
            fields.append("forced=?")
            values.append(1 if forced else 0)
        values.append(int(task_id))
        with self._lock:
            try:
                # 手动重试给一次新的尝试预算（否则 attempts 已达上限时一上来就判失败）
                self._conn.execute(
                    f"UPDATE tasks SET {', '.join(fields)} WHERE id=? AND state IN (?, ?, ?)",
                    (*values, *FINAL_STATES))
                self._conn.commit()
            except sqlite3.IntegrityError as exc:
                self._conn.rollback()
                raise ValueError("同一路径已有活跃任务，稍后再重试或等待当前任务结束") from exc
        return self.get(task_id)

    def skip(self, task_id: int, reason: str = "手动跳过") -> Optional[Dict[str, Any]]:
        # 状态约束在 API 层（只有终态才能手动跳过）；store 自身保持可调用，
        # 兼容测试与内部直接收尾（worker 不调用 skip）。
        if not self.get(task_id):
            return None
        self.finish(task_id, "skipped", detail=reason, reason="manual")
        self.event(task_id, "skip", reason)
        return self.get(task_id)

    def clear_finished(self, states: Optional[Sequence[str]] = None) -> int:
        """清理台账里的终态任务（默认只清 done + skipped，失败留着给人处理）。

        `states` 只允许 FINAL_STATES 的子集——把失败记录一起删掉等于把「待处理」的
        线索抹了，所以默认不动 failed。事件流水跟着一起删，不留孤儿行。
        """
        marks = [str(s) for s in (states or DEFAULT_CLEAR_STATES)]
        bad = [s for s in marks if s not in FINAL_STATES]
        if bad:
            raise ValueError(f"只能清理终态（{', '.join(FINAL_STATES)}）：{', '.join(bad)}")
        if not marks:
            return 0
        placeholders = ",".join("?" * len(marks))
        with self._lock:
            ids = [row[0] for row in self._conn.execute(
                f"SELECT id FROM tasks WHERE state IN ({placeholders})", marks).fetchall()]
            if ids:
                self._conn.executemany("DELETE FROM events WHERE task_id=?", [(i,) for i in ids])
            cur = self._conn.execute(f"DELETE FROM tasks WHERE state IN ({placeholders})", marks)
            self._conn.commit()
            return int(cur.rowcount or 0)

    def recent_paths(self, limit: int = 5000) -> set[str]:
        """已登记过的路径（监控目录去重用，含终态；路径移走后不会重复入队）。"""
        with self._lock:
            rows = self._conn.execute(
                "SELECT path FROM tasks ORDER BY id DESC LIMIT ?", (int(limit),)).fetchall()
            return {r["path"] for r in rows}

    def watch_seen_paths(self, limit: int = 50000) -> set[str]:
        """监控目录已经见过的路径（独立表，不随任务清理/条数上限丢失）。"""
        with self._lock:
            rows = self._conn.execute(
                "SELECT path FROM watch_seen ORDER BY at DESC LIMIT ?", (int(limit),)).fetchall()
            return {r["path"] for r in rows}

    def mark_watch_seen(self, paths: Sequence[str]) -> None:
        now = int(time.time())
        rows = [(str(path), now) for path in paths if str(path or "").strip()]
        if not rows:
            return
        with self._lock:
            self._conn.executemany(
                "INSERT INTO watch_seen(path, at) VALUES(?, ?)"
                " ON CONFLICT(path) DO UPDATE SET at=excluded.at", rows)
            self._conn.commit()
