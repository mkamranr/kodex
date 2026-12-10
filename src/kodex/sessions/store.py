"""SQLite persistence for sessions, transcripts, file snapshots and the audit trail.

Writes for one agent step (assistant message + its tool results) are committed
together, so a crash or failed model request never leaves a half-written step.
"""

from __future__ import annotations

import json
import sqlite3
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterator

from kodex.llm_gateway.types import ChatMessage
from kodex.shared.util import kodex_home, new_id

SCHEMA = """
CREATE TABLE IF NOT EXISTS sessions (
    id TEXT PRIMARY KEY,
    project_path TEXT NOT NULL,
    title TEXT,
    status TEXT NOT NULL DEFAULT 'idle',
    model TEXT,
    role TEXT,
    permission_profile TEXT,
    base_revision TEXT,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    metadata TEXT NOT NULL DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS idx_sessions_project ON sessions(project_path, updated_at);
CREATE TABLE IF NOT EXISTS messages (
    session_id TEXT NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
    seq INTEGER NOT NULL,
    turn_id TEXT,
    message TEXT NOT NULL,
    created_at REAL NOT NULL,
    PRIMARY KEY (session_id, seq)
);
CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id TEXT NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
    turn_id TEXT,
    type TEXT NOT NULL,
    agent TEXT,
    data TEXT NOT NULL,
    ts REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_events_session ON events(session_id, id);
CREATE TABLE IF NOT EXISTS file_snapshots (
    session_id TEXT NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
    path TEXT NOT NULL,
    existed INTEGER NOT NULL,
    original BLOB,
    original_hash TEXT,
    last_hash TEXT,
    pre_dirty INTEGER NOT NULL DEFAULT 0,
    created_at REAL NOT NULL,
    PRIMARY KEY (session_id, path)
);
CREATE TABLE IF NOT EXISTS schema_version (version INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS tasks (
    id TEXT PRIMARY KEY,
    session_id TEXT NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
    graph_id TEXT NOT NULL,
    key TEXT NOT NULL,
    role TEXT NOT NULL,
    title TEXT NOT NULL,
    spec TEXT NOT NULL,
    status TEXT NOT NULL,
    isolation TEXT,
    child_session_id TEXT,
    worktree TEXT,
    base_revision TEXT,
    result TEXT NOT NULL DEFAULT '{}',
    patch TEXT,
    created_at REAL NOT NULL,
    started_at REAL,
    finished_at REAL
);
CREATE INDEX IF NOT EXISTS idx_tasks_session ON tasks(session_id, created_at);
"""
SCHEMA_VERSION = 2

# Task states. Terminal: everything except pending/running/integrating.
TASK_ACTIVE = ("pending", "running", "integrating")


@dataclass
class SessionRecord:
    id: str
    project_path: str
    title: str | None
    status: str
    model: str | None
    role: str | None
    permission_profile: str | None
    base_revision: str | None
    created_at: float
    updated_at: float
    metadata: dict[str, Any]
    parent_id: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return dict(self.__dict__)


@dataclass
class Snapshot:
    path: str
    existed: bool
    original: bytes | None
    original_hash: str | None
    last_hash: str | None
    pre_dirty: bool


class SessionStore:
    def __init__(self, db_path: str | Path | None = None):
        self.db_path = Path(db_path) if db_path else Path(kodex_home()) / "kodex.db"
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(self.db_path, check_same_thread=False, isolation_level=None)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA foreign_keys=ON")
        self._conn.execute("PRAGMA busy_timeout=5000")
        self._conn.executescript(SCHEMA)
        cols = {r[1] for r in self._conn.execute("PRAGMA table_info(sessions)")}
        if "parent_id" not in cols:  # v1 -> v2: child agent sessions
            self._conn.execute("ALTER TABLE sessions ADD COLUMN parent_id TEXT")
        self._conn.execute("CREATE INDEX IF NOT EXISTS idx_sessions_parent ON sessions(parent_id)")
        if not self._conn.execute("SELECT 1 FROM schema_version").fetchone():
            self._conn.execute("INSERT INTO schema_version VALUES (?)", (SCHEMA_VERSION,))
        else:
            self._conn.execute("UPDATE schema_version SET version = ?", (SCHEMA_VERSION,))
        try:
            self.db_path.chmod(0o600)
        except OSError:
            pass

    def close(self) -> None:
        self._conn.close()

    @contextmanager
    def tx(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                yield self._conn
            except BaseException:
                self._conn.execute("ROLLBACK")
                raise
            else:
                self._conn.execute("COMMIT")

    # -- sessions --------------------------------------------------------------
    def create_session(self, project_path: str, *, model: str | None, role: str | None, permission_profile: str | None,
                       base_revision: str | None = None, title: str | None = None,
                       metadata: dict[str, Any] | None = None, parent_id: str | None = None) -> SessionRecord:
        now = time.time()
        sid = new_id("agt_" if parent_id else "ses_")
        with self.tx() as c:
            c.execute("INSERT INTO sessions (id, project_path, title, status, model, role, permission_profile, "
                      "base_revision, created_at, updated_at, metadata, parent_id) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                      (sid, project_path, title, "idle", model, role, permission_profile, base_revision, now, now,
                       json.dumps(metadata or {}), parent_id))
        return self.get_session(sid)  # type: ignore[return-value]

    def get_session(self, sid: str) -> SessionRecord | None:
        with self._lock:
            row = self._conn.execute("SELECT * FROM sessions WHERE id = ?", (sid,)).fetchone()
            if row is None:
                row = self._conn.execute("SELECT * FROM sessions WHERE id LIKE ? ORDER BY updated_at DESC LIMIT 2",
                                         (sid + "%",)).fetchall()
                row = row[0] if len(row) == 1 else None
        return _session(row) if row else None

    def list_sessions(self, project_path: str | None = None, limit: int = 50) -> list[SessionRecord]:
        with self._lock:
            if project_path:
                rows = self._conn.execute("SELECT * FROM sessions WHERE project_path = ? AND parent_id IS NULL "
                                          "ORDER BY updated_at DESC LIMIT ?", (project_path, limit)).fetchall()
            else:
                rows = self._conn.execute("SELECT * FROM sessions WHERE parent_id IS NULL ORDER BY updated_at DESC "
                                          "LIMIT ?", (limit,)).fetchall()
        return [_session(r) for r in rows]

    def update_session(self, sid: str, **fields: Any) -> None:
        if not fields:
            return
        if "metadata" in fields:
            fields["metadata"] = json.dumps(fields["metadata"])
        fields["updated_at"] = time.time()
        cols = ", ".join(f"{k} = ?" for k in fields)
        with self.tx() as c:
            c.execute(f"UPDATE sessions SET {cols} WHERE id = ?", (*fields.values(), sid))

    def delete_session(self, sid: str) -> bool:
        with self.tx() as c:
            c.execute("DELETE FROM sessions WHERE parent_id = ?", (sid,))
            cur = c.execute("DELETE FROM sessions WHERE id = ?", (sid,))
        return cur.rowcount > 0

    # -- transcript ------------------------------------------------------------
    def append_messages(self, sid: str, messages: list[ChatMessage], turn_id: str | None = None) -> None:
        now = time.time()
        with self.tx() as c:
            row = c.execute("SELECT COALESCE(MAX(seq), -1) FROM messages WHERE session_id = ?", (sid,)).fetchone()
            seq = row[0] + 1
            for m in messages:
                c.execute("INSERT INTO messages VALUES (?,?,?,?,?)", (sid, seq, turn_id, json.dumps(m.to_dict()), now))
                seq += 1
            c.execute("UPDATE sessions SET updated_at = ? WHERE id = ?", (now, sid))

    def load_messages(self, sid: str) -> list[ChatMessage]:
        with self._lock:
            rows = self._conn.execute("SELECT message FROM messages WHERE session_id = ? ORDER BY seq", (sid,)).fetchall()
        return [ChatMessage.from_dict(json.loads(r[0])) for r in rows]

    # -- audit events ----------------------------------------------------------
    def append_event(self, sid: str, type_: str, data: dict[str, Any], *, turn_id: str | None = None,
                     agent: str | None = None, ts: float | None = None) -> None:
        with self._lock:
            self._conn.execute("INSERT INTO events (session_id, turn_id, type, agent, data, ts) VALUES (?,?,?,?,?,?)",
                               (sid, turn_id, type_, agent, json.dumps(data, default=str), ts or time.time()))

    def load_events(self, sid: str, types: list[str] | None = None, limit: int = 10_000) -> list[dict[str, Any]]:
        q = "SELECT * FROM events WHERE session_id = ?"
        args: list[Any] = [sid]
        if types:
            q += f" AND type IN ({','.join('?' * len(types))})"
            args += types
        q += " ORDER BY id LIMIT ?"
        args.append(limit)
        with self._lock:
            rows = self._conn.execute(q, args).fetchall()
        return [{"id": r["id"], "turn_id": r["turn_id"], "type": r["type"], "agent": r["agent"],
                 "data": json.loads(r["data"]), "ts": r["ts"]} for r in rows]

    def recent_events(self, types: list[str], *, project_path: str | None = None, limit: int = 100
                      ) -> list[dict[str, Any]]:
        """The newest events of ``types`` across sessions (newest first), with their session's project and title."""
        q = (f"SELECT e.*, s.project_path, s.title FROM events e JOIN sessions s ON s.id = e.session_id "
             f"WHERE e.type IN ({','.join('?' * len(types))})")
        args: list[Any] = list(types)
        if project_path:
            q += " AND s.project_path = ?"
            args.append(project_path)
        q += " ORDER BY e.id DESC LIMIT ?"
        args.append(limit)
        with self._lock:
            rows = self._conn.execute(q, args).fetchall()
        return [{"id": r["id"], "session_id": r["session_id"], "type": r["type"], "agent": r["agent"],
                 "data": json.loads(r["data"]), "ts": r["ts"], "project_path": r["project_path"],
                 "title": r["title"]} for r in rows]

    # -- file snapshots --------------------------------------------------------
    def get_snapshot(self, sid: str, path: str) -> Snapshot | None:
        with self._lock:
            r = self._conn.execute("SELECT * FROM file_snapshots WHERE session_id = ? AND path = ?", (sid, path)).fetchone()
        return _snap(r) if r else None

    def list_snapshots(self, sid: str) -> list[Snapshot]:
        with self._lock:
            rows = self._conn.execute("SELECT * FROM file_snapshots WHERE session_id = ? ORDER BY path", (sid,)).fetchall()
        return [_snap(r) for r in rows]

    def save_snapshot(self, sid: str, snap: Snapshot) -> None:
        with self.tx() as c:
            c.execute("INSERT OR IGNORE INTO file_snapshots VALUES (?,?,?,?,?,?,?,?)",
                      (sid, snap.path, int(snap.existed), snap.original, snap.original_hash, snap.last_hash,
                       int(snap.pre_dirty), time.time()))

    def set_snapshot_hash(self, sid: str, path: str, last_hash: str | None) -> None:
        with self.tx() as c:
            c.execute("UPDATE file_snapshots SET last_hash = ? WHERE session_id = ? AND path = ?", (last_hash, sid, path))

    def delete_snapshot(self, sid: str, path: str) -> None:
        with self.tx() as c:
            c.execute("DELETE FROM file_snapshots WHERE session_id = ? AND path = ?", (sid, path))

    # -- delegated tasks (task graph, spec AGT-10) -----------------------------
    def create_task(self, session_id: str, graph_id: str, key: str, role: str, title: str, spec: dict[str, Any],
                    status: str = "pending") -> dict[str, Any]:
        tid = new_id("tsk_")
        with self.tx() as c:
            c.execute("INSERT INTO tasks (id, session_id, graph_id, key, role, title, spec, status, created_at) "
                      "VALUES (?,?,?,?,?,?,?,?,?)",
                      (tid, session_id, graph_id, key, role, title, json.dumps(spec), status, time.time()))
        return self.get_task(tid)  # type: ignore[return-value]

    def update_task(self, tid: str, **fields: Any) -> None:
        if not fields:
            return
        for k in ("result", "spec"):
            if k in fields:
                fields[k] = json.dumps(fields[k], default=str)
        cols = ", ".join(f"{k} = ?" for k in fields)
        with self.tx() as c:
            c.execute(f"UPDATE tasks SET {cols} WHERE id = ?", (*fields.values(), tid))

    def get_task(self, tid: str) -> dict[str, Any] | None:
        with self._lock:
            r = self._conn.execute("SELECT * FROM tasks WHERE id = ?", (tid,)).fetchone()
        return _task(r) if r else None

    def list_tasks(self, session_id: str) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute("SELECT * FROM tasks WHERE session_id = ? ORDER BY created_at, rowid",
                                      (session_id,)).fetchall()
        return [_task(r) for r in rows]

    def interrupt_stale_tasks(self) -> list[dict[str, Any]]:
        """Mark tasks left active by a crash or restart as interrupted; returns them (for worktree cleanup)."""
        with self.tx() as c:
            rows = c.execute(f"SELECT * FROM tasks WHERE status IN ({','.join('?' * len(TASK_ACTIVE))})",
                             TASK_ACTIVE).fetchall()
            c.execute(f"UPDATE tasks SET status = 'interrupted', finished_at = ? "
                      f"WHERE status IN ({','.join('?' * len(TASK_ACTIVE))})", (time.time(), *TASK_ACTIVE))
        return [_task(r) for r in rows]


def _session(r: sqlite3.Row) -> SessionRecord:
    return SessionRecord(r["id"], r["project_path"], r["title"], r["status"], r["model"], r["role"],
                         r["permission_profile"], r["base_revision"], r["created_at"], r["updated_at"],
                         json.loads(r["metadata"] or "{}"), r["parent_id"])


def _task(r: sqlite3.Row) -> dict[str, Any]:
    d = dict(r)
    d["spec"] = json.loads(d["spec"])
    d["result"] = json.loads(d["result"] or "{}")
    return d


def _snap(r: sqlite3.Row) -> Snapshot:
    return Snapshot(r["path"], bool(r["existed"]), r["original"], r["original_hash"], r["last_hash"], bool(r["pre_dirty"]))
