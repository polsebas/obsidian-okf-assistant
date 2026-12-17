"""Pendientes y recordatorios locales. La hora se guarda en UTC."""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from typing import Literal
from uuid import uuid4
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import BaseModel, ConfigDict

from obsidian_okf_assistant.agent.errors import AgentError
from obsidian_okf_assistant.agent.state_store import SQLiteRuntimeStore
from obsidian_okf_assistant.agent.vault_ops_store import (
    REMINDERS_PATH,
    TASKS_PATH,
    ReminderSeed,
    TaskSeed,
    VaultOpsStore,
    VaultReminder,
    VaultTask,
)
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


class DateOnlyReminder(BaseModel):
    """Falta la hora. No es un aviso definitivo."""

    model_config = ConfigDict(frozen=True)

    ok: bool = True
    status: Literal["needs_time"] = "needs_time"
    target_date: str
    message: str
    question: str = "¿A qué hora te aviso?"


class TaskReminderService:
    """Redacta, convierte la zona y recién después escribe en el store."""

    def __init__(
        self,
        store: SQLiteRuntimeStore,
        *,
        clock_fn: Callable[[], datetime] | None = None,
        default_timezone: str = "UTC",
        vault_ops: VaultOpsStore | None = None,
    ) -> None:
        self.store = store
        self._clock = clock_fn or (lambda: datetime.now(UTC))
        self.default_timezone = _require_zone(default_timezone)
        self.vault_ops = vault_ops

    def add_task(
        self,
        title: str,
        scope: str,
        notes: str = "",
        *,
        actor: str = "user",
    ) -> UserTaskRecord:
        if self.vault_ops is not None:
            stored = self.vault_ops.add_task(
                title=_required_text(title),
                scope=_scope(scope),
                notes=_optional_text(notes),
            )
            return _task_from_vault(stored, _actor(actor), self.default_timezone)
        record = self.store.insert_user_task(
            task_id=f"task-{uuid4().hex}",
            title=_required_text(title),
            scope=_scope(scope),
            notes=_optional_text(notes),
            created_at=self._now(),
            actor=_actor(actor),
        )
        return record

    def list_tasks(self, scope: str | None = None) -> tuple[UserTaskRecord, ...]:
        chosen = None if scope is None else _scope(scope)
        if self.vault_ops is not None:
            rows = tuple(
                _task_from_vault(item, "user", self.default_timezone)
                for item in self.vault_ops.list_tasks()
            )
            if chosen is None:
                return rows
            return tuple(item for item in rows if item.scope == chosen)
        return self.store.list_user_tasks(chosen)

    def complete_task(self, task_id: str) -> UserTaskRecord:
        if task_id.strip() == "":
            raise AgentError("falta el id de la tarea")
        _number, found = resolve_task_ref(self.list_tasks(), task_id)
        if self.vault_ops is not None:
            finished = self.vault_ops.complete_task(
                _stable_number(found.id, "task-"),
                self._local_stamp(),
            )
            if finished is None:
                raise AgentError(f"la tarea {found.id} no está pendiente")
            return _task_from_vault(finished, found.actor, self.default_timezone)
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
    ) -> ReminderRecord | DateOnlyReminder:
        zone_name = self.default_timezone if timezone is None or timezone.strip() == "" else timezone.strip()
        zone_name = _require_zone(zone_name)
        if _DATE_ONLY.fullmatch(due_at.strip()):
            return self._hold_for_time(
                message,
                due_at.strip(),
                target_channel=target_channel,
                target_chat_id=target_chat_id,
                scope=scope,
                timezone_name=zone_name,
                actor=actor,
            )
        instant, label = _to_utc(due_at, zone_name)
        if instant <= self._now():
            raise AgentError("el recordatorio tiene que ser en el futuro")
        channel = target_channel.strip()
        chat = target_chat_id.strip()
        if channel == "" or chat == "":
            raise AgentError("falta el canal para el recordatorio")
        if self.vault_ops is not None:
            due_local = instant.astimezone(ZoneInfo(label)).strftime("%Y-%m-%d %H:%M")
            stored = self.vault_ops.add_reminder(
                message=_required_text(message),
                scope=_scope(scope),
                due_local=due_local,
            )
            self.store.upsert_delivery(
                f"R{stored.number}",
                channel,
                chat,
                0,
                self._now(),
            )
            return _reminder_from_vault(
                stored,
                self.default_timezone,
                channel=channel,
                chat=chat,
                attempts=0,
                actor=_actor(actor),
            )
        record = self.store.insert_reminder(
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
        return record

    def list_reminders(self, scope: str | None = None) -> tuple[ReminderRecord, ...]:
        chosen = None if scope is None else _scope(scope)
        if self.vault_ops is not None:
            rows = tuple(self._reminder_row(item) for item in self.vault_ops.list_reminders())
            if chosen is None:
                return rows
            return tuple(item for item in rows if item.scope == chosen)
        return self.store.list_reminders(chosen)

    def cancel_reminder(self, reminder_id: str) -> ReminderRecord:
        if reminder_id.strip() == "":
            raise AgentError("falta el id del recordatorio")
        _number, found = resolve_reminder_ref(self.list_reminders(), reminder_id)
        if self.vault_ops is not None:
            stored = self.vault_ops.set_reminder_status(
                _stable_number(found.id, "rem-"),
                "cancelled",
                None,
            )
            if stored is None:
                raise AgentError(f"el recordatorio {found.id} no está programado")
            return self._reminder_row(stored)
        return self.store.cancel_reminder(found.id)

    def migrate_legacy_sqlite_if_needed(self) -> None:
        """Copia ``user_tasks`` y ``reminders`` si las notas todavía no existen."""
        ops = self.vault_ops
        if ops is None:
            return
        if not ops.file_exists(TASKS_PATH):
            tasks = tuple(sorted(self.store.list_user_tasks(), key=lambda item: (item.created_at, item.id)))
            if tasks:
                ops.import_tasks(
                    tuple(
                        TaskSeed(
                            title=item.title,
                            notes=item.notes,
                            scope=item.scope,
                            status=item.status.value,
                            completed_at=item.completed_at,
                        )
                        for item in tasks
                    )
                )
        if not ops.file_exists(REMINDERS_PATH):
            reminders = tuple(
                sorted(self.store.list_reminders(), key=lambda item: (item.due_at, item.id))
            )
            if reminders:
                ops.import_reminders(
                    tuple(
                        ReminderSeed(
                            message=item.message,
                            scope=item.scope,
                            status=item.status.value,
                            due_at=item.due_at,
                            timezone=item.timezone,
                            fired_at=item.fired_at,
                        )
                        for item in reminders
                    )
                )
                for index, item in enumerate(reminders, start=1):
                    self.store.upsert_delivery(
                        f"R{index}",
                        item.target_channel,
                        item.target_chat_id,
                        item.attempts,
                        self._now(),
                    )

    def claim_due_reminders(
        self,
        now_utc: datetime,
        *,
        target_channel: str = "telegram",
        max_catchup_hours: int = 24,
    ) -> tuple[ReminderRecord, ...]:
        if self.vault_ops is None:
            return self.store.claim_due_reminders(
                now_utc,
                target_channel=target_channel,
                max_catchup_hours=max_catchup_hours,
            )
        found = self.vault_ops.claim_due(
            now_utc,
            meta_for=self.store.get_delivery,
            last_chat=lambda: self.store.last_channel_chat(target_channel),
            target_channel=target_channel,
            catchup_hours=max_catchup_hours,
        )
        rows: list[ReminderRecord] = []
        for item in found:
            ref = f"R{item.number}"
            meta = self.store.get_delivery(ref)
            attempts = 0 if meta is None else meta[2]
            if item.chat and (meta is None or meta[1].strip() == ""):
                self.store.upsert_delivery(ref, item.channel or target_channel, item.chat, attempts, self._now())
            rows.append(self._reminder_row(item))
        return tuple(rows)

    def mark_reminder_fired(self, reminder_id: str, fired_at: datetime) -> ReminderRecord:
        if self.vault_ops is None:
            return self.store.mark_reminder_fired(reminder_id, fired_at)
        number = _stable_number(reminder_id, "rem-")
        when = fired_at if fired_at.tzinfo is not None else fired_at.replace(tzinfo=UTC)
        stored = self.vault_ops.set_reminder_status(
            number,
            "fired",
            when.astimezone(ZoneInfo(self.default_timezone)).strftime("%Y-%m-%d %H:%M"),
        )
        if stored is None:
            raise AgentError(f"el recordatorio {reminder_id} no está programado")
        return self._reminder_row(stored)

    def record_reminder_delivery_failure(
        self,
        reminder_id: str,
        max_attempts: int = 3,
    ) -> ReminderRecord:
        if self.vault_ops is None:
            return self.store.record_reminder_delivery_failure(reminder_id, max_attempts)
        number = _stable_number(reminder_id, "rem-")
        attempts = self.store.bump_delivery_attempt(f"R{number}", self._now())
        stored: VaultReminder | None
        if attempts >= max_attempts:
            stored = self.vault_ops.set_reminder_status(number, "failed", self._local_stamp())
        else:
            stored = _find_reminder(self.vault_ops.list_reminders(), number)
        if stored is None:
            raise AgentError(f"el recordatorio {reminder_id} no está programado")
        return self._reminder_row(stored)

    def _reminder_row(self, item: VaultReminder) -> ReminderRecord:
        meta = self.store.get_delivery(f"R{item.number}")
        channel = item.channel or ("" if meta is None else meta[0])
        chat = item.chat or ("" if meta is None else meta[1])
        attempts = item.attempts if item.attempts else (0 if meta is None else meta[2])
        return _reminder_from_vault(
            item,
            self.default_timezone,
            channel=channel or "telegram",
            chat=chat,
            attempts=attempts,
            actor="user",
        )

    def _hold_for_time(
        self,
        message: str,
        target_date: str,
        *,
        target_channel: str,
        target_chat_id: str,
        scope: str,
        timezone_name: str,
        actor: str,
    ) -> DateOnlyReminder:
        today = self._now().astimezone(ZoneInfo(timezone_name)).date()
        chosen = datetime.fromisoformat(target_date).date()
        if chosen < today:
            raise AgentError("el recordatorio tiene que ser en el futuro")
        clean = _required_text(message)
        channel = target_channel.strip()
        chat = target_chat_id.strip()
        if channel == "" or chat == "":
            raise AgentError("falta el canal para el recordatorio")
        created = self._now()
        self.store.upsert_pending_reminder(
            actor=_actor(actor),
            target_chat_id=chat,
            target_channel=channel,
            scope=_scope(scope),
            message=clean,
            target_date=target_date,
            created_at=created,
            expires_at=created + timedelta(minutes=30),
        )
        return DateOnlyReminder(target_date=target_date, message=clean)

    def _now(self) -> datetime:
        moment = self._clock()
        if moment.tzinfo is None:
            return moment.replace(tzinfo=UTC)
        return moment.astimezone(UTC)

    def _local_stamp(self) -> str:
        return self._now().astimezone(ZoneInfo(self.default_timezone)).strftime("%Y-%m-%d %H:%M")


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


_DATE_ONLY = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_TIME_NUMBER = re.compile(
    r"(?:a las\s+)?(\d{1,2})(?::(\d{2}))?\s*(hs|de la manana|de la tarde|de la noche)?"
)


def parse_time_expression(text: str) -> tuple[int, int] | None:
    """Hora local dicha en castellano. ``None`` si no hay una hora."""
    folded = _fold_time(text)
    if "medianoche" in folded:
        return (0, 0)
    if "mediodia" in folded:
        return (12, 0)
    match = _TIME_NUMBER.search(folded)
    if match is None:
        return None
    hour = int(match.group(1))
    minute = int(match.group(2) or "0")
    hint = match.group(3) or ""
    if minute > 59 or hour > 23:
        return None
    if hint == "de la tarde" and hour < 12:
        hour += 12
    elif hint == "de la noche" and hour < 12:
        hour = 0 if hour == 12 else hour + 12
    elif hint == "de la manana" and hour == 12:
        hour = 0
    if hour > 23:
        return None
    return (hour, minute)


def is_cancel_expression(text: str) -> bool:
    """True si la persona no quiere el aviso que quedó a medias."""
    folded = _fold_time(text)
    return any(phrase in folded for phrase in ("cancela", "deja", "olvidate", "no importa"))


is_reminder_cancellation = is_cancel_expression


def _fold_time(text: str) -> str:
    ascii_text = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode("ascii")
    return " ".join(ascii_text.casefold().split())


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


def _task_from_vault(item: VaultTask, actor: str, timezone_name: str) -> UserTaskRecord:
    status = UserTaskStatus(item.status if item.status in {"pending", "done", "cancelled"} else "pending")
    completed = None
    if item.when_local and status is not UserTaskStatus.PENDING:
        completed = _wall_to_utc(item.when_local, timezone_name)
    return UserTaskRecord(
        id=f"task-{item.number}",
        title=item.title,
        scope=item.scope,
        status=status,
        notes=item.notes,
        created_at=item.created_at or "2000-01-01T00:00:00+00:00",
        completed_at=completed,
        actor=actor,
    )


def _reminder_from_vault(
    item: VaultReminder,
    timezone_name: str,
    *,
    channel: str,
    chat: str,
    attempts: int,
    actor: str,
) -> ReminderRecord:
    zone = item.timezone or timezone_name
    fired = None
    if item.status == "fired" and item.when_local:
        fired = _wall_to_utc(item.when_local, zone)
    return ReminderRecord(
        id=f"rem-{item.number}",
        message=item.message,
        scope=item.scope,
        due_at=_wall_to_utc(item.due_local, zone),
        timezone=zone,
        target_channel=channel,
        target_chat_id=chat,
        status=ReminderStatus(item.status),
        attempts=attempts,
        created_at=_wall_to_utc(item.due_local, zone),
        fired_at=fired,
        actor=actor,
    )


def _wall_to_utc(stamp: str, timezone_name: str) -> str:
    try:
        zone = ZoneInfo(timezone_name)
    except ZoneInfoNotFoundError:
        zone = ZoneInfo("UTC")
    parsed = datetime.strptime(stamp, "%Y-%m-%d %H:%M").replace(tzinfo=zone)
    return parsed.astimezone(UTC).isoformat(timespec="seconds")


def _stable_number(item_id: str, prefix: str) -> int:
    token = item_id.strip()
    if token.startswith(prefix) and token[len(prefix) :].isdigit():
        return int(token[len(prefix) :])
    if len(token) >= 2 and token[0] in {"R", "r"} and token[1:].isdigit():
        return int(token[1:])
    if token.isdigit():
        return int(token)
    raise AgentError(f"no existe el id {item_id}")


def _find_reminder(rows: tuple[VaultReminder, ...], number: int) -> VaultReminder | None:
    for item in rows:
        if item.number == number:
            return item
    return None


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
