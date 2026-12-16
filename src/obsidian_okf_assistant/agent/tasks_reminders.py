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
        _number, found = resolve_task_ref(self.list_tasks(), task_id)
        return self.store.complete_user_task(found.id, self._now())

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
        _number, found = resolve_reminder_ref(self.list_reminders(), reminder_id)
        return self.store.cancel_reminder(found.id)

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


def format_task_list(
    tasks: tuple[UserTaskRecord, ...],
    *,
    scope: str | None = None,
    show_all: bool = False,
) -> str:
    """Lista corta. El número es el de los pendientes, salvo con ``show_all``."""
    if show_all:
        rows = [item for item in tasks if scope is None or item.scope == scope]
        if not rows:
            return "Ninguna tarea."
        lines = [
            f"#{index} [{item.scope}] {item.status.value} {item.title}"
            for index, item in enumerate(rows, start=1)
        ]
        return "\n".join(lines)
    pending_rows = [row for row in tasks if row.status is UserTaskStatus.PENDING]
    pending = [
        (index, item)
        for index, item in enumerate(pending_rows, start=1)
        if scope is None or item.scope == scope
    ]
    if not pending:
        return "Ninguna tarea."
    return "\n".join(f"#{index} [{item.scope}] {item.title}" for index, item in pending)


def format_reminder_list(
    reminders: tuple[ReminderRecord, ...],
    timezone_name: str,
    *,
    show_all: bool = False,
) -> str:
    """Hora local de ``timezone_name``. ``R1`` sigue el orden de los activos."""
    if show_all:
        rows = list(reminders)
    else:
        rows = [item for item in reminders if item.status is ReminderStatus.SCHEDULED]
    if not rows:
        return "Ningún recordatorio."
    return "\n".join(
        f"R{index} {_local_stamp(item, timezone_name)} [{item.scope}] {item.message}"
        for index, item in enumerate(rows, start=1)
    )


def resolve_task_ref(tasks: tuple[UserTaskRecord, ...], raw: str) -> tuple[int, UserTaskRecord]:
    """Acepta ``1``, ``#1`` o el id interno. El número sale de la lista pendiente."""
    pending = [item for item in tasks if item.status is UserTaskStatus.PENDING]
    token = raw.strip()
    if token.startswith("#"):
        token = token[1:].strip()
    if token.isdigit():
        number = int(token)
        if number < 1 or number > len(pending):
            raise AgentError(f"no existe la tarea #{number}")
        return number, pending[number - 1]
    for number, item in enumerate(pending, start=1):
        if item.id == token:
            return number, item
    for item in tasks:
        if item.id == token:
            raise AgentError(f"la tarea {token} no está pendiente")
    raise AgentError(f"no existe la tarea {token}")


def resolve_reminder_ref(
    reminders: tuple[ReminderRecord, ...],
    raw: str,
) -> tuple[int, ReminderRecord]:
    """Acepta ``1``, ``R1``, ``r1`` o el id interno. El número sale de los activos."""
    active = [item for item in reminders if item.status is ReminderStatus.SCHEDULED]
    token = raw.strip()
    number = _reminder_number(token)
    if number is not None:
        if number < 1 or number > len(active):
            raise AgentError(f"no existe el recordatorio R{number}")
        return number, active[number - 1]
    for index, item in enumerate(active, start=1):
        if item.id == token:
            return index, item
    for item in reminders:
        if item.id == token:
            raise AgentError(f"el recordatorio {token} no está programado")
    raise AgentError(f"no existe el recordatorio {token}")


def reminder_local_clock(reminder: ReminderRecord, timezone_name: str) -> str:
    """Hora original ``HH:MM`` en la zona del pedido."""
    due = _due_utc(reminder)
    try:
        zone = ZoneInfo(reminder.timezone or timezone_name)
    except ZoneInfoNotFoundError:
        zone = ZoneInfo("UTC")
    return due.astimezone(zone).strftime("%H:%M")


def _reminder_number(token: str) -> int | None:
    if len(token) >= 2 and token[0] in {"R", "r"} and token[1:].isdigit():
        return int(token[1:])
    if token.isdigit():
        return int(token)
    return None


def _local_stamp(reminder: ReminderRecord, timezone_name: str) -> str:
    due = _due_utc(reminder)
    try:
        zone = ZoneInfo(timezone_name)
    except ZoneInfoNotFoundError:
        zone = ZoneInfo("UTC")
    return due.astimezone(zone).strftime("%Y-%m-%d %H:%M")


def _due_utc(reminder: ReminderRecord) -> datetime:
    parsed = datetime.fromisoformat(reminder.due_at)
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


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
