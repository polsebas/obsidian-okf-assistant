"""Tarjetas de aprobación. El disco se toca recién después del consumo único."""

from __future__ import annotations

import difflib
import hashlib
import json
from collections.abc import Callable
from datetime import UTC, datetime
from uuid import uuid4

from obsidian_okf_assistant.agent.errors import ApprovalError, UncertainMutationError
from obsidian_okf_assistant.agent.models import (
    ApprovalCard,
    MutationRecord,
    MutationStatus,
    RiskClass,
    RuntimeConfig,
    TaskStatus,
)
from obsidian_okf_assistant.agent.onboarding import (
    SCHEMA_PATH,
    OnboardingCommitBundle,
    OnboardingPhase,
    OnboardingStatus,
    canonical_hash,
    publish_schema_commit,
    schema_diff,
)
from obsidian_okf_assistant.agent.policy import (
    PolicyEngine,
    ProposeDeletePayload,
    ProposeWritePayload,
    ensure_agent_frontmatter,
)
from obsidian_okf_assistant.agent.state_store import SQLiteRuntimeStore
from obsidian_okf_assistant.agent.vault_rename import (
    RenameIOFault,
    RenamePlan,
    RenameRollbackFailed,
    RenameRolledBack,
    execute_rename_plan,
    plan_digest,
    rebase_rename_plan,
)
from obsidian_okf_assistant.memory.engine import MemoryEngine
from obsidian_okf_assistant.memory.models import OperationalEventType
from obsidian_okf_assistant.vault.errors import VaultConflictError, VaultPathError
from obsidian_okf_assistant.vault.models import DeleteRequest, WriteRequest
from obsidian_okf_assistant.vault.parse import resolve_inside_vault
from obsidian_okf_assistant.vault.repository import VaultRepository
from obsidian_okf_assistant.vault.write import sha256_text


class ApprovalService:
    """Prepara, consume y reconcilia mutaciones. No reintenta una escritura."""

    def __init__(
        self,
        *,
        policy: PolicyEngine,
        store: SQLiteRuntimeStore,
        vault: VaultRepository,
        memory: MemoryEngine,
        config: RuntimeConfig | None = None,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self.policy = policy
        self.store = store
        self.vault = vault
        self.memory = memory
        self.config = config or RuntimeConfig()
        self._clock = clock or (lambda: datetime.now(UTC))
        self.after_note: Callable[[str], None] | None = None
        self.rename_fault: RenameIOFault | None = None

    def prepare_write(
        self,
        task_id: str,
        request: WriteRequest,
        summary: str,
        *,
        now: datetime | None = None,
    ) -> ApprovalCard:
        moment = now or self._clock()
        ensure_agent_frontmatter(self.vault, request.source_path, request.content)
        self.policy.evaluate(
            "propose_write",
            ProposeWritePayload(
                task_id=task_id,
                source_path=request.source_path,
                content=request.content,
                summary=summary,
                expected_sha256=request.expected_sha256,
            ),
        )
        preview = self.vault.preview_write(request)
        command_id = _command_id("write")
        self.store.create_mutation(
            command_id=command_id,
            task_id=task_id,
            source_path=request.source_path,
            created_at=moment,
            risk=RiskClass.HIGH,
            expected_sha256=preview.expected_sha256,
        )
        self.store.set_mutation_payload(
            command_id,
            kind="write",
            payload_json=_dump(
                {
                    "kind": "write",
                    "source_path": request.source_path,
                    "content": request.content,
                    "expected_sha256": preview.expected_sha256,
                    "proposed_sha256": preview.proposed_sha256,
                }
            ),
        )
        self.store.transition_mutation(
            command_id,
            MutationStatus.PREPARED,
            moment,
            approved_payload_hash=preview.payload_hash,
        )
        card = self.store.create_approval_card(
            command_id=command_id,
            approved_payload_hash=preview.payload_hash,
            expected_sha256=preview.expected_sha256,
            unified_diff=_with_summary(summary, preview.unified_diff),
            created_at=moment,
            ttl_seconds=self.config.approval_ttl_seconds,
        )
        self._park(task_id, moment)
        return card

    def prepare_delete(
        self,
        task_id: str,
        source_path: str,
        summary: str,
        *,
        now: datetime | None = None,
    ) -> ApprovalCard:
        moment = now or self._clock()
        self.policy.evaluate(
            "propose_delete",
            ProposeDeletePayload(task_id=task_id, source_path=source_path, summary=summary),
        )
        origin = resolve_inside_vault(self.vault.vault_root, source_path)
        if not origin.is_file():
            raise ApprovalError(f"la nota no existe: {source_path}")
        raw = origin.read_bytes()
        expected = hashlib.sha256(raw).hexdigest()
        payload_hash = _delete_hash(source_path, expected)
        diff = _with_summary(summary, _delete_diff(source_path, raw))
        command_id = _command_id("delete")
        self.store.create_mutation(
            command_id=command_id,
            task_id=task_id,
            source_path=source_path,
            created_at=moment,
            risk=RiskClass.HIGH,
            expected_sha256=expected,
        )
        self.store.set_mutation_payload(
            command_id,
            kind="delete",
            payload_json=_dump(
                {
                    "kind": "delete",
                    "source_path": source_path,
                    "expected_sha256": expected,
                }
            ),
        )
        self.store.transition_mutation(
            command_id,
            MutationStatus.PREPARED,
            moment,
            approved_payload_hash=payload_hash,
        )
        card = self.store.create_approval_card(
            command_id=command_id,
            approved_payload_hash=payload_hash,
            expected_sha256=expected,
            unified_diff=diff,
            created_at=moment,
            ttl_seconds=self.config.approval_ttl_seconds,
        )
        self._park(task_id, moment)
        return card

    def prepare_move(
        self,
        task_id: str,
        *,
        source_path: str,
        destination_path: str,
        content: str,
        area_id: str,
        summary: str,
    ) -> ApprovalCard:
        return self._prepare_relocation(
            task_id,
            kind="move",
            source_path=source_path,
            destination_path=destination_path,
            content=content,
            area_id=area_id,
            summary=summary,
            destination_expected=None,
        )

    def prepare_merge(
        self,
        task_id: str,
        *,
        source_path: str,
        destination_path: str,
        content: str,
        area_id: str,
        summary: str,
    ) -> ApprovalCard:
        origin = resolve_inside_vault(self.vault.vault_root, destination_path)
        if not origin.is_file():
            raise ApprovalError(f"la nota no existe: {destination_path}")
        destination_expected = hashlib.sha256(origin.read_bytes()).hexdigest()
        return self._prepare_relocation(
            task_id,
            kind="merge",
            source_path=source_path,
            destination_path=destination_path,
            content=content,
            area_id=area_id,
            summary=summary,
            destination_expected=destination_expected,
        )

    def prepare_onboarding_commit(
        self,
        task_id: str,
        bundle: OnboardingCommitBundle,
        summary: str,
        *,
        now: datetime | None = None,
    ) -> ApprovalCard:
        moment = now or self._clock()
        canonical = bundle.canonical()
        digest = canonical_hash(canonical)
        diff, expected = schema_diff(self.vault, bundle.schema_markdown)
        command_id = _command_id("onboarding")
        self.store.create_mutation(
            command_id=command_id,
            task_id=task_id,
            source_path=SCHEMA_PATH,
            created_at=moment,
            risk=RiskClass.HIGH,
            expected_sha256=expected,
        )
        self.store.set_mutation_payload(
            command_id,
            kind="onboarding_commit",
            payload_json=_dump(
                {
                    "assistant_yaml_updates": bundle.assistant_yaml_updates,
                    "canonical": canonical,
                    "expected_sha256": expected,
                    "kind": "onboarding_commit",
                    "schema_markdown": bundle.schema_markdown,
                }
            ),
        )
        self.store.transition_mutation(
            command_id,
            MutationStatus.PREPARED,
            moment,
            approved_payload_hash=digest,
        )
        card = self.store.create_approval_card(
            command_id=command_id,
            approved_payload_hash=digest,
            expected_sha256=expected,
            unified_diff=_with_summary(summary, diff),
            created_at=moment,
            ttl_seconds=self.config.approval_ttl_seconds,
        )
        self._park(task_id, moment)
        self.store.set_onboarding_status(OnboardingStatus.AWAITING_CONFIRMATION, moment)
        return card

    def approve_card(
        self,
        command_id: str,
        actor: str,
        *,
        now: datetime | None = None,
    ) -> MutationRecord:
        moment = now or self._clock()
        mutation = self.store.get_mutation(command_id)
        card = self.store.get_approval_card(command_id)
        if mutation.status is not MutationStatus.PREPARED or card.consumed_at is not None:
            raise ApprovalError(f"la tarjeta {command_id} no está preparada")
        if card.expires_at <= _stamp(moment):
            self.store.transition_mutation(command_id, MutationStatus.REJECTED_NO_EFFECT, moment)
            self._move(mutation.task_id, TaskStatus.EXPIRED, moment)
            raise ApprovalError(f"la tarjeta {command_id} está vencida")
        kind, payload = self._checked_payload(card)
        self._mark_running(mutation.task_id, moment)
        self.store.consume_approval(command_id, moment)
        self.store.transition_mutation(command_id, MutationStatus.DISPATCHED, moment)
        self._event(OperationalEventType.TOOL_INVOKED, f"{actor} {command_id}", moment)
        try:
            self._apply(command_id, kind, payload)
        except VaultConflictError as exc:
            record = self.store.transition_mutation(
                command_id,
                MutationStatus.REJECTED_NO_EFFECT,
                moment,
            )
            self._event(OperationalEventType.TOOL_REJECTED, f"{actor} {command_id} {exc}", moment)
            return record
        except RenameRolledBack as exc:
            record = self.store.transition_mutation(
                command_id,
                MutationStatus.REJECTED_NO_EFFECT,
                moment,
            )
            self._event(OperationalEventType.TOOL_FAILED, f"{actor} {command_id} {exc}", moment)
            return record
        except RenameRollbackFailed as exc:
            self.store.transition_mutation(command_id, MutationStatus.UNCERTAIN, moment)
            self._move(mutation.task_id, TaskStatus.RECONCILING, moment)
            self._event(OperationalEventType.TOOL_FAILED, f"{actor} {command_id} {exc}", moment)
            raise UncertainMutationError(f"efecto incierto en {mutation.source_path}") from exc
        except Exception as exc:
            self.store.transition_mutation(command_id, MutationStatus.UNCERTAIN, moment)
            self._move(mutation.task_id, TaskStatus.RECONCILING, moment)
            self._event(OperationalEventType.TOOL_FAILED, f"{actor} {command_id} {exc}", moment)
            raise UncertainMutationError(f"efecto incierto en {mutation.source_path}") from exc
        self._event(OperationalEventType.TOOL_SUCCEEDED, f"{actor} {command_id}", moment)
        record = self.store.transition_mutation(command_id, MutationStatus.SUCCEEDED, moment)
        self.memory.sync_vault()
        return record

    def reject_card(
        self,
        command_id: str,
        actor: str,
        reason: str = "",
        *,
        now: datetime | None = None,
    ) -> MutationRecord:
        moment = now or self._clock()
        mutation = self.store.get_mutation(command_id)
        card = self.store.get_approval_card(command_id)
        if mutation.status is not MutationStatus.PREPARED:
            raise ApprovalError(f"la tarjeta {command_id} no está preparada")
        self._event(
            OperationalEventType.TOOL_REJECTED,
            f"{actor} rechazó {command_id} {reason}".strip(),
            moment,
        )
        if card.consumed_at is None and card.expires_at > _stamp(moment):
            self.store.consume_approval(command_id, moment)
        record = self.store.transition_mutation(
            command_id,
            MutationStatus.REJECTED_NO_EFFECT,
            moment,
        )
        task = self.store.get_task(mutation.task_id)
        if task.status is TaskStatus.WAITING:
            self._move(mutation.task_id, TaskStatus.RUNNING, moment)
        kind, _payload = self.store.mutation_payload(command_id)
        if kind == "onboarding_commit":
            current = self.store.get_onboarding_state()
            self.store.save_onboarding_state(
                current.model_copy(
                    update={
                        "pending_card_id": None,
                        "phase": OnboardingPhase.REVIEWING,
                        "status": OnboardingStatus.INTERVIEW_IN_PROGRESS,
                    }
                ),
                moment,
            )
        return record

    def reconcile_uncertain(
        self,
        command_id: str,
        *,
        sla_expired: bool = False,
        now: datetime | None = None,
    ) -> MutationRecord:
        moment = now or self._clock()
        mutation = self.store.get_mutation(command_id)
        if mutation.status is not MutationStatus.UNCERTAIN:
            raise ApprovalError(f"{command_id} no está UNCERTAIN")
        kind, payload = self.store.mutation_payload(command_id)
        if payload is None:
            return self._manual(command_id, mutation.task_id, moment)
        parsed = _load(payload)
        if sla_expired:
            return self._manual(command_id, mutation.task_id, moment)
        if kind == "delete":
            outcome = _delete_outcome(self.vault, mutation.source_path, _optional_str(parsed, "expected_sha256"))
        elif kind in {"move", "merge"}:
            outcome = _relocation_outcome(self.vault, parsed)
        else:
            outcome = _write_outcome(
                self.vault,
                mutation.source_path,
                _required_str(parsed, "proposed_sha256"),
                _optional_str(parsed, "expected_sha256"),
            )
        if outcome == "succeeded":
            record = self.store.transition_mutation(command_id, MutationStatus.SUCCEEDED, moment)
            self.memory.sync_vault()
            self._move(mutation.task_id, TaskStatus.RUNNING, moment)
            return record
        if outcome == "rejected":
            record = self.store.transition_mutation(
                command_id,
                MutationStatus.REJECTED_NO_EFFECT,
                moment,
            )
            self._move(mutation.task_id, TaskStatus.RUNNING, moment)
            return record
        return self._manual(command_id, mutation.task_id, moment)

    def _apply(self, command_id: str, kind: str, payload: dict[str, object]) -> None:
        if kind == "onboarding_commit":
            publish_schema_commit(self.vault, payload)
            from obsidian_okf_assistant.agent.schema_catalog import (
                SchemaCatalog,
                materialize_area_scaffolding,
            )

            materialize_area_scaffolding(
                self.vault.vault_root,
                SchemaCatalog.load(self.vault.vault_root),
            )
            current = self.store.get_onboarding_state()
            self.store.save_onboarding_state(
                current.model_copy(
                    update={
                        "pending_card_id": None,
                        "status": OnboardingStatus.COMPLETED,
                    }
                ),
                self._clock(),
            )
            return
        if kind in {"move", "merge"}:
            self._apply_relocation(command_id, payload)
            return
        if kind == "rename":
            self._apply_rename(command_id, payload)
            return
        if kind == "delete":
            expected = _optional_str(payload, "expected_sha256")
            self.vault.delete(
                DeleteRequest(
                    source_path=_required_str(payload, "source_path"),
                    command_id=command_id,
                    expected_sha256=expected,
                )
            )
            return
        self.vault.write_note_atomic(
            WriteRequest(
                source_path=_required_str(payload, "source_path"),
                content=_required_str(payload, "content"),
                expected_sha256=_optional_str(payload, "expected_sha256"),
            )
        )
        self._notify(_required_str(payload, "source_path"))

    def _prepare_relocation(
        self,
        task_id: str,
        *,
        kind: str,
        source_path: str,
        destination_path: str,
        content: str,
        area_id: str,
        summary: str,
        destination_expected: str | None,
    ) -> ApprovalCard:
        moment = self._clock()
        origin = resolve_inside_vault(self.vault.vault_root, source_path)
        if not origin.is_file():
            raise ApprovalError(f"la nota no existe: {source_path}")
        source_expected = hashlib.sha256(origin.read_bytes()).hexdigest()
        proposed = sha256_text(content)
        diff = _unified(destination_path, "", content)
        if destination_expected is not None:
            current = resolve_inside_vault(self.vault.vault_root, destination_path).read_text(
                encoding="utf-8"
            )
            diff = _unified(destination_path, current, content)
        payload: dict[str, object] = {
            "area_id": area_id,
            "destination_expected_sha256": destination_expected,
            "destination_path": destination_path,
            "expected_sha256": source_expected,
            "kind": kind,
            "proposed_content": content,
            "proposed_sha256": proposed,
            "source_expected_sha256": source_expected,
            "source_path": source_path,
        }
        digest = _relocation_hash(payload)
        command_id = _command_id(kind)
        self.store.create_mutation(
            command_id=command_id,
            task_id=task_id,
            source_path=source_path,
            created_at=moment,
            risk=RiskClass.HIGH,
            expected_sha256=source_expected,
        )
        self.store.set_mutation_payload(command_id, kind=kind, payload_json=_dump(payload))
        self.store.transition_mutation(
            command_id,
            MutationStatus.PREPARED,
            moment,
            approved_payload_hash=digest,
        )
        card = self.store.create_approval_card(
            command_id=command_id,
            approved_payload_hash=digest,
            expected_sha256=source_expected,
            unified_diff=_with_summary(summary, diff),
            created_at=moment,
            ttl_seconds=self.config.approval_ttl_seconds,
        )
        self._park(task_id, moment)
        return card

    def _apply_relocation(self, command_id: str, payload: dict[str, object]) -> None:
        source_path = _required_str(payload, "source_path")
        destination_path = _required_str(payload, "destination_path")
        content = _required_str(payload, "proposed_content")
        _assert_hash(self.vault, source_path, _required_str(payload, "source_expected_sha256"))
        _assert_hash(self.vault, destination_path, _optional_str(payload, "destination_expected_sha256"))
        self.vault.write_note_atomic(
            WriteRequest(
                source_path=destination_path,
                content=content,
                expected_sha256=_optional_str(payload, "destination_expected_sha256"),
            )
        )
        written = resolve_inside_vault(self.vault.vault_root, destination_path)
        if not written.is_file():
            raise ApprovalError(f"no quedó escrito {destination_path}")
        self.vault.delete(
            DeleteRequest(
                source_path=source_path,
                command_id=command_id,
                expected_sha256=_required_str(payload, "source_expected_sha256"),
            )
        )
        self._notify(destination_path)

    def prepare_rename(self, plan: RenamePlan, *, actor: str, session_id: str) -> ApprovalCard:
        del actor
        moment = self._clock()
        blocked = self._blocked_plan_path(plan.touched_paths(), ignore="")
        if blocked is not None:
            raise ApprovalError(f"{blocked} tiene una mutación en curso")
        digest = plan_digest(plan)
        command_id = _command_id("rename")
        self.store.create_mutation(
            command_id=command_id,
            task_id=session_id,
            source_path=plan.source_path or plan.old_name,
            created_at=moment,
            risk=RiskClass.HIGH,
            expected_sha256=None,
        )
        self.store.set_mutation_payload(
            command_id,
            kind="rename",
            payload_json=_dump({"kind": "rename", "plan": plan.model_dump(mode="json")}),
        )
        self.store.transition_mutation(
            command_id,
            MutationStatus.PREPARED,
            moment,
            approved_payload_hash=digest,
        )
        card = self.store.create_approval_card(
            command_id=command_id,
            approved_payload_hash=digest,
            expected_sha256=None,
            unified_diff=_with_summary(plan.summary, plan.unified_diff),
            created_at=moment,
            ttl_seconds=self.config.approval_ttl_seconds,
        )
        self._park(session_id, moment)
        return card

    def _apply_rename(self, command_id: str, payload: dict[str, object]) -> None:
        raw_plan = payload.get("plan")
        if not isinstance(raw_plan, dict):
            raise ApprovalError("falta el plan de renombre")
        plan = rebase_rename_plan(self.vault.vault_root, RenamePlan.model_validate(raw_plan))
        blocked = self._blocked_plan_path(plan.touched_paths(), ignore=command_id)
        if blocked is not None:
            raise ApprovalError(f"{blocked} tiene una mutación en curso")
        execute_rename_plan(
            self.vault.vault_root,
            self.vault.assistant_data_dir,
            plan,
            command_id,
            rename_scope=self.memory.rename_session_scope,
            rename_pending=self.store.rename_pending_reminder_scope,
            fault=self.rename_fault,
        )

    def _blocked_plan_path(self, paths: tuple[str, ...], *, ignore: str) -> str | None:
        for path in paths:
            for mutation in self.store.blocking_mutations(path):
                if mutation.command_id != ignore:
                    return path
        return None

    def _notify(self, source_path: str) -> None:
        if self.after_note is not None:
            self.after_note(source_path)

    def _checked_payload(self, card: ApprovalCard) -> tuple[str, dict[str, object]]:
        kind, raw = self.store.mutation_payload(card.command_id)
        if raw is None:
            raise ApprovalError(f"la mutación {card.command_id} no tiene payload")
        payload = _load(raw)
        digest = _payload_digest(kind, payload)
        if digest != card.approved_payload_hash:
            raise ApprovalError(f"el hash de {card.command_id} no coincide")
        if kind == "onboarding_commit":
            return kind, payload
        if kind == "rename":
            raw_plan = payload.get("plan")
            if not isinstance(raw_plan, dict):
                raise ApprovalError("falta el plan de renombre")
            if plan_digest(RenamePlan.model_validate(raw_plan)) != card.approved_payload_hash:
                raise ApprovalError(f"el hash de {card.command_id} no coincide")
            return kind, payload
        if kind in {"write", "move", "merge"}:
            content_key = "content" if kind == "write" else "proposed_content"
            content = _required_str(payload, content_key)
            if sha256_text(content) != _required_str(payload, "proposed_sha256"):
                raise ApprovalError(f"proposed_sha256 de {card.command_id} no coincide")
        expected = _optional_str(payload, "expected_sha256")
        if expected != card.expected_sha256:
            raise ApprovalError(f"expected_sha256 de {card.command_id} no coincide")
        return kind, payload

    def _mark_running(self, task_id: str, moment: datetime) -> None:
        task = self.store.get_task(task_id)
        if task.status is TaskStatus.RUNNING:
            return
        self._move(task_id, TaskStatus.RUNNING, moment)

    def _park(self, task_id: str, moment: datetime) -> None:
        task = self.store.get_task(task_id)
        if task.status is TaskStatus.CREATED:
            self._move(task_id, TaskStatus.RUNNING, moment)
        task = self.store.get_task(task_id)
        if task.status is TaskStatus.RUNNING:
            self._move(task_id, TaskStatus.WAITING, moment)

    def _move(self, task_id: str, nxt: TaskStatus, moment: datetime) -> None:
        self.store.transition_task(task_id, nxt, moment)

    def _manual(self, command_id: str, task_id: str, moment: datetime) -> MutationRecord:
        record = self.store.transition_mutation(command_id, MutationStatus.MANUAL_REVIEW, moment)
        self._move(task_id, TaskStatus.WAITING, moment)
        return record

    def _event(self, event_type: OperationalEventType, text: str, moment: datetime) -> None:
        self.memory.record_tool_event(
            namespace="session",
            event_type=event_type,
            text=text,
            created_at=moment,
        )


def _command_id(prefix: str) -> str:
    return f"{prefix}-{uuid4().hex}"


def _stamp(value: datetime) -> str:
    moment = value if value.tzinfo is not None else value.replace(tzinfo=UTC)
    return moment.astimezone(UTC).isoformat(timespec="seconds")


def _dump(payload: dict[str, object]) -> str:
    return json.dumps(payload, ensure_ascii=False, sort_keys=True)


def _load(raw: str) -> dict[str, object]:
    loaded = json.loads(raw)
    if not isinstance(loaded, dict):
        raise ApprovalError("payload inválido")
    parsed: dict[str, object] = {}
    for key, value in loaded.items():
        if not isinstance(key, str):
            raise ApprovalError("payload inválido")
        parsed[key] = value
    return parsed


def _required_str(payload: dict[str, object], key: str) -> str:
    value = payload.get(key)
    if not isinstance(value, str) or value == "":
        raise ApprovalError(f"falta {key}")
    return value


def _optional_str(payload: dict[str, object], key: str) -> str | None:
    value = payload.get(key)
    if value is None:
        return None
    if not isinstance(value, str):
        raise ApprovalError(f"{key} inválido")
    return value


def _delete_hash(source_path: str, expected_sha256: str) -> str:
    raw = f"delete\n{source_path}\n{expected_sha256}".encode()
    return hashlib.sha256(raw).hexdigest()


def _payload_digest(kind: str, payload: dict[str, object]) -> str:
    if kind == "onboarding_commit":
        canonical = payload.get("canonical")
        if not isinstance(canonical, dict):
            raise ApprovalError("falta canonical")
        parsed: dict[str, object] = {}
        for key, value in canonical.items():
            if not isinstance(key, str):
                raise ApprovalError("canonical inválido")
            parsed[key] = value
        return canonical_hash(parsed)
    if kind == "delete":
        return _delete_hash(
            _required_str(payload, "source_path"),
            _required_str(payload, "expected_sha256"),
        )
    if kind in {"move", "merge"}:
        return _relocation_hash(payload)
    if kind == "rename":
        raw_plan = payload.get("plan")
        if not isinstance(raw_plan, dict):
            raise ApprovalError("falta el plan de renombre")
        return plan_digest(RenamePlan.model_validate(raw_plan))
    return sha256_text(
        "\n".join(
            (
                _required_str(payload, "source_path"),
                _optional_str(payload, "expected_sha256") or "",
                _required_str(payload, "content"),
            )
        )
    )


def _relocation_hash(payload: dict[str, object]) -> str:
    return sha256_text(
        "\n".join(
            (
                _required_str(payload, "kind"),
                _required_str(payload, "source_path"),
                _required_str(payload, "destination_path"),
                _required_str(payload, "source_expected_sha256"),
                _optional_str(payload, "destination_expected_sha256") or "",
                _required_str(payload, "proposed_content"),
                _required_str(payload, "area_id"),
            )
        )
    )


def _assert_hash(vault: VaultRepository, source_path: str, expected: str | None) -> None:
    path = resolve_inside_vault(vault.vault_root, source_path)
    if expected is None:
        if path.is_file():
            raise VaultConflictError("se esperaba un archivo nuevo")
        return
    if not path.is_file():
        raise VaultConflictError("el archivo no existe")
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    if digest != expected:
        raise VaultConflictError("sha256 distinto")


def _relocation_outcome(vault: VaultRepository, payload: dict[str, object]) -> str:
    destination = resolve_inside_vault(vault.vault_root, _required_str(payload, "destination_path"))
    source = resolve_inside_vault(vault.vault_root, _required_str(payload, "source_path"))
    proposed = _required_str(payload, "proposed_sha256")
    dest_ok = destination.is_file() and hashlib.sha256(destination.read_bytes()).hexdigest() == proposed
    if dest_ok and not source.is_file():
        return "succeeded"
    if not destination.is_file() and source.is_file():
        return "rejected"
    return "manual"


def _unified(source_path: str, old: str, new: str) -> str:
    return "".join(
        difflib.unified_diff(
            old.splitlines(keepends=True),
            new.splitlines(keepends=True),
            fromfile=source_path,
            tofile=source_path,
        )
    )


def _with_summary(summary: str, diff: str) -> str:
    if summary == "":
        return diff
    return f"{summary}\n{diff}"


def _delete_diff(source_path: str, raw: bytes) -> str:
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise VaultPathError(f"{source_path} no es UTF-8") from exc
    lines = difflib.unified_diff(
        text.splitlines(keepends=True),
        [],
        fromfile=source_path,
        tofile="/dev/null",
    )
    return "".join(lines)


def _file_sha256(vault: VaultRepository, source_path: str) -> str | None:
    path = resolve_inside_vault(vault.vault_root, source_path)
    if not path.is_file():
        return None
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _write_outcome(
    vault: VaultRepository,
    source_path: str,
    proposed_sha256: str,
    expected_sha256: str | None,
) -> str:
    try:
        current = _file_sha256(vault, source_path)
    except OSError:
        return "manual"
    if current == proposed_sha256:
        return "succeeded"
    if current == expected_sha256 or (expected_sha256 is None and current is None):
        return "rejected"
    return "manual"


def _delete_outcome(vault: VaultRepository, source_path: str, expected_sha256: str | None) -> str:
    try:
        origin = _file_sha256(vault, source_path)
        trash = vault.vault_root.resolve() / ".trash" / source_path
        trash_hash = hashlib.sha256(trash.read_bytes()).hexdigest() if trash.is_file() else None
    except OSError:
        return "manual"
    if origin is None and trash_hash is not None and trash_hash == expected_sha256:
        return "succeeded"
    if origin is not None and origin == expected_sha256 and trash_hash is None:
        return "rejected"
    return "manual"
