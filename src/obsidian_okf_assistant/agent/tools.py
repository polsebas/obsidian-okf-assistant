"""Catálogo de tools del agente. Todas pasan por ``ToolGateway``."""

from __future__ import annotations

import hashlib
import json
import logging
from collections.abc import Callable
from contextvars import ContextVar, Token

from obsidian_okf_assistant.agent.errors import (
    ApprovalError,
    BudgetExceededError,
    PolicyDeniedError,
    SkillLoadError,
)
from obsidian_okf_assistant.agent.policy import ToolGateway
from obsidian_okf_assistant.memory.errors import MemoryPersistenceError
from obsidian_okf_assistant.vault.errors import (
    VaultConflictError,
    VaultPathError,
    VaultValidationError,
)
from obsidian_okf_assistant.vault.parse import resolve_inside_vault

_LOG = logging.getLogger("obsidian_okf_assistant.agent")
_OBSERVATIONS: ContextVar[list[dict[str, str]] | None] = ContextVar(
    "okf_tool_observations",
    default=None,
)
_TURN_TASK: ContextVar[str | None] = ContextVar("okf_turn_task", default=None)
_TURN_CHANNEL: ContextVar[tuple[str, str] | None] = ContextVar(
    "okf_turn_channel",
    default=None,
)
_RECOVERABLE = (
    PolicyDeniedError,
    VaultPathError,
    VaultValidationError,
    VaultConflictError,
    ApprovalError,
    SkillLoadError,
)
_INBOX_HINT = "Usa una ruta bajo Inbox/ terminada en .md, por ejemplo: Inbox/nota-rapida.md"


def start_turn_task(task_id: str) -> Token[str | None]:
    """Fija la tarea del turno para que el modelo no invente un ``task_id``."""
    return _TURN_TASK.set(task_id)


def finish_turn_task(token: Token[str | None]) -> None:
    _TURN_TASK.reset(token)


def start_turn_channel(
    channel: str | None,
    chat_id: str | None,
) -> Token[tuple[str, str] | None]:
    """Recuerda dónde entregar un recordatorio pedido en este turno."""
    if channel is None or channel.strip() == "":
        return _TURN_CHANNEL.set(None)
    return _TURN_CHANNEL.set((channel.strip(), (chat_id or "").strip()))


def finish_turn_channel(token: Token[tuple[str, str] | None]) -> None:
    _TURN_CHANNEL.reset(token)


def turn_task_id() -> str | None:
    """Tarea del turno, si el runtime ya la fijó."""
    return _TURN_TASK.get()


def turn_channel() -> tuple[str | None, str | None]:
    current = _TURN_CHANNEL.get()
    if current is None:
        return None, None
    return current


def start_tool_observations() -> Token[list[dict[str, str]] | None]:
    """Abre la lista de rechazos del turno en curso."""
    return _OBSERVATIONS.set([])


def finish_tool_observations(
    token: Token[list[dict[str, str]] | None],
) -> tuple[dict[str, str], ...]:
    """Cierra la lista y devuelve los rechazos vistos en el turno."""
    notes = tuple(_OBSERVATIONS.get() or ())
    _OBSERVATIONS.reset(token)
    return notes


def build_agent_tools(gateway: ToolGateway) -> list[Callable[..., str]]:
    """Tools que el agente puede invocar. Sin aprobar, rechazar ni borrar directo."""

    def read_note(source_path: str) -> str:
        """Lee una nota del vault."""
        return _call(gateway, "read_note", {"source_path": source_path}, source_path=source_path)

    def search_memory(text: str) -> str:
        """Busca en la memoria del vault y de la sesión."""
        return _call(gateway, "search_memory", {"text": text})

    def expand_evidence(fact_id: str) -> str:
        """Expande la evidencia de un hecho."""
        return _call(gateway, "expand_evidence", {"fact_id": fact_id})

    def audit_unlinked() -> str:
        """Lista notas sin enlaces de entrada."""
        return _call(gateway, "audit_unlinked", {})

    def load_skill(name: str) -> str:
        """Carga el cuerpo de una skill."""
        return _call(gateway, "load_skill", {"name": name})

    def load_skill_resource(name: str, relative_path: str) -> str:
        """Lee un recurso citado por una skill."""
        return _call(
            gateway,
            "load_skill_resource",
            {"name": name, "relative_path": relative_path},
        )

    def record_semantic_fact(fact_id: str, text: str) -> str:
        """Anota un hecho semántico de la sesión."""
        return _call(gateway, "record_semantic_fact", {"fact_id": fact_id, "text": text})

    def create_inbox_note(source_path: str, content: str) -> str:
        """Crea una nota nueva estrictamente bajo Inbox/."""
        return _call(
            gateway,
            "create_inbox_note",
            {"source_path": source_path, "content": content},
            source_path=source_path,
        )

    def propose_write(
        task_id: str,
        source_path: str,
        content: str,
        summary: str,
        expected_sha256: str | None = None,
    ) -> str:
        """Prepara una edición. Si no hay hash, congela el SHA-256 actual del disco."""
        frozen = expected_sha256 if expected_sha256 is not None else _disk_sha256(gateway, source_path)
        return _call(
            gateway,
            "propose_write",
            {
                "task_id": _active_task(task_id),
                "source_path": source_path,
                "content": content,
                "summary": summary,
                "expected_sha256": frozen,
            },
            source_path=source_path,
        )

    def propose_delete(task_id: str, source_path: str, summary: str) -> str:
        """Prepara un borrado. No mueve el archivo."""
        return _call(
            gateway,
            "propose_delete",
            {"task_id": _active_task(task_id), "source_path": source_path, "summary": summary},
            source_path=source_path,
        )

    def save_onboarding_progress(patch_json: str, increment_reask: bool = False) -> str:
        """Actualiza el borrador de la entrevista. No escribe notas ni YAML."""
        return _call(
            gateway,
            "save_onboarding_progress",
            {"patch_json": patch_json, "increment_reask": increment_reask},
        )

    def propose_onboarding_commit(task_id: str, summary: str) -> str:
        """Prepara la tarjeta única del lote. No escribe el vault."""
        return _call(
            gateway,
            "propose_onboarding_commit",
            {"task_id": _active_task(task_id), "summary": summary},
        )

    def add_task(title: str, scope: str = "personal", notes: str = "") -> str:
        """Anota un pendiente operativo. No escribe el vault."""
        return _call(
            gateway,
            "add_task",
            {"title": title, "scope": scope, "notes": notes},
        )

    def list_tasks(scope: str | None = None) -> str:
        """Lista pendientes. Sin scope, devuelve todos."""
        payload: dict[str, object] = {}
        if scope is not None:
            payload["scope"] = scope
        return _call(gateway, "list_tasks", payload)

    def complete_task(task_id: str) -> str:
        """Marca un pendiente como hecho."""
        return _call(gateway, "complete_task", {"task_id": task_id})

    def schedule_reminder(
        message: str,
        due_at: str,
        scope: str = "personal",
        timezone: str | None = None,
        target_channel: str | None = None,
        target_chat_id: str | None = None,
    ) -> str:
        """Programa un aviso solo si la persona lo pidió."""
        payload: dict[str, object] = {
            "message": message,
            "due_at": due_at,
            "scope": scope,
        }
        if timezone is not None:
            payload["timezone"] = timezone
        if target_channel is not None:
            payload["target_channel"] = target_channel
        if target_chat_id is not None:
            payload["target_chat_id"] = target_chat_id
        return _call(gateway, "schedule_reminder", payload)

    def list_reminders(scope: str | None = None) -> str:
        """Lista recordatorios. Sin scope, devuelve todos."""
        payload: dict[str, object] = {}
        if scope is not None:
            payload["scope"] = scope
        return _call(gateway, "list_reminders", payload)

    def cancel_reminder(reminder_id: str) -> str:
        """Cancela un recordatorio que todavía no se envió."""
        return _call(gateway, "cancel_reminder", {"reminder_id": reminder_id})

    return [
        read_note,
        search_memory,
        expand_evidence,
        audit_unlinked,
        load_skill,
        load_skill_resource,
        record_semantic_fact,
        create_inbox_note,
        propose_write,
        propose_delete,
        save_onboarding_progress,
        propose_onboarding_commit,
        add_task,
        list_tasks,
        complete_task,
        schedule_reminder,
        list_reminders,
        cancel_reminder,
    ]


def _call(
    gateway: ToolGateway,
    name: str,
    payload: dict[str, object],
    *,
    source_path: str | None = None,
) -> str:
    _LOG.info("tool %s path=%s", name, source_path or "")
    try:
        result = gateway.invoke(name, payload)
    except (BudgetExceededError, MemoryPersistenceError):
        raise
    except _RECOVERABLE as exc:
        _LOG.warning("tool %s rechazada: %s", name, exc)
        return _observation(name, exc)
    _LOG.info("tool %s ok", name)
    return result


def _observation(name: str, exc: BaseException) -> str:
    hint = _hint(name, exc)
    code = _code(exc)
    note = {"tool": name, "error_code": code, "message": str(exc)}
    if hint:
        note["hint"] = hint
    current = _OBSERVATIONS.get()
    if current is not None:
        current.append(note)
    payload: dict[str, object] = {"ok": False, "error_code": code, "message": str(exc)}
    if hint:
        payload["hint"] = hint
    return json.dumps(payload, ensure_ascii=False)


def _code(exc: BaseException) -> str:
    if isinstance(exc, PolicyDeniedError):
        return "POLICY_DENIED"
    if isinstance(exc, VaultPathError):
        return "VAULT_PATH"
    if isinstance(exc, VaultValidationError):
        return "VALIDATION_ERROR"
    if isinstance(exc, VaultConflictError):
        return "VAULT_CONFLICT"
    if isinstance(exc, ApprovalError):
        return "APPROVAL"
    if isinstance(exc, SkillLoadError):
        return "SKILL_LOAD"
    return "TOOL_ERROR"


_NEW_FRONTMATTER_HINT = (
    "Las notas nuevas deben comenzar con frontmatter YAML válido, por ejemplo:\n---\ntype: note\n---"
)
_KEEP_FRONTMATTER_HINT = (
    "La nota original tiene frontmatter YAML (--- ... ---). "
    "Debes preservarlo completo al proponer la edición."
)


def _hint(name: str, exc: BaseException) -> str:
    if name == "create_inbox_note" and isinstance(exc, PolicyDeniedError) and "Inbox/" in str(exc):
        return _INBOX_HINT
    if isinstance(exc, VaultValidationError) and "nota nueva" in str(exc):
        return _NEW_FRONTMATTER_HINT
    if isinstance(exc, VaultValidationError) and "frontmatter original" in str(exc):
        return _KEEP_FRONTMATTER_HINT
    return ""


def _active_task(task_id: str) -> str:
    active = _TURN_TASK.get()
    return active if active else task_id


def _disk_sha256(gateway: ToolGateway, source_path: str) -> str | None:
    path = resolve_inside_vault(gateway.vault.vault_root, source_path)
    if not path.is_file():
        return None
    return hashlib.sha256(path.read_bytes()).hexdigest()
