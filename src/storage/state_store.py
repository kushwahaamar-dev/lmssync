"""SQLite-based persistent state store with connection reuse and batch writes."""

import logging
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterable, Optional

from .models import SyncState

logger = logging.getLogger(__name__)


def _utc_now() -> datetime:
    """Return current UTC timestamp (naive, matching existing schema/tests)."""
    return datetime.now(timezone.utc).replace(tzinfo=None)


class StateStoreError(Exception):
    """Raised when state store operations fail."""


class StateStore:
    """SQLite-based persistent state store with persistent WAL connection."""

    SCHEMA_VERSION = 1

    _SELECT_COLS = (
        "canvas_course_id, canvas_assignment_id, outlook_task_id, "
        "last_seen_submission_state, last_seen_due_date, last_seen_title, "
        "last_synced_at, is_archived, created_at"
    )

    CREATE_TABLE_SQL = """
        CREATE TABLE IF NOT EXISTS sync_state (
            canvas_course_id INTEGER NOT NULL,
            canvas_assignment_id INTEGER NOT NULL,
            outlook_task_id TEXT,
            last_seen_submission_state TEXT DEFAULT 'not_submitted',
            last_seen_due_date TEXT,
            last_seen_title TEXT,
            last_synced_at TEXT,
            is_archived INTEGER DEFAULT 0,
            created_at TEXT,
            PRIMARY KEY (canvas_course_id, canvas_assignment_id)
        )
    """

    CREATE_INDEXES_SQL = (
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_outlook_task_id "
        "ON sync_state(outlook_task_id) WHERE outlook_task_id IS NOT NULL",
        "CREATE INDEX IF NOT EXISTS idx_is_archived ON sync_state(is_archived)",
    )

    CREATE_METADATA_TABLE_SQL = """
        CREATE TABLE IF NOT EXISTS _metadata (
            key TEXT PRIMARY KEY,
            value TEXT
        )
    """

    _UPSERT_SQL = """
        INSERT INTO sync_state (
            canvas_course_id, canvas_assignment_id, outlook_task_id,
            last_seen_submission_state, last_seen_due_date, last_seen_title,
            last_synced_at, is_archived, created_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(canvas_course_id, canvas_assignment_id) DO UPDATE SET
            outlook_task_id = excluded.outlook_task_id,
            last_seen_submission_state = excluded.last_seen_submission_state,
            last_seen_due_date = excluded.last_seen_due_date,
            last_seen_title = excluded.last_seen_title,
            last_synced_at = excluded.last_synced_at,
            is_archived = excluded.is_archived,
            created_at = COALESCE(sync_state.created_at, excluded.created_at)
    """

    def __init__(self, database_path: Path):
        self.database_path = Path(database_path)
        self.database_path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = self._open_connection()
        self._initialize_database()
        logger.info(f"State store initialized at {self.database_path}")

    def _open_connection(self) -> sqlite3.Connection:
        conn = sqlite3.connect(
            self.database_path,
            timeout=30.0,
            isolation_level="DEFERRED",
        )
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute("PRAGMA foreign_keys=ON")
        return conn

    def _initialize_database(self) -> None:
        cur = self._conn.cursor()
        cur.execute(self.CREATE_METADATA_TABLE_SQL)
        cur.execute("SELECT value FROM _metadata WHERE key = 'schema_version'")
        row = cur.fetchone()
        current_version = int(row[0]) if row else 0
        if current_version < self.SCHEMA_VERSION:
            cur.execute(
                "INSERT OR REPLACE INTO _metadata (key, value) VALUES (?, ?)",
                ("schema_version", str(self.SCHEMA_VERSION)),
            )
        cur.execute(self.CREATE_TABLE_SQL)
        for index_sql in self.CREATE_INDEXES_SQL:
            cur.execute(index_sql)
        self._conn.commit()

    def get(self, course_id: int, assignment_id: int) -> Optional[SyncState]:
        row = self._conn.execute(
            f"SELECT {self._SELECT_COLS} FROM sync_state "
            "WHERE canvas_course_id = ? AND canvas_assignment_id = ?",
            (course_id, assignment_id),
        ).fetchone()
        return SyncState.from_row(row) if row else None

    def get_by_outlook_task_id(self, task_id: str) -> Optional[SyncState]:
        row = self._conn.execute(
            f"SELECT {self._SELECT_COLS} FROM sync_state WHERE outlook_task_id = ?",
            (task_id,),
        ).fetchone()
        return SyncState.from_row(row) if row else None

    def get_all(self, include_archived: bool = False) -> list[SyncState]:
        where = "" if include_archived else "WHERE is_archived = 0 "
        rows = self._conn.execute(
            f"SELECT {self._SELECT_COLS} FROM sync_state "
            f"{where}ORDER BY canvas_course_id, canvas_assignment_id"
        ).fetchall()
        return [SyncState.from_row(row) for row in rows]

    def get_all_map(self, include_archived: bool = False) -> dict[tuple[int, int], SyncState]:
        """Load all sync states indexed by (canvas_course_id, canvas_assignment_id)."""
        return {state.unique_key: state for state in self.get_all(include_archived=include_archived)}

    @staticmethod
    def _stamp_state(state: SyncState, now: datetime) -> SyncState:
        return SyncState(
            canvas_course_id=state.canvas_course_id,
            canvas_assignment_id=state.canvas_assignment_id,
            outlook_task_id=state.outlook_task_id,
            last_seen_submission_state=state.last_seen_submission_state,
            last_seen_due_date=state.last_seen_due_date,
            last_seen_title=state.last_seen_title,
            last_synced_at=now,
            is_archived=state.is_archived,
            created_at=state.created_at or now,
        )

    @staticmethod
    def _to_row_params(state: SyncState) -> tuple:
        return (
            state.canvas_course_id,
            state.canvas_assignment_id,
            state.outlook_task_id,
            state.last_seen_submission_state,
            state.last_seen_due_date,
            state.last_seen_title,
            state.last_synced_at.isoformat() if state.last_synced_at else None,
            1 if state.is_archived else 0,
            state.created_at.isoformat() if state.created_at else None,
        )

    def save(self, state: SyncState) -> SyncState:
        stamped = self._stamp_state(state, _utc_now())
        self._conn.execute(self._UPSERT_SQL, self._to_row_params(stamped))
        self._conn.commit()
        return stamped

    def save_many(self, states: Iterable[SyncState]) -> list[SyncState]:
        """Upsert multiple SyncState records in a single SQLite transaction."""
        now = _utc_now()
        stamped = [self._stamp_state(s, now) for s in states]
        if not stamped:
            return []
        self._conn.executemany(
            self._UPSERT_SQL,
            [self._to_row_params(s) for s in stamped],
        )
        self._conn.commit()
        return stamped

    def archive(self, course_id: int, assignment_id: int) -> bool:
        cur = self._conn.execute(
            "UPDATE sync_state SET is_archived = 1, last_synced_at = ? "
            "WHERE canvas_course_id = ? AND canvas_assignment_id = ?",
            (_utc_now().isoformat(), course_id, assignment_id),
        )
        self._conn.commit()
        return cur.rowcount > 0

    def archive_many(self, keys: Iterable[tuple[int, int]]) -> int:
        """Archive multiple assignments in a single SQLite transaction."""
        key_list = list(keys)
        if not key_list:
            return 0
        now_iso = _utc_now().isoformat()
        cur = self._conn.executemany(
            "UPDATE sync_state SET is_archived = 1, last_synced_at = ? "
            "WHERE canvas_course_id = ? AND canvas_assignment_id = ? AND is_archived = 0",
            [(now_iso, cid, aid) for cid, aid in key_list],
        )
        self._conn.commit()
        return cur.rowcount

    def get_synced_assignment_keys(self) -> set[tuple[int, int]]:
        rows = self._conn.execute(
            "SELECT canvas_course_id, canvas_assignment_id FROM sync_state "
            "WHERE outlook_task_id IS NOT NULL AND is_archived = 0"
        ).fetchall()
        return {(row[0], row[1]) for row in rows}

    def count(self, include_archived: bool = False) -> int:
        sql = (
            "SELECT COUNT(*) FROM sync_state"
            if include_archived
            else "SELECT COUNT(*) FROM sync_state WHERE is_archived = 0"
        )
        return self._conn.execute(sql).fetchone()[0]

    def clear(self) -> None:
        self._conn.execute("DELETE FROM sync_state")
        self._conn.commit()
        logger.warning("All sync state cleared")

    def close(self) -> None:
        if getattr(self, "_conn", None) is not None:
            self._conn.close()
            self._conn = None

    def __enter__(self) -> "StateStore":
        return self

    def __exit__(self, exc_type, exc_val, exc_tb) -> None:
        self.close()

    def __del__(self) -> None:
        try:
            self.close()
        except Exception:
            pass
