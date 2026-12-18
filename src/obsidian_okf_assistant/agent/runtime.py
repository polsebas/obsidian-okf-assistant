"""Un agente universal. La sesión vive en ``runtime.sqlite3``, no en la memoria."""

from __future__ import annotations

import logging
import os
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, cast
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import httpx
from agno.agent import Agent

from obsidian_okf_assistant.agent.approvals import ApprovalService
from obsidian_okf_assistant.agent.errors import AgentError, BudgetExceededError, SelfWaitError
from obsidian_okf_assistant.agent.model_ladder import (
    ModelFactory,
    ModelSpec,
    fallback_reply,
    model_reply_unusable,
    soften_model_failure,
    unique_model_ids,
)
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
from obsidian_okf_assistant.agent.note_orchestration import NoteOrchestrator, OrganizeReport
from obsidian_okf_assistant.agent.onboarding import (
    ASK_MORE,
    CARD_MESSAGE,
    CLARIFY_MESSAGE,
    OPEN_QUESTION,
    RESUME_LINE,
    WAITING_MESSAGE,
    OnboardingPhase,
    OnboardingStatus,
    compile_onboarding_bundle,
    is_short_greeting,
    normalize_schema_draft,
    parse_schema_json,
    render_schema_tree,
)
from obsidian_okf_assistant.agent.policy import PolicyEngine, ToolGateway, load_inbox_mode
from obsidian_okf_assistant.agent.schema_catalog import (
    SchemaCatalog,
    materialize_area_scaffolding,
    refresh_area_index,
)
from obsidian_okf_assistant.agent.skills_loader import SkillsLoader
from obsidian_okf_assistant.agent.state_store import SQLiteRuntimeStore
from obsidian_okf_assistant.agent.tasks_reminders import (
    TaskReminderService,
    is_cancel_expression,
    parse_time_expression,
)
from obsidian_okf_assistant.agent.tools import (
    build_agent_tools,
    finish_tool_observations,
    finish_turn_channel,
    finish_turn_task,
    start_tool_observations,
    start_turn_channel,
    start_turn_task,
)
from obsidian_okf_assistant.agent.vault_ops_store import VaultOpsStore
from obsidian_okf_assistant.memory.engine import MemoryEngine
from obsidian_okf_assistant.memory.errors import MemoryPersistenceError
from obsidian_okf_assistant.memory.models import MemoryQuery, SyncReport
from obsidian_okf_assistant.memory.redaction import redact_and_truncate
from obsidian_okf_assistant.vault.repository import VaultRepository

_CONSTITUTION = (
    "Sos el asistente personal del espacio de notas. "
    "No inventás hechos. No escribís un archivo sin la herramienta que corresponde. "
    "No aprobás tus propias tarjetas. No corrés git dentro de la carpeta de notas.\n"
)
_TOOL_RULES = (
    "Herramientas: read_note, search_memory, expand_evidence, audit_unlinked, "
    "load_skill, load_skill_resource, record_semantic_fact, capture_note, create_inbox_note, "
    "propose_write, propose_delete, propose_rename, "
    "add_task, list_tasks, complete_task, schedule_reminder, list_reminders, cancel_reminder. "
    "add_task guarda un pendiente por ámbito y no escribe archivos. "
    "schedule_reminder solo si la persona pidió un aviso, usando el canal del bloque dinámico. "
    "No ofrezcas recordatorios por tu cuenta. "
    "Para guardar lo que dice la persona, usá capture_note(content=...) "
    "sin inventar frontmatter, rutas ni wikilinks. "
    "Para crear una nota nueva rápida en Inbox/: "
    'create_inbox_note(source_path="Inbox/<slug>.md", content="...") '
    "con frontmatter mínimo (type: note). "
    "Para editar una nota existente o crear fuera de Inbox/: "
    "primero read_note para leer el contenido actual y después "
    "propose_write(source_path=..., content=..., summary=...) "
    "para generar la tarjeta de aprobación. "
    "propose_delete solo prepara un borrado. "
    "Para renombrar un área, una nota o un tag, usá propose_rename(old_name, new_name) "
    "en una sola llamada. "
    "No uses propose_write y propose_delete para cambiar un nombre. "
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
        self.vault_ops = VaultOpsStore(
            vault.vault_root,
            self.timezone_name,
            clock_fn=self._clock,
        )
        self.tasks = TaskReminderService(
            store,
            clock_fn=self._clock,
            default_timezone=self.timezone_name,
            vault_ops=self.vault_ops,
        )
        self.tasks.migrate_legacy_sqlite_if_needed()
        self.approvals = ApprovalService(
            policy=self.policy,
            store=store,
            vault=vault,
            memory=memory,
            config=self.config,
            clock=self._clock,
        )
        self.approvals.after_note = self._after_routed_note
        self.orchestrator = NoteOrchestrator(
            vault=vault,
            memory=memory,
            classify_fn=self._model_text,
            approvals=self.approvals,
            mark_dirty=self.vault_ops.mark_dirty,
            ensure_task=self._touch_task,
            clock_fn=self._clock,
            timezone_name=self.timezone_name,
        )
        self.gateway = ToolGateway(
            policy=self.policy,
            memory=memory,
            vault=vault,
            skills=skills,
            approvals=self.approvals,
            tasks=self.tasks,
            clock=self._clock,
            orchestrator=self.orchestrator,
        )
        self._ensure_area_scaffolding()
        self.tools = build_agent_tools(self.gateway)
        self._static_prefix = _static_prefix(skills)
        self._use_model_chain = model is None
        self._preferred_model_id: str | None = None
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
        pending_reply = self._answer_pending_reminder(request)
        if pending_reply is not None:
            dynamic = self.build_dynamic_block(request)
            self._remember(moment, f"{dynamic}\n\n[TURNO]\n{request.text}", pending_reply)
            return TurnResult(
                task_id=request.task_id,
                origin=request.origin,
                text=request.text,
                autonomous_streak=streak,
                reply=pending_reply,
                static_prefix=self._static_prefix,
                dynamic_block=dynamic,
            )
        interview = self.store.get_onboarding_state()
        dynamic = self.build_dynamic_block(request)
        if (
            request.origin is TurnOrigin.USER
            and interview.status is OnboardingStatus.INTERVIEW_IN_PROGRESS
        ):
            reply = self._conduct_onboarding(request)
            self._remember(moment, f"{dynamic}\n\n[TURNO]\n{request.text}", reply)
            return TurnResult(
                task_id=request.task_id,
                origin=request.origin,
                text=request.text,
                autonomous_streak=streak,
                reply=reply,
                static_prefix=self._static_prefix,
                dynamic_block=dynamic,
            )
        user_message = f"{dynamic}\n\n[TURNO]\n{request.text}"
        if not self._use_model_chain and self.agent.model is None:
            raise AgentError("el runtime no tiene modelo")
        before = {card.command_id for card in self.list_pending_cards()}
        task_token = start_turn_task(request.task_id)
        channel_token = start_turn_channel(request.target_channel, request.target_chat_id)
        token = start_tool_observations()
        try:
            if self._use_model_chain:
                reply = self._run_with_model_chain(user_message)
            else:
                reply = _reply(self.agent.run(user_message, session_id=self.session_id))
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
        return "\n".join(lines)

    def _conduct_onboarding(self, request: TurnRequest) -> str:
        state = self.store.get_onboarding_state()
        if state.status is OnboardingStatus.AWAITING_CONFIRMATION:
            return WAITING_MESSAGE
        safe = redact_and_truncate(request.text).text
        reviewing = state.phase is OnboardingPhase.REVIEWING
        if not reviewing and is_short_greeting(safe):
            return OPEN_QUESTION
        parsed = self._schema_json(_schema_prompt(state, safe), reviewing=reviewing)
        if parsed is None:
            return CLARIFY_MESSAGE
        action = parsed.get("action")
        if action == "side_task":
            reply = self._delegate_tools(request)
            return f"{reply}\n\n{RESUME_LINE}".strip()
        if not reviewing:
            if action != "propose":
                return ASK_MORE
            draft = normalize_schema_draft(parsed.get("areas"), parsed.get("relations"))
            if not draft.areas:
                return ASK_MORE
            self.store.save_onboarding_state(
                state.model_copy(
                    update={
                        "draft": draft,
                        "phase": OnboardingPhase.REVIEWING,
                        "raw_inputs": state.raw_inputs + (safe,),
                        "status": OnboardingStatus.INTERVIEW_IN_PROGRESS,
                    }
                ),
                self._clock(),
            )
            return render_schema_tree(draft)
        if action == "confirm":
            incoming = normalize_schema_draft(parsed.get("areas"), parsed.get("relations"))
            draft = incoming if incoming.areas else state.draft
            if not draft.areas:
                return CLARIFY_MESSAGE
            self.store.save_onboarding_state(
                state.model_copy(
                    update={"draft": draft, "raw_inputs": state.raw_inputs + (safe,)}
                ),
                self._clock(),
            )
            bundle = compile_onboarding_bundle(draft)
            card = self.approvals.prepare_onboarding_commit(
                request.task_id,
                bundle,
                bundle.summary,
            )
            current = self.store.get_onboarding_state()
            self.store.save_onboarding_state(
                current.model_copy(update={"draft": draft, "pending_card_id": card.command_id}),
                self._clock(),
            )
            return CARD_MESSAGE
        if action != "revise":
            return CLARIFY_MESSAGE
        draft = normalize_schema_draft(parsed.get("areas"), parsed.get("relations"))
        if not draft.areas:
            return CLARIFY_MESSAGE
        self.store.save_onboarding_state(
            state.model_copy(
                update={"draft": draft, "raw_inputs": state.raw_inputs + (safe,)}
            ),
            self._clock(),
        )
        return render_schema_tree(draft)

    def _schema_json(self, prompt: str, *, reviewing: bool) -> dict[str, object] | None:
        parsed = parse_schema_json(self._model_text(prompt), reviewing=reviewing)
        if parsed is not None:
            return parsed
        repair = (
            "El JSON anterior no sirve. Devolvé solo un objeto JSON. "
            "areas es una lista y relations es una lista. Sin texto alrededor. "
        )
        if reviewing:
            repair += "action es confirm, revise o side_task."
        else:
            repair += "action es propose, ask_more o side_task."
        return parse_schema_json(self._model_text(repair), reviewing=reviewing)

    def _model_text(self, prompt: str) -> str:
        from agno.models.message import Message
        from ollama import ResponseError

        model = self.agent.model
        invoke = getattr(model, "invoke", None)
        if not callable(invoke):
            return ""
        try:
            response = invoke(
                [Message(role="user", content=prompt)],
                Message(role="assistant", content=""),
            )
        except (
            AttributeError,
            IndexError,
            ResponseError,
            RuntimeError,
            TypeError,
            ValueError,
            OSError,
            httpx.HTTPError,
        ) as exc:
            _LOG.warning("la llamada al esquema falló: %s", type(exc).__name__)
            return ""
        content = getattr(response, "content", None)
        return "" if content is None else str(content)

    def _delegate_tools(self, request: TurnRequest) -> str:
        dynamic = self.build_dynamic_block(request)
        user_message = f"{dynamic}\n\n[TURNO]\n{request.text}"
        before = {card.command_id for card in self.list_pending_cards()}
        task_token = start_turn_task(request.task_id)
        channel_token = start_turn_channel(request.target_channel, request.target_chat_id)
        token = start_tool_observations()
        try:
            if self._use_model_chain:
                reply = self._run_with_model_chain(user_message)
            else:
                reply = _reply(self.agent.run(user_message, session_id=self.session_id))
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
        return reply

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

    def capture_note(
        self,
        content: str,
        title_hint: str | None = None,
        *,
        task_id: str = "consulta",
    ) -> str:
        self.ensure_task(task_id, "captura")
        token = start_turn_task(task_id)
        try:
            payload: dict[str, object] = {"content": content}
            if title_hint is not None:
                payload["title_hint"] = title_hint
            return self.gateway.invoke("capture_note", payload)
        finally:
            finish_turn_task(token)

    def plan_inbox_organization(
        self,
        limit: int = 10,
        *,
        dry_run: bool = False,
        task_id: str = "organize",
    ) -> OrganizeReport:
        self.ensure_task(task_id, "organizar")
        return self.orchestrator.plan_inbox_organization(
            limit=limit,
            dry_run=dry_run,
            task_id=task_id,
        )

    def _touch_task(self, task_id: str, title: str) -> None:
        self.ensure_task(task_id, title)

    def _ensure_area_scaffolding(self) -> None:
        catalog = SchemaCatalog.load(self.vault.vault_root)
        created = materialize_area_scaffolding(self.vault.vault_root, catalog)
        if created:
            self.vault_ops.mark_dirty()

    def _after_routed_note(self, source_path: str) -> None:
        catalog = SchemaCatalog.load(self.vault.vault_root)
        area = catalog.area_for_path(source_path)
        if area is not None:
            refresh_area_index(self.vault.vault_root, area)
        self.vault_ops.mark_dirty()

    def maybe_sync_vault(self, interval_seconds: int = 300, force: bool = False) -> bool:
        return self.vault_ops.maybe_sync_vault(
            self.memory.sync_vault,
            now=self._clock(),
            interval_seconds=interval_seconds,
            force=force,
        )

    def record_channel_chat_id(self, channel: str, chat_id: str) -> None:
        cleaned = chat_id.strip()
        if channel.strip() == "" or cleaned == "":
            return
        self.store.upsert_channel_chat(channel.strip(), cleaned, self._clock())

    def _answer_pending_reminder(self, request: TurnRequest) -> str | None:
        if request.origin is not TurnOrigin.USER:
            return None
        state = self.store.get_onboarding_state()
        if state.status in {
            OnboardingStatus.INTERVIEW_IN_PROGRESS,
            OnboardingStatus.AWAITING_CONFIRMATION,
        }:
            return None
        chat = request.target_chat_id or ""
        pending = self.store.get_active_pending_reminder("user", chat, self._clock())
        if pending is None:
            return None
        if is_cancel_expression(request.text):
            self.store.clear_pending_reminder("user", chat)
            return "Listo, no te aviso."
        parsed = parse_time_expression(request.text)
        if parsed is None:
            return None
        hour, minute = parsed
        zone = ZoneInfo(self.timezone_name)
        day = datetime.fromisoformat(pending["target_date"])
        local = datetime(day.year, day.month, day.day, hour, minute, tzinfo=zone)
        now = self._clock()
        if now.tzinfo is None:
            now = now.replace(tzinfo=UTC)
        if local <= now.astimezone(zone):
            return "Esa hora ya pasó. ¿A qué hora te aviso?"
        self.tasks.schedule_reminder(
            pending["message"],
            local.strftime("%Y-%m-%dT%H:%M:%S"),
            target_channel=pending["target_channel"],
            target_chat_id=pending["target_chat_id"],
            scope=pending["scope"],
            timezone=self.timezone_name,
            actor="user",
        )
        self.store.clear_pending_reminder("user", chat)
        return (
            f"Listo, te aviso el {pending['target_date']} "
            f"a las {hour:02d}:{minute:02d}: {pending['message']}."
        )

    def _run_with_model_chain(self, user_message: str) -> str:
        ids = unique_model_ids(
            self._preferred_model_id or "",
            self.config.router_model,
            self.config.primary_model,
            self.config.heavy_model,
        )
        failed: list[str] = []
        for model_id in ids:
            self.agent.model = cast(Any, ModelFactory().build(self._spec(model_id)))
            try:
                reply = _reply(self.agent.run(user_message, session_id=self.session_id))
            except (BudgetExceededError, MemoryPersistenceError):
                raise
            except Exception as exc:
                if not model_reply_unusable(str(exc)):
                    raise
                reply = str(exc)
            if not model_reply_unusable(reply):
                if failed:
                    _LOG.info("sigo con el modelo %s", model_id)
                self._preferred_model_id = model_id
                return reply
            failed.append(model_id)
            _LOG.warning("el modelo %s no acepta herramientas, pruebo otro", model_id)
        installed = (
            _installed_ollama_models(self.config.ollama_host)
            if self.config.provider == "ollama"
            else ()
        )
        return fallback_reply(tuple(failed), installed)

    def _spec(self, model_id: str) -> ModelSpec:
        return ModelSpec(
            provider=self.config.provider,
            model_id=model_id,
            host=self.config.llm_base_url or self.config.ollama_host,
            think=self.config.ollama_think,
            base_url=self.config.llm_base_url,
            api_key=self.config.llm_api_key,
        )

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


def _schema_prompt(state: object, text: str) -> str:
    from obsidian_okf_assistant.agent.onboarding import OnboardingPhase, OnboardingState

    if not isinstance(state, OnboardingState):
        return text
    prior = "\n".join(f"- {item}" for item in state.raw_inputs)
    if state.phase is OnboardingPhase.REVIEWING:
        draft = state.draft.model_dump(mode="json")
        return (
            "Revisá el esquema de notas. Devolvé solo JSON con action "
            "(confirm, revise o side_task), areas y relations. "
            "confirm si la persona dice que así está bien. "
            "revise si pide un cambio. side_task si pide anotar una nota o una tarea suelta. "
            "No repitas el texto de la persona. No uses tools.\n"
            f"Esquema actual: {draft}\n"
            f"Ya dicho:\n{prior}\n\nNuevo:\n{text}"
        )
    return (
        "Extraé un esquema de notas. Devolvé solo JSON con action "
        "(propose, ask_more o side_task), areas como lista de {label, tags} "
        "y relations como lista de {source, target, note}. "
        "side_task si pide anotar una nota suelta o una tarea, no el esquema. "
        "No repitas el texto de la persona. No uses tools.\n"
        f"Ya dicho:\n{prior}\n\nNuevo:\n{text}"
    )


def _static_prefix(skills: SkillsLoader) -> str:
    return f"{_CONSTITUTION}{skills.render_level1_catalog()}\n{_TOOL_RULES}"


def _installed_ollama_models(host: str) -> tuple[str, ...]:
    try:
        response = httpx.get(f"{host.rstrip('/')}/api/tags", timeout=2.0)
    except (httpx.HTTPError, OSError, ValueError):
        return ()
    if response.status_code != 200:
        return ()
    try:
        payload = response.json()
    except ValueError:
        return ()
    models = payload.get("models") if isinstance(payload, dict) else None
    if not isinstance(models, list):
        return ()
    names: list[str] = []
    for item in models:
        if isinstance(item, dict) and isinstance(item.get("name"), str):
            names.append(str(item["name"]))
    return tuple(names)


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
    text = str(content)
    softened = soften_model_failure(text)
    if softened != text:
        _LOG.warning("el modelo no pudo responder: %s", text)
    return softened


def runtime_paths(assistant_dir: Path) -> tuple[Path, Path]:
    """Sesión y memoria quedan en archivos distintos."""
    return assistant_dir / "runtime.sqlite3", assistant_dir / "memory.sqlite3"
