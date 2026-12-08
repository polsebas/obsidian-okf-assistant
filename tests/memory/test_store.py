"""M2-T2: SQLite WAL, BM25 FTS5 y ledger fail-closed."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from obsidian_okf_assistant.memory.errors import (
    LedgerIntegrityError,
    MemoryError,
    MemoryPersistenceError,
)
from obsidian_okf_assistant.memory.models import (
    EvidenceRef,
    OperationalEventType,
    SemanticCategory,
    SemanticRecord,
    StoredPassage,
)
from obsidian_okf_assistant.memory.store import SQLiteMemoryStore

_SECRET = "sk-" + ("Z" * 20)
_WHEN = datetime(2026, 12, 7, 15, 0, tzinfo=UTC)


def _passage(passage_id: str, text: str, scope: str = "personal", namespace: str = "vault") -> StoredPassage:
    return StoredPassage(
        passage_id=passage_id,
        namespace=namespace,  # type: ignore[arg-type]
        scope=scope,
        source_path="notes/a.md",
        concept_id="notes/a",
        chunk_id="notes/a#cuerpo@abc",
        text=text,
        created_at=_WHEN.isoformat(),
    )


def _open(tmp_path: Path) -> tuple[SQLiteMemoryStore, Path]:
    path = tmp_path / "memory.sqlite3"
    return SQLiteMemoryStore(path), path


def test_pragmas_wal_and_foreign_keys(tmp_path: Path) -> None:
    store, _path = _open(tmp_path)
    mode = store._conn.execute("PRAGMA journal_mode").fetchone()
    foreign_keys = store._conn.execute("PRAGMA foreign_keys").fetchone()
    assert mode is not None
    assert str(mode[0]).lower() == "wal"
    assert foreign_keys is not None
    assert int(foreign_keys[0]) == 1
    store.close()


def test_passages_survive_reopen_and_redaction(tmp_path: Path) -> None:
    store, path = _open(tmp_path)
    stored = store.upsert_passage(_passage("p1", f"el gato duerme {_SECRET}"))
    assert _SECRET not in stored.text
    assert "[REDACTED]" in stored.text
    store.upsert_vault_file(
        namespace="vault",
        source_path="notes/a.md",
        concept_id="notes/a",
        scope="personal",
        content_hash=stored.content_hash,
        updated_at=_WHEN,
    )
    fact = store.upsert_fact(
        SemanticRecord(
            fact_id="f1",
            namespace="vault",
            category=SemanticCategory.DECISION,
            text=f"decidimos {_SECRET}",
            evidence=(EvidenceRef(kind="note", ref_id="p1", source_path="notes/a.md"),),
            source_path="notes/a.md",
            created_at=_WHEN.isoformat(),
        )
    )
    assert _SECRET not in fact.text
    store.close()

    reopened = SQLiteMemoryStore(path)
    passages = reopened.list_passages("vault")
    assert len(passages) == 1
    assert passages[0].text == stored.text
    assert passages[0].content_hash == stored.content_hash
    facts = reopened.list_facts("vault")
    assert facts[0].category is SemanticCategory.DECISION
    assert facts[0].evidence[0].ref_id == "p1"
    reopened.close()


def test_bm25_filters_namespace_and_scope(tmp_path: Path) -> None:
    store, _path = _open(tmp_path)
    store.upsert_passage(_passage("cat", "el gato duerme en el tejado", scope="personal"))
    store.upsert_passage(_passage("dog", "el perro corre en el parque", scope="work"))
    store.upsert_passage(
        _passage("session-cat", "el gato de la sesión", scope="personal", namespace="session")
    )
    personal = store.search_bm25("vault", "gato", ("personal",))
    work = store.search_bm25("vault", "gato", ("work",))
    everything = store.search_bm25("vault", "gato", None)
    none = store.search_bm25("vault", "gato", ())
    session = store.search_bm25("session", "gato", None)
    assert [item.passage_id for item in personal] == ["cat"]
    assert work == ()
    assert [item.passage_id for item in everything] == ["cat"]
    assert none == ()
    assert [item.passage_id for item in session] == ["session-cat"]
    assert store.search_bm25("vault", _SECRET, None) == ()
    removed = store.delete_passages("vault", "notes/a.md")
    assert removed == 2
    assert store.search_bm25("vault", "gato", None) == ()
    store.close()


def test_ledger_chain_ttl_and_tamper(tmp_path: Path) -> None:
    store, _path = _open(tmp_path)
    first = store.append_event(
        namespace="vault",
        event_type=OperationalEventType.TOOL_FAILED,
        text=f"falló con {_SECRET}",
        created_at=_WHEN,
        ttl_seconds=60,
    )
    assert _SECRET not in first.text
    assert first.prev_hash == "0" * 64
    assert store.verify_ledger_integrity() is True
    second = store.append_event(
        namespace="session",
        event_type=OperationalEventType.TOOL_TIMEOUT,
        text="siguió",
        created_at=_WHEN,
        ttl_seconds=None,
    )
    assert second.prev_hash == first.entry_hash
    active = store.list_active_events("vault", _WHEN + timedelta(seconds=10))
    assert [item.event_type for item in active] == [OperationalEventType.TOOL_FAILED]
    expired = store.list_active_events("vault", _WHEN + timedelta(seconds=120))
    assert expired == ()
    assert len(store.list_active_events("session", _WHEN + timedelta(days=9))) == 1

    store._conn.execute("DROP TRIGGER ledger_events_no_update")
    store._conn.execute("UPDATE ledger_events SET text = 'hacked' WHERE id = 1")
    assert store.verify_ledger_integrity() is False
    with pytest.raises(LedgerIntegrityError):
        store.append_event(
            namespace="vault",
            event_type=OperationalEventType.TOOL_INVOKED,
            text="otro",
            created_at=_WHEN,
        )
    assert store._conn.execute("SELECT COUNT(*) FROM ledger_events").fetchone() == (2,)
    store.close()


def test_ledger_insert_failure_is_fail_closed(tmp_path: Path) -> None:
    store, path = _open(tmp_path)
    store.append_event(
        namespace="vault",
        event_type=OperationalEventType.TOOL_SUCCEEDED,
        text="ok",
        created_at=_WHEN,
    )
    store._conn.execute(
        """
        CREATE TRIGGER ledger_fail BEFORE INSERT ON ledger_events
        BEGIN
            SELECT RAISE(ABORT, 'boom');
        END
        """
    )
    with pytest.raises(MemoryPersistenceError):
        store.append_event(
            namespace="vault",
            event_type=OperationalEventType.TOOL_REJECTED,
            text="no",
            created_at=_WHEN,
        )
    store.close()
    reopened = SQLiteMemoryStore(path)
    assert reopened.verify_ledger_integrity() is True
    rows = reopened._conn.execute("SELECT text FROM ledger_events").fetchall()
    assert rows == [("ok",)]
    reopened.close()


def test_invalid_namespace_is_rejected(tmp_path: Path) -> None:
    store, _path = _open(tmp_path)
    with pytest.raises(MemoryError):
        store.list_passages("other")  # type: ignore[arg-type]
    store.close()
