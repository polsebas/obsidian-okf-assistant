"""Un agente universal. La sesión vive en ``runtime.sqlite3``, no en la memoria."""

from __future__ import annotations

import logging
import os
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, cast
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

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
from obsidian_okf_assistant.agent.onboarding import (
    OnboardingService,
    OnboardingStatus,
    render_onboarding_block,
)
from obsidian_okf_assistant.agent.policy import PolicyEngine, ToolGateway, load_inbox_mode
from obsidian_okf_assistant.agent.skills_loader import SkillsLoader
from obsidian_okf_assistant.agent.state_store import SQLiteRuntimeStore
from obsidian_okf_assistant.agent.tasks_reminders import TaskReminderService
from obsidian_okf_assistant.agent.tools import (
    build_agent_tools,
    finish_tool_observations,
    finish_turn_channel,
    finish_turn_task,
    start_tool_observations,
    start_turn_channel,
    start_turn_task,
)
from obsidian_okf_assistant.memory.engine import MemoryEngine
from obsidian_okf_assistant.memory.models import MemoryQuery, SyncReport
from obsidian_okf_assistant.vault.repository import VaultRepository

_CONSTITUTION = (
    "Sos el asistente personal del espacio de notas. "
    "No inventás hechos. No escribís un archivo sin la herramienta que corresponde. "
    "No aprobás tus propias tarjetas. No corrés git dentro de la carpeta de notas.\n"
)
_TOOL_RULES = (
    "Herramientas: read_note, search_memory, expand_evidence, audit_unlinked, "
    "load_skill, load_skill_resource, record_semantic_fact, create_inbox_note, "
    "propose_write, propose_delete, save_onboarding_progress, propose_onboarding_commit, "
    "add_task, list_tasks, complete_task, schedule_reminder, list_reminders, cancel_reminder. "
    "add_task guarda un pendiente por ámbito y no escribe archivos. "
    "schedule_reminder solo si la persona pidió un aviso, usando el canal del bloque dinámico. "
    "No ofrezcas recordatorios por tu cuenta. "
    "Para crear una nota nueva rápida en Inbox/: "
    'create_inbox_note(source_path="Inbox/<slug>.md", content="...") '
    "con frontmatter mínimo (type: note). "
    "Para editar una nota existente o crear fuera de Inbox/: "
    "primero read_note para leer el contenido actual y después "
    "propose_write(source_path=..., content=..., summary=...) "
    "para generar la tarjeta de aprobación. "
    "propose_delete solo prepara un borrado. "
    "No tenés approve_card, reject_card, write_note_atomic ni delete.\n"
)
_LOG = logging.getLogger("obsidian_okf_assistant.agent")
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
        clock_fn: Callable[[], datetime] | None = None,
        timezone_name: str | None = None,
        inbox_mode: str | None = None,
    ) -> None:
        self.vault = vault
        self.memory = memory
        self.store = store
        self.skills = skills
        self.config = config or RuntimeConfig()
        self.session_id = session_id
        self._clock = clock_fn or clock or (lambda: datetime.now(UTC))
        self.timezone_name = resolve_timezone_name(timezone_name)
        mode = (
            inbox_mode
            if inbox_mode is not None
            else load_inbox_mode(vault.assistant_data_dir)
        )
        self.policy = PolicyEngine(store, vault, inbox_mode=mode)
        self.onboarding = OnboardingService(store)
        self.tasks = TaskReminderService(
            store,
            clock_fn=self._clock,
            default_timezone=self.timezone_name,
        )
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
            onboarding=self.onboarding,
            tasks=self.tasks,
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
        if request.origin is TurnOrigin.USER:
            self._open_interview_if_ready(moment)
        streak = self.store.record_turn(request.task_id, request.origin, moment)
        dynamic = self.build_dynamic_block(request)
        user_message = f"{dynamic}\n\n[TURNO]\n{request.text}"
        if self.agent.model is None:
            raise AgentError("el runtime no tiene modelo")
        before = {card.command_id for card in self.list_pending_cards()}
        task_token = start_turn_task(request.task_id)
        channel_token = start_turn_channel(request.target_channel, request.target_chat_id)
        token = start_tool_observations()
        try:
            output = self.agent.run(user_message, session_id=self.session_id)
            reply = _reply(output)
            fresh = tuple(card for card in self.list_pending_cards() if card.command_id not in before)
            notes = finish_tool_observations(token)
        except Exception:
            finish_tool_observations(token)
            raise
        finally:
            finish_turn_channel(channel_token)
            finish_turn_task(task_token)
        if reply.strip() == "":
            reply = self._spoken_reply(request.task_id, fresh, notes)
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
        lines = [render_current_time(self._clock(), self.timezone_name), "[MEMORY]"]
        if request.target_channel:
            chat = request.target_chat_id or ""
            lines.append(f"[CHANNEL: target_channel={request.target_channel} target_chat_id={chat}]")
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
        interview = self.store.get_onboarding_state()
        if interview.status in {
            OnboardingStatus.INTERVIEW_IN_PROGRESS,
            OnboardingStatus.AWAITING_CONFIRMATION,
        }:
            lines.append(render_onboarding_block(interview))
        return "\n".join(lines)

    def _open_interview_if_ready(self, moment: datetime) -> None:
        state = self.store.get_onboarding_state()
        if state.status is OnboardingStatus.INFRA_READY:
            self.store.set_onboarding_status(OnboardingStatus.INTERVIEW_IN_PROGRESS, moment)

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

    def _spoken_reply(
        self,
        task_id: str,
        cards: tuple[ApprovalCard, ...],
        notes: tuple[dict[str, str], ...],
    ) -> str:
        if cards:
            lines = []
            for card in cards:
                source = self.store.get_mutation(card.command_id).source_path
                lines.append(
                    "Se generó una tarjeta de aprobación pendiente para "
                    f"{source} (command_id: {card.command_id})."
                )
            return " ".join(lines)
        if notes:
            last = notes[-1]
            text = f"La herramienta {last['tool']} fue rechazada: {last['message']}"
            hint = last.get("hint", "")
            if hint:
                return f"{text} {hint}"
            return text
        _LOG.warning("respuesta vacía task_id=%s", task_id)
        return "El modelo no devolvió texto ni ejecutó herramientas. No hay datos nuevos del vault."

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


def resolve_timezone_name(explicit: str | None) -> str:
    """Zona pedida, si no ``ASSISTANT_TIMEZONE``, si no la local, si no UTC."""
    if explicit is not None and explicit.strip() != "":
        return _valid_zone(explicit.strip())
    env = os.environ.get("ASSISTANT_TIMEZONE", "").strip()
    if env:
        return _valid_zone(env)
    local = datetime.now().astimezone().tzinfo
    key = getattr(local, "key", None)
    if isinstance(key, str) and key != "":
        try:
            ZoneInfo(key)
        except ZoneInfoNotFoundError:
            return "UTC"
        return key
    return "UTC"


def render_current_time(moment: datetime, timezone_name: str) -> str:
    """Línea del bloque dinámico. No entra al prefijo estático."""
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)
    local = moment.astimezone(ZoneInfo(timezone_name))
    return f"[CURRENT_TIME: {local.isoformat(timespec='seconds')} ({timezone_name})]"


def _valid_zone(name: str) -> str:
    try:
        ZoneInfo(name)
    except ZoneInfoNotFoundError as exc:
        raise AgentError(f"zona horaria desconocida: {name}") from exc
    return name


def _static_prefix(skills: SkillsLoader) -> str:
    return f"{_CONSTITUTION}{skills.render_level1_catalog()}\n{_TOOL_RULES}"


def _default_model(config: RuntimeConfig) -> object:
    return ModelFactory().build(
        ModelSpec(
            provider=config.provider,
            model_id=config.primary_model,
            host=config.llm_base_url or config.ollama_host,
            think=config.ollama_think,
            base_url=config.llm_base_url,
            api_key=config.llm_api_key,
        )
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
