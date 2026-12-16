"""M3-T3: PDP, compuerta, tarjeta y reconciliación read-after-write."""

from __future__ import annotations

import hashlib
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from obsidian_okf_assistant.agent.approvals import ApprovalService
from obsidian_okf_assistant.agent.errors import (
    ApprovalError,
    PolicyDeniedError,
    UncertainMutationError,
)
from obsidian_okf_assistant.agent.models import MutationStatus, RuntimeConfig, TaskStatus
from obsidian_okf_assistant.agent.policy import PolicyEngine, ReadNotePayload, ToolGateway
from obsidian_okf_assistant.agent.skills_loader import SkillsLoader
from obsidian_okf_assistant.agent.state_store import SQLiteRuntimeStore
from obsidian_okf_assistant.agent.tools import (
    build_agent_tools,
    finish_turn_task,
    start_turn_task,
)
from obsidian_okf_assistant.memory.engine import MemoryEngine
from obsidian_okf_assistant.memory.errors import MemoryPersistenceError
from obsidian_okf_assistant.memory.models import MemoryQuery, OperationalEvent, OperationalEventType
from obsidian_okf_assistant.vault.errors import VaultConflictError
from obsidian_okf_assistant.vault.models import (
    DeleteRequest,
    DeleteResult,
    WriteRequest,
    WriteResult,
)
from obsidian_okf_assistant.vault.repository import VaultRepository

NOW = datetime(2026, 12, 9, 15, 0, tzinfo=UTC)
DAY = timedelta(seconds=86400)


class Stack:
    def __init__(self, tmp_path: Path, vault: VaultRepository | None = None) -> None:
        self.root = tmp_path / "vault"
        self.assistant = tmp_path / ".assistant"
        self.root.mkdir()
        self.skills_root = tmp_path / "skills"
        _write_skill(self.skills_root)
        self.vault = vault or VaultRepository(self.root, self.assistant)
        self.memory = MemoryEngine.open(self.assistant / "memory.sqlite3", self.vault)
        self.store = SQLiteRuntimeStore(self.assistant / "runtime.sqlite3")
        self.policy = PolicyEngine(self.store, self.vault)
        self.approvals = ApprovalService(
            policy=self.policy,
            store=self.store,
            vault=self.vault,
            memory=self.memory,
            config=RuntimeConfig(),
            clock=lambda: NOW,
        )
        self.gateway = ToolGateway(
            policy=self.policy,
            memory=self.memory,
            vault=self.vault,
            skills=SkillsLoader(self.skills_root),
            approvals=self.approvals,
            clock=lambda: NOW,
        )

    def close(self) -> None:
        self.memory.close()
        self.store.close()

    def task(self, task_id: str = "tarea") -> None:
        self.store.create_task(task_id, "tarea", NOW)

    def events(self) -> tuple[OperationalEvent, ...]:
        return self.memory.store.list_events("session")


class OrderedVault(VaultRepository):
    """Falla si el Ledger todavía no tiene TOOL_INVOKED al tocar el disco."""

    def __init__(self, vault_root: Path, assistant: Path, stack: Stack) -> None:
        super().__init__(vault_root, assistant)
        self.stack = stack

    def write_note_atomic(self, request: WriteRequest) -> WriteResult:
        _require_invoked(self.stack)
        return super().write_note_atomic(request)

    def delete(self, request: DeleteRequest) -> DeleteResult:
        _require_invoked(self.stack)
        return super().delete(request)


class CutVault(VaultRepository):
    def __init__(self, vault_root: Path, assistant: Path, stack: Stack) -> None:
        super().__init__(vault_root, assistant)
        self.stack = stack

    def write_note_atomic(self, request: WriteRequest) -> WriteResult:
        _require_invoked(self.stack)
        raise OSError(f"corte de io en {request.source_path}")

    def delete(self, request: DeleteRequest) -> DeleteResult:
        _require_invoked(self.stack)
        raise OSError(f"corte de io en {request.source_path}")


def test_low_tools_run_and_unknown_tool_is_denied(tmp_path: Path) -> None:
    stack = Stack(tmp_path)
    try:
        tools = {tool.__name__: tool for tool in build_agent_tools(stack.gateway)}
        note = stack.root / "nota.md"
        note.write_text("cuerpo visible\n", encoding="utf-8")
        assert "cuerpo visible" in tools["read_note"]("nota.md")
        assert tools["audit_unlinked"]() == "nota.md"
        assert "nota.txt" in tools["load_skill"]("demo-skill")
        assert tools["load_skill_resource"]("demo-skill", "nota.txt").startswith("recurso-demo")
        assert tools["record_semantic_fact"]("fact-1", "el usuario prefiere listas") == "fact-1"
        assert "listas" in tools["search_memory"]("listas")
        stack.memory.sync_vault()
        vault_fact = stack.memory.store.list_facts("vault")[0].fact_id
        assert tools["expand_evidence"](vault_fact)
        stack.task()
        _seed(stack.root, "projects/borrar.md", "se va\n")
        prepared = tools["propose_delete"]("tarea", "projects/borrar.md", "borrar")
        assert prepared.startswith("PREPARED ")
        assert (stack.root / "projects" / "borrar.md").is_file()
        with pytest.raises(PolicyDeniedError):
            stack.gateway.invoke("approve_card", {"command_id": "x"})
        with pytest.raises(PolicyDeniedError):
            stack.gateway.invoke("read_note", {})
        with pytest.raises(PolicyDeniedError):
            stack.policy.evaluate("approve_card", ReadNotePayload(source_path="nota.md"))

        def explode(request: WriteRequest) -> WriteResult:
            raise RuntimeError(f"falló {request.source_path}")

        stack.vault.write_note_atomic = explode  # type: ignore[method-assign]
        with pytest.raises(RuntimeError):
            tools["create_inbox_note"]("Inbox/boom.md", "---\ntype: note\n---\n\nno\n")
        assert any(event.event_type is OperationalEventType.TOOL_FAILED for event in stack.events())

        def conflict(request: WriteRequest) -> WriteResult:
            raise VaultConflictError(request.source_path)

        stack.vault.write_note_atomic = conflict  # type: ignore[method-assign]
        observed = json.loads(tools["create_inbox_note"]("Inbox/carrera.md", "---\ntype: note\n---\n\nno\n"))
        assert observed["ok"] is False
        assert observed["error_code"] == "VAULT_CONFLICT"
        assert any(event.event_type is OperationalEventType.TOOL_REJECTED for event in stack.events())
    finally:
        stack.close()


def test_strict_inbox_prepares_a_card_until_approval(tmp_path: Path) -> None:
    assistant = tmp_path / ".assistant"
    assistant.mkdir()
    (assistant / "governance.yaml").write_text(
        "profile: strict\ninbox: approval_gated\n",
        encoding="utf-8",
    )
    stack = Stack(tmp_path)
    try:
        assert stack.policy.inbox_mode == "approval_gated"
        stack.task()
        token = start_turn_task("tarea")
        try:
            prepared = stack.gateway.invoke(
                "create_inbox_note",
                {
                    "source_path": "Inbox/estricta.md",
                    "content": "---\ntype: note\n---\n\nestricta\n",
                },
            )
        finally:
            finish_turn_task(token)
        assert prepared.startswith("PREPARED ")
        note = stack.root / "Inbox" / "estricta.md"
        assert not note.exists()
        command_id = prepared.split()[1]
        assert stack.store.get_mutation(command_id).status is MutationStatus.PREPARED
        assert stack.store.get_task("tarea").status is TaskStatus.WAITING
        approved = stack.approvals.approve_card(command_id, "auditor", now=NOW)
        assert approved.status is MutationStatus.SUCCEEDED
        assert note.read_text(encoding="utf-8") == "---\ntype: note\n---\n\nestricta\n"
    finally:
        stack.close()


def test_conservative_inbox_still_writes_the_new_note(tmp_path: Path) -> None:
    assistant = tmp_path / ".assistant"
    assistant.mkdir()
    (assistant / "governance.yaml").write_text(
        "profile: conservative\ninbox: free\n",
        encoding="utf-8",
    )
    stack = Stack(tmp_path)
    try:
        assert stack.policy.inbox_mode == "free"
        created = stack.gateway.invoke(
            "create_inbox_note",
            {
                "source_path": "Inbox/libre.md",
                "content": "---\ntype: note\n---\n\nlibre\n",
            },
        )
        assert created == "created Inbox/libre.md"
        assert (stack.root / "Inbox" / "libre.md").is_file()
        assert stack.store.pending_cards(NOW) == ()
    finally:
        stack.close()


def test_inbox_is_free_only_for_a_new_note_and_ledger_gates_the_write(tmp_path: Path) -> None:
    stack = Stack(tmp_path)
    try:
        with pytest.raises(PolicyDeniedError):
            stack.gateway.invoke(
                "create_inbox_note",
                {"source_path": "projects/fuera.md", "content": "no\n"},
            )
        with pytest.raises(PolicyDeniedError):
            stack.gateway.invoke(
                "create_inbox_note",
                {"source_path": "Inbox/nueva.md", "content": "no\n", "expected_sha256": "abc"},
            )
        assert not (stack.root / "projects" / "fuera.md").exists()
        assert stack.events() == ()
        created = stack.gateway.invoke(
            "create_inbox_note",
            {
                "source_path": "Inbox/nueva.md",
                "content": "---\ntype: note\n---\n\nidea suelta\n",
            },
        )
        assert created == "created Inbox/nueva.md"
        assert (stack.root / "Inbox" / "nueva.md").read_text(encoding="utf-8") == (
            "---\ntype: note\n---\n\nidea suelta\n"
        )
        kinds = [event.event_type for event in stack.events()]
        assert kinds[:2] == [OperationalEventType.TOOL_INVOKED, OperationalEventType.TOOL_SUCCEEDED]
        with pytest.raises(PolicyDeniedError):
            stack.gateway.invoke(
                "create_inbox_note",
                {"source_path": "Inbox/nueva.md", "content": "otra\n"},
            )
        assert (stack.root / "Inbox" / "nueva.md").read_text(encoding="utf-8") == (
            "---\ntype: note\n---\n\nidea suelta\n"
        )
    finally:
        stack.close()


def test_store_or_ledger_failure_does_not_write(tmp_path: Path) -> None:
    stack = Stack(tmp_path)
    try:

        def broken_store(source_path: str) -> tuple[object, ...]:
            raise RuntimeError(f"store caído: {source_path}")

        stack.store.blocking_mutations = broken_store  # type: ignore[method-assign]
        with pytest.raises(RuntimeError, match="store caído"):
            stack.gateway.invoke(
                "create_inbox_note",
                {"source_path": "Inbox/nueva.md", "content": "no\n"},
            )
        assert not (stack.root / "Inbox" / "nueva.md").exists()

        class BoomLedger(MemoryEngine):
            def record_tool_event(self, **kwargs: object) -> OperationalEvent:
                raise MemoryPersistenceError("ledger caído")

        stack.policy.store = stack.store
        healthy = SQLiteRuntimeStore(stack.assistant / "runtime-sano.sqlite3")
        stack.policy.store = healthy
        stack.gateway.policy = PolicyEngine(healthy, stack.vault)
        stack.gateway.memory = BoomLedger(stack.memory.store, stack.vault)
        with pytest.raises(MemoryPersistenceError):
            stack.gateway.invoke(
                "create_inbox_note",
                {"source_path": "Inbox/nueva.md", "content": "no\n"},
            )
        assert not (stack.root / "Inbox" / "nueva.md").exists()
        healthy.close()
    finally:
        stack.close()


def test_prepare_does_not_touch_disk_and_approve_is_single_use(tmp_path: Path) -> None:
    stack = _ordered(tmp_path)
    try:
        stack.task()
        _seed(stack.root, "projects/nota.md", "texto viejo\n")
        original = (stack.root / "projects" / "nota.md").read_bytes()
        request = WriteRequest(
            source_path="projects/nota.md",
            content="texto nuevo\n",
            expected_sha256=hashlib.sha256(original).hexdigest(),
        )
        card = stack.approvals.prepare_write("tarea", request, "actualizar", now=NOW)
        assert card.approved_payload_hash
        assert card.expected_sha256 == hashlib.sha256(original).hexdigest()
        assert "actualizar" in card.unified_diff
        assert card.expires_at == (NOW + DAY).isoformat(timespec="seconds")
        assert (stack.root / "projects" / "nota.md").read_bytes() == original
        mutation = stack.store.get_mutation(card.command_id)
        assert mutation.status is MutationStatus.PREPARED
        assert stack.store.get_task("tarea").status is TaskStatus.WAITING
        assert card.command_id in {item.command_id for item in stack.store.pending_cards(NOW)}

        approved = stack.approvals.approve_card(card.command_id, "pablo", now=NOW)
        assert approved.status is MutationStatus.SUCCEEDED
        assert (stack.root / "projects" / "nota.md").read_text(encoding="utf-8") == "texto nuevo\n"
        assert stack.store.get_task("tarea").status is TaskStatus.RUNNING
        assert stack.store.get_approval_card(card.command_id).consumed_at is not None
        kinds = [event.event_type for event in stack.events()]
        assert OperationalEventType.TOOL_INVOKED in kinds
        assert OperationalEventType.TOOL_SUCCEEDED in kinds
        found = stack.memory.query(MemoryQuery(text="texto nuevo"))
        assert any("texto nuevo" in item.text for item in found.passages)
        with pytest.raises(ApprovalError):
            stack.approvals.approve_card(card.command_id, "pablo", now=NOW)
        with pytest.raises(ApprovalError):
            stack.store.consume_approval(card.command_id, NOW)
        with pytest.raises(ApprovalError):
            stack.approvals.reject_card(card.command_id, "pablo", now=NOW)
        with pytest.raises(ApprovalError, match="UNCERTAIN"):
            stack.approvals.reconcile_uncertain(card.command_id, now=NOW)
    finally:
        stack.close()


def test_expired_card_and_hash_mismatch_do_not_write(tmp_path: Path) -> None:
    stack = Stack(tmp_path)
    try:
        stack.task("vencida")
        _seed(stack.root, "projects/vieja.md", "intacto\n")
        raw = (stack.root / "projects" / "vieja.md").read_bytes()
        card = stack.approvals.prepare_write(
            "vencida",
            WriteRequest(
                source_path="projects/vieja.md",
                content="cambiada\n",
                expected_sha256=hashlib.sha256(raw).hexdigest(),
            ),
            "editar",
            now=NOW,
        )
        with pytest.raises(ApprovalError, match="vencida"):
            stack.approvals.approve_card(card.command_id, "pablo", now=NOW + DAY)
        assert stack.store.get_mutation(card.command_id).status is MutationStatus.REJECTED_NO_EFFECT
        assert stack.store.get_task("vencida").status is TaskStatus.EXPIRED
        assert (stack.root / "projects" / "vieja.md").read_bytes() == raw

        stack.task("trucha")
        _seed(stack.root, "projects/trucha.md", "base\n")
        base = (stack.root / "projects" / "trucha.md").read_bytes()
        other = stack.approvals.prepare_write(
            "trucha",
            WriteRequest(
                source_path="projects/trucha.md",
                content="propuesta\n",
                expected_sha256=hashlib.sha256(base).hexdigest(),
            ),
            "editar",
            now=NOW,
        )
        kind, payload_json = stack.store.mutation_payload(other.command_id)
        assert payload_json is not None
        payload = json.loads(payload_json)
        payload["content"] = "contenido alterado\n"
        stack.store.set_mutation_payload(
            other.command_id,
            kind=kind,
            payload_json=json.dumps(payload),
        )
        with pytest.raises(ApprovalError, match="hash"):
            stack.approvals.approve_card(other.command_id, "pablo", now=NOW)
        assert stack.store.get_mutation(other.command_id).status is MutationStatus.PREPARED
        assert stack.store.get_approval_card(other.command_id).consumed_at is None
        assert (stack.root / "projects" / "trucha.md").read_bytes() == base
    finally:
        stack.close()


def test_conflict_reject_and_delete_round_trip(tmp_path: Path) -> None:
    stack = _ordered(tmp_path)
    try:
        stack.task("conflicto")
        _seed(stack.root, "projects/carrera.md", "version uno\n")
        path = stack.root / "projects" / "carrera.md"
        expected = hashlib.sha256(path.read_bytes()).hexdigest()
        card = stack.approvals.prepare_write(
            "conflicto",
            WriteRequest(
                source_path="projects/carrera.md",
                content="version dos\n",
                expected_sha256=expected,
            ),
            "editar",
            now=NOW,
        )
        path.write_text("version ajena\n", encoding="utf-8")
        rejected = stack.approvals.approve_card(card.command_id, "pablo", now=NOW)
        assert rejected.status is MutationStatus.REJECTED_NO_EFFECT
        assert path.read_text(encoding="utf-8") == "version ajena\n"
        assert not (stack.root / ".trash" / "projects" / "carrera.md").exists()
        assert any(event.event_type is OperationalEventType.TOOL_REJECTED for event in stack.events())

        stack.task("borrado")
        _seed(stack.root, "projects/adiós.md", "se va\n")
        target = stack.root / "projects" / "adiós.md"
        delete_card = stack.approvals.prepare_delete("borrado", "projects/adiós.md", "borrar", now=NOW)
        assert target.is_file()
        assert stack.store.get_mutation(delete_card.command_id).status is MutationStatus.PREPARED
        assert stack.store.get_task("borrado").status is TaskStatus.WAITING
        gone = stack.approvals.approve_card(delete_card.command_id, "pablo", now=NOW)
        assert gone.status is MutationStatus.SUCCEEDED
        assert not target.exists()
        trash = stack.root / ".trash" / "projects" / "adiós.md"
        assert trash.is_file()
        assert hashlib.sha256(trash.read_bytes()).hexdigest() == delete_card.expected_sha256

        stack.task("rechazo")
        _seed(stack.root, "projects/queda.md", "queda\n")
        kept = stack.approvals.prepare_delete("rechazo", "projects/queda.md", "no", now=NOW)
        record = stack.approvals.reject_card(kept.command_id, "pablo", "mejor no", now=NOW)
        assert record.status is MutationStatus.REJECTED_NO_EFFECT
        assert stack.store.get_task("rechazo").status is TaskStatus.RUNNING
        assert (stack.root / "projects" / "queda.md").is_file()
        assert kept.command_id not in {item.command_id for item in stack.store.pending_cards(NOW)}
        with pytest.raises(ApprovalError):
            stack.approvals.prepare_delete("rechazo", "projects/no-esta.md", "nada", now=NOW)
    finally:
        stack.close()


def test_uncertain_blocks_the_path_and_reconcile_has_three_exits(tmp_path: Path) -> None:
    stack = Stack(tmp_path)
    try:
        cut = CutVault(stack.root, stack.assistant, stack)
        stack.vault = cut
        stack.policy.vault = cut
        stack.approvals.vault = cut
        stack.gateway.vault = cut
        stack.task("incierta")
        _seed(stack.root, "projects/corte.md", "antes\n")
        raw = (stack.root / "projects" / "corte.md").read_bytes()
        card = stack.approvals.prepare_write(
            "incierta",
            WriteRequest(
                source_path="projects/corte.md",
                content="despues\n",
                expected_sha256=hashlib.sha256(raw).hexdigest(),
            ),
            "editar",
            now=NOW,
        )
        with pytest.raises(UncertainMutationError):
            stack.approvals.approve_card(card.command_id, "pablo", now=NOW)
        assert (stack.root / "projects" / "corte.md").read_bytes() == raw
        assert stack.store.get_mutation(card.command_id).status is MutationStatus.UNCERTAIN
        assert stack.store.get_task("incierta").status is TaskStatus.RECONCILING
        assert any(event.event_type is OperationalEventType.TOOL_FAILED for event in stack.events())
        with pytest.raises(PolicyDeniedError, match="UNCERTAIN"):
            stack.approvals.prepare_write(
                "incierta",
                WriteRequest(source_path="projects/corte.md", content="otra\n", expected_sha256=None),
                "de nuevo",
                now=NOW,
            )
        assert "antes" in stack.gateway.invoke("read_note", {"source_path": "projects/corte.md"})

        rejected = stack.approvals.reconcile_uncertain(card.command_id, now=NOW)
        assert rejected.status is MutationStatus.REJECTED_NO_EFFECT
        assert stack.store.get_task("incierta").status is TaskStatus.RUNNING

        applied = _uncertain_write(stack, "apply.md", "queda\n", "queda\n")
        assert applied.status is MutationStatus.SUCCEEDED
        assert stack.store.get_task("incierta").status is TaskStatus.RUNNING

        manual = _uncertain_write(stack, "manual.md", "previsto\n", "distinto\n")
        assert manual.status is MutationStatus.MANUAL_REVIEW
        assert stack.store.get_task("incierta").status is TaskStatus.WAITING
        with pytest.raises(PolicyDeniedError, match="MANUAL_REVIEW"):
            stack.gateway.invoke(
                "propose_delete",
                {"task_id": "incierta", "source_path": "projects/manual.md", "summary": "no"},
            )

        forced = _uncertain_write(stack, "sla.md", "mismo\n", "mismo\n", sla_expired=True)
        assert forced.status is MutationStatus.MANUAL_REVIEW

        deleted = _uncertain_delete(stack, "ok-delete.md", land_in_trash=True)
        assert deleted.status is MutationStatus.SUCCEEDED
        kept = _uncertain_delete(stack, "keep-delete.md", land_in_trash=False)
        assert kept.status is MutationStatus.REJECTED_NO_EFFECT
        messy = _uncertain_delete(stack, "messy-delete.md", land_in_trash=False, rewrite=True)
        assert messy.status is MutationStatus.MANUAL_REVIEW
    finally:
        stack.close()


def test_ledger_failure_on_reject_does_not_change_the_card(tmp_path: Path) -> None:
    stack = Stack(tmp_path)
    try:
        stack.task()
        _seed(stack.root, "projects/nota.md", "base\n")
        card = stack.approvals.prepare_delete("tarea", "projects/nota.md", "borrar", now=NOW)

        class Boom(MemoryEngine):
            def record_tool_event(self, **kwargs: object) -> OperationalEvent:
                raise MemoryPersistenceError("ledger caído")

        stack.approvals.memory = Boom(stack.memory.store, stack.vault)
        with pytest.raises(MemoryPersistenceError):
            stack.approvals.reject_card(card.command_id, "pablo", "no", now=NOW)
        assert stack.store.get_mutation(card.command_id).status is MutationStatus.PREPARED
        assert (stack.root / "projects" / "nota.md").is_file()
    finally:
        stack.close()


def _ordered(tmp_path: Path) -> Stack:
    stack = Stack(tmp_path)
    ordered = OrderedVault(stack.root, stack.assistant, stack)
    stack.vault = ordered
    stack.policy.vault = ordered
    stack.approvals.vault = ordered
    stack.gateway.vault = ordered
    stack.memory.vault_repo = ordered
    return stack


def _seed(root: Path, relative: str, content: str) -> None:
    path = root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")


def _write_skill(root: Path) -> None:
    folder = root / "demo-skill"
    folder.mkdir(parents=True)
    (folder / "nota.txt").write_text("recurso-demo\n", encoding="utf-8")
    (folder / "SKILL.md").write_text(
        "---\n"
        "name: demo-skill\n"
        "description: Demo de skill\n"
        "metadata:\n"
        "  version: '0.1.0'\n"
        "---\n\n"
        "Ver nota.txt\n",
        encoding="utf-8",
    )


def _require_invoked(stack: Stack) -> None:
    assert any(event.event_type is OperationalEventType.TOOL_INVOKED for event in stack.events())


def _uncertain_write(
    stack: Stack,
    name: str,
    proposed: str,
    landed: str,
    *,
    sla_expired: bool = False,
) -> object:
    relative = f"projects/{name}"
    _seed(stack.root, relative, "origen\n")
    raw = (stack.root / relative).read_bytes()
    card = stack.approvals.prepare_write(
        "incierta",
        WriteRequest(
            source_path=relative,
            content=proposed,
            expected_sha256=hashlib.sha256(raw).hexdigest(),
        ),
        "editar",
        now=NOW,
    )
    with pytest.raises(UncertainMutationError):
        stack.approvals.approve_card(card.command_id, "pablo", now=NOW)
    (stack.root / relative).write_text(landed, encoding="utf-8")
    return stack.approvals.reconcile_uncertain(card.command_id, sla_expired=sla_expired, now=NOW)


def _uncertain_delete(
    stack: Stack,
    name: str,
    *,
    land_in_trash: bool,
    rewrite: bool = False,
) -> object:
    relative = f"projects/{name}"
    _seed(stack.root, relative, "borrar\n")
    card = stack.approvals.prepare_delete("incierta", relative, "borrar", now=NOW)
    with pytest.raises(UncertainMutationError):
        stack.approvals.approve_card(card.command_id, "pablo", now=NOW)
    origin = stack.root / relative
    if rewrite:
        origin.write_text("cambió\n", encoding="utf-8")
    elif land_in_trash:
        trash = stack.root / ".trash" / relative
        trash.parent.mkdir(parents=True, exist_ok=True)
        origin.replace(trash)
    return stack.approvals.reconcile_uncertain(card.command_id, now=NOW)
