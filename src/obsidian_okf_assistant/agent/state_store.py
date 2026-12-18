"""Estado operativo en ``runtime.sqlite3``, separado de la memoria semántica."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, TypeVar

from obsidian_okf_assistant.agent.errors import AgentError, ApprovalError
from obsidian_okf_assistant.agent.models import (
    BLOCKING_MUTATION_STATUSES,
    ApprovalCard,
    MutationRecord,
    MutationStatus,
    RiskClass,
    TaskRecord,
    TaskStatus,
    TurnOrigin,
    ensure_mutation_transition,
    ensure_task_transition,
)

if TYPE_CHECKING:
    from obsidian_okf_assistant.agent.onboarding import OnboardingState, OnboardingStatus
    from obsidian_okf_assistant.agent.tasks_reminders import ReminderRecord, UserTaskRecord

_T = TypeVar("_T")
_SCHEMA = """
CREATE TABLE IF NOT EXISTS tasks (
    task_id TEXT PRIMARY KEY,
    status TEXT NOT NULL,
    title TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS mutations (
    command_id TEXT PRIMARY KEY,
    task_id TEXT NOT NULL REFERENCES tasks(task_id),
    source_path TEXT NOT NULL,
    status TEXT NOT NULL,
    risk TEXT NOT NULL,
    approved_payload_hash TEXT,
    expected_sha256 TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS approval_cards (
    command_id TEXT PRIMARY KEY REFERENCES mutations(command_id),
    approved_payload_hash TEXT NOT NULL,
    expected_sha256 TEXT,
    unified_diff TEXT NOT NULL,
    created_at TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    consumed_at TEXT
);
CREATE TABLE IF NOT EXISTS autonomous_runs (
    run_id INTEGER PRIMARY KEY,
    task_id TEXT NOT NULL REFERENCES tasks(task_id),
    origin TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS agent_messages (
    message_id INTEGER PRIMARY KEY,
    session_id TEXT NOT NULL,
    role TEXT NOT NULL,
    content TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS onboarding_state (
    singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
    status TEXT NOT NULL,
    state_json TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS user_tasks (
    id TEXT PRIMARY KEY,
    title TEXT NOT NULL,
    scope TEXT NOT NULL,
    status TEXT NOT NULL,
    notes TEXT NOT NULL,
    created_at TEXT NOT NULL,
    completed_at TEXT,
    actor TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS reminders (
    id TEXT PRIMARY KEY,
    message TEXT NOT NULL,
    scope TEXT NOT NULL,
    due_at TEXT NOT NULL,
    timezone TEXT NOT NULL,
    target_channel TEXT NOT NULL,
    target_chat_id TEXT NOT NULL,
    status TEXT NOT NULL,
    attempts INTEGER NOT NULL,
    created_at TEXT NOT NULL,
    fired_at TEXT,
    actor TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS reminders_due
    ON reminders (target_channel, status, due_at);
CREATE TABLE IF NOT EXISTS pending_reminders (
    actor TEXT NOT NULL,
    target_chat_id TEXT NOT NULL,
    target_channel TEXT NOT NULL,
    scope TEXT NOT NULL,
    message TEXT NOT NULL,
    target_date TEXT NOT NULL,
    created_at TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    PRIMARY KEY (actor, target_chat_id)
);
CREATE TABLE IF NOT EXISTS reminder_delivery_meta (
    reminder_ref TEXT PRIMARY KEY,
    target_channel TEXT NOT NULL,
    target_chat_id TEXT NOT NULL,
    attempts INTEGER NOT NULL,
    last_error TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS channel_routing (
    channel TEXT PRIMARY KEY,
    last_chat_id TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
"""


class SQLiteRuntimeStore:
    """WAL, foreign keys y transiciones de estado en la misma transacción."""

    def __init__(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        self.path = path
        self._conn = sqlite3.connect(path, check_same_thread=False)
        self._conn.isolation_level = None
        self._conn.execute("PRAGMA journal_mode = WAL")
        self._conn.execute("PRAGMA foreign_keys = ON")
        self._conn.executescript(_SCHEMA)
        self._ensure_mutation_payload_columns()

    def close(self) -> None:
        self._conn.close()

    def create_task(self, task_id: str, title: str, created_at: datetime) -> TaskRecord:
        stamp = _stamp(created_at)
        record = TaskRecord(
            task_id=task_id,
            status=TaskStatus.CREATED,
            title=title,
            created_at=stamp,
            updated_at=stamp,
        )
        self._persist(
            lambda: self._conn.execute(
                """
                INSERT INTO tasks (task_id, status, title, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (record.task_id, record.status.value, record.title, record.created_at, record.updated_at),
            )
        )
        return record

    def transition_task(self, task_id: str, nxt: TaskStatus, updated_at: datetime) -> TaskRecord:
        stamp = _stamp(updated_at)

        def write() -> TaskRecord:
            row = self._conn.execute(
                "SELECT task_id, status, title, created_at, updated_at FROM tasks WHERE task_id = ?",
                (task_id,),
            ).fetchone()
            if row is None:
                raise AgentError(f"no existe la tarea {task_id}")
            current = TaskStatus(str(row[1]))
            ensure_task_transition(current, nxt)
            self._conn.execute(
                "UPDATE tasks SET status = ?, updated_at = ? WHERE task_id = ?",
                (nxt.value, stamp, task_id),
            )
            return TaskRecord(
                task_id=str(row[0]),
                status=nxt,
                title=str(row[2]),
                created_at=str(row[3]),
                updated_at=stamp,
            )

        return self._persist(write)

    def create_mutation(
        self,
        *,
        command_id: str,
        task_id: str,
        source_path: str,
        created_at: datetime,
        risk: RiskClass = RiskClass.MEDIUM,
        expected_sha256: str | None = None,
    ) -> MutationRecord:
        stamp = _stamp(created_at)
        record = MutationRecord(
            command_id=command_id,
            task_id=task_id,
            source_path=source_path,
            status=MutationStatus.CREATED,
            risk=risk,
            expected_sha256=expected_sha256,
            created_at=stamp,
            updated_at=stamp,
        )
        self._persist(
            lambda: self._conn.execute(
                """
                INSERT INTO mutations (
                    command_id, task_id, source_path, status, risk,
                    approved_payload_hash, expected_sha256, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    record.command_id,
                    record.task_id,
                    record.source_path,
                    record.status.value,
                    record.risk.value,
                    record.approved_payload_hash,
                    record.expected_sha256,
                    record.created_at,
                    record.updated_at,
                ),
            )
        )
        return record

    def transition_mutation(
        self,
        command_id: str,
        nxt: MutationStatus,
        updated_at: datetime,
        *,
        approved_payload_hash: str | None = None,
    ) -> MutationRecord:
        stamp = _stamp(updated_at)

        def write() -> MutationRecord:
            row = self._mutation_row(command_id)
            current = MutationStatus(str(row[3]))
            ensure_mutation_transition(current, nxt)
            payload_hash = approved_payload_hash
            if payload_hash is None and row[5] is not None:
                payload_hash = str(row[5])
            self._conn.execute(
                """
                UPDATE mutations
                SET status = ?, updated_at = ?, approved_payload_hash = ?
                WHERE command_id = ?
                """,
                (nxt.value, stamp, payload_hash, command_id),
            )
            return _mutation_from_row(
                (
                    row[0],
                    row[1],
                    row[2],
                    nxt.value,
                    row[4],
                    payload_hash,
                    row[6],
                    row[7],
                    stamp,
                )
            )

        return self._persist(write)

    def create_approval_card(
        self,
        *,
        command_id: str,
        approved_payload_hash: str,
        expected_sha256: str | None,
        unified_diff: str,
        created_at: datetime,
        ttl_seconds: int = 86400,
    ) -> ApprovalCard:
        created = _as_utc(created_at)
        card = ApprovalCard(
            command_id=command_id,
            approved_payload_hash=approved_payload_hash,
            expected_sha256=expected_sha256,
            unified_diff=unified_diff,
            created_at=_stamp(created),
            expires_at=_stamp(created + timedelta(seconds=ttl_seconds)),
            operation=self._operation(command_id),
        )
        self._persist(
            lambda: self._conn.execute(
                """
                INSERT INTO approval_cards (
                    command_id, approved_payload_hash, expected_sha256, unified_diff,
                    created_at, expires_at, consumed_at
                ) VALUES (?, ?, ?, ?, ?, ?, NULL)
                """,
                (
                    card.command_id,
                    card.approved_payload_hash,
                    card.expected_sha256,
                    card.unified_diff,
                    card.created_at,
                    card.expires_at,
                ),
            )
        )
        return card

    def pending_cards(self, now: datetime) -> tuple[ApprovalCard, ...]:
        stamp = _stamp(now)
        rows = self._conn.execute(
            """
            SELECT command_id, approved_payload_hash, expected_sha256, unified_diff,
                   created_at, expires_at, consumed_at
            FROM approval_cards
            WHERE consumed_at IS NULL AND expires_at > ?
            ORDER BY command_id
            """,
            (stamp,),
        ).fetchall()
        return tuple(self._card_with_operation(_card_from_row(row)) for row in rows)

    def list_mutations(self, statuses: tuple[MutationStatus, ...]) -> tuple[MutationRecord, ...]:
        if not statuses:
            return ()
        marks = ", ".join("?" for _ in statuses)
        rows = self._conn.execute(
            f"""
            SELECT command_id, task_id, source_path, status, risk, approved_payload_hash,
                   expected_sha256, created_at, updated_at, kind
            FROM mutations
            WHERE status IN ({marks})
            ORDER BY command_id
            """,
            [status.value for status in statuses],
        ).fetchall()
        return tuple(_mutation_from_row(row) for row in rows)

    def consume_approval(self, command_id: str, now: datetime) -> ApprovalCard:
        stamp = _stamp(now)

        def write() -> ApprovalCard:
            row = self._conn.execute(
                """
                SELECT command_id, approved_payload_hash, expected_sha256, unified_diff,
                       created_at, expires_at, consumed_at
                FROM approval_cards WHERE command_id = ?
                """,
                (command_id,),
            ).fetchone()
            if row is None:
                raise ApprovalError(f"no existe la tarjeta {command_id}")
            if row[6] is not None:
                raise ApprovalError(f"la tarjeta {command_id} ya fue consumida")
            if str(row[5]) <= stamp:
                raise ApprovalError(f"la tarjeta {command_id} está vencida")
            self._conn.execute(
                "UPDATE approval_cards SET consumed_at = ? WHERE command_id = ?",
                (stamp, command_id),
            )
            return self._card_with_operation(
                _card_from_row((row[0], row[1], row[2], row[3], row[4], row[5], stamp))
            )

        return self._persist(write)

    def blocking_mutations(self, source_path: str) -> tuple[MutationRecord, ...]:
        marks = ", ".join("?" for _ in BLOCKING_MUTATION_STATUSES)
        params: list[object] = [source_path, *[status.value for status in BLOCKING_MUTATION_STATUSES]]
        rows = self._conn.execute(
            f"""
            SELECT command_id, task_id, source_path, status, risk, approved_payload_hash,
                   expected_sha256, created_at, updated_at, kind
            FROM mutations
            WHERE source_path = ? AND status IN ({marks})
            ORDER BY command_id
            """,
            params,
        ).fetchall()
        found = [_mutation_from_row(row) for row in rows]
        seen = {item.command_id for item in found}
        extra = self._conn.execute(
            f"""
            SELECT command_id, task_id, source_path, status, risk, approved_payload_hash,
                   expected_sha256, created_at, updated_at, kind, payload_json
            FROM mutations
            WHERE status IN ({marks})
            ORDER BY command_id
            """,
            [status.value for status in BLOCKING_MUTATION_STATUSES],
        ).fetchall()
        for row in extra:
            command_id = str(row[0])
            if command_id in seen or source_path not in _paths_in_payload(row[10]):
                continue
            found.append(_mutation_from_row(tuple(row[:10])))
            seen.add(command_id)
        return tuple(found)

    def record_turn(self, task_id: str, origin: TurnOrigin, created_at: datetime) -> int:
        """Inserta el turno y devuelve la racha autónoma consecutiva."""
        stamp = _stamp(created_at)

        def write() -> int:
            exists = self._conn.execute(
                "SELECT 1 FROM tasks WHERE task_id = ?",
                (task_id,),
            ).fetchone()
            if exists is None:
                raise AgentError(f"no existe la tarea {task_id}")
            streak = _next_streak(self._conn, task_id, origin)
            self._conn.execute(
                """
                INSERT INTO autonomous_runs (task_id, origin, created_at)
                VALUES (?, ?, ?)
                """,
                (task_id, origin.value, stamp),
            )
            return streak

        return self._persist(write)

    def get_task(self, task_id: str) -> TaskRecord:
        row = self._conn.execute(
            "SELECT task_id, status, title, created_at, updated_at FROM tasks WHERE task_id = ?",
            (task_id,),
        ).fetchone()
        if row is None:
            raise AgentError(f"no existe la tarea {task_id}")
        return TaskRecord(
            task_id=str(row[0]),
            status=TaskStatus(str(row[1])),
            title=str(row[2]),
            created_at=str(row[3]),
            updated_at=str(row[4]),
        )

    def get_mutation(self, command_id: str) -> MutationRecord:
        return _mutation_from_row(self._mutation_row(command_id))

    def get_approval_card(self, command_id: str) -> ApprovalCard:
        row = self._conn.execute(
            """
            SELECT command_id, approved_payload_hash, expected_sha256, unified_diff,
                   created_at, expires_at, consumed_at
            FROM approval_cards WHERE command_id = ?
            """,
            (command_id,),
        ).fetchone()
        if row is None:
            raise ApprovalError(f"no existe la tarjeta {command_id}")
        return self._card_with_operation(_card_from_row(tuple(row)))

    def set_mutation_payload(self, command_id: str, *, kind: str, payload_json: str) -> None:
        def write() -> None:
            self._mutation_row(command_id)
            self._conn.execute(
                "UPDATE mutations SET kind = ?, payload_json = ? WHERE command_id = ?",
                (kind, payload_json, command_id),
            )

        self._persist(write)

    def mutation_payload(self, command_id: str) -> tuple[str, str | None]:
        row = self._conn.execute(
            "SELECT kind, payload_json FROM mutations WHERE command_id = ?",
            (command_id,),
        ).fetchone()
        if row is None:
            raise AgentError(f"no existe la mutación {command_id}")
        payload = None if row[1] is None else str(row[1])
        return str(row[0]), payload

    def consecutive_autonomous_turns(self, task_id: str) -> int:
        """Racha autónoma ya persistida, sin insertar el turno nuevo."""
        exists = self._conn.execute(
            "SELECT 1 FROM tasks WHERE task_id = ?",
            (task_id,),
        ).fetchone()
        if exists is None:
            raise AgentError(f"no existe la tarea {task_id}")
        rows = self._conn.execute(
            "SELECT origin FROM autonomous_runs WHERE task_id = ? ORDER BY run_id DESC",
            (task_id,),
        ).fetchall()
        streak = 0
        for row in rows:
            if str(row[0]) != TurnOrigin.AUTONOMOUS.value:
                break
            streak += 1
        return streak

    def append_session_message(
        self,
        session_id: str,
        role: str,
        content: str,
        created_at: datetime,
    ) -> None:
        stamp = _stamp(created_at)
        self._persist(
            lambda: self._conn.execute(
                """
                INSERT INTO agent_messages (session_id, role, content, created_at)
                VALUES (?, ?, ?, ?)
                """,
                (session_id, role, content, stamp),
            )
        )

    def session_messages(self, session_id: str) -> tuple[tuple[str, str], ...]:
        rows = self._conn.execute(
            """
            SELECT role, content FROM agent_messages
            WHERE session_id = ? ORDER BY message_id
            """,
            (session_id,),
        ).fetchall()
        return tuple((str(row[0]), str(row[1])) for row in rows)

    def get_onboarding_state(self) -> OnboardingState:
        from obsidian_okf_assistant.agent.onboarding import (
            OnboardingState,
            coerce_stored_onboarding,
        )

        row = self._conn.execute(
            "SELECT state_json FROM onboarding_state WHERE singleton = 1"
        ).fetchone()
        if row is None:
            return OnboardingState()
        return coerce_stored_onboarding(str(row[0]))

    def save_onboarding_state(self, state: OnboardingState, updated_at: datetime | None = None) -> None:
        from obsidian_okf_assistant.agent.onboarding import OnboardingState

        if not isinstance(state, OnboardingState):
            raise AgentError("estado de onboarding inválido")
        stamp = _stamp(updated_at or datetime.now(UTC))
        raw = state.model_dump_json()

        def write() -> None:
            self._conn.execute(
                """
                INSERT INTO onboarding_state (singleton, status, state_json, updated_at)
                VALUES (1, ?, ?, ?)
                ON CONFLICT(singleton) DO UPDATE SET
                    status = excluded.status,
                    state_json = excluded.state_json,
                    updated_at = excluded.updated_at
                """,
                (state.status.value, raw, stamp),
            )

        self._persist(write)

    def set_onboarding_status(
        self,
        status: OnboardingStatus,
        updated_at: datetime | None = None,
    ) -> OnboardingState:
        from obsidian_okf_assistant.agent.onboarding import OnboardingStatus

        if not isinstance(status, OnboardingStatus):
            raise AgentError("estado de onboarding inválido")
        current = self.get_onboarding_state()
        nxt = current.model_copy(update={"status": status})
        self.save_onboarding_state(nxt, updated_at)
        return nxt

    def _operation(self, command_id: str) -> str:
        row = self._conn.execute(
            "SELECT kind FROM mutations WHERE command_id = ?",
            (command_id,),
        ).fetchone()
        if row is None or row[0] is None:
            return "write"
        return str(row[0])

    def _card_with_operation(self, card: ApprovalCard) -> ApprovalCard:
        operation = self._operation(card.command_id)
        if operation == card.operation:
            return card
        return card.model_copy(update={"operation": operation})

    def insert_user_task(
        self,
        *,
        task_id: str,
        title: str,
        scope: str,
        notes: str,
        created_at: datetime,
        actor: str,
    ) -> UserTaskRecord:
        from obsidian_okf_assistant.agent.tasks_reminders import UserTaskRecord, UserTaskStatus

        record = UserTaskRecord(
            id=task_id,
            title=title,
            scope=scope,
            status=UserTaskStatus.PENDING,
            notes=notes,
            created_at=_stamp(created_at),
            completed_at=None,
            actor=actor,
        )

        def write() -> None:
            self._conn.execute(
                """
                INSERT INTO user_tasks (
                    id, title, scope, status, notes, created_at, completed_at, actor
                ) VALUES (?, ?, ?, ?, ?, ?, NULL, ?)
                """,
                (
                    record.id,
                    record.title,
                    record.scope,
                    record.status.value,
                    record.notes,
                    record.created_at,
                    record.actor,
                ),
            )

        self._persist(write)
        return record

    def list_user_tasks(self, scope: str | None = None) -> tuple[UserTaskRecord, ...]:
        from obsidian_okf_assistant.agent.tasks_reminders import user_task_from_row

        if scope is None:
            rows = self._conn.execute(
                """
                SELECT id, title, scope, status, notes, created_at, completed_at, actor
                FROM user_tasks ORDER BY created_at, id
                """
            ).fetchall()
        else:
            rows = self._conn.execute(
                """
                SELECT id, title, scope, status, notes, created_at, completed_at, actor
                FROM user_tasks WHERE scope = ? ORDER BY created_at, id
                """,
                (scope,),
            ).fetchall()
        return tuple(user_task_from_row(tuple(row)) for row in rows)

    def complete_user_task(self, task_id: str, completed_at: datetime) -> UserTaskRecord:
        from obsidian_okf_assistant.agent.tasks_reminders import UserTaskStatus, user_task_from_row

        stamp = _stamp(completed_at)

        def write() -> UserTaskRecord:
            row = self._user_task_row(task_id)
            if str(row[3]) != UserTaskStatus.PENDING.value:
                raise AgentError(f"la tarea {task_id} no está pendiente")
            self._conn.execute(
                """
                UPDATE user_tasks SET status = ?, completed_at = ? WHERE id = ?
                """,
                (UserTaskStatus.DONE.value, stamp, task_id),
            )
            updated = self._user_task_row(task_id)
            return user_task_from_row(updated)

        return self._persist(write)

    def insert_reminder(
        self,
        *,
        reminder_id: str,
        message: str,
        scope: str,
        due_at: datetime,
        timezone: str,
        target_channel: str,
        target_chat_id: str,
        created_at: datetime,
        actor: str,
    ) -> ReminderRecord:
        from obsidian_okf_assistant.agent.tasks_reminders import ReminderRecord, ReminderStatus

        record = ReminderRecord(
            id=reminder_id,
            message=message,
            scope=scope,
            due_at=_stamp(due_at),
            timezone=timezone,
            target_channel=target_channel,
            target_chat_id=target_chat_id,
            status=ReminderStatus.SCHEDULED,
            attempts=0,
            created_at=_stamp(created_at),
            fired_at=None,
            actor=actor,
        )

        def write() -> None:
            self._conn.execute(
                """
                INSERT INTO reminders (
                    id, message, scope, due_at, timezone, target_channel, target_chat_id,
                    status, attempts, created_at, fired_at, actor
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 0, ?, NULL, ?)
                """,
                (
                    record.id,
                    record.message,
                    record.scope,
                    record.due_at,
                    record.timezone,
                    record.target_channel,
                    record.target_chat_id,
                    record.status.value,
                    record.created_at,
                    record.actor,
                ),
            )

        self._persist(write)
        return record

    def list_reminders(self, scope: str | None = None) -> tuple[ReminderRecord, ...]:
        from obsidian_okf_assistant.agent.tasks_reminders import reminder_from_row

        if scope is None:
            rows = self._conn.execute(
                f"SELECT {_REMINDER_COLUMNS} FROM reminders ORDER BY due_at, id"
            ).fetchall()
        else:
            rows = self._conn.execute(
                f"SELECT {_REMINDER_COLUMNS} FROM reminders WHERE scope = ? ORDER BY due_at, id",
                (scope,),
            ).fetchall()
        return tuple(reminder_from_row(tuple(row)) for row in rows)

    def cancel_reminder(self, reminder_id: str) -> ReminderRecord:
        from obsidian_okf_assistant.agent.tasks_reminders import ReminderStatus, reminder_from_row

        def write() -> ReminderRecord:
            row = self._reminder_row(reminder_id)
            if str(row[7]) != ReminderStatus.SCHEDULED.value:
                raise AgentError(f"el recordatorio {reminder_id} no está programado")
            self._conn.execute(
                "UPDATE reminders SET status = ? WHERE id = ?",
                (ReminderStatus.CANCELLED.value, reminder_id),
            )
            return reminder_from_row(self._reminder_row(reminder_id))

        return self._persist(write)

    def upsert_pending_reminder(
        self,
        *,
        actor: str,
        target_chat_id: str,
        target_channel: str,
        scope: str,
        message: str,
        target_date: str,
        created_at: datetime,
        expires_at: datetime,
    ) -> None:
        def write() -> None:
            self._conn.execute(
                """
                INSERT INTO pending_reminders (
                    actor, target_chat_id, target_channel, scope, message,
                    target_date, created_at, expires_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(actor, target_chat_id) DO UPDATE SET
                    target_channel = excluded.target_channel,
                    scope = excluded.scope,
                    message = excluded.message,
                    target_date = excluded.target_date,
                    created_at = excluded.created_at,
                    expires_at = excluded.expires_at
                """,
                (
                    actor,
                    target_chat_id,
                    target_channel,
                    scope,
                    message,
                    target_date,
                    _stamp(created_at),
                    _stamp(expires_at),
                ),
            )

        self._persist(write)

    def rename_pending_reminder_scope(self, old_scope: str, new_scope: str) -> int:
        def write() -> int:
            row = self._conn.execute(
                "SELECT COUNT(*) FROM pending_reminders WHERE scope = ?",
                (old_scope,),
            ).fetchone()
            self._conn.execute(
                "UPDATE pending_reminders SET scope = ? WHERE scope = ?",
                (new_scope, old_scope),
            )
            return int(row[0] if row else 0)

        return self._persist(write)

    def get_active_pending_reminder(
        self,
        actor: str,
        target_chat_id: str,
        now_utc: datetime,
    ) -> dict[str, str] | None:
        row = self._conn.execute(
            """
            SELECT actor, target_chat_id, target_channel, scope, message,
                   target_date, created_at, expires_at
            FROM pending_reminders
            WHERE actor = ? AND target_chat_id = ?
            """,
            (actor, target_chat_id),
        ).fetchone()
        if row is None:
            return None
        expires = datetime.fromisoformat(str(row[7]))
        moment = now_utc if now_utc.tzinfo is not None else now_utc.replace(tzinfo=UTC)
        if expires.tzinfo is None:
            expires = expires.replace(tzinfo=UTC)
        if expires <= moment.astimezone(UTC):
            return None
        return {
            "actor": str(row[0]),
            "target_chat_id": str(row[1]),
            "target_channel": str(row[2]),
            "scope": str(row[3]),
            "message": str(row[4]),
            "target_date": str(row[5]),
            "created_at": str(row[6]),
            "expires_at": str(row[7]),
        }

    def get_delivery(self, reminder_ref: str) -> tuple[str, str, int] | None:
        row = self._conn.execute(
            """
            SELECT target_channel, target_chat_id, attempts
            FROM reminder_delivery_meta WHERE reminder_ref = ?
            """,
            (reminder_ref,),
        ).fetchone()
        if row is None:
            return None
        return (str(row[0]), str(row[1]), int(str(row[2])))

    def upsert_delivery(
        self,
        reminder_ref: str,
        target_channel: str,
        target_chat_id: str,
        attempts: int,
        updated_at: datetime,
        last_error: str = "",
    ) -> None:
        def write() -> None:
            self._conn.execute(
                """
                INSERT INTO reminder_delivery_meta (
                    reminder_ref, target_channel, target_chat_id, attempts, last_error, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(reminder_ref) DO UPDATE SET
                    target_channel = excluded.target_channel,
                    target_chat_id = excluded.target_chat_id,
                    attempts = excluded.attempts,
                    last_error = excluded.last_error,
                    updated_at = excluded.updated_at
                """,
                (
                    reminder_ref,
                    target_channel,
                    target_chat_id,
                    attempts,
                    last_error,
                    _stamp(updated_at),
                ),
            )

        self._persist(write)

    def bump_delivery_attempt(
        self,
        reminder_ref: str,
        updated_at: datetime,
        last_error: str = "",
    ) -> int:
        def write() -> int:
            row = self._conn.execute(
                """
                SELECT target_channel, target_chat_id, attempts
                FROM reminder_delivery_meta WHERE reminder_ref = ?
                """,
                (reminder_ref,),
            ).fetchone()
            channel = "" if row is None else str(row[0])
            chat = "" if row is None else str(row[1])
            attempts = 1 if row is None else int(str(row[2])) + 1
            self._conn.execute(
                """
                INSERT INTO reminder_delivery_meta (
                    reminder_ref, target_channel, target_chat_id, attempts, last_error, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(reminder_ref) DO UPDATE SET
                    attempts = excluded.attempts,
                    last_error = excluded.last_error,
                    updated_at = excluded.updated_at
                """,
                (reminder_ref, channel, chat, attempts, last_error, _stamp(updated_at)),
            )
            return attempts

        return self._persist(write)

    def upsert_channel_chat(self, channel: str, chat_id: str, updated_at: datetime) -> None:
        def write() -> None:
            self._conn.execute(
                """
                INSERT INTO channel_routing (channel, last_chat_id, updated_at)
                VALUES (?, ?, ?)
                ON CONFLICT(channel) DO UPDATE SET
                    last_chat_id = excluded.last_chat_id,
                    updated_at = excluded.updated_at
                """,
                (channel, chat_id, _stamp(updated_at)),
            )

        self._persist(write)

    def last_channel_chat(self, channel: str) -> str | None:
        row = self._conn.execute(
            "SELECT last_chat_id FROM channel_routing WHERE channel = ?",
            (channel,),
        ).fetchone()
        if row is None or str(row[0]).strip() == "":
            return None
        return str(row[0])

    def clear_pending_reminder(self, actor: str, target_chat_id: str) -> None:
        def write() -> None:
            self._conn.execute(
                "DELETE FROM pending_reminders WHERE actor = ? AND target_chat_id = ?",
                (actor, target_chat_id),
            )

        self._persist(write)

    def claim_due_reminders(
        self,
        now_utc: datetime,
        *,
        target_channel: str = "telegram",
        max_catchup_hours: int = 24,
    ) -> tuple[ReminderRecord, ...]:
        from obsidian_okf_assistant.agent.tasks_reminders import ReminderStatus, reminder_from_row

        moment = _as_utc(now_utc)
        cutoff = _stamp(moment - timedelta(hours=max_catchup_hours))
        now_stamp = _stamp(moment)

        def write() -> tuple[ReminderRecord, ...]:
            self._conn.execute(
                """
                UPDATE reminders SET status = ?
                WHERE status = ? AND target_channel = ? AND due_at <= ?
                """,
                (
                    ReminderStatus.EXPIRED.value,
                    ReminderStatus.SCHEDULED.value,
                    target_channel,
                    cutoff,
                ),
            )
            rows = self._conn.execute(
                f"""
                SELECT {_REMINDER_COLUMNS} FROM reminders
                WHERE status = ? AND target_channel = ? AND due_at <= ? AND attempts < 3
                ORDER BY due_at, id
                """,
                (ReminderStatus.SCHEDULED.value, target_channel, now_stamp),
            ).fetchall()
            return tuple(reminder_from_row(tuple(row)) for row in rows)

        return self._persist(write)

    def mark_reminder_fired(self, reminder_id: str, fired_at: datetime) -> ReminderRecord:
        from obsidian_okf_assistant.agent.tasks_reminders import ReminderStatus, reminder_from_row

        stamp = _stamp(fired_at)

        def write() -> ReminderRecord:
            row = self._reminder_row(reminder_id)
            if str(row[7]) != ReminderStatus.SCHEDULED.value:
                raise AgentError(f"el recordatorio {reminder_id} no está programado")
            self._conn.execute(
                "UPDATE reminders SET status = ?, fired_at = ? WHERE id = ?",
                (ReminderStatus.FIRED.value, stamp, reminder_id),
            )
            return reminder_from_row(self._reminder_row(reminder_id))

        return self._persist(write)

    def record_reminder_delivery_failure(
        self,
        reminder_id: str,
        max_attempts: int = 3,
    ) -> ReminderRecord:
        from obsidian_okf_assistant.agent.tasks_reminders import ReminderStatus, reminder_from_row

        def write() -> ReminderRecord:
            row = self._reminder_row(reminder_id)
            if str(row[7]) != ReminderStatus.SCHEDULED.value:
                raise AgentError(f"el recordatorio {reminder_id} no está programado")
            attempts = int(str(row[8])) + 1
            status = ReminderStatus.FAILED if attempts >= max_attempts else ReminderStatus.SCHEDULED
            self._conn.execute(
                "UPDATE reminders SET attempts = ?, status = ? WHERE id = ?",
                (attempts, status.value, reminder_id),
            )
            return reminder_from_row(self._reminder_row(reminder_id))

        return self._persist(write)

    def _user_task_row(self, task_id: str) -> tuple[object, ...]:
        row = self._conn.execute(
            """
            SELECT id, title, scope, status, notes, created_at, completed_at, actor
            FROM user_tasks WHERE id = ?
            """,
            (task_id,),
        ).fetchone()
        if row is None:
            raise AgentError(f"no existe la tarea {task_id}")
        return tuple(row)

    def _reminder_row(self, reminder_id: str) -> tuple[object, ...]:
        row = self._conn.execute(
            f"SELECT {_REMINDER_COLUMNS} FROM reminders WHERE id = ?",
            (reminder_id,),
        ).fetchone()
        if row is None:
            raise AgentError(f"no existe el recordatorio {reminder_id}")
        return tuple(row)

    def _ensure_mutation_payload_columns(self) -> None:
        columns = {str(row[1]) for row in self._conn.execute("PRAGMA table_info(mutations)")}
        if "kind" not in columns:
            self._conn.execute(
                "ALTER TABLE mutations ADD COLUMN kind TEXT NOT NULL DEFAULT 'write'"
            )
        if "payload_json" not in columns:
            self._conn.execute("ALTER TABLE mutations ADD COLUMN payload_json TEXT")

    def _mutation_row(self, command_id: str) -> tuple[object, ...]:
        row = self._conn.execute(
            """
            SELECT command_id, task_id, source_path, status, risk, approved_payload_hash,
                   expected_sha256, created_at, updated_at, kind
            FROM mutations WHERE command_id = ?
            """,
            (command_id,),
        ).fetchone()
        if row is None:
            raise AgentError(f"no existe la mutación {command_id}")
        return tuple(row)

    def _persist(self, write: Callable[[], _T]) -> _T:
        self._conn.execute("BEGIN IMMEDIATE")
        try:
            result = write()
        except sqlite3.Error as exc:
            _rollback(self._conn)
            raise AgentError("no se pudo confirmar runtime.sqlite3") from exc
        except Exception:
            _rollback(self._conn)
            raise
        else:
            self._conn.execute("COMMIT")
            return result


def _next_streak(conn: sqlite3.Connection, task_id: str, origin: TurnOrigin) -> int:
    if origin is TurnOrigin.USER:
        return 0
    rows = conn.execute(
        "SELECT origin FROM autonomous_runs WHERE task_id = ? ORDER BY run_id DESC",
        (task_id,),
    ).fetchall()
    streak = 0
    for row in rows:
        if str(row[0]) != TurnOrigin.AUTONOMOUS.value:
            break
        streak += 1
    return streak + 1


def _paths_in_payload(raw: object) -> set[str]:
    if not isinstance(raw, str) or raw == "":
        return set()
    try:
        loaded = json.loads(raw)
    except json.JSONDecodeError:
        return set()
    if not isinstance(loaded, dict):
        return set()
    plan = loaded.get("plan")
    if not isinstance(plan, dict):
        return set()
    found: set[str] = set()
    moves = plan.get("file_moves")
    updates = plan.get("file_updates")
    if isinstance(moves, list):
        for item in moves:
            if isinstance(item, dict):
                for key in ("old_path", "new_path"):
                    value = item.get(key)
                    if isinstance(value, str):
                        found.add(value)
    if isinstance(updates, list):
        for item in updates:
            if isinstance(item, dict) and isinstance(item.get("path"), str):
                found.add(str(item["path"]))
    return found


def _mutation_from_row(row: tuple[object, ...]) -> MutationRecord:
    payload = None if row[5] is None else str(row[5])
    expected = None if row[6] is None else str(row[6])
    operation = "write"
    if len(row) > 9 and row[9] is not None:
        operation = str(row[9])
    return MutationRecord(
        command_id=str(row[0]),
        task_id=str(row[1]),
        source_path=str(row[2]),
        status=MutationStatus(str(row[3])),
        risk=RiskClass(str(row[4])),
        approved_payload_hash=payload,
        expected_sha256=expected,
        created_at=str(row[7]),
        updated_at=str(row[8]),
        operation=operation,
    )


def _card_from_row(row: tuple[object, ...]) -> ApprovalCard:
    expected = None if row[2] is None else str(row[2])
    consumed = None if row[6] is None else str(row[6])
    return ApprovalCard(
        command_id=str(row[0]),
        approved_payload_hash=str(row[1]),
        expected_sha256=expected,
        unified_diff=str(row[3]),
        created_at=str(row[4]),
        expires_at=str(row[5]),
        consumed_at=consumed,
    )


_REMINDER_COLUMNS = (
    "id, message, scope, due_at, timezone, target_channel, target_chat_id, "
    "status, attempts, created_at, fired_at, actor"
)


def _stamp(value: datetime) -> str:
    return _as_utc(value).isoformat(timespec="seconds")


def _as_utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


def _rollback(conn: sqlite3.Connection) -> None:
    try:
        conn.execute("ROLLBACK")
    except sqlite3.Error:
        return
