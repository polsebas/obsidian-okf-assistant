"""Tareas y recordatorios en el vault. SQLite no es la fuente de verdad."""

from __future__ import annotations

import logging
import os
import tempfile
import threading
from collections.abc import Callable, Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Literal
from uuid import uuid4
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import BaseModel, ConfigDict

from obsidian_okf_assistant.agent.errors import AgentError
from obsidian_okf_assistant.vault.errors import VaultPathError, VaultValidationError
from obsidian_okf_assistant.vault.parse import parse_text, resolve_inside_vault
from obsidian_okf_assistant.vault.validate import ValidationEngine

_LOG = logging.getLogger("obsidian_okf_assistant.agent")
TASKS_PATH = "_meta/tareas.md"
REMINDERS_PATH = "_meta/recordatorios.md"
_CHECKBOX_MARKS = (" ", "x", "X", "-")
_REMINDER_KINDS = {
    "enviado": "fired",
    "cancelado": "cancelled",
    "vencido": "expired",
    "fallido": "failed",
}
_STATUS_KIND = {value: key for key, value in _REMINDER_KINDS.items()}


class VaultTask(BaseModel):
    """Tarea leída de ``_meta/tareas.md``."""

    model_config = ConfigDict(frozen=True)

    number: int
    title: str
    notes: str = ""
    scope: str = "personal"
    status: str = "pending"
    when_local: str | None = None
    created_at: str = ""


class VaultReminder(BaseModel):
    """Recordatorio leído de ``_meta/recordatorios.md``."""

    model_config = ConfigDict(frozen=True)

    number: int
    message: str
    scope: str = "personal"
    due_local: str
    status: str = "scheduled"
    when_local: str | None = None
    timezone: str = "UTC"
    channel: str = ""
    chat: str = ""
    attempts: int = 0


class TaskSeed(BaseModel):
    """Fila legacy que se copia una sola vez al vault."""

    model_config = ConfigDict(frozen=True)

    title: str
    notes: str = ""
    scope: str = "personal"
    status: str = "pending"
    completed_at: str | None = None


class ReminderSeed(BaseModel):
    """Fila legacy de un aviso. ``due_at`` está en UTC."""

    model_config = ConfigDict(frozen=True)

    message: str
    scope: str = "personal"
    status: str = "scheduled"
    due_at: str
    timezone: str = "UTC"
    fired_at: str | None = None


class Node(BaseModel):
    """Línea de una nota. El texto libre no se reinterpreta."""

    model_config = ConfigDict(frozen=True)

    kind: Literal["text", "task", "reminder"]
    text: str = ""
    token: str = ""
    number: int | None = None
    title: str = ""
    notes: str = ""
    scope: str = "personal"
    status: str = "pending"
    when_local: str | None = None
    due_local: str = ""
    message: str = ""


class Section(BaseModel):
    """Bloque bajo un ``##``. El preámbulo no tiene encabezado."""

    model_config = ConfigDict(frozen=True)

    heading: str | None
    nodes: tuple[Node, ...]


class VaultOpsStore:
    """Lee y escribe las dos notas con lock, validación y reemplazo atómico."""

    def __init__(
        self,
        vault_root: Path,
        timezone_name: str,
        *,
        clock_fn: Callable[[], datetime] | None = None,
    ) -> None:
        self.vault_root = vault_root
        self.timezone_name = timezone_name
        self._zone = _zone(timezone_name)
        self._clock = clock_fn or (lambda: datetime.now(UTC))
        self._lock = threading.Lock()
        self._dirty = False
        self._last_sync_at: datetime | None = None
        self._snapshot: dict[str, tuple[int, int] | None] = {}
        self._capture_snapshot()

    def mark_dirty(self) -> None:
        """El próximo tick puede resincronizar el grafo."""
        with self._lock:
            self._dirty = True

    def file_exists(self, relative: str) -> bool:
        with self._lock:
            return self._is_file(relative)

    def list_tasks(self) -> tuple[VaultTask, ...]:
        with self._lock:
            _front, sections = self._read(TASKS_PATH, "Tareas", "task")
            found = [_as_task(node) for node in _iter_kind(_number(sections, "task"), "task")]
        found.sort(key=lambda item: item.number)
        return tuple(found)

    def list_reminders(self) -> tuple[VaultReminder, ...]:
        with self._lock:
            _front, sections = self._read(REMINDERS_PATH, "Recordatorios", "reminder")
            found = [
                _as_reminder(node, self.timezone_name)
                for node in _iter_kind(_number(sections, "reminder"), "reminder")
            ]
        found.sort(key=lambda item: item.number)
        return tuple(found)

    def add_task(self, *, title: str, scope: str, notes: str) -> VaultTask:
        token = uuid4().hex
        node = Node(
            kind="task",
            token=token,
            title=_one_line(title),
            notes=_one_line(notes),
            scope=_scope_name(scope),
            status="pending",
        )
        with self._lock:
            sections = self._saved_tasks(_append(self._task_sections(), _scope_name(scope), node))
            return _as_task(_require_token(sections, token))

    def complete_task(self, number: int, when_local: str) -> VaultTask | None:
        return self._set_task_status(number, "done", when_local)

    def add_reminder(self, *, message: str, scope: str, due_local: str) -> VaultReminder:
        token = uuid4().hex
        node = Node(
            kind="reminder",
            token=token,
            message=_one_line(message),
            scope=_scope_name(scope),
            due_local=due_local,
            status="scheduled",
        )
        with self._lock:
            sections = self._saved_reminders(
                _append(self._reminder_sections(), "Programados", node)
            )
            return _as_reminder(_require_token(sections, token), self.timezone_name)

    def set_reminder_status(
        self,
        number: int,
        status: str,
        when_local: str | None,
    ) -> VaultReminder | None:
        with self._lock:
            sections = _number(self._reminder_sections(), "reminder")
            updated, found = _replace_reminder(sections, number, status, when_local)
            if not found:
                return None
            saved = self._saved_reminders(updated)
            for node in _iter_kind(saved, "reminder"):
                if node.number == number:
                    return _as_reminder(node, self.timezone_name)
        return None

    def import_tasks(self, seeds: Sequence[TaskSeed]) -> None:
        """Copia filas legacy solo si la nota todavía no existe."""
        with self._lock:
            if self._is_file(TASKS_PATH):
                return
            pending: dict[str, list[Node]] = {}
            history: list[Node] = []
            for index, seed in enumerate(seeds, start=1):
                status = seed.status if seed.status in {"pending", "done", "cancelled"} else "pending"
                when = _wall_from_iso(seed.completed_at, self._zone) if seed.completed_at else None
                node = Node(
                    kind="task",
                    number=index,
                    title=_one_line(seed.title),
                    notes=_one_line(seed.notes),
                    scope=_scope_name(seed.scope),
                    status=status,
                    when_local=when,
                )
                if status == "pending":
                    pending.setdefault(node.scope, []).append(node)
                else:
                    history.append(node)
            sections = [
                Section(heading=scope, nodes=tuple(nodes)) for scope, nodes in pending.items()
            ]
            sections.append(Section(heading="Historial", nodes=tuple(history)))
            self._publish(TASKS_PATH, _render(_front_for("Tareas"), tuple(sections), self._local_now()))

    def import_reminders(self, seeds: Sequence[ReminderSeed]) -> None:
        """Copia avisos legacy solo si la nota todavía no existe."""
        with self._lock:
            if self._is_file(REMINDERS_PATH):
                return
            scheduled: list[Node] = []
            history: list[Node] = []
            for index, seed in enumerate(seeds, start=1):
                zone = _zone(seed.timezone or self.timezone_name)
                status = seed.status if seed.status in _STATUS_KIND or seed.status == "scheduled" else "scheduled"
                when_source = seed.fired_at or seed.due_at
                node = Node(
                    kind="reminder",
                    number=index,
                    message=_one_line(seed.message),
                    scope=_scope_name(seed.scope),
                    due_local=_wall_from_iso(seed.due_at, zone),
                    status=status,
                    when_local=None if status == "scheduled" else _wall_from_iso(when_source, zone),
                )
                if status == "scheduled":
                    scheduled.append(node)
                else:
                    history.append(node)
            sections = (
                Section(heading="Programados", nodes=tuple(scheduled)),
                Section(heading="Historial", nodes=tuple(history)),
            )
            self._publish(
                REMINDERS_PATH,
                _render(_front_for("Recordatorios"), sections, self._local_now()),
            )

    def claim_due(
        self,
        now: datetime,
        *,
        meta_for: Callable[[str], tuple[str, str, int] | None],
        last_chat: Callable[[], str | None],
        target_channel: str = "telegram",
        catchup_hours: int = 24,
    ) -> tuple[VaultReminder, ...]:
        """Marca vencidos y devuelve los que tienen un chat para despachar."""
        with self._lock:
            sections = _number(self._reminder_sections(), "reminder")
            moment = _as_utc(now)
            expired: set[int] = set()
            failed: set[int] = set()
            ready: list[VaultReminder] = []
            for node in _iter_kind(sections, "reminder"):
                if node.status != "scheduled" or node.number is None:
                    continue
                due = _due_utc(node.due_local, self._zone)
                if due is None:
                    continue
                if moment - due >= timedelta(hours=catchup_hours):
                    expired.add(node.number)
                    continue
                if due > moment:
                    continue
                ref = f"R{node.number}"
                meta = meta_for(ref)
                if meta is not None and meta[2] >= 3:
                    failed.add(node.number)
                    continue
                if meta is not None and meta[0].strip() not in {"", target_channel}:
                    continue
                chat = meta[1].strip() if meta is not None and meta[1].strip() else ""
                channel = (meta[0].strip() if meta is not None and meta[0].strip() else "") or target_channel
                if chat == "":
                    fallback = last_chat()
                    chat = fallback.strip() if isinstance(fallback, str) else ""
                if chat == "":
                    _LOG.warning("recordatorio %s sin chat autorizado", ref)
                    continue
                ready.append(
                    _as_reminder(node, self.timezone_name).model_copy(
                        update={
                            "channel": channel,
                            "chat": chat,
                            "attempts": 0 if meta is None else meta[2],
                        }
                    )
                )
            if expired or failed:
                sections = _stamp_closed(sections, expired, failed, self._local_now())
                self._saved_reminders(sections)
            return tuple(ready)

    def normalize(self) -> None:
        """Reescribe las dos notas si existen, asignando ``#N`` y ``RN``."""
        with self._lock:
            if self._is_file(TASKS_PATH):
                self._saved_tasks(self._task_sections())
            if self._is_file(REMINDERS_PATH):
                self._saved_reminders(self._reminder_sections())

    def maybe_sync_vault(
        self,
        sync_fn: Callable[[], object],
        *,
        now: datetime,
        interval_seconds: int = 300,
        force: bool = False,
    ) -> bool:
        """Sincroniza si ``force`` o si hubo cambios y pasó el intervalo."""
        with self._lock:
            changed = self._dirty or self._external_change()
            if not force and not changed:
                return False
            if not force and self._last_sync_at is not None:
                elapsed = (_as_utc(now) - _as_utc(self._last_sync_at)).total_seconds()
                if elapsed < interval_seconds:
                    return False
            sync_fn()
            self._dirty = False
            self._capture_snapshot()
            self._last_sync_at = _as_utc(now)
            return True

    def _task_sections(self) -> tuple[Section, ...]:
        _front, sections = self._read(TASKS_PATH, "Tareas", "task")
        return sections

    def _reminder_sections(self) -> tuple[Section, ...]:
        _front, sections = self._read(REMINDERS_PATH, "Recordatorios", "reminder")
        return sections

    def _saved_tasks(self, sections: tuple[Section, ...]) -> tuple[Section, ...]:
        saved = _rebuild_tasks(sections, self._local_now())
        front, _current = self._read(TASKS_PATH, "Tareas", "task")
        self._publish(TASKS_PATH, _render(front, saved, self._local_now()))
        return saved

    def _saved_reminders(self, sections: tuple[Section, ...]) -> tuple[Section, ...]:
        saved = _rebuild_reminders(sections, self._local_now())
        front, _current = self._read(REMINDERS_PATH, "Recordatorios", "reminder")
        self._publish(REMINDERS_PATH, _render(front, saved, self._local_now()))
        return saved

    def _set_task_status(self, number: int, status: str, when_local: str) -> VaultTask | None:
        with self._lock:
            sections = _number(self._task_sections(), "task")
            updated, found = _replace_task(sections, number, status, when_local)
            if not found:
                return None
            saved = self._saved_tasks(updated)
            for node in _iter_kind(saved, "task"):
                if node.number == number:
                    return _as_task(node)
        return None

    def _read(self, relative: str, title: str, kind: Literal["task", "reminder"]) -> tuple[str, tuple[Section, ...]]:
        path = self._destination(relative)
        if not path.is_file():
            return _front_for(title), ()
        front, body = _split_front(path.read_text(encoding="utf-8"), title)
        return front, _parse_body(body, kind)

    def _publish(self, relative: str, content: str) -> None:
        try:
            destination = resolve_inside_vault(self.vault_root, relative)
            ValidationEngine().require(parse_text(relative, content))
            if destination.is_file() and destination.read_text(encoding="utf-8") == content:
                return
            destination.parent.mkdir(parents=True, exist_ok=True)
            descriptor, temporary = tempfile.mkstemp(
                dir=destination.parent,
                prefix=f".{destination.name}.",
                suffix=".tmp",
            )
            try:
                with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
                    handle.write(content)
                    handle.flush()
                    os.fsync(handle.fileno())
                os.replace(temporary, destination)
            except OSError:
                if Path(temporary).exists():
                    Path(temporary).unlink()
                raise
        except (OSError, VaultPathError, VaultValidationError) as exc:
            _LOG.warning("no se pudo escribir %s: %s", relative, type(exc).__name__)
            raise AgentError(f"no pude escribir {relative}") from exc
        self._dirty = True
        self._remember(relative)

    def _destination(self, relative: str) -> Path:
        try:
            return resolve_inside_vault(self.vault_root, relative)
        except VaultPathError:
            return self.vault_root / relative

    def _is_file(self, relative: str) -> bool:
        try:
            return resolve_inside_vault(self.vault_root, relative).is_file()
        except (OSError, VaultPathError):
            return False

    def _local_now(self) -> str:
        return _as_utc(self._clock()).astimezone(self._zone).strftime("%Y-%m-%d %H:%M")

    def _capture_snapshot(self) -> None:
        for relative in (TASKS_PATH, REMINDERS_PATH):
            self._snapshot[relative] = _stat(self._destination(relative))

    def _remember(self, relative: str) -> None:
        self._snapshot[relative] = _stat(self._destination(relative))

    def _external_change(self) -> bool:
        for relative in (TASKS_PATH, REMINDERS_PATH):
            if _stat(self._destination(relative)) != self._snapshot.get(relative):
                return True
        return False


def _rebuild_tasks(sections: tuple[Section, ...], now_local: str) -> tuple[Section, ...]:
    numbered = _number(sections, "task")
    loose: list[Section] = []
    pending: dict[str, list[Node]] = {}
    history_text: list[Node] = []
    history: list[Node] = []
    for section in numbered:
        texts: list[Node] = []
        for node in section.nodes:
            if node.kind != "task":
                texts.append(node)
                continue
            if node.status == "pending" and not _is_history(section.heading):
                pending.setdefault(node.scope or "personal", []).append(node)
                continue
            status = "done" if node.status == "pending" else node.status
            history.append(
                node.model_copy(update={"status": status, "when_local": node.when_local or now_local})
            )
        if _is_history(section.heading):
            history_text.extend(_visible_text(texts))
        elif _visible(texts):
            loose.append(Section(heading=section.heading, nodes=tuple(texts)))
    merged: list[Section] = []
    placed: set[str] = set()
    for section in loose:
        heading = section.heading
        extra = pending.get(heading or "", [])
        if heading is not None and heading in pending:
            merged.append(Section(heading=heading, nodes=(*section.nodes, *extra)))
            placed.add(heading)
        else:
            merged.append(section)
    for scope, nodes in pending.items():
        if scope not in placed:
            merged.append(Section(heading=scope, nodes=tuple(nodes)))
    merged.append(Section(heading="Historial", nodes=(*tuple(history_text), *tuple(history))))
    return tuple(merged)


def _rebuild_reminders(sections: tuple[Section, ...], now_local: str) -> tuple[Section, ...]:
    numbered = _number(sections, "reminder")
    loose: list[Section] = []
    scheduled: list[Node] = []
    program_text: list[Node] = []
    history_text: list[Node] = []
    history: list[Node] = []
    for section in numbered:
        texts: list[Node] = []
        for node in section.nodes:
            if node.kind != "reminder":
                texts.append(node)
                continue
            if node.status == "scheduled" and not _is_history(section.heading):
                scheduled.append(node)
            else:
                status = "fired" if node.status == "scheduled" else node.status
                history.append(
                    node.model_copy(
                        update={"status": status, "when_local": node.when_local or now_local}
                    )
                )
        if _is_program(section.heading):
            program_text = _visible_text(texts)
        elif _is_history(section.heading):
            history_text.extend(_visible_text(texts))
        elif _visible(texts):
            loose.append(Section(heading=section.heading, nodes=tuple(texts)))
    return (
        *tuple(loose),
        Section(heading="Programados", nodes=(*tuple(program_text), *tuple(scheduled))),
        Section(heading="Historial", nodes=(*tuple(history_text), *tuple(history))),
    )


def _parse_body(body: str, kind: Literal["task", "reminder"]) -> tuple[Section, ...]:
    sections: list[Section] = []
    heading: str | None = None
    bucket: list[Node] = []
    for line in body.splitlines():
        if line.startswith("## ") and line[3:].strip():
            sections.append(Section(heading=heading, nodes=tuple(bucket)))
            heading = line[3:].strip()
            bucket = []
            continue
        bucket.append(_parse_line(line, heading, kind))
    sections.append(Section(heading=heading, nodes=tuple(bucket)))
    if sections and sections[0].heading is None and not sections[0].nodes:
        sections = sections[1:]
    return tuple(sections)


def _parse_line(line: str, heading: str | None, kind: Literal["task", "reminder"]) -> Node:
    mark, body = _checkbox(line)
    if mark is None:
        return Node(kind="text", text=line)
    if kind == "task":
        parsed = _parse_task(body, mark, heading)
        return parsed if parsed is not None else Node(kind="text", text=line)
    parsed_reminder = _parse_reminder(body, mark, heading, line)
    return parsed_reminder if parsed_reminder is not None else Node(kind="text", text=line)


def _parse_task(body: str, mark: str, heading: str | None) -> Node | None:
    historic = _match_history_task(body)
    if historic is not None and (mark != " " or _is_history(heading)):
        number, title, notes, scope, when = historic
        return Node(
            kind="task",
            number=number,
            title=title,
            notes=notes,
            scope=scope or _default_scope(heading, tasks=True),
            status=_mark_status(mark),
            when_local=when,
        )
    plain = _match_plain_task(body)
    if plain is None:
        return None
    number, title, notes = plain
    return Node(
        kind="task",
        number=number,
        title=title,
        notes=notes,
        scope=_default_scope(heading, tasks=True),
        status=_mark_status(mark),
    )


def _parse_reminder(body: str, mark: str, heading: str | None, line: str) -> Node | None:
    matched = _match_reminder(body)
    if matched is None:
        if body.strip():
            _LOG.warning("recordatorio con fecha inválida: %s", line[:120])
        return None
    number, due_local, message, scope, kind_name, when = matched
    status = _REMINDER_KINDS.get(kind_name or "", _mark_status(mark, reminder=True))
    return Node(
        kind="reminder",
        number=number,
        due_local=due_local,
        message=message,
        scope=scope or _default_scope(heading, tasks=False),
        status=status,
        when_local=when,
    )


def _match_history_task(body: str) -> tuple[int | None, str, str, str, str] | None:
    text = body.strip()
    number, rest = _leading_number(text, "#")
    if not rest.endswith(")") or " [" not in rest or " (" not in rest:
        return None
    when = rest[rest.rfind("(") + 1 : -1].strip()
    if len(when) != 16 or when[10] != " ":
        return None
    try:
        datetime.strptime(when, "%Y-%m-%d %H:%M")
    except ValueError:
        return None
    before = rest[: rest.rfind("(")].rstrip()
    scope_at = before.rfind(" [")
    if scope_at < 0 or not before.endswith("]"):
        return None
    scope = before[scope_at + 2 : -1].strip()
    title_notes = before[:scope_at].strip()
    title, notes = _split_notes(title_notes)
    if title == "" or scope == "":
        return None
    return number, title, notes, scope, when


def _match_plain_task(body: str) -> tuple[int | None, str, str] | None:
    number, rest = _leading_number(body.strip(), "#")
    title, notes = _split_notes(rest)
    if title == "":
        return None
    return number, title, notes


def _match_reminder(
    body: str,
) -> tuple[int | None, str, str, str, str | None, str | None] | None:
    number, rest = _leading_number(body.strip(), "R")
    if len(rest) < 16 or rest[10] != " " or rest[13] != ":":
        return None
    due = rest[:16]
    try:
        datetime.strptime(due, "%Y-%m-%d %H:%M")
    except ValueError:
        return None
    tail = rest[16:].strip()
    if not tail.startswith("—") and not tail.startswith("-") and not tail.startswith("–"):
        return None
    tail = tail[1:].strip()
    kind_name: str | None = None
    when: str | None = None
    if tail.endswith(")"):
        opened = tail.rfind("(")
        if opened >= 0:
            label = tail[opened + 1 : -1].strip()
            kind_token = label.split(" ", 1)[0]
            if kind_token in _REMINDER_KINDS:
                kind_name = kind_token
                if label.startswith("enviado "):
                    when = label[len("enviado ") :].strip()
                tail = tail[:opened].rstrip()
    scope = ""
    if tail.endswith("]") and " [" in tail:
        scope_at = tail.rfind(" [")
        scope = tail[scope_at + 2 : -1].strip()
        tail = tail[:scope_at].rstrip()
    message = " ".join(tail.split())
    if message == "":
        return None
    return number, due, message, scope, kind_name, when


def _checkbox(line: str) -> tuple[str | None, str]:
    stripped = line.lstrip(" \t")
    if not stripped.startswith("- [") or len(stripped) < 4 or stripped[3] not in _CHECKBOX_MARKS:
        return None, ""
    if len(stripped) < 5 or stripped[4] != "]":
        return None, ""
    return stripped[3], stripped[5:].strip()


def _leading_number(text: str, prefix: str) -> tuple[int | None, str]:
    if text.startswith(prefix) and len(text) > len(prefix):
        digits = []
        for char in text[len(prefix) :]:
            if char.isdigit():
                digits.append(char)
            else:
                break
        if digits and (len(text) == len(prefix) + len(digits) or text[len(prefix) + len(digits)] == " "):
            return int("".join(digits)), text[len(prefix) + len(digits) :].strip()
    return None, text


def _split_notes(text: str) -> tuple[str, str]:
    if " — " not in text:
        return text.strip(), ""
    title, notes = text.split(" — ", 1)
    return title.strip(), notes.strip()


def _mark_status(mark: str, *, reminder: bool = False) -> str:
    if mark in {"x", "X"}:
        return "fired" if reminder else "done"
    if mark == "-":
        return "cancelled"
    return "scheduled" if reminder else "pending"


def _number(sections: tuple[Section, ...], kind: str) -> tuple[Section, ...]:
    highest = 0
    for section in sections:
        for node in section.nodes:
            if node.kind == kind and node.number is not None and node.number > highest:
                highest = node.number
    rebuilt: list[Section] = []
    for section in sections:
        nodes: list[Node] = []
        for node in section.nodes:
            if node.kind == kind and node.number is None:
                highest += 1
                nodes.append(node.model_copy(update={"number": highest}))
            else:
                nodes.append(node)
        rebuilt.append(Section(heading=section.heading, nodes=tuple(nodes)))
    return tuple(rebuilt)


def _append(sections: tuple[Section, ...], heading: str, node: Node) -> tuple[Section, ...]:
    rebuilt: list[Section] = []
    placed = False
    for section in sections:
        if not placed and section.heading == heading:
            rebuilt.append(Section(heading=heading, nodes=(*section.nodes, node)))
            placed = True
        else:
            rebuilt.append(section)
    if not placed:
        rebuilt.append(Section(heading=heading, nodes=(node,)))
    return tuple(rebuilt)


def _replace_task(
    sections: tuple[Section, ...],
    number: int,
    status: str,
    when_local: str,
) -> tuple[tuple[Section, ...], bool]:
    found = False

    def update(node: Node) -> Node:
        nonlocal found
        if node.kind == "task" and node.number == number and node.status == "pending":
            found = True
            return node.model_copy(update={"status": status, "when_local": when_local})
        return node

    return _map_nodes(sections, update), found


def _replace_reminder(
    sections: tuple[Section, ...],
    number: int,
    status: str,
    when_local: str | None,
) -> tuple[tuple[Section, ...], bool]:
    found = False

    def update(node: Node) -> Node:
        nonlocal found
        if node.kind == "reminder" and node.number == number and node.status == "scheduled":
            found = True
            return node.model_copy(update={"status": status, "when_local": when_local or node.when_local})
        return node

    return _map_nodes(sections, update), found


def _stamp_closed(
    sections: tuple[Section, ...],
    expired: set[int],
    failed: set[int],
    when_local: str,
) -> tuple[Section, ...]:
    def update(node: Node) -> Node:
        if node.kind != "reminder" or node.number is None:
            return node
        if node.number in expired:
            return node.model_copy(update={"status": "expired", "when_local": when_local})
        if node.number in failed:
            return node.model_copy(update={"status": "failed", "when_local": when_local})
        return node

    return _map_nodes(sections, update)


def _map_nodes(sections: tuple[Section, ...], update: Callable[[Node], Node]) -> tuple[Section, ...]:
    return tuple(
        Section(heading=section.heading, nodes=tuple(update(node) for node in section.nodes))
        for section in sections
    )


def _render(front: str, sections: tuple[Section, ...], now_local: str) -> str:
    lines = [front, ""]
    for section in sections:
        if section.heading is not None:
            if lines[-1] != "":
                lines.append("")
            lines.append(f"## {section.heading}")
        for node in section.nodes:
            if node.kind == "text":
                lines.append(node.text)
            elif node.kind == "task":
                lines.append(_task_line(node, now_local))
            else:
                lines.append(_reminder_line(node, now_local))
    return "\n".join(lines).rstrip() + "\n"


def _task_line(node: Node, now_local: str) -> str:
    number = node.number if node.number is not None else 0
    notes = f" — {node.notes}" if node.notes else ""
    if node.status == "pending":
        return f"- [ ] #{number} {node.title}{notes}"
    mark = "x" if node.status == "done" else "-"
    when = node.when_local or now_local
    return f"- [{mark}] #{number} {node.title}{notes} [{node.scope}] ({when})"


def _reminder_line(node: Node, now_local: str) -> str:
    number = node.number if node.number is not None else 0
    scope = node.scope or "personal"
    if node.status == "scheduled":
        return f"- [ ] R{number} {node.due_local} — {node.message} [{scope}]"
    mark = "x" if node.status == "fired" else "-"
    kind = _STATUS_KIND.get(node.status, "cancelado")
    if node.status == "fired":
        tail = f"(enviado {node.when_local or now_local})"
    else:
        tail = f"({kind})"
    return f"- [{mark}] R{number} {node.due_local} — {node.message} [{scope}] {tail}"


def _as_task(node: Node) -> VaultTask:
    return VaultTask(
        number=node.number or 0,
        title=node.title,
        notes=node.notes,
        scope=node.scope or "personal",
        status=node.status,
        when_local=node.when_local,
    )


def _as_reminder(node: Node, timezone_name: str) -> VaultReminder:
    return VaultReminder(
        number=node.number or 0,
        message=node.message,
        scope=node.scope or "personal",
        due_local=node.due_local,
        status=node.status,
        when_local=node.when_local,
        timezone=timezone_name,
    )


def _iter_kind(sections: tuple[Section, ...], kind: str) -> tuple[Node, ...]:
    return tuple(node for section in sections for node in section.nodes if node.kind == kind)


def _require_token(sections: tuple[Section, ...], token: str) -> Node:
    for section in sections:
        for node in section.nodes:
            if node.token == token:
                return node
    raise AgentError("no pude guardar el ítem")


def _visible(nodes: Sequence[Node]) -> bool:
    return any(node.kind != "text" or node.text.strip() for node in nodes)


def _visible_text(nodes: Sequence[Node]) -> list[Node]:
    if not _visible(nodes):
        return []
    return [node for node in nodes if node.kind == "text"]


def _is_history(heading: str | None) -> bool:
    return heading is not None and heading.casefold().startswith("historial")


def _is_program(heading: str | None) -> bool:
    return heading is not None and heading.casefold().startswith("programad")


def _default_scope(heading: str | None, *, tasks: bool) -> str:
    if heading is None or _is_history(heading):
        return "personal"
    if not tasks and _is_program(heading):
        return "personal"
    return heading.strip() or "personal"


def _scope_name(scope: str) -> str:
    cleaned = scope.strip()
    return cleaned or "personal"


def _one_line(value: str) -> str:
    return " ".join(value.split())


def _front_for(title: str) -> str:
    return f"---\ntype: index\ntitle: {title}\n---"


def _split_front(text: str, title: str) -> tuple[str, str]:
    if not text.startswith("---\n"):
        return _front_for(title), text
    end = text.find("\n---", 4)
    if end < 0:
        return _front_for(title), text
    front = _ensure_front(text[: end + 4], title)
    rest = text[end + 4 :].removeprefix("\n")
    return front, rest


def _ensure_front(front: str, title: str) -> str:
    body = front[4:].removesuffix("\n---")
    lines = body.splitlines()
    has_type = any(line.startswith(("type:", "tipo:")) for line in lines)
    has_title = any(line.startswith("title:") for line in lines)
    if not has_type:
        lines.insert(0, "type: index")
    if not has_title:
        lines.insert(0, f"title: {title}")
    return "---\n" + "\n".join(lines) + "\n---"


def _wall_from_iso(stamp: str | None, zone: ZoneInfo) -> str:
    if stamp is None or stamp.strip() == "":
        return _as_utc(datetime.now(UTC)).astimezone(zone).strftime("%Y-%m-%d %H:%M")
    text = stamp.strip()
    if text.endswith("Z"):
        text = f"{text[:-1]}+00:00"
    parsed = datetime.fromisoformat(text)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.astimezone(zone).strftime("%Y-%m-%d %H:%M")


def _due_utc(due_local: str, zone: ZoneInfo) -> datetime | None:
    try:
        parsed = datetime.strptime(due_local, "%Y-%m-%d %H:%M")
    except ValueError:
        return None
    return parsed.replace(tzinfo=zone).astimezone(UTC)


def _as_utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


def _zone(name: str) -> ZoneInfo:
    try:
        return ZoneInfo(name)
    except ZoneInfoNotFoundError:
        return ZoneInfo("UTC")


def _stat(path: Path) -> tuple[int, int] | None:
    try:
        if not path.is_file():
            return None
        info = path.stat()
    except OSError:
        return None
    return (info.st_mtime_ns, info.st_size)
