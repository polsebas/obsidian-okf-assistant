"""Un agente universal. La sesión vive en ``runtime.sqlite3``, no en la memoria."""

from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, cast

from agno.agent import Agent

from obsidian_okf_assistant.agent.approvals import ApprovalService
from obsidian_okf_assistant.agent.errors import AgentError, BudgetExceededError, SelfWaitError
from obsidian_okf_assistant.agent.model_ladder import ModelFactory, ModelSpec
from obsidian_okf_assistant.agent.models import (
    ApprovalCard,
    MutationRecord,
    MutationStatus,
    RuntimeConfig,
    TaskRecord,
    TaskStatus,
    TurnOrigin,
    TurnRequest,
    TurnResult,
)
from obsidian_okf_assistant.agent.policy import PolicyEngine, ToolGateway
from obsidian_okf_assistant.agent.skills_loader import SkillsLoader
from obsidian_okf_assistant.agent.state_store import SQLiteRuntimeStore
from obsidian_okf_assistant.agent.tools import build_agent_tools
from obsidian_okf_assistant.memory.engine import MemoryEngine
from obsidian_okf_assistant.memory.models import MemoryQuery, SyncReport
from obsidian_okf_assistant.vault.repository import VaultRepository

_CONSTITUTION = (
    "Sos el asistente personal del vault Obsidian. "
    "No inventás hechos. No escribís el vault sin la herramienta que corresponde. "
    "No aprobás tus propias tarjetas. No corrés git dentro del vault.\n"
)
_TOOL_RULES = (
    "Herramientas: read_note, search_memory, expand_evidence, audit_unlinked, "
    "load_skill, load_skill_resource, record_semantic_fact, create_inbox_note, "
    "propose_write, propose_delete. "
    "create_inbox_note solo crea una nota nueva bajo Inbox/. "
    "propose_write y propose_delete solo preparan una tarjeta. "
    "No tenés approve_card, reject_card, write_note_atomic ni delete.\n"
)
_SELF_WAIT = (
    "aprobación",
    "aprobacion",
    "approval",
    "self-wait",
    "esperar la tarjeta",
)


class AssistantRuntime:
    """Canal único del agente. Los canales humanos aprueban por estos métodos."""

    def __init__(
        self,
        *,
        vault: VaultRepository,
        memory: MemoryEngine,
        store: SQLiteRuntimeStore,
        skills: SkillsLoader,
        config: RuntimeConfig | None = None,
        model: object | None = None,
        session_id: str = "assistant",
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self.vault = vault
        self.memory = memory
        self.store = store
        self.skills = skills
        self.config = config or RuntimeConfig()
        self.session_id = session_id
        self._clock = clock or (lambda: datetime.now(UTC))
        self.policy = PolicyEngine(store, vault)
        self.approvals = ApprovalService(
            policy=self.policy,
            store=store,
            vault=vault,
            memory=memory,
            config=self.config,
            clock=self._clock,
        )
        self.gateway = ToolGateway(
            policy=self.policy,
            memory=memory,
            vault=vault,
            skills=skills,
            approvals=self.approvals,
            clock=self._clock,
        )
        self.tools = build_agent_tools(self.gateway)
        self._static_prefix = _static_prefix(skills)
        resolved: Any = model if model is not None else _default_model(self.config)
        self.agent = Agent(
            name="obsidian-okf-assistant",
            id="obsidian-okf-assistant",
            model=resolved,
            tools=self.tools,
            session_id=session_id,
            system_message=self._static_prefix,
            add_datetime_to_context=False,
            add_location_to_context=False,
            telemetry=False,
            markdown=False,
        )

    @property
    def static_prefix(self) -> str:
        """Prefijo inmutable del prompt. No se reconstruye entre turnos."""
        return self._static_prefix

    def run_turn(self, request: TurnRequest) -> TurnResult:
        moment = self._clock()
        task = self.store.get_task(request.task_id)
        if request.origin is TurnOrigin.AUTONOMOUS:
            persisted = self.store.consecutive_autonomous_turns(request.task_id)
            if persisted >= self.config.max_autonomous_turns:
                raise BudgetExceededError(
                    f"racha autónoma {persisted} alcanzó {self.config.max_autonomous_turns}"
                )
            if task.status is TaskStatus.WAITING or _asks_self_wait(request.text):
                raise SelfWaitError("el turno autónomo espera una aprobación propia")
        streak = self.store.record_turn(request.task_id, request.origin, moment)
        dynamic = self.build_dynamic_block(request)
        user_message = f"{dynamic}\n\n[TURNO]\n{request.text}"
        if self.agent.model is None:
            raise AgentError("el runtime no tiene modelo")
        output = self.agent.run(user_message, session_id=self.session_id)
        reply = _reply(output)
        self._remember(moment, user_message, reply)
        return TurnResult(
            task_id=request.task_id,
            origin=request.origin,
            text=request.text,
            autonomous_streak=streak,
            reply=reply,
            static_prefix=self._static_prefix,
            dynamic_block=dynamic,
        )

    def build_dynamic_block(self, request: TurnRequest) -> str:
        """Memoria, restricciones vigentes y poda. Cambia de turno a turno."""
        found = self.memory.query(MemoryQuery(text=request.text, scopes=request.scopes))
        lines = ["[MEMORY]"]
        lines.extend(item.text for item in found.facts)
        lines.extend(item.text for item in found.passages)
        lines.append("[active_operational_constraints]")
        lines.extend(
            f"{event.event_type.value}: {event.text}" for event in found.active_operational_constraints
        )
        report = found.report
        if (
            report.omitted_by_ttl > 0
            or report.omitted_by_topk_facts > 0
            or report.omitted_by_topk_passages > 0
        ):
            lines.append(
                "[MEMORY_PRUNING: "
                f"omitted_by_ttl={report.omitted_by_ttl} "
                f"omitted_by_topk_facts={report.omitted_by_topk_facts} "
                f"omitted_by_topk_passages={report.omitted_by_topk_passages}]"
            )
        return "\n".join(lines)

    def list_pending_cards(self, *, now: datetime | None = None) -> tuple[ApprovalCard, ...]:
        return self.store.pending_cards(now or self._clock())

    def list_reconciling_mutations(self) -> tuple[MutationRecord, ...]:
        return self.store.list_mutations((MutationStatus.UNCERTAIN, MutationStatus.MANUAL_REVIEW))

    def get_card(self, command_id: str) -> ApprovalCard:
        return self.store.get_approval_card(command_id)

    def ensure_task(self, task_id: str, title: str, *, now: datetime | None = None) -> TaskRecord:
        try:
            return self.store.get_task(task_id)
        except AgentError:
            return self.store.create_task(task_id, title, now or self._clock())

    def approve_card(
        self,
        command_id: str,
        actor: str,
        *,
        now: datetime | None = None,
    ) -> MutationRecord:
        return self.approvals.approve_card(command_id, actor, now=now)

    def reject_card(
        self,
        command_id: str,
        actor: str,
        reason: str = "",
        *,
        now: datetime | None = None,
    ) -> MutationRecord:
        return self.approvals.reject_card(command_id, actor, reason, now=now)

    def reconcile_uncertain(
        self,
        command_id: str,
        *,
        sla_expired: bool = False,
        now: datetime | None = None,
    ) -> MutationRecord:
        return self.approvals.reconcile_uncertain(
            command_id,
            sla_expired=sla_expired,
            now=now,
        )

    def sync_vault(self) -> SyncReport:
        return self.memory.sync_vault()

    def _remember(self, moment: datetime, user_message: str, reply: str) -> None:
        if not self.store.session_messages(self.session_id):
            self.store.append_session_message(
                self.session_id,
                "system",
                self._static_prefix,
                moment,
            )
        self.store.append_session_message(self.session_id, "user", user_message, moment)
        self.store.append_session_message(self.session_id, "assistant", reply, moment)


def _static_prefix(skills: SkillsLoader) -> str:
    return f"{_CONSTITUTION}{skills.render_level1_catalog()}\n{_TOOL_RULES}"


def _default_model(config: RuntimeConfig) -> object:
    return ModelFactory().build(
        ModelSpec(provider=config.provider, model_id=config.primary_model, host=config.ollama_host)
    )


def _asks_self_wait(text: str) -> bool:
    folded = text.casefold()
    return any(marker.casefold() in folded for marker in _SELF_WAIT)


def _reply(output: object) -> str:
    content = getattr(cast(Any, output), "content", "")
    if content is None:
        return ""
    return str(content)


def runtime_paths(assistant_dir: Path) -> tuple[Path, Path]:
    """Sesión y memoria quedan en archivos distintos."""
    return assistant_dir / "runtime.sqlite3", assistant_dir / "memory.sqlite3"
