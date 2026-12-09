"""Eventos ya vistos. Un reinicio no los vuelve a ejecutar."""

from __future__ import annotations

import sqlite3
from datetime import UTC, datetime
from pathlib import Path

_SCHEMA = """
CREATE TABLE IF NOT EXISTS bridge_cursors (
    adapter TEXT PRIMARY KEY,
    cursor_value TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS processed_events (
    adapter TEXT NOT NULL,
    event_id TEXT NOT NULL,
    processed_at TEXT NOT NULL,
    PRIMARY KEY (adapter, event_id)
);
"""


class SQLiteInboxStore:
    """WAL y claves foráneas, en ``messaging.sqlite3``."""

    def __init__(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        self.path = path
        self._conn = sqlite3.connect(path, check_same_thread=False)
        self._conn.isolation_level = None
        self._conn.execute("PRAGMA journal_mode = WAL")
        self._conn.execute("PRAGMA foreign_keys = ON")
        self._conn.executescript(_SCHEMA)

    def close(self) -> None:
        self._conn.close()

    def get_cursor(self, adapter: str) -> str | None:
        row = self._conn.execute(
            "SELECT cursor_value FROM bridge_cursors WHERE adapter = ?",
            (adapter,),
        ).fetchone()
        if row is None:
            return None
        return str(row[0])

    def set_cursor(self, adapter: str, value: str, updated_at: datetime | None = None) -> None:
        stamp = _stamp(updated_at or datetime.now(UTC))
        self._write(
            """
            INSERT INTO bridge_cursors (adapter, cursor_value, updated_at)
            VALUES (?, ?, ?)
            ON CONFLICT(adapter) DO UPDATE SET
                cursor_value = excluded.cursor_value,
                updated_at = excluded.updated_at
            """,
            (adapter, value, stamp),
        )

    def is_processed(self, adapter: str, event_id: str) -> bool:
        row = self._conn.execute(
            "SELECT 1 FROM processed_events WHERE adapter = ? AND event_id = ?",
            (adapter, event_id),
        ).fetchone()
        return row is not None

    def mark_processed(
        self,
        adapter: str,
        event_id: str,
        processed_at: datetime | None = None,
    ) -> None:
        stamp = _stamp(processed_at or datetime.now(UTC))
        self._write(
            """
            INSERT INTO processed_events (adapter, event_id, processed_at)
            VALUES (?, ?, ?)
            ON CONFLICT(adapter, event_id) DO NOTHING
            """,
            (adapter, event_id, stamp),
        )

    def _write(self, sql: str, params: tuple[object, ...]) -> None:
        self._conn.execute("BEGIN IMMEDIATE")
        try:
            self._conn.execute(sql, params)
        except sqlite3.Error:
            self._conn.execute("ROLLBACK")
            raise
        else:
            self._conn.execute("COMMIT")


def _stamp(value: datetime) -> str:
    moment = value if value.tzinfo is not None else value.replace(tzinfo=UTC)
    return moment.astimezone(UTC).isoformat(timespec="seconds")
