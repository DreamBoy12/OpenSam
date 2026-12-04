"""Session registry - SQLite persistence for multi-project session routing.

Manages: projects, development sessions, tasks, session connections,
IM message mappings, user bindings, and received command dedup.

All IDs are stable and survive restarts. Short codes (S01, S02...) are
unique within the registry and never reused after deletion.
"""

from __future__ import annotations

import json
import hashlib
import uuid
import logging
import sqlite3
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from functools import wraps
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)


def _locked_read(method):
    """Readers sharing this connection must not observe another thread's transaction."""
    @wraps(method)
    def read(self, *args, **kwargs):
        with self._lock:
            return method(self, *args, **kwargs)
    return read


# --- Data classes ---

@dataclass
class Project:
    project_id: str = ""
    display_name: str = ""
    repo_entry: str = ""


@dataclass
class Session:
    session_id: str = ""
    short_code: str = ""
    project_id: str = ""
    device_id: str = ""
    agent_type: str = ""
    native_session_id: str = ""
    working_dir: str = ""
    title: str = ""
    owner: str = ""
    capabilities: str = ""        # JSON array of capability strings
    archived: bool = False
    created_at: float = 0.0
    updated_at: float = 0.0


@dataclass
class Task:
    task_id: str = ""
    session_id: str = ""
    status: str = ""              # queued|running|waiting_input|succeeded|failed|cancelled
    progress_summary: str = ""
    pending_question: str = ""
    started_at: float = 0.0
    updated_at: float = 0.0
    ended_at: float = 0.0


@dataclass
class SessionConnection:
    session_id: str = ""
    last_heartbeat: float = 0.0
    connection_state: str = "unknown"   # online|offline|unknown
    adapter_instance: str = ""


@dataclass
class MessageMapping:
    platform: str = ""
    bot_instance: str = ""
    chat_id: str = ""
    platform_msg_id: str = ""
    session_id: str = ""
    task_id: str = ""
    created_at: float = 0.0


@dataclass
class UserBinding:
    platform: str = ""
    bot_instance: str = ""
    chat_id: str = ""
    user_id: str = ""
    session_id: str = ""
    bound_at: float = 0.0


@dataclass
class ReceivedCommand:
    platform: str = ""
    bot_instance: str = ""
    platform_msg_id: str = ""
    resolved_target: str = ""
    processing_state: str = "pending"    # pending|processing|done|error
    received_at: float = 0.0


# --- Registry ---

class SessionRegistry:
    """Thread-safe SQLite registry for multi-project session routing."""

    def __init__(self, db_path: str):
        self.db_path = db_path
        Path(db_path).parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(db_path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA foreign_keys=ON")
        self._init_tables()
        self._short_code_counter = self._load_max_short_code()
        logger.info("SessionRegistry initialized at %s", db_path)

    def _init_tables(self):
        with self._lock:
            c = self._conn
            c.executescript("""
                CREATE TABLE IF NOT EXISTS projects (
                    project_id   TEXT PRIMARY KEY,
                    display_name TEXT NOT NULL DEFAULT '',
                    repo_entry   TEXT NOT NULL DEFAULT '',
                    created_at   REAL NOT NULL DEFAULT 0
                );

                CREATE TABLE IF NOT EXISTS sessions (
                    session_id        TEXT PRIMARY KEY,
                    short_code        TEXT UNIQUE NOT NULL,
                    project_id        TEXT NOT NULL REFERENCES projects(project_id),
                    device_id         TEXT NOT NULL DEFAULT '',
                    agent_type        TEXT NOT NULL DEFAULT '',
                    native_session_id TEXT NOT NULL DEFAULT '',
                    working_dir       TEXT NOT NULL DEFAULT '',
                    title             TEXT NOT NULL DEFAULT '',
                    owner             TEXT NOT NULL DEFAULT '',
                    capabilities      TEXT NOT NULL DEFAULT '[]',
                    archived          INTEGER NOT NULL DEFAULT 0,
                    created_at        REAL NOT NULL DEFAULT 0,
                    updated_at        REAL NOT NULL DEFAULT 0
                );

                CREATE TABLE IF NOT EXISTS tasks (
                    task_id          TEXT PRIMARY KEY,
                    session_id       TEXT NOT NULL REFERENCES sessions(session_id),
                    status           TEXT NOT NULL DEFAULT 'queued',
                    progress_summary TEXT NOT NULL DEFAULT '',
                    pending_question TEXT NOT NULL DEFAULT '',
                    started_at       REAL NOT NULL DEFAULT 0,
                    updated_at       REAL NOT NULL DEFAULT 0,
                    ended_at         REAL NOT NULL DEFAULT 0
                );

                CREATE TABLE IF NOT EXISTS session_connections (
                    session_id         TEXT PRIMARY KEY REFERENCES sessions(session_id),
                    last_heartbeat     REAL NOT NULL DEFAULT 0,
                    connection_state   TEXT NOT NULL DEFAULT 'unknown',
                    adapter_instance   TEXT NOT NULL DEFAULT ''
                );

                CREATE TABLE IF NOT EXISTS message_mappings (
                    id               INTEGER PRIMARY KEY AUTOINCREMENT,
                    platform         TEXT NOT NULL,
                    bot_instance     TEXT NOT NULL,
                    chat_id          TEXT NOT NULL,
                    platform_msg_id  TEXT NOT NULL,
                    session_id       TEXT NOT NULL,
                    task_id          TEXT NOT NULL DEFAULT '',
                    created_at       REAL NOT NULL DEFAULT 0,
                    UNIQUE(platform, bot_instance, platform_msg_id)
                );

                CREATE TABLE IF NOT EXISTS user_bindings (
                    id           INTEGER PRIMARY KEY AUTOINCREMENT,
                    platform     TEXT NOT NULL,
                    bot_instance TEXT NOT NULL,
                    chat_id      TEXT NOT NULL,
                    user_id      TEXT NOT NULL,
                    session_id   TEXT NOT NULL,
                    bound_at     REAL NOT NULL DEFAULT 0,
                    UNIQUE(platform, bot_instance, chat_id, user_id)
                );

                CREATE TABLE IF NOT EXISTS received_commands (
                    id               INTEGER PRIMARY KEY AUTOINCREMENT,
                    platform         TEXT NOT NULL,
                    bot_instance     TEXT NOT NULL,
                    platform_msg_id  TEXT NOT NULL,
                    resolved_target  TEXT NOT NULL DEFAULT '',
                    processing_state TEXT NOT NULL DEFAULT 'pending',
                    received_at      REAL NOT NULL DEFAULT 0,
                    UNIQUE(platform, bot_instance, platform_msg_id)
                );
            """)
            c.commit()

    @_locked_read
    def _load_max_short_code(self) -> int:
        row = self._conn.execute(
            "SELECT MAX(CAST(SUBSTR(short_code, 2) AS INTEGER)) FROM sessions"
        ).fetchone()
        return (row[0] or 0) + 1

    def _next_short_code(self) -> str:
        # Optional engineering projections can add sessions from another
        # registry connection between ordinary legacy registrations.
        self._short_code_counter = max(self._short_code_counter, self._load_max_short_code())
        code = f"S{self._short_code_counter:02d}"
        self._short_code_counter += 1
        return code

    @staticmethod
    def _now() -> float:
        return datetime.now(timezone.utc).timestamp()

    # --- Project operations ---

    def register_project(self, project_id: str, display_name: str,
                         repo_entry: str = "") -> Project:
        with self._lock:
            now = self._now()
            self._conn.execute(
                """INSERT INTO projects (project_id, display_name, repo_entry, created_at)
                   VALUES (?, ?, ?, ?)
                   ON CONFLICT(project_id) DO UPDATE SET
                     display_name=excluded.display_name,
                     repo_entry=excluded.repo_entry""",
                (project_id, display_name, repo_entry, now),
            )
            self._conn.commit()
            return self.get_project(project_id)

    @_locked_read
    def get_project(self, project_id: str) -> Project | None:
        row = self._conn.execute(
            "SELECT * FROM projects WHERE project_id = ?", (project_id,)
        ).fetchone()
        if not row:
            return None
        return Project(row["project_id"], row["display_name"], row["repo_entry"])

    @_locked_read
    def list_projects(self) -> list[Project]:
        rows = self._conn.execute("SELECT * FROM projects ORDER BY display_name").fetchall()
        return [Project(r["project_id"], r["display_name"], r["repo_entry"]) for r in rows]

    # --- Session operations ---

    def register_session(
        self,
        project_id: str,
        device_id: str,
        agent_type: str,
        native_session_id: str,
        working_dir: str = "",
        title: str = "",
        owner: str = "",
        capabilities: list[str] | None = None,
    ) -> Session:
        with self._lock, self._conn:
            # Desktop and Bridge workers use independent connections. Reserve
            # the write transaction before looking up a session or short code.
            self._conn.execute("BEGIN IMMEDIATE")
            now = self._now()
            existing = self._conn.execute(
                """SELECT * FROM sessions
                   WHERE project_id=? AND device_id=? AND native_session_id=?""",
                (project_id, device_id, native_session_id),
            ).fetchone()

            caps_json = json.dumps(capabilities or [], ensure_ascii=False)

            if existing:
                self._conn.execute(
                    """UPDATE sessions SET
                         agent_type=?, working_dir=?, title=?, owner=?,
                         capabilities=?, updated_at=?, archived=0
                       WHERE session_id=?""",
                    (agent_type, working_dir, title, owner, caps_json, now, existing["session_id"]),
                )
                return self.get_session(existing["session_id"])

            session_id = f"ses_{int(now*1000)}_{device_id[:8]}_{uuid.uuid4().hex[:16]}"
            short_code = self._next_short_code()

            self._conn.execute(
                """INSERT INTO sessions
                   (session_id, short_code, project_id, device_id, agent_type,
                    native_session_id, working_dir, title, owner, capabilities,
                    archived, created_at, updated_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?)""",
                (session_id, short_code, project_id, device_id, agent_type,
                 native_session_id, working_dir, title, owner, caps_json, now, now),
            )
            self._conn.execute(
                """INSERT INTO session_connections
                   (session_id, last_heartbeat, connection_state, adapter_instance)
                   VALUES (?, ?, 'unknown', '')""",
                (session_id, now),
            )
            logger.info("Registered session %s (%s) for project %s", short_code, session_id, project_id)
            return self.get_session(session_id)

    def set_native_session_id(self, session_id: str, native_session_id: str) -> None:
        """Attach the agent conversation to the existing logical session, without registering another."""
        if not native_session_id:
            raise ValueError("native_session_id must not be empty")
        with self._lock, self._conn:
            self._conn.execute("BEGIN IMMEDIATE")
            row = self._conn.execute(
                "SELECT native_session_id FROM sessions WHERE session_id=?", (session_id,)
            ).fetchone()
            if row is None:
                raise ValueError("Session does not exist")
            if row["native_session_id"] and row["native_session_id"] != native_session_id:
                raise ValueError("Session already belongs to a different agent conversation")
            self._conn.execute(
                "UPDATE sessions SET native_session_id=?, updated_at=? WHERE session_id=?",
                (native_session_id, self._now(), session_id),
            )

    def _engineering_schema(self):
        """Lazy optional projection metadata, within the caller's transaction."""
        self._conn.execute("""CREATE TABLE IF NOT EXISTS schema_migrations (
            component TEXT NOT NULL,version INTEGER NOT NULL,applied_at REAL NOT NULL,
            PRIMARY KEY(component,version))""")
        version = self._conn.execute("SELECT MAX(version) FROM schema_migrations WHERE component='engineering_projection'").fetchone()[0]
        if version is not None and (type(version) is not int or version != 1):
            raise ValueError("Unsupported engineering projection schema")
        self._conn.execute("""CREATE TABLE IF NOT EXISTS engineering_session_bindings (
            source_turn_id TEXT PRIMARY KEY,conversation_id TEXT NOT NULL,target_session_id TEXT NOT NULL,
            actor_id TEXT NOT NULL,session_id TEXT NOT NULL UNIQUE REFERENCES sessions(session_id))""")
        self._conn.execute("""CREATE TABLE IF NOT EXISTS engineering_task_projections (
            task_id TEXT PRIMARY KEY REFERENCES tasks(task_id),revision INTEGER NOT NULL,payload_hash TEXT NOT NULL)""")
        self._conn.execute("INSERT OR IGNORE INTO schema_migrations VALUES ('engineering_projection',1,?)", (self._now(),))

    def ensure_engineering_session(self, source_turn_id: str, cid: str,
                                   target_session_id: str, actor_id: str) -> Session:
        """Create one fresh Codex thread slot per source turn, never inherit a thread."""
        for value in (source_turn_id, cid, target_session_id, actor_id):
            if not isinstance(value, str) or not value.strip() or len(value) > 512 or any(ord(c) < 32 for c in value):
                raise ValueError("Invalid engineering session identity")
        with self._lock, self._conn:
            self._conn.execute("BEGIN IMMEDIATE")
            self._engineering_schema()
            existing = self._conn.execute("SELECT * FROM engineering_session_bindings WHERE source_turn_id=?", (source_turn_id,)).fetchone()
            if existing:
                if (existing["conversation_id"], existing["target_session_id"], existing["actor_id"]) != (cid, target_session_id, actor_id):
                    raise ValueError("Engineering session binding conflict")
                return self.get_session(existing["session_id"])
            target = self.get_session(target_session_id)
            if (target is None or target.archived or target.agent_type != "codex"
                    or target.device_id.startswith("personal-") or not Path(target.working_dir).is_absolute()):
                raise ValueError("Invalid engineering target session")
            fingerprint = hashlib.sha256((cid + "\0" + source_turn_id).encode()).hexdigest()[:32]
            session_id, device = "engses_" + fingerprint, "engineering:" + fingerprint
            now = self._now()
            # The DB write lock makes this allocation safe across registry instances.
            self._short_code_counter = max(self._short_code_counter, self._load_max_short_code())
            short_code = self._next_short_code()
            self._conn.execute("""INSERT INTO sessions
                (session_id,short_code,project_id,device_id,agent_type,native_session_id,working_dir,title,owner,capabilities,created_at,updated_at)
                VALUES (?,?,?,?,?,'',?,?,?,?,?,?)""", (session_id, short_code, target.project_id, device, "codex",
                    target.working_dir, "工程任务", actor_id, target.capabilities, now, now))
            self._conn.execute("INSERT INTO engineering_session_bindings VALUES (?,?,?,?,?)",
                               (source_turn_id, cid, target_session_id, actor_id, session_id))
            return self.get_session(session_id)

    def project_engineering_task(self, task_id: str, session_id: str, *, status: str,
                                 revision: int, progress_summary: str = "",
                                 started_at: float = 0, ended_at: float = 0) -> Task:
        """Idempotent compatibility projection; it never starts an execution."""
        if (not isinstance(task_id, str) or not task_id.startswith("job_")
                or type(revision) is not int or revision < 1
                or status not in {"queued", "running", "waiting_input", "succeeded", "failed", "cancelled"}):
            raise ValueError("Invalid engineering task projection")
        payload = json.dumps([session_id, status, progress_summary, started_at, ended_at], ensure_ascii=False, allow_nan=False)
        digest = hashlib.sha256(payload.encode()).hexdigest()
        with self._lock, self._conn:
            self._conn.execute("BEGIN IMMEDIATE")
            self._engineering_schema()
            session = self.get_session(session_id)
            if session is None:
                raise ValueError("Engineering session does not exist")
            prior = self.get_task(task_id)
            projection = self._conn.execute("SELECT * FROM engineering_task_projections WHERE task_id=?", (task_id,)).fetchone()
            if prior:
                if prior.session_id != session_id or projection is None:
                    raise ValueError("Engineering task collides with an existing task")
                if revision < projection["revision"]:
                    return prior
                if revision == projection["revision"]:
                    if digest != projection["payload_hash"]:
                        raise ValueError("Engineering projection revision conflicts")
                    return prior
                if prior.status in {"succeeded", "failed", "cancelled"} and status != prior.status:
                    raise ValueError("Terminal engineering projection cannot regress")
            now = self._now()
            self._conn.execute("""INSERT INTO tasks
                (task_id,session_id,status,progress_summary,pending_question,started_at,updated_at,ended_at)
                VALUES (?,?,?,?,'',?,?,?) ON CONFLICT(task_id) DO UPDATE SET
                    status=excluded.status,progress_summary=excluded.progress_summary,
                    started_at=excluded.started_at,updated_at=excluded.updated_at,ended_at=excluded.ended_at""",
                (task_id, session_id, status, progress_summary, started_at, now, ended_at))
            self._conn.execute("""INSERT INTO engineering_task_projections VALUES (?,?,?)
                ON CONFLICT(task_id) DO UPDATE SET revision=excluded.revision,payload_hash=excluded.payload_hash""", (task_id, revision, digest))
            return self.get_task(task_id)

    @_locked_read
    def get_session(self, session_id: str) -> Session | None:
        row = self._conn.execute(
            "SELECT * FROM sessions WHERE session_id = ?", (session_id,)
        ).fetchone()
        if not row:
            return None
        return self._row_to_session(row)

    @_locked_read
    def get_session_by_short_code(self, short_code: str) -> Session | None:
        row = self._conn.execute(
            "SELECT * FROM sessions WHERE short_code = ?", (short_code,)
        ).fetchone()
        if not row:
            return None
        return self._row_to_session(row)

    @_locked_read
    def list_sessions(self, include_archived: bool = False) -> list[Session]:
        if include_archived:
            rows = self._conn.execute("SELECT * FROM sessions ORDER BY short_code").fetchall()
        else:
            rows = self._conn.execute(
                "SELECT * FROM sessions WHERE archived=0 ORDER BY short_code"
            ).fetchall()
        return [self._row_to_session(r) for r in rows]

    def archive_session(self, session_id: str) -> bool:
        with self._lock:
            cur = self._conn.execute(
                "UPDATE sessions SET archived=1, updated_at=? WHERE session_id=?",
                (self._now(), session_id),
            )
            self._conn.commit()
            return cur.rowcount > 0

    def _row_to_session(self, row: sqlite3.Row) -> Session:
        return Session(
            session_id=row["session_id"],
            short_code=row["short_code"],
            project_id=row["project_id"],
            device_id=row["device_id"],
            agent_type=row["agent_type"],
            native_session_id=row["native_session_id"],
            working_dir=row["working_dir"],
            title=row["title"],
            owner=row["owner"],
            capabilities=row["capabilities"],
            archived=bool(row["archived"]),
            created_at=row["created_at"],
            updated_at=row["updated_at"],
        )

    def get_session_capabilities(self, session: Session) -> list[str]:
        try:
            return json.loads(session.capabilities) if session.capabilities else []
        except (json.JSONDecodeError, TypeError):
            return []

    # --- Task operations ---

    def create_task(self, session_id: str, task_id: str = "") -> Task:
        with self._lock:
            now = self._now()
            if not task_id:
                task_id = f"tsk_{uuid.uuid4().hex}"
            self._conn.execute(
                """INSERT INTO tasks
                   (task_id, session_id, status, progress_summary, pending_question,
                    started_at, updated_at, ended_at)
                   VALUES (?, ?, 'queued', '', '', ?, ?, 0)""",
                (task_id, session_id, now, now),
            )
            self._conn.commit()
            return self.get_task(task_id)

    @_locked_read
    def get_task(self, task_id: str) -> Task | None:
        row = self._conn.execute("SELECT * FROM tasks WHERE task_id=?", (task_id,)).fetchone()
        if not row:
            return None
        return self._row_to_task(row)

    @_locked_read
    def get_active_task_for_session(self, session_id: str) -> Task | None:
        row = self._conn.execute(
            """SELECT * FROM tasks
               WHERE session_id=? AND status IN ('queued','running','waiting_input')
               ORDER BY updated_at DESC LIMIT 1""",
            (session_id,),
        ).fetchone()
        if not row:
            return None
        return self._row_to_task(row)

    @_locked_read
    def get_latest_task_for_session(self, session_id: str) -> Task | None:
        row = self._conn.execute(
            "SELECT * FROM tasks WHERE session_id=? ORDER BY updated_at DESC LIMIT 1",
            (session_id,),
        ).fetchone()
        if not row:
            return None
        return self._row_to_task(row)

    @_locked_read
    def list_active_tasks(self) -> list[Task]:
        rows = self._conn.execute(
            """SELECT * FROM tasks
               WHERE status IN ('queued','running','waiting_input')
               ORDER BY updated_at DESC"""
        ).fetchall()
        return [self._row_to_task(r) for r in rows]

    def update_task(self, task_id: str, **kwargs) -> bool:
        with self._lock:
            allowed = {"status", "progress_summary", "pending_question", "ended_at"}
            sets = []
            vals = []
            for k, v in kwargs.items():
                if k in allowed:
                    sets.append(f"{k}=?")
                    vals.append(v)
            if not sets:
                return False
            sets.append("updated_at=?")
            vals.append(self._now())
            vals.append(task_id)
            cur = self._conn.execute(
                f"UPDATE tasks SET {', '.join(sets)} WHERE task_id=?", vals
            )
            self._conn.commit()
            return cur.rowcount > 0

    def _row_to_task(self, row: sqlite3.Row) -> Task:
        return Task(
            task_id=row["task_id"],
            session_id=row["session_id"],
            status=row["status"],
            progress_summary=row["progress_summary"],
            pending_question=row["pending_question"],
            started_at=row["started_at"],
            updated_at=row["updated_at"],
            ended_at=row["ended_at"],
        )

    # --- Connection / heartbeat ---

    def update_heartbeat(self, session_id: str, adapter_instance: str = "") -> None:
        with self._lock:
            now = self._now()
            self._conn.execute(
                """INSERT INTO session_connections (session_id, last_heartbeat, connection_state, adapter_instance)
                   VALUES (?, ?, 'online', ?)
                   ON CONFLICT(session_id) DO UPDATE SET
                     last_heartbeat=excluded.last_heartbeat,
                     connection_state='online',
                     adapter_instance=excluded.adapter_instance""",
                (session_id, now, adapter_instance),
            )
            self._conn.commit()

    @_locked_read
    def get_connection(self, session_id: str) -> SessionConnection:
        row = self._conn.execute(
            "SELECT * FROM session_connections WHERE session_id=?", (session_id,)
        ).fetchone()
        if not row:
            return SessionConnection(session_id=session_id)
        return SessionConnection(
            session_id=row["session_id"],
            last_heartbeat=row["last_heartbeat"],
            connection_state=row["connection_state"],
            adapter_instance=row["adapter_instance"],
        )

    def check_connections(self, timeout_seconds: int) -> None:
        """Mark sessions as offline if heartbeat exceeded timeout."""
        with self._lock:
            now = self._now()
            cutoff = now - timeout_seconds
            self._conn.execute(
                """UPDATE session_connections
                   SET connection_state='offline'
                   WHERE last_heartbeat < ? AND connection_state='online'""",
                (cutoff,),
            )
            self._conn.commit()

    @_locked_read
    def get_effective_connection_state(self, session_id: str, timeout_seconds: int) -> str:
        conn = self.get_connection(session_id)
        if conn.connection_state == "offline":
            return "offline"
        if conn.connection_state == "online":
            if self._now() - conn.last_heartbeat > timeout_seconds:
                return "unknown"
            return "online"
        return "unknown"

    # --- Message mapping ---

    def record_message_mapping(
        self, platform: str, bot_instance: str, chat_id: str,
        platform_msg_id: str, session_id: str, task_id: str = "",
    ) -> None:
        with self._lock:
            self._conn.execute(
                """INSERT OR IGNORE INTO message_mappings
                   (platform, bot_instance, chat_id, platform_msg_id, session_id, task_id, created_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?)""",
                (platform, bot_instance, chat_id, platform_msg_id,
                 session_id, task_id, self._now()),
            )
            self._conn.commit()

    @_locked_read
    def get_session_by_message(self, platform: str, bot_instance: str,
                                platform_msg_id: str) -> str:
        row = self._conn.execute(
            """SELECT session_id FROM message_mappings
               WHERE platform=? AND bot_instance=? AND platform_msg_id=?""",
            (platform, bot_instance, platform_msg_id),
        ).fetchone()
        return row["session_id"] if row else ""

    # --- User binding ---

    def set_user_binding(self, platform: str, bot_instance: str,
                         chat_id: str, user_id: str, session_id: str) -> None:
        with self._lock:
            self._conn.execute(
                """INSERT INTO user_bindings
                   (platform, bot_instance, chat_id, user_id, session_id, bound_at)
                   VALUES (?, ?, ?, ?, ?, ?)
                   ON CONFLICT(platform, bot_instance, chat_id, user_id)
                   DO UPDATE SET session_id=excluded.session_id, bound_at=excluded.bound_at""",
                (platform, bot_instance, chat_id, user_id, session_id, self._now()),
            )
            self._conn.commit()

    @_locked_read
    def get_user_binding(self, platform: str, bot_instance: str,
                         chat_id: str, user_id: str) -> str:
        row = self._conn.execute(
            """SELECT session_id FROM user_bindings
               WHERE platform=? AND bot_instance=? AND chat_id=? AND user_id=?""",
            (platform, bot_instance, chat_id, user_id),
        ).fetchone()
        return row["session_id"] if row else ""

    def clear_user_binding(self, platform: str, bot_instance: str,
                           chat_id: str, user_id: str) -> bool:
        with self._lock:
            cur = self._conn.execute(
                """DELETE FROM user_bindings
                   WHERE platform=? AND bot_instance=? AND chat_id=? AND user_id=?""",
                (platform, bot_instance, chat_id, user_id),
            )
            self._conn.commit()
            return cur.rowcount > 0

    # --- Dedup ---

    def is_command_seen(self, platform: str, bot_instance: str,
                        platform_msg_id: str) -> bool:
        with self._lock:
            cur = self._conn.execute(
                """SELECT 1 FROM received_commands
                   WHERE platform=? AND bot_instance=? AND platform_msg_id=?""",
                (platform, bot_instance, platform_msg_id),
            )
            return cur.fetchone() is not None

    def record_command(self, platform: str, bot_instance: str,
                       platform_msg_id: str, resolved_target: str = "") -> None:
        with self._lock:
            self._conn.execute(
                """INSERT OR IGNORE INTO received_commands
                   (platform, bot_instance, platform_msg_id, resolved_target,
                    processing_state, received_at)
                   VALUES (?, ?, ?, ?, 'pending', ?)""",
                (platform, bot_instance, platform_msg_id, resolved_target, self._now()),
            )
            self._conn.commit()

    def update_command_state(self, platform: str, bot_instance: str,
                             platform_msg_id: str, state: str) -> None:
        with self._lock:
            self._conn.execute(
                """UPDATE received_commands SET processing_state=?
                   WHERE platform=? AND bot_instance=? AND platform_msg_id=?""",
                (state, platform, bot_instance, platform_msg_id),
            )
            self._conn.commit()

    def close(self):
        with self._lock:
            self._conn.close()
