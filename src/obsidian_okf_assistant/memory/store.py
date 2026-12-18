"""SQLite durable: pasajes, FTS5 BM25 y ledger append-only."""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
from collections.abc import Callable, Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TypeVar

from obsidian_okf_assistant.memory.errors import (
    LedgerIntegrityError,
    MemoryError,
    MemoryPersistenceError,
)
from obsidian_okf_assistant.memory.models import (
    EvidenceRef,
    Namespace,
    OperationalEvent,
    OperationalEventType,
    SemanticCategory,
    SemanticRecord,
    StoredPassage,
)
from obsidian_okf_assistant.memory.redaction import redact_and_truncate

_GENESIS = "0" * 64
_NAMESPACES = frozenset({"vault", "session"})
_T = TypeVar("_T")

_SCHEMA = """
CREATE TABLE IF NOT EXISTS vault_files (
    namespace TEXT NOT NULL CHECK (namespace IN ('vault', 'session')),
    source_path TEXT NOT NULL,
    concept_id TEXT NOT NULL,
    scope TEXT NOT NULL,
    content_hash TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (namespace, source_path)
);
CREATE TABLE IF NOT EXISTS passages (
    id INTEGER PRIMARY KEY,
    passage_id TEXT NOT NULL UNIQUE,
    namespace TEXT NOT NULL CHECK (namespace IN ('vault', 'session')),
    scope TEXT NOT NULL,
    source_path TEXT NOT NULL,
    concept_id TEXT NOT NULL,
    chunk_id TEXT NOT NULL,
    text TEXT NOT NULL,
    content_hash TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS semantic_facts (
    fact_id TEXT NOT NULL,
    namespace TEXT NOT NULL CHECK (namespace IN ('vault', 'session')),
    scope TEXT NOT NULL,
    category TEXT NOT NULL,
    text TEXT NOT NULL,
    evidence_json TEXT NOT NULL,
    source_path TEXT,
    created_at TEXT NOT NULL,
    relation TEXT,
    head_entity TEXT,
    tail_entity TEXT,
    is_rejection INTEGER NOT NULL DEFAULT 0,
    ttl_seconds INTEGER,
    is_invalidated INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (namespace, fact_id)
);
CREATE TABLE IF NOT EXISTS ledger_events (
    id INTEGER PRIMARY KEY,
    namespace TEXT NOT NULL CHECK (namespace IN ('vault', 'session')),
    event_type TEXT NOT NULL,
    text TEXT NOT NULL,
    created_at TEXT NOT NULL,
    ttl_seconds INTEGER,
    prev_hash TEXT NOT NULL,
    entry_hash TEXT NOT NULL
);
CREATE TRIGGER IF NOT EXISTS ledger_events_no_update
BEFORE UPDATE ON ledger_events
BEGIN
    SELECT RAISE(ABORT, 'ledger append-only');
END;
CREATE TRIGGER IF NOT EXISTS ledger_events_no_delete
BEFORE DELETE ON ledger_events
BEGIN
    SELECT RAISE(ABORT, 'ledger append-only');
END;
"""


class SQLiteMemoryStore:
    """Una base por proceso. WAL, FTS5 y ledger en la misma conexión."""

    def __init__(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        self.path = path
        self._conn = sqlite3.connect(path, check_same_thread=False)
        self._conn.isolation_level = None
        self._conn.execute("PRAGMA journal_mode = WAL")
        self._conn.execute("PRAGMA foreign_keys = ON")
        self._conn.executescript(_SCHEMA)
        self._conn.execute(
            """
            CREATE VIRTUAL TABLE IF NOT EXISTS fts_passages USING fts5(
                text,
                content='passages',
                content_rowid='id',
                tokenize='unicode61'
            )
            """
        )

    def close(self) -> None:
        self._conn.close()

    def upsert_vault_file(
        self,
        *,
        namespace: Namespace,
        source_path: str,
        concept_id: str,
        scope: str,
        content_hash: str,
        updated_at: datetime,
    ) -> None:
        _require_namespace(namespace)
        stamp = _stamp(updated_at)
        self._persist(
            lambda: self._conn.execute(
                """
                INSERT INTO vault_files (
                    namespace, source_path, concept_id, scope, content_hash, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT (namespace, source_path) DO UPDATE SET
                    concept_id = excluded.concept_id,
                    scope = excluded.scope,
                    content_hash = excluded.content_hash,
                    updated_at = excluded.updated_at
                """,
                (namespace, source_path, concept_id, scope, content_hash, stamp),
            )
        )

    def upsert_passage(self, passage: StoredPassage) -> StoredPassage:
        _require_namespace(passage.namespace)
        redacted = redact_and_truncate(passage.text)
        content_hash = hashlib.sha256(redacted.text.encode("utf-8")).hexdigest()
        stored = passage.model_copy(update={"text": redacted.text, "content_hash": content_hash})

        def write() -> None:
            found = self._conn.execute(
                "SELECT id, text FROM passages WHERE passage_id = ?",
                (stored.passage_id,),
            ).fetchone()
            if found is None:
                cursor = self._conn.execute(
                    """
                    INSERT INTO passages (
                        passage_id, namespace, scope, source_path, concept_id,
                        chunk_id, text, content_hash, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        stored.passage_id,
                        stored.namespace,
                        stored.scope,
                        stored.source_path,
                        stored.concept_id,
                        stored.chunk_id,
                        stored.text,
                        stored.content_hash,
                        stored.created_at,
                    ),
                )
                self._conn.execute(
                    "INSERT INTO fts_passages(rowid, text) VALUES (?, ?)",
                    (cursor.lastrowid, stored.text),
                )
                return
            row_id = int(found[0])
            old_text = str(found[1])
            self._conn.execute(
                "INSERT INTO fts_passages(fts_passages, rowid, text) VALUES ('delete', ?, ?)",
                (row_id, old_text),
            )
            self._conn.execute(
                """
                UPDATE passages
                SET namespace = ?, scope = ?, source_path = ?, concept_id = ?,
                    chunk_id = ?, text = ?, content_hash = ?, created_at = ?
                WHERE id = ?
                """,
                (
                    stored.namespace,
                    stored.scope,
                    stored.source_path,
                    stored.concept_id,
                    stored.chunk_id,
                    stored.text,
                    stored.content_hash,
                    stored.created_at,
                    row_id,
                ),
            )
            self._conn.execute(
                "INSERT INTO fts_passages(rowid, text) VALUES (?, ?)",
                (row_id, stored.text),
            )

        self._persist(write)
        return stored

    def delete_passages(self, namespace: Namespace, source_path: str) -> int:
        _require_namespace(namespace)
        rows = self._conn.execute(
            "SELECT id, text FROM passages WHERE namespace = ? AND source_path = ?",
            (namespace, source_path),
        ).fetchall()

        def write() -> None:
            for row in rows:
                self._conn.execute(
                    "INSERT INTO fts_passages(fts_passages, rowid, text) VALUES ('delete', ?, ?)",
                    (int(row[0]), str(row[1])),
                )
            self._conn.execute(
                "DELETE FROM passages WHERE namespace = ? AND source_path = ?",
                (namespace, source_path),
            )

        if rows:
            self._persist(write)
        return len(rows)

    def list_passages(
        self,
        namespace: Namespace,
        scope: str | None = None,
    ) -> tuple[StoredPassage, ...]:
        _require_namespace(namespace)
        if scope is None:
            rows = self._conn.execute(
                """
                SELECT passage_id, namespace, scope, source_path, concept_id,
                       chunk_id, text, content_hash, created_at
                FROM passages WHERE namespace = ? ORDER BY passage_id
                """,
                (namespace,),
            ).fetchall()
        else:
            rows = self._conn.execute(
                """
                SELECT passage_id, namespace, scope, source_path, concept_id,
                       chunk_id, text, content_hash, created_at
                FROM passages WHERE namespace = ? AND scope = ? ORDER BY passage_id
                """,
                (namespace, scope),
            ).fetchall()
        return tuple(_passage_from_row(row) for row in rows)

    def rename_session_scope(self, old_scope: str, new_scope: str) -> int:
        """Cambia el scope de la sesión. El ledger queda como está."""

        def write() -> int:
            passages = self._conn.execute(
                "SELECT COUNT(*) FROM passages WHERE namespace = 'session' AND scope = ?",
                (old_scope,),
            ).fetchone()
            facts = self._conn.execute(
                "SELECT COUNT(*) FROM semantic_facts WHERE namespace = 'session' AND scope = ?",
                (old_scope,),
            ).fetchone()
            self._conn.execute(
                "UPDATE passages SET scope = ? WHERE namespace = 'session' AND scope = ?",
                (new_scope, old_scope),
            )
            self._conn.execute(
                "UPDATE semantic_facts SET scope = ? WHERE namespace = 'session' AND scope = ?",
                (new_scope, old_scope),
            )
            return int(passages[0] if passages else 0) + int(facts[0] if facts else 0)

        return self._persist(write)

    def upsert_fact(self, record: SemanticRecord) -> SemanticRecord:
        _require_namespace(record.namespace)
        redacted = redact_and_truncate(record.text)
        stored = record.model_copy(update={"text": redacted.text})
        payload = json.dumps(
            [item.model_dump(mode="json") for item in stored.evidence],
            ensure_ascii=True,
        )
        self._persist(
            lambda: self._conn.execute(
                """
                INSERT INTO semantic_facts (
                    fact_id, namespace, scope, category, text, evidence_json,
                    source_path, created_at, relation, head_entity, tail_entity,
                    is_rejection, ttl_seconds, is_invalidated
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT (namespace, fact_id) DO UPDATE SET
                    scope = excluded.scope,
                    category = excluded.category,
                    text = excluded.text,
                    evidence_json = excluded.evidence_json,
                    source_path = excluded.source_path,
                    created_at = excluded.created_at,
                    relation = excluded.relation,
                    head_entity = excluded.head_entity,
                    tail_entity = excluded.tail_entity,
                    is_rejection = excluded.is_rejection,
                    ttl_seconds = excluded.ttl_seconds,
                    is_invalidated = excluded.is_invalidated
                """,
                (
                    stored.fact_id,
                    stored.namespace,
                    stored.scope,
                    stored.category.value,
                    stored.text,
                    payload,
                    stored.source_path,
                    stored.created_at,
                    stored.relation,
                    stored.head_entity,
                    stored.tail_entity,
                    int(stored.is_rejection),
                    stored.ttl_seconds,
                    int(stored.is_invalidated),
                ),
            )
        )
        return stored

    def list_facts(self, namespace: Namespace) -> tuple[SemanticRecord, ...]:
        _require_namespace(namespace)
        rows = self._conn.execute(
            """
            SELECT fact_id, namespace, scope, category, text, evidence_json,
                   source_path, created_at, relation, head_entity, tail_entity,
                   is_rejection, ttl_seconds, is_invalidated
            FROM semantic_facts WHERE namespace = ? ORDER BY fact_id
            """,
            (namespace,),
        ).fetchall()
        return tuple(_fact_from_row(row) for row in rows)

    def append_event(
        self,
        *,
        namespace: Namespace,
        event_type: OperationalEventType,
        text: str,
        created_at: datetime,
        ttl_seconds: int | None = None,
    ) -> OperationalEvent:
        _require_namespace(namespace)
        if not self.verify_ledger_integrity():
            raise LedgerIntegrityError("la cadena del ledger no verifica")
        redacted = redact_and_truncate(text)
        stamp = _stamp(created_at)
        prev_hash = self._last_hash()
        canonical = _canonical(namespace, event_type.value, redacted.text, stamp, ttl_seconds)
        entry_hash = _entry_hash(prev_hash, canonical)
        event = OperationalEvent(
            namespace=namespace,
            event_type=event_type,
            text=redacted.text,
            created_at=stamp,
            ttl_seconds=ttl_seconds,
            prev_hash=prev_hash,
            entry_hash=entry_hash,
        )

        def write() -> None:
            self._conn.execute(
                """
                INSERT INTO ledger_events (
                    namespace, event_type, text, created_at, ttl_seconds, prev_hash, entry_hash
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    event.namespace,
                    event.event_type.value,
                    event.text,
                    event.created_at,
                    event.ttl_seconds,
                    event.prev_hash,
                    event.entry_hash,
                ),
            )

        self._persist(write)
        return event

    def list_vault_files(self, namespace: Namespace) -> tuple[tuple[str, str, str, str, str], ...]:
        """Filas `(source_path, concept_id, scope, content_hash, updated_at)`."""
        _require_namespace(namespace)
        rows = self._conn.execute(
            """
            SELECT source_path, concept_id, scope, content_hash, updated_at
            FROM vault_files WHERE namespace = ? ORDER BY source_path
            """,
            (namespace,),
        ).fetchall()
        return tuple(
            (str(row[0]), str(row[1]), str(row[2]), str(row[3]), str(row[4])) for row in rows
        )

    def delete_vault_file(self, namespace: Namespace, source_path: str) -> None:
        _require_namespace(namespace)
        self._persist(
            lambda: self._conn.execute(
                "DELETE FROM vault_files WHERE namespace = ? AND source_path = ?",
                (namespace, source_path),
            )
        )

    def delete_facts_for_source(self, namespace: Namespace, source_path: str) -> int:
        _require_namespace(namespace)
        count_row = self._conn.execute(
            "SELECT COUNT(*) FROM semantic_facts WHERE namespace = ? AND source_path = ?",
            (namespace, source_path),
        ).fetchone()
        count = 0 if count_row is None else int(str(count_row[0]))

        def write() -> None:
            self._conn.execute(
                "DELETE FROM semantic_facts WHERE namespace = ? AND source_path = ?",
                (namespace, source_path),
            )

        if count:
            self._persist(write)
        return count

    def list_events(self, namespace: Namespace) -> tuple[OperationalEvent, ...]:
        _require_namespace(namespace)
        rows = self._conn.execute(
            """
            SELECT namespace, event_type, text, created_at, ttl_seconds, prev_hash, entry_hash
            FROM ledger_events WHERE namespace = ? ORDER BY id
            """,
            (namespace,),
        ).fetchall()
        return tuple(_event_from_row(row) for row in rows)

    def list_active_events(self, namespace: Namespace, now: datetime) -> tuple[OperationalEvent, ...]:
        _require_namespace(namespace)
        moment = _as_utc(now)
        rows = self._conn.execute(
            """
            SELECT namespace, event_type, text, created_at, ttl_seconds, prev_hash, entry_hash
            FROM ledger_events WHERE namespace = ? ORDER BY id
            """,
            (namespace,),
        ).fetchall()
        active: list[OperationalEvent] = []
        for row in rows:
            event = _event_from_row(row)
            if _event_is_active(event, moment):
                active.append(event)
        return tuple(active)

    def search_bm25(
        self,
        namespace: Namespace,
        query: str,
        scopes: tuple[str, ...] | None,
        limit: int = 10,
    ) -> tuple[StoredPassage, ...]:
        _require_namespace(namespace)
        if scopes is not None and len(scopes) == 0:
            return ()
        match = " ".join(re_tokens(query))
        if match == "" or limit < 1:
            return ()
        sql = """
            SELECT p.passage_id, p.namespace, p.scope, p.source_path, p.concept_id,
                   p.chunk_id, p.text, p.content_hash, p.created_at
            FROM fts_passages
            JOIN passages p ON p.id = fts_passages.rowid
            WHERE fts_passages MATCH ? AND p.namespace = ?
        """
        params: list[object] = [match, namespace]
        if scopes is not None:
            marks = ", ".join("?" for _ in scopes)
            sql += f" AND p.scope IN ({marks})"
            params.extend(scopes)
        sql += " ORDER BY bm25(fts_passages) LIMIT ?"
        params.append(limit)
        rows = self._conn.execute(sql, params).fetchall()
        return tuple(_passage_from_row(row) for row in rows)

    def verify_ledger_integrity(self) -> bool:
        rows = self._conn.execute(
            """
            SELECT namespace, event_type, text, created_at, ttl_seconds, prev_hash, entry_hash
            FROM ledger_events ORDER BY id
            """
        ).fetchall()
        prev = _GENESIS
        for row in rows:
            namespace = str(row[0])
            event_type = str(row[1])
            text = str(row[2])
            created_at = str(row[3])
            ttl = None if row[4] is None else int(str(row[4]))
            prev_hash = str(row[5])
            entry_hash = str(row[6])
            canonical = _canonical(namespace, event_type, text, created_at, ttl)
            if prev_hash != prev or entry_hash != _entry_hash(prev, canonical):
                return False
            prev = entry_hash
        return True

    def _last_hash(self) -> str:
        row = self._conn.execute(
            "SELECT entry_hash FROM ledger_events ORDER BY id DESC LIMIT 1"
        ).fetchone()
        if row is None:
            return _GENESIS
        return str(row[0])

    def _persist(self, write: Callable[[], _T]) -> _T:
        self._conn.execute("BEGIN IMMEDIATE")
        try:
            result = write()
        except sqlite3.Error as exc:
            _rollback(self._conn)
            raise MemoryPersistenceError("no se pudo confirmar la escritura") from exc
        except Exception:
            _rollback(self._conn)
            raise
        else:
            self._conn.execute("COMMIT")
            return result


def re_tokens(query: str) -> list[str]:
    """Tokens unicode para MATCH. Sin la sintaxis cruda de FTS."""
    return re.findall(r"\w+", query, flags=re.UNICODE)


def _require_namespace(namespace: str) -> None:
    if namespace not in _NAMESPACES:
        raise MemoryError(f"namespace inválido: {namespace}")


def _stamp(value: datetime) -> str:
    return _as_utc(value).isoformat()


def _as_utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


def _canonical(
    namespace: str,
    event_type: str,
    text: str,
    created_at: str,
    ttl_seconds: int | None,
) -> str:
    ttl = "" if ttl_seconds is None else str(ttl_seconds)
    return f"{namespace}\n{event_type}\n{text}\n{created_at}\n{ttl}"


def _entry_hash(prev_hash: str, canonical: str) -> str:
    return hashlib.sha256(f"{prev_hash}\n{canonical}".encode()).hexdigest()


def _event_is_active(event: OperationalEvent, now: datetime) -> bool:
    if event.ttl_seconds is None:
        return True
    created = datetime.fromisoformat(event.created_at)
    return created + timedelta(seconds=event.ttl_seconds) > now


def _rollback(conn: sqlite3.Connection) -> None:
    try:
        conn.execute("ROLLBACK")
    except sqlite3.Error:
        return


def _passage_from_row(row: Sequence[object]) -> StoredPassage:
    return StoredPassage(
        passage_id=str(row[0]),
        namespace=_as_namespace(row[1]),
        scope=str(row[2]),
        source_path=str(row[3]),
        concept_id=str(row[4]),
        chunk_id=str(row[5]),
        text=str(row[6]),
        content_hash=str(row[7]),
        created_at=str(row[8]),
    )


def _fact_from_row(row: Sequence[object]) -> SemanticRecord:
    raw = json.loads(str(row[5]))
    evidence = tuple(EvidenceRef.model_validate(item) for item in raw)
    source = None if row[6] is None else str(row[6])
    relation = None if len(row) < 9 or row[8] is None else str(row[8])
    head = None if len(row) < 10 or row[9] is None else str(row[9])
    tail = None if len(row) < 11 or row[10] is None else str(row[10])
    is_rejection = len(row) > 11 and bool(int(str(row[11] or 0)))
    fact_ttl = None if len(row) < 13 or row[12] is None else int(str(row[12]))
    invalidated = len(row) > 13 and bool(int(str(row[13] or 0)))
    return SemanticRecord(
        fact_id=str(row[0]),
        namespace=_as_namespace(row[1]),
        scope=str(row[2]),
        category=SemanticCategory(str(row[3])),
        text=str(row[4]),
        evidence=evidence,
        source_path=source,
        created_at=str(row[7]),
        relation=relation,
        head_entity=head,
        tail_entity=tail,
        is_rejection=is_rejection,
        ttl_seconds=fact_ttl,
        is_invalidated=invalidated,
    )


def _event_from_row(row: Sequence[object]) -> OperationalEvent:
    ttl = None if row[4] is None else int(str(row[4]))
    return OperationalEvent(
        namespace=_as_namespace(row[0]),
        event_type=OperationalEventType(str(row[1])),
        text=str(row[2]),
        created_at=str(row[3]),
        ttl_seconds=ttl,
        prev_hash=str(row[5]),
        entry_hash=str(row[6]),
    )


def _as_namespace(value: object) -> Namespace:
    text = str(value)
    if text == "vault":
        return "vault"
    if text == "session":
        return "session"
    raise MemoryError(f"namespace inválido: {text}")
