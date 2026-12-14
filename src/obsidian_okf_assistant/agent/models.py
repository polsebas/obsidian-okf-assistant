"""Estados, tarjetas y configuración del runtime. Sin IO."""

from __future__ import annotations

from enum import StrEnum

from pydantic import BaseModel, ConfigDict, Field

from obsidian_okf_assistant.agent.errors import InvalidStateTransitionError


class TaskStatus(StrEnum):
    """Estado de una tarea. No es el estado de una mutación."""

    CREATED = "CREATED"
    RUNNING = "RUNNING"
    WAITING = "WAITING"
    RECONCILING = "RECONCILING"
    SUCCEEDED = "SUCCEEDED"
    FAILED = "FAILED"
    CANCELLED = "CANCELLED"
    EXPIRED = "EXPIRED"


class MutationStatus(StrEnum):
    """Estado de una mutación. ``CREATED`` no salta a ``DISPATCHED``."""

    CREATED = "CREATED"
    PREPARED = "PREPARED"
    DISPATCHED = "DISPATCHED"
    SUCCEEDED = "SUCCEEDED"
    REJECTED_NO_EFFECT = "REJECTED_NO_EFFECT"
    UNCERTAIN = "UNCERTAIN"
    COMPENSATING = "COMPENSATING"
    COMPENSATED = "COMPENSATED"
    MANUAL_REVIEW = "MANUAL_REVIEW"


class RiskClass(StrEnum):
    """Riesgo de una mutación, para la tarjeta y el PDP."""

    LOW = "LOW"
    MEDIUM = "MEDIUM"
    HIGH = "HIGH"


class TurnOrigin(StrEnum):
    """Quién originó el turno."""

    USER = "USER"
    AUTONOMOUS = "AUTONOMOUS"


_TERMINAL_TASKS: frozenset[TaskStatus] = frozenset()
TASK_TRANSITIONS: dict[TaskStatus, frozenset[TaskStatus]] = {
    TaskStatus.CREATED: frozenset({TaskStatus.RUNNING, TaskStatus.CANCELLED}),
    TaskStatus.RUNNING: frozenset(
        {
            TaskStatus.WAITING,
            TaskStatus.RECONCILING,
            TaskStatus.SUCCEEDED,
            TaskStatus.FAILED,
            TaskStatus.CANCELLED,
        }
    ),
    TaskStatus.WAITING: frozenset(
        {TaskStatus.RUNNING, TaskStatus.EXPIRED, TaskStatus.CANCELLED, TaskStatus.FAILED}
    ),
    TaskStatus.RECONCILING: frozenset(
        {
            TaskStatus.RUNNING,
            TaskStatus.WAITING,
            TaskStatus.SUCCEEDED,
            TaskStatus.FAILED,
            TaskStatus.CANCELLED,
        }
    ),
    TaskStatus.SUCCEEDED: _TERMINAL_TASKS,
    TaskStatus.FAILED: _TERMINAL_TASKS,
    TaskStatus.CANCELLED: _TERMINAL_TASKS,
    TaskStatus.EXPIRED: _TERMINAL_TASKS,
}

_TERMINAL_MUTATIONS: frozenset[MutationStatus] = frozenset()
MUTATION_TRANSITIONS: dict[MutationStatus, frozenset[MutationStatus]] = {
    MutationStatus.CREATED: frozenset(
        {MutationStatus.PREPARED, MutationStatus.REJECTED_NO_EFFECT}
    ),
    MutationStatus.PREPARED: frozenset(
        {MutationStatus.DISPATCHED, MutationStatus.REJECTED_NO_EFFECT}
    ),
    MutationStatus.DISPATCHED: frozenset(
        {
            MutationStatus.SUCCEEDED,
            MutationStatus.UNCERTAIN,
            MutationStatus.REJECTED_NO_EFFECT,
        }
    ),
    MutationStatus.UNCERTAIN: frozenset(
        {
            MutationStatus.COMPENSATING,
            MutationStatus.MANUAL_REVIEW,
            MutationStatus.SUCCEEDED,
            MutationStatus.REJECTED_NO_EFFECT,
        }
    ),
    MutationStatus.COMPENSATING: frozenset(
        {MutationStatus.COMPENSATED, MutationStatus.MANUAL_REVIEW}
    ),
    MutationStatus.MANUAL_REVIEW: frozenset(
        {
            MutationStatus.COMPENSATING,
            MutationStatus.SUCCEEDED,
            MutationStatus.REJECTED_NO_EFFECT,
        }
    ),
    MutationStatus.SUCCEEDED: _TERMINAL_MUTATIONS,
    MutationStatus.REJECTED_NO_EFFECT: _TERMINAL_MUTATIONS,
    MutationStatus.COMPENSATED: _TERMINAL_MUTATIONS,
}

BLOCKING_MUTATION_STATUSES: frozenset[MutationStatus] = frozenset(
    {MutationStatus.DISPATCHED, MutationStatus.UNCERTAIN, MutationStatus.MANUAL_REVIEW}
)


def ensure_task_transition(current: TaskStatus, nxt: TaskStatus) -> None:
    """Rechaza un salto que no está en ``TASK_TRANSITIONS``."""
    if nxt not in TASK_TRANSITIONS[current]:
        raise InvalidStateTransitionError(f"{current.value} → {nxt.value}")


def ensure_mutation_transition(current: MutationStatus, nxt: MutationStatus) -> None:
    """Rechaza un salto que no está en ``MUTATION_TRANSITIONS``."""
    if nxt not in MUTATION_TRANSITIONS[current]:
        raise InvalidStateTransitionError(f"{current.value} → {nxt.value}")


class ApprovalCard(BaseModel):
    """Tarjeta de aprobación. Se consume una sola vez."""

    model_config = ConfigDict(frozen=True)

    command_id: str
    approved_payload_hash: str
    expected_sha256: str | None
    unified_diff: str
    created_at: str
    expires_at: str
    consumed_at: str | None = None
    operation: str = Field(default="write", exclude=True)


class TaskRecord(BaseModel):
    """Fila de ``tasks``."""

    model_config = ConfigDict(frozen=True)

    task_id: str
    status: TaskStatus
    title: str
    created_at: str
    updated_at: str


class MutationRecord(BaseModel):
    """Fila de ``mutations``."""

    model_config = ConfigDict(frozen=True)

    command_id: str
    task_id: str
    source_path: str
    status: MutationStatus
    risk: RiskClass = RiskClass.MEDIUM
    approved_payload_hash: str | None = None
    expected_sha256: str | None = None
    created_at: str
    updated_at: str
    operation: str = Field(default="write", exclude=True)


class TurnRequest(BaseModel):
    """Pedido de un turno."""

    model_config = ConfigDict(frozen=True)

    task_id: str
    origin: TurnOrigin
    text: str
    scopes: tuple[str, ...] | None = None
    target_channel: str | None = None
    target_chat_id: str | None = None


class TurnResult(BaseModel):
    """Turno registrado, respuesta y bloques de contexto usados."""

    model_config = ConfigDict(frozen=True)

    task_id: str
    origin: TurnOrigin
    text: str
    autonomous_streak: int
    reply: str = ""
    static_prefix: str = ""
    dynamic_block: str = ""


class RuntimeConfig(BaseModel):
    """Configuración del runtime. No lee el entorno."""

    model_config = ConfigDict(frozen=True)

    approval_ttl_seconds: int = 86400
    max_autonomous_turns: int = 3
    provider: str = "ollama"
    ollama_host: str = "http://127.0.0.1:11434"
    router_model: str = "qwen3.5:3b"
    primary_model: str = "qwen3.5:9b"
    heavy_model: str = "qwen3.5:14b"
    ollama_think: bool = False
    llm_base_url: str | None = None
    llm_api_key: str | None = Field(default=None, repr=False)
