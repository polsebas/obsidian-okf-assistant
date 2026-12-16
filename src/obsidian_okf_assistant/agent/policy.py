"""PEP/PDP y compuerta de herramientas. Ninguna mutación saltea esta frontera."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path, PurePosixPath
from typing import Protocol

import yaml
from pydantic import BaseModel, ConfigDict, ValidationError

from obsidian_okf_assistant.agent.errors import AgentError, PolicyDeniedError
from obsidian_okf_assistant.agent.models import ApprovalCard, RiskClass
from obsidian_okf_assistant.agent.onboarding import (
    OnboardingCommitBundle,
    OnboardingPatch,
    OnboardingService,
    OnboardingStatus,
    draft_is_complete,
    observation_json,
)
from obsidian_okf_assistant.agent.skills_loader import SkillsLoader
from obsidian_okf_assistant.agent.state_store import SQLiteRuntimeStore
from obsidian_okf_assistant.agent.tasks_reminders import (
    ReminderRecord,
    TaskReminderService,
    UserTaskRecord,
    resolve_reminder_ref,
    resolve_task_ref,
)
from obsidian_okf_assistant.memory.engine import MemoryEngine
from obsidian_okf_assistant.memory.models import (
    MemoryQuery,
    OperationalEventType,
    SemanticCategory,
    SemanticRecord,
)
from obsidian_okf_assistant.vault.errors import VaultConflictError, VaultValidationError
from obsidian_okf_assistant.vault.models import WriteRequest
from obsidian_okf_assistant.vault.parse import parse_note, parse_text, resolve_inside_vault
from obsidian_okf_assistant.vault.repository import VaultRepository

_LOW = frozenset(
    {
        "read_note",
        "search_memory",
        "expand_evidence",
        "audit_unlinked",
        "load_skill",
        "load_skill_resource",
        "record_semantic_fact",
        "save_onboarding_progress",
    }
)
_MUTATING = frozenset({"create_inbox_note", "propose_write", "propose_delete"})
_TASK_READ = frozenset({"list_tasks", "list_reminders"})
_TASK_WRITE = frozenset(
    {"add_task", "complete_task", "schedule_reminder", "cancel_reminder"}
)


class PolicyEffect(StrEnum):
    """Qué puede hacer la compuerta después del PDP."""

    EXECUTE = "EXECUTE"
    PREPARE = "PREPARE"


class PolicyDecision(BaseModel):
    """Resultado del PDP. No autoriza a saltarse el efecto."""

    model_config = ConfigDict(frozen=True)

    tool_name: str
    risk: RiskClass
    effect: PolicyEffect


class ReadNotePayload(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    source_path: str


class SearchMemoryPayload(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    text: str
    scopes: tuple[str, ...] | None = None


class ExpandEvidencePayload(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    fact_id: str


class AuditUnlinkedPayload(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class LoadSkillPayload(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    name: str


class LoadSkillResourcePayload(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    name: str
    relative_path: str


class RecordSemanticFactPayload(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    fact_id: str
    text: str
    scope: str = "personal"
    category: SemanticCategory = SemanticCategory.FACT


class CreateInboxNotePayload(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    source_path: str
    content: str
    expected_sha256: str | None = None


class ProposeWritePayload(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    task_id: str
    source_path: str
    content: str
    summary: str
    expected_sha256: str | None = None


class ProposeDeletePayload(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    task_id: str
    source_path: str
    summary: str


class SaveOnboardingProgressPayload(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    patch_json: str
    increment_reask: bool = False


class ProposeOnboardingCommitPayload(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    task_id: str
    summary: str


class AddTaskPayload(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    title: str
    scope: str = "personal"
    notes: str = ""
    actor: str = "user"


class ListTasksPayload(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    scope: str | None = None


class CompleteTaskPayload(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    task_id: str


class ScheduleReminderPayload(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    message: str
    due_at: str
    scope: str = "personal"
    timezone: str | None = None
    target_channel: str | None = None
    target_chat_id: str | None = None
    actor: str = "user"


class ListRemindersPayload(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    scope: str | None = None


class CancelReminderPayload(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    reminder_id: str


_SCHEMAS: dict[str, type[BaseModel]] = {
    "read_note": ReadNotePayload,
    "search_memory": SearchMemoryPayload,
    "expand_evidence": ExpandEvidencePayload,
    "audit_unlinked": AuditUnlinkedPayload,
    "load_skill": LoadSkillPayload,
    "load_skill_resource": LoadSkillResourcePayload,
    "record_semantic_fact": RecordSemanticFactPayload,
    "create_inbox_note": CreateInboxNotePayload,
    "propose_write": ProposeWritePayload,
    "propose_delete": ProposeDeletePayload,
    "save_onboarding_progress": SaveOnboardingProgressPayload,
    "propose_onboarding_commit": ProposeOnboardingCommitPayload,
    "add_task": AddTaskPayload,
    "list_tasks": ListTasksPayload,
    "complete_task": CompleteTaskPayload,
    "schedule_reminder": ScheduleReminderPayload,
    "list_reminders": ListRemindersPayload,
    "cancel_reminder": CancelReminderPayload,
}


class ApprovalPreparer(Protocol):
    """Lo que la compuerta necesita de las tarjetas, sin importar el servicio."""

    def prepare_write(self, task_id: str, request: WriteRequest, summary: str) -> ApprovalCard:
        """Arma una tarjeta de escritura. No toca el disco."""

    def prepare_delete(self, task_id: str, source_path: str, summary: str) -> ApprovalCard:
        """Arma una tarjeta de borrado. No toca el disco."""

    def prepare_onboarding_commit(
        self,
        task_id: str,
        bundle: OnboardingCommitBundle,
        summary: str,
    ) -> ApprovalCard:
        """Arma la tarjeta del lote. No escribe notas ni YAML."""


def inbox_mode_from_values(inbox: object, profile: object) -> str:
    """`approval_gated` solo si el archivo o el perfil lo piden. Si no, `free`."""
    if isinstance(inbox, str):
        cleaned = inbox.strip()
        if cleaned == "approval_gated":
            return "approval_gated"
        if cleaned == "free":
            return "free"
    if isinstance(profile, str) and profile.strip() == "strict":
        return "approval_gated"
    return "free"


def load_inbox_mode(assistant_dir: Path) -> str:
    """Lee `.assistant/governance.yaml`. Sin archivo, o con inbox libre, queda `free`."""
    path = assistant_dir / "governance.yaml"
    if not path.is_file():
        return "free"
    try:
        loaded = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, yaml.YAMLError):
        return "approval_gated"
    if not isinstance(loaded, dict):
        return "approval_gated"
    return inbox_mode_from_values(loaded.get("inbox"), loaded.get("profile"))


class PolicyEngine:
    """PDP determinista. Si el store falla, la excepción sale y no hay permiso."""

    def __init__(
        self,
        store: SQLiteRuntimeStore,
        vault: VaultRepository,
        *,
        inbox_mode: str | None = None,
    ) -> None:
        self.store = store
        self.vault = vault
        self.inbox_mode = (
            load_inbox_mode(vault.assistant_data_dir) if inbox_mode is None else inbox_mode
        )

    def evaluate(self, tool_name: str, payload: BaseModel) -> PolicyDecision:
        source_path = getattr(payload, "source_path", None)
        if tool_name in _MUTATING and isinstance(source_path, str):
            blocking = self.store.blocking_mutations(source_path)
            if blocking:
                raise PolicyDeniedError(
                    f"{source_path} tiene una mutación en {blocking[0].status.value}"
                )
        if tool_name in _LOW or tool_name in _TASK_READ:
            return PolicyDecision(tool_name=tool_name, risk=RiskClass.LOW, effect=PolicyEffect.EXECUTE)
        if tool_name in _TASK_WRITE:
            return PolicyDecision(
                tool_name=tool_name,
                risk=RiskClass.MEDIUM,
                effect=PolicyEffect.EXECUTE,
            )
        if tool_name == "create_inbox_note":
            decision = self._inbox(payload)
            if self.inbox_mode == "approval_gated":
                return PolicyDecision(
                    tool_name=tool_name,
                    risk=RiskClass.HIGH,
                    effect=PolicyEffect.PREPARE,
                )
            return decision
        if tool_name in {"propose_write", "propose_delete", "propose_onboarding_commit"}:
            return PolicyDecision(tool_name=tool_name, risk=RiskClass.HIGH, effect=PolicyEffect.PREPARE)
        raise PolicyDeniedError(f"herramienta desconocida: {tool_name}")

    def _inbox(self, payload: BaseModel) -> PolicyDecision:
        source_path = str(getattr(payload, "source_path", ""))
        expected = getattr(payload, "expected_sha256", None)
        if expected is not None:
            raise PolicyDeniedError("create_inbox_note solo crea; expected_sha256 debe ser nulo")
        if not _under_inbox(source_path):
            raise PolicyDeniedError("create_inbox_note solo escribe bajo Inbox/")
        destination = resolve_inside_vault(self.vault.vault_root, source_path)
        if destination.is_file():
            raise PolicyDeniedError("la nota ya existe; usá propose_write")
        return PolicyDecision(
            tool_name="create_inbox_note",
            risk=RiskClass.MEDIUM,
            effect=PolicyEffect.EXECUTE,
        )


class ToolGateway:
    """Valida, consulta el PDP, anota el Ledger y recién ahí ejecuta."""

    def __init__(
        self,
        *,
        policy: PolicyEngine,
        memory: MemoryEngine,
        vault: VaultRepository,
        skills: SkillsLoader,
        approvals: ApprovalPreparer,
        onboarding: OnboardingService | None = None,
        tasks: TaskReminderService | None = None,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self.policy = policy
        self.memory = memory
        self.vault = vault
        self.skills = skills
        self.approvals = approvals
        self.onboarding = onboarding or OnboardingService(policy.store)
        self._clock = clock or (lambda: datetime.now(UTC))
        self.tasks = tasks or TaskReminderService(policy.store, clock_fn=self._clock)

    def invoke(self, name: str, payload: Mapping[str, object]) -> str:
        schema = _SCHEMAS.get(name)
        if schema is None:
            raise PolicyDeniedError(f"herramienta desconocida: {name}")
        try:
            parsed = schema.model_validate(dict(payload))
        except ValidationError as exc:
            raise PolicyDeniedError(f"payload inválido para {name}") from exc
        decision = self.policy.evaluate(name, parsed)
        self._event(OperationalEventType.TOOL_INVOKED, name)
        try:
            result = self._execute(parsed, decision)
        except VaultConflictError as exc:
            self._event(OperationalEventType.TOOL_REJECTED, f"{name} {exc}")
            raise
        except (PolicyDeniedError, VaultValidationError):
            raise
        except Exception as exc:
            self._event(OperationalEventType.TOOL_FAILED, f"{name} {exc}")
            raise
        self._event(OperationalEventType.TOOL_SUCCEEDED, name)
        return result

    def _execute(self, payload: BaseModel, decision: PolicyDecision) -> str:
        if isinstance(payload, ProposeWritePayload) and decision.effect is PolicyEffect.PREPARE:
            card = self.approvals.prepare_write(payload.task_id, _as_write(payload), payload.summary)
            return f"PREPARED {card.command_id}"
        if isinstance(payload, ProposeDeletePayload) and decision.effect is PolicyEffect.PREPARE:
            card = self.approvals.prepare_delete(payload.task_id, payload.source_path, payload.summary)
            return f"PREPARED {card.command_id}"
        if isinstance(payload, SaveOnboardingProgressPayload):
            return self._save_onboarding(payload)
        if isinstance(payload, ProposeOnboardingCommitPayload) and decision.effect is PolicyEffect.PREPARE:
            return self._propose_onboarding(payload)
        if isinstance(payload, ReadNotePayload):
            note = self.vault.parse_note(Path(payload.source_path))
            raw = resolve_inside_vault(self.vault.vault_root, payload.source_path).read_text(
                encoding="utf-8"
            )
            return f"source_path: {note.source_path}\nconcept_id: {note.concept_id}\n{raw}"
        if isinstance(payload, SearchMemoryPayload):
            found = self.memory.query(MemoryQuery(text=payload.text, scopes=payload.scopes))
            lines = [item.text for item in found.facts]
            lines.extend(item.text for item in found.passages)
            return "\n".join(lines)
        if isinstance(payload, ExpandEvidencePayload):
            return self.memory.expand_evidence(payload.fact_id)
        if isinstance(payload, AuditUnlinkedPayload):
            return "\n".join(self.vault.audit_unlinked())
        if isinstance(payload, LoadSkillPayload):
            return self.skills.load_level2(payload.name).body
        if isinstance(payload, LoadSkillResourcePayload):
            return self.skills.load_level3_resource(payload.name, payload.relative_path)
        if isinstance(payload, RecordSemanticFactPayload):
            stored = self.memory.record_semantic(
                SemanticRecord(
                    fact_id=payload.fact_id,
                    namespace="session",
                    scope=payload.scope,
                    category=payload.category,
                    text=payload.text,
                    created_at=self._clock().isoformat(timespec="seconds"),
                )
            )
            return stored.fact_id
        if decision.tool_name in _TASK_READ or decision.tool_name in _TASK_WRITE:
            return self._run_task(payload)
        if isinstance(payload, CreateInboxNotePayload) and decision.effect is PolicyEffect.PREPARE:
            return self._prepare_inbox(payload)
        if isinstance(payload, CreateInboxNotePayload):
            ensure_agent_frontmatter(self.vault, payload.source_path, payload.content)
            request = WriteRequest(
                source_path=payload.source_path,
                content=payload.content,
                expected_sha256=None,
            )
            self.vault.write_note_atomic(request)
            self.memory.sync_vault()
            return f"created {request.source_path}"
        raise PolicyDeniedError(f"efecto no permitido para {decision.tool_name}")

    def _run_task(self, payload: BaseModel) -> str:
        try:
            if isinstance(payload, AddTaskPayload):
                created = self.tasks.add_task(
                    payload.title,
                    payload.scope,
                    payload.notes,
                    actor=payload.actor,
                )
                return f"pending {created.id} {created.scope}: {created.title}"
            if isinstance(payload, ListTasksPayload):
                return _task_lines(self.tasks.list_tasks(payload.scope))
            if isinstance(payload, CompleteTaskPayload):
                _number, task = resolve_task_ref(self.tasks.list_tasks(), payload.task_id)
                finished = self.tasks.complete_task(task.id)
                return f"done {finished.id}"
            if isinstance(payload, ScheduleReminderPayload):
                channel, chat = _delivery_target(payload)
                scheduled = self.tasks.schedule_reminder(
                    payload.message,
                    payload.due_at,
                    target_channel=channel,
                    target_chat_id=chat,
                    scope=payload.scope,
                    timezone=payload.timezone,
                    actor=payload.actor,
                )
                return f"scheduled {scheduled.id} {scheduled.due_at}"
            if isinstance(payload, ListRemindersPayload):
                return _reminder_lines(self.tasks.list_reminders(payload.scope))
            if isinstance(payload, CancelReminderPayload):
                _number, reminder = resolve_reminder_ref(
                    self.tasks.list_reminders(),
                    payload.reminder_id,
                )
                cancelled = self.tasks.cancel_reminder(reminder.id)
                return f"cancelled {cancelled.id}"
        except AgentError as exc:
            raise PolicyDeniedError(str(exc)) from exc
        raise PolicyDeniedError(f"efecto no permitido para {type(payload).__name__}")

    def _save_onboarding(self, payload: SaveOnboardingProgressPayload) -> str:
        try:
            patch = OnboardingPatch.model_validate_json(payload.patch_json)
        except ValidationError as exc:
            raise PolicyDeniedError("patch de onboarding inválido") from exc
        observation = self.onboarding.apply_patch(
            patch,
            increment_reask=payload.increment_reask,
        )
        return observation_json(observation)

    def _propose_onboarding(self, payload: ProposeOnboardingCommitPayload) -> str:
        current = self.onboarding.state()
        if current.status is not OnboardingStatus.INTERVIEW_IN_PROGRESS:
            raise PolicyDeniedError("el onboarding no está en entrevista")
        if not draft_is_complete(current.draft):
            raise PolicyDeniedError("el onboarding no está listo para el resumen")
        bundle = self.onboarding.compile_artifacts(current.draft)
        card = self.approvals.prepare_onboarding_commit(
            payload.task_id,
            bundle,
            payload.summary,
        )
        return f"PREPARED {card.command_id}"

    def _prepare_inbox(self, payload: CreateInboxNotePayload) -> str:
        from obsidian_okf_assistant.agent.tools import turn_task_id

        task_id = turn_task_id()
        if task_id is None or task_id.strip() == "":
            raise PolicyDeniedError("falta la tarea del turno")
        card = self.approvals.prepare_write(
            task_id,
            WriteRequest(
                source_path=payload.source_path,
                content=payload.content,
                expected_sha256=None,
            ),
            "nota nueva en la bandeja",
        )
        return f"PREPARED {card.command_id}"

    def _event(self, event_type: OperationalEventType, text: str) -> None:
        self.memory.record_tool_event(
            namespace="session",
            event_type=event_type,
            text=text,
            created_at=self._clock(),
        )


def _delivery_target(payload: ScheduleReminderPayload) -> tuple[str, str]:
    from obsidian_okf_assistant.agent.tools import turn_channel

    channel = payload.target_channel
    chat = payload.target_chat_id
    fallback_channel, fallback_chat = turn_channel()
    if channel is None or channel.strip() == "":
        channel = fallback_channel
    if chat is None or chat.strip() == "":
        chat = fallback_chat
    if channel is None or chat is None or channel.strip() == "" or chat.strip() == "":
        raise PolicyDeniedError("falta el canal para el recordatorio")
    return channel.strip(), chat.strip()


def _task_lines(records: tuple[UserTaskRecord, ...]) -> str:
    if not records:
        return "ninguna"
    lines: list[str] = []
    for item in records:
        lines.append(f"{item.id} [{item.status.value}] {item.scope}: {item.title}")
    return "\n".join(lines)


def _reminder_lines(records: tuple[ReminderRecord, ...]) -> str:
    if not records:
        return "ninguna"
    lines: list[str] = []
    for item in records:
        lines.append(
            f"{item.id} [{item.status.value}] {item.due_at} {item.timezone} "
            f"{item.target_channel}:{item.target_chat_id}: {item.message}"
        )
    return "\n".join(lines)


def ensure_agent_frontmatter(vault: VaultRepository, source_path: str, content: str) -> None:
    """El agente no crea notas mudas ni borra el frontmatter de una nota que ya lo tiene."""
    destination = resolve_inside_vault(vault.vault_root, source_path)
    if not destination.is_file():
        if not _typed_frontmatter(source_path, content):
            raise VaultValidationError("falta frontmatter en nota nueva")
        return
    current = parse_note(vault.vault_root, Path(source_path))
    if not current.frontmatter_present:
        return
    if not _typed_frontmatter(source_path, content):
        raise VaultValidationError("la edición quita el frontmatter original")


def _typed_frontmatter(source_path: str, content: str) -> bool:
    try:
        note = parse_text(source_path, content)
    except VaultValidationError:
        return False
    if not note.frontmatter_present or note.invalid_fields:
        return False
    return bool(note.type or note.tipo)


def _under_inbox(source_path: str) -> bool:
    path = PurePosixPath(source_path)
    if path.is_absolute() or ".." in path.parts or len(path.parts) < 2:
        return False
    if path.parts[0] != "Inbox" or path.suffix != ".md":
        return False
    return all(part not in {"", ".", ".."} and not part.startswith(".") for part in path.parts)


def _as_write(payload: ProposeWritePayload) -> WriteRequest:
    return WriteRequest(
        source_path=payload.source_path,
        content=payload.content,
        expected_sha256=payload.expected_sha256,
    )
