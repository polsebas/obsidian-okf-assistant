"""Pendientes y recordatorios locales. La hora se guarda en UTC."""

from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, datetime
from enum import StrEnum
from uuid import uuid4
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import BaseModel, ConfigDict

from obsidian_okf_assistant.agent.errors import AgentError
from obsidian_okf_assistant.agent.state_store import SQLiteRuntimeStore
from obsidian_okf_assistant.memory.redaction import redact_and_truncate


class UserTaskStatus(StrEnum):
    """Estado de un pendiente. No es el estado de una mutación del vault."""

    PENDING = "pending"
    DONE = "done"
    CANCELLED = "cancelled"


class ReminderStatus(StrEnum):
    """Estado de un aviso. ``fired`` no se vuelve a reclamar."""

    SCHEDULED = "scheduled"
    FIRED = "fired"
    CANCELLED = "cancelled"
    EXPIRED = "expired"
    FAILED = "failed"


class UserTaskRecord(BaseModel):
    """Fila de ``user_tasks``."""

    model_config = ConfigDict(frozen=True)

    id: str
    title: str
    scope: str
    status: UserTaskStatus
    notes: str = ""
    created_at: str
    completed_at: str | None = None
    actor: str


class ReminderRecord(BaseModel):
    """Fila de ``reminders``. ``due_at`` está en UTC."""

    model_config = ConfigDict(frozen=True)

    id: str
    message: str
    scope: str
    due_at: str
    timezone: str
    target_channel: str
    target_chat_id: str
    status: ReminderStatus
    attempts: int = 0
    created_at: str
    fired_at: str | None = None
    actor: str


class TaskReminderService:
    """Redacta, convierte la zona y recién después escribe en el store."""

    def __init__(
        self,
        store: SQLiteRuntimeStore,
        *,
        clock_fn: Callable[[], datetime] | None = None,
        default_timezone: str = "UTC",
    ) -> None:
        self.store = store
        self._clock = clock_fn or (lambda: datetime.now(UTC))
        self.default_timezone = _require_zone(default_timezone)

    def add_task(
        self,
        title: str,
        scope: str,
        notes: str = "",
        *,
        actor: str = "user",
    ) -> UserTaskRecord:
        return self.store.insert_user_task(
            task_id=f"task-{uuid4().hex}",
            title=_required_text(title),
            scope=_scope(scope),
            notes=_optional_text(notes),
            created_at=self._now(),
            actor=_actor(actor),
        )

    def list_tasks(self, scope: str | None = None) -> tuple[UserTaskRecord, ...]:
        chosen = None if scope is None else _scope(scope)
        return self.store.list_user_tasks(chosen)

    def complete_task(self, task_id: str) -> UserTaskRecord:
        if task_id.strip() == "":
            raise AgentError("falta el id de la tarea")
        return self.store.complete_user_task(task_id, self._now())

    def schedule_reminder(
        self,
        message: str,
        due_at: str,
        *,
        target_channel: str,
        target_chat_id: str,
        scope: str = "personal",
        timezone: str | None = None,
        actor: str = "user",
    ) -> ReminderRecord:
        zone_name = self.default_timezone if timezone is None or timezone.strip() == "" else timezone.strip()
        instant, label = _to_utc(due_at, zone_name)
        if instant <= self._now():
            raise AgentError("el recordatorio tiene que ser en el futuro")
        channel = target_channel.strip()
        chat = target_chat_id.strip()
        if channel == "" or chat == "":
            raise AgentError("falta el canal para el recordatorio")
        return self.store.insert_reminder(
            reminder_id=f"rem-{uuid4().hex}",
            message=_required_text(message),
            scope=_scope(scope),
            due_at=instant,
            timezone=label,
            target_channel=channel,
            target_chat_id=chat,
            created_at=self._now(),
            actor=_actor(actor),
        )

    def list_reminders(self, scope: str | None = None) -> tuple[ReminderRecord, ...]:
        chosen = None if scope is None else _scope(scope)
        return self.store.list_reminders(chosen)

    def cancel_reminder(self, reminder_id: str) -> ReminderRecord:
        if reminder_id.strip() == "":
            raise AgentError("falta el id del recordatorio")
        return self.store.cancel_reminder(reminder_id)

    def _now(self) -> datetime:
        moment = self._clock()
        if moment.tzinfo is None:
            return moment.replace(tzinfo=UTC)
        return moment.astimezone(UTC)


def user_task_from_row(row: tuple[object, ...]) -> UserTaskRecord:
    completed = None if row[6] is None else str(row[6])
    return UserTaskRecord(
        id=str(row[0]),
        title=str(row[1]),
        scope=str(row[2]),
        status=UserTaskStatus(str(row[3])),
        notes=str(row[4]),
        created_at=str(row[5]),
        completed_at=completed,
        actor=str(row[7]),
    )


def reminder_from_row(row: tuple[object, ...]) -> ReminderRecord:
    fired = None if row[10] is None else str(row[10])
    return ReminderRecord(
        id=str(row[0]),
        message=str(row[1]),
        scope=str(row[2]),
        due_at=str(row[3]),
        timezone=str(row[4]),
        target_channel=str(row[5]),
        target_chat_id=str(row[6]),
        status=ReminderStatus(str(row[7])),
        attempts=int(str(row[8])),
        created_at=str(row[9]),
        fired_at=fired,
        actor=str(row[11]),
    )


def _required_text(value: str) -> str:
    cleaned = redact_and_truncate(value.strip()).text.strip()
    if cleaned == "":
        raise AgentError("el texto está vacío")
    return cleaned


def _optional_text(value: str) -> str:
    return redact_and_truncate(value.strip()).text.strip()


def _scope(value: str) -> str:
    cleaned = value.strip()
    if cleaned == "":
        raise AgentError("falta el scope")
    return cleaned


def _actor(value: str) -> str:
    cleaned = value.strip()
    if cleaned == "":
        raise AgentError("falta el actor")
    return cleaned


def _require_zone(name: str) -> str:
    try:
        ZoneInfo(name)
    except ZoneInfoNotFoundError as exc:
        raise AgentError(f"zona horaria desconocida: {name}") from exc
    return name


def _to_utc(raw: str, zone_name: str) -> tuple[datetime, str]:
    text = raw.strip()
    if text == "":
        raise AgentError("falta la fecha del recordatorio")
    if text.endswith("Z"):
        text = f"{text[:-1]}+00:00"
    label = _require_zone(zone_name)
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError as exc:
        raise AgentError("la fecha del recordatorio no es ISO-8601") from exc
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=ZoneInfo(label))
    return parsed.astimezone(UTC), label
