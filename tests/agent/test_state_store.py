"""M3-T1: runtime.sqlite3, transiciones, tarjetas y racha autónoma."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from obsidian_okf_assistant.agent.errors import ApprovalError, InvalidStateTransitionError
from obsidian_okf_assistant.agent.models import MutationStatus, TaskStatus, TurnOrigin
from obsidian_okf_assistant.agent.state_store import SQLiteRuntimeStore

_WHEN = datetime(2026, 12, 9, 12, 0, tzinfo=UTC)


def _store(tmp_path: Path) -> SQLiteRuntimeStore:
    return SQLiteRuntimeStore(tmp_path / "runtime.sqlite3")


def test_pragmas_and_illegal_mutation_jump_does_not_write(tmp_path: Path) -> None:
    store = _store(tmp_path)
    mode = store._conn.execute("PRAGMA journal_mode").fetchone()
    foreign_keys = store._conn.execute("PRAGMA foreign_keys").fetchone()
    assert mode is not None and str(mode[0]).lower() == "wal"
    assert foreign_keys is not None and int(foreign_keys[0]) == 1
    store.create_task("t1", "capturar", _WHEN)
    store.create_mutation(command_id="c1", task_id="t1", source_path="Inbox/a.md", created_at=_WHEN)
    with pytest.raises(InvalidStateTransitionError):
        store.transition_mutation("c1", MutationStatus.DISPATCHED, _WHEN)
    status = store._conn.execute("SELECT status FROM mutations WHERE command_id = 'c1'").fetchone()
    assert status == ("CREATED",)
    prepared = store.transition_mutation("c1", MutationStatus.PREPARED, _WHEN)
    dispatched = store.transition_mutation(
        "c1",
        MutationStatus.DISPATCHED,
        _WHEN,
        approved_payload_hash="hash-1",
    )
    assert prepared.status is MutationStatus.PREPARED
    assert dispatched.status is MutationStatus.DISPATCHED
    assert dispatched.approved_payload_hash == "hash-1"
    running = store.transition_task("t1", TaskStatus.RUNNING, _WHEN)
    assert running.status is TaskStatus.RUNNING
    with pytest.raises(InvalidStateTransitionError):
        store.transition_task("t1", TaskStatus.EXPIRED, _WHEN)
    store.close()


def test_card_is_single_use_and_pending_query_skips_expired(tmp_path: Path) -> None:
    store = _store(tmp_path)
    store.create_task("t1", "editar", _WHEN)
    store.create_mutation(command_id="c1", task_id="t1", source_path="a.md", created_at=_WHEN)
    store.transition_mutation("c1", MutationStatus.PREPARED, _WHEN)
    card = store.create_approval_card(
        command_id="c1",
        approved_payload_hash="hash-1",
        expected_sha256="sha-1",
        unified_diff="--- a\n+++ b",
        created_at=_WHEN,
    )
    assert card.expires_at == (_WHEN + timedelta(seconds=86400)).isoformat(timespec="seconds")
    assert [item.command_id for item in store.pending_cards(_WHEN)] == ["c1"]
    consumed = store.consume_approval("c1", _WHEN)
    assert consumed.consumed_at is not None
    assert store.pending_cards(_WHEN) == ()
    with pytest.raises(ApprovalError):
        store.consume_approval("c1", _WHEN)
    store.create_mutation(command_id="c2", task_id="t1", source_path="b.md", created_at=_WHEN)
    store.create_approval_card(
        command_id="c2",
        approved_payload_hash="hash-2",
        expected_sha256=None,
        unified_diff="diff",
        created_at=_WHEN,
        ttl_seconds=60,
    )
    assert store.pending_cards(_WHEN + timedelta(seconds=61)) == ()
    with pytest.raises(ApprovalError):
        store.consume_approval("c2", _WHEN + timedelta(seconds=61))
    store.close()


def test_blocking_paths_and_autonomous_streak(tmp_path: Path) -> None:
    store = _store(tmp_path)
    store.create_task("t1", "seguir", _WHEN)
    store.create_mutation(command_id="c1", task_id="t1", source_path="notes/a.md", created_at=_WHEN)
    store.transition_mutation("c1", MutationStatus.PREPARED, _WHEN)
    store.transition_mutation("c1", MutationStatus.DISPATCHED, _WHEN)
    store.transition_mutation("c1", MutationStatus.UNCERTAIN, _WHEN)
    blocking = store.blocking_mutations("notes/a.md")
    assert [item.command_id for item in blocking] == ["c1"]
    assert store.blocking_mutations("notes/otra.md") == ()
    assert store.record_turn("t1", TurnOrigin.USER, _WHEN) == 0
    assert store.record_turn("t1", TurnOrigin.AUTONOMOUS, _WHEN) == 1
    assert store.record_turn("t1", TurnOrigin.AUTONOMOUS, _WHEN) == 2
    assert store.record_turn("t1", TurnOrigin.USER, _WHEN) == 0
    assert store.record_turn("t1", TurnOrigin.AUTONOMOUS, _WHEN) == 1
    store.close()
