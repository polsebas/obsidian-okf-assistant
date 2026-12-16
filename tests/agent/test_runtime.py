"""M3-T4: agente offline, prefijo estable y compuerta humana."""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
from collections.abc import AsyncIterator, Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

import pytest
from agno.agent import Agent
from agno.models.base import Model
from agno.models.response import ModelResponse

from obsidian_okf_assistant.agent.errors import (
    AgentError,
    ApprovalError,
    BudgetExceededError,
    SelfWaitError,
)
from obsidian_okf_assistant.agent.models import (
    MutationStatus,
    RuntimeConfig,
    TaskStatus,
    TurnOrigin,
    TurnRequest,
)
from obsidian_okf_assistant.agent.runtime import AssistantRuntime, runtime_paths
from obsidian_okf_assistant.agent.skills_loader import SkillsLoader
from obsidian_okf_assistant.agent.state_store import SQLiteRuntimeStore
from obsidian_okf_assistant.memory.engine import MemoryEngine
from obsidian_okf_assistant.memory.models import (
    MemoryQuery,
    OperationalEventType,
    SemanticCategory,
    SemanticRecord,
)
from obsidian_okf_assistant.vault.repository import VaultRepository

NOW = datetime(2026, 12, 9, 15, 0, tzinfo=UTC)
SKILLS = Path(__file__).resolve().parents[2] / "skills"
_DATE = re.compile(r"\d{4}-\d{2}-\d{2}")


@dataclass
class ScriptedModel(Model):
    """Modelo falso. No abre red."""

    id: str = "scripted"
    provider: str = "scripted"
    script: list[dict[str, object]] = field(default_factory=list)
    seen: list[list[tuple[str, str]]] = field(default_factory=list)

    def invoke(
        self,
        messages: list[object],
        assistant_message: object,
        **kwargs: object,
    ) -> ModelResponse:
        del assistant_message, kwargs
        self.seen.append([(str(getattr(item, "role", "")), str(getattr(item, "content", ""))) for item in messages])
        step = self.script.pop(0)
        content = step.get("content")
        tool_calls = step.get("tool_calls")
        return ModelResponse(
            role="assistant",
            content=None if content is None else str(content),
            tool_calls=list(tool_calls) if isinstance(tool_calls, list) else [],
        )

    async def ainvoke(self, *args: object, **kwargs: object) -> ModelResponse:
        del args, kwargs
        raise NotImplementedError

    def invoke_stream(self, *args: object, **kwargs: object) -> Iterator[ModelResponse]:
        yield self.invoke(*args, **kwargs)

    async def ainvoke_stream(self, *args: object, **kwargs: object) -> AsyncIterator[ModelResponse]:
        del args, kwargs
        if False:
            yield ModelResponse()
        raise NotImplementedError

    def _parse_provider_response(self, response: object, **kwargs: object) -> ModelResponse:
        del kwargs
        assert isinstance(response, ModelResponse)
        return response

    def _parse_provider_response_delta(self, response: object) -> ModelResponse:
        assert isinstance(response, ModelResponse)
        return response


def test_static_prefix_is_stable_and_dynamic_block_shows_pruning(tmp_path: Path) -> None:
    runtime, model = _runtime(tmp_path, [{"content": "primera"}, {"content": "segunda"}])
    try:
        _seed_memory(runtime)
        runtime.store.create_task("consulta", "consultar", NOW)
        first = runtime.run_turn(TurnRequest(task_id="consulta", origin=TurnOrigin.USER, text="qué sé"))
        second = runtime.run_turn(
            TurnRequest(task_id="consulta", origin=TurnOrigin.USER, text="qué más")
        )
        assert first.static_prefix.encode() == second.static_prefix.encode()
        assert first.static_prefix == runtime.static_prefix
        assert _DATE.search(first.static_prefix) is None
        assert "vault-inbox-capture" in first.static_prefix
        assert "Obsidian" not in first.static_prefix
        assert " del vault" not in first.static_prefix
        assert "[MEMORY_PRUNING:" in first.dynamic_block
        assert "[active_operational_constraints]" in first.dynamic_block
        assert "restriccion-operativa-77" in first.dynamic_block
        assert model.seen[0][0] == ("system", first.static_prefix)
        assert model.seen[1][0] == ("system", second.static_prefix)
        runtime_db, memory_db = runtime_paths(tmp_path / ".assistant")
        assert _tables(runtime_db, "agent_messages") == ["agent_messages"]
        assert _tables(memory_db, "agent_messages") == []
        roles = [role for role, _content in runtime.store.session_messages(runtime.session_id)]
        assert roles[0] == "system"
        assert roles.count("user") == 2
    finally:
        runtime.memory.close()
        runtime.store.close()


def test_agent_captures_inbox_and_human_approves_the_edit(tmp_path: Path) -> None:
    target = tmp_path / "vault" / "projects" / "nota.md"
    target.parent.mkdir(parents=True)
    target.write_text("texto viejo\n", encoding="utf-8")
    expected = hashlib.sha256(target.read_bytes()).hexdigest()
    model = ScriptedModel(
        script=[
            {
                "tool_calls": [
                    _call(
                        "create_inbox_note",
                        {
                            "source_path": "Inbox/idea.md",
                            "content": "---\ntype: note\n---\n\nidea token-inbox-77\n",
                        },
                    ),
                    _call(
                        "propose_write",
                        {
                            "task_id": "editar",
                            "source_path": "projects/nota.md",
                            "content": "texto nuevo token-edit-88\n",
                            "summary": "actualizar la nota",
                            "expected_sha256": expected,
                        },
                    ),
                ]
            },
            {"content": "propuesta lista"},
        ]
    )
    runtime, _model = _runtime(tmp_path, model=model)
    try:
        names = _tool_names(runtime.agent)
        assert "approve_card" not in names
        assert "reject_card" not in names
        assert "delete" not in names
        assert "write_note_atomic" not in names
        assert {"create_inbox_note", "propose_write", "propose_delete"} <= names
        runtime.store.create_task("editar", "editar", NOW)
        result = runtime.run_turn(
            TurnRequest(task_id="editar", origin=TurnOrigin.USER, text="capturá y proponé")
        )
        assert result.reply == "propuesta lista"
        assert (tmp_path / "vault" / "Inbox" / "idea.md").read_text(encoding="utf-8") == (
            "---\ntype: note\n---\n\nidea token-inbox-77\n"
        )
        assert target.read_text(encoding="utf-8") == "texto viejo\n"
        events = runtime.memory.store.list_events("session")
        assert any(
            event.event_type is OperationalEventType.TOOL_SUCCEEDED and event.text == "create_inbox_note"
            for event in events
        )
        pending = runtime.list_pending_cards(now=NOW)
        assert len(pending) == 1
        assert runtime.store.get_mutation(pending[0].command_id).status is MutationStatus.PREPARED
        assert runtime.store.get_task("editar").status is TaskStatus.WAITING
        approved = runtime.approve_card(pending[0].command_id, "pablo", now=NOW)
        assert approved.status is MutationStatus.SUCCEEDED
        assert target.read_text(encoding="utf-8") == "texto nuevo token-edit-88\n"
        found = runtime.memory.query(MemoryQuery(text="token-edit-88"))
        assert any("token-edit-88" in item.text for item in found.passages)
    finally:
        runtime.memory.close()
        runtime.store.close()


def test_human_channel_defaults_and_empty_reply(tmp_path: Path) -> None:
    runtime, _model = _runtime(tmp_path, [{"content": None}])
    bare = _bare_runtime(tmp_path / "bare")
    try:
        assert bare.agent.model is not None
        runtime.store.create_task("canal", "canal", NOW)
        result = runtime.run_turn(TurnRequest(task_id="canal", origin=TurnOrigin.USER, text="sin texto"))
        assert "No hay datos nuevos del vault" in result.reply
        runtime.sync_vault()
        note = tmp_path / "vault" / "projects" / "queda.md"
        note.parent.mkdir(parents=True)
        note.write_text("queda\n", encoding="utf-8")
        card = runtime.approvals.prepare_delete("canal", "projects/queda.md", "no", now=NOW)
        rejected = runtime.reject_card(card.command_id, "pablo", "mejor no", now=NOW)
        assert rejected.status is MutationStatus.REJECTED_NO_EFFECT
        with pytest.raises(ApprovalError):
            runtime.reconcile_uncertain(card.command_id, now=NOW)
        assert note.is_file()
        runtime.agent.model = None
        with pytest.raises(AgentError):
            runtime.run_turn(TurnRequest(task_id="canal", origin=TurnOrigin.USER, text="otra"))
    finally:
        runtime.memory.close()
        runtime.store.close()
        bare.memory.close()
        bare.store.close()


def test_autonomous_budget_and_self_wait(tmp_path: Path) -> None:
    runtime, _model = _runtime(
        tmp_path,
        [{"content": "uno"}, {"content": "dos"}, {"content": "tres"}],
        max_autonomous_turns=2,
    )
    try:
        runtime.store.create_task("auto", "auto", NOW)
        runtime.run_turn(TurnRequest(task_id="auto", origin=TurnOrigin.AUTONOMOUS, text="sigo"))
        runtime.run_turn(TurnRequest(task_id="auto", origin=TurnOrigin.AUTONOMOUS, text="sigo otra"))
        with pytest.raises(BudgetExceededError):
            runtime.run_turn(TurnRequest(task_id="auto", origin=TurnOrigin.AUTONOMOUS, text="otra más"))
        assert runtime.store.consecutive_autonomous_turns("auto") == 2
        runtime.store.create_task("espera", "espera", NOW)
        with pytest.raises(SelfWaitError):
            runtime.run_turn(
                TurnRequest(
                    task_id="espera",
                    origin=TurnOrigin.AUTONOMOUS,
                    text="voy a esperar la aprobación",
                )
            )
        assert runtime.store.consecutive_autonomous_turns("espera") == 0
        runtime.store.transition_task("espera", TaskStatus.RUNNING, NOW)
        runtime.store.transition_task("espera", TaskStatus.WAITING, NOW)
        with pytest.raises(SelfWaitError):
            runtime.run_turn(TurnRequest(task_id="espera", origin=TurnOrigin.AUTONOMOUS, text="sigo"))
    finally:
        runtime.memory.close()
        runtime.store.close()


def _bare_runtime(tmp_path: Path) -> AssistantRuntime:
    vault_root = tmp_path / "vault"
    assistant = tmp_path / ".assistant"
    vault_root.mkdir(parents=True)
    repo = VaultRepository(vault_root, assistant)
    runtime_db, memory_db = runtime_paths(assistant)
    return AssistantRuntime(
        vault=repo,
        memory=MemoryEngine.open(memory_db, repo),
        store=SQLiteRuntimeStore(runtime_db),
        skills=SkillsLoader(SKILLS),
        clock=lambda: NOW,
    )


def test_an_incompatible_model_falls_through_the_configured_list(tmp_path: Path) -> None:
    vault_root = tmp_path / "vault"
    assistant = tmp_path / ".assistant"
    vault_root.mkdir()
    repo = VaultRepository(vault_root, assistant)
    runtime = AssistantRuntime(
        vault=repo,
        memory=MemoryEngine.open(assistant / "memory.sqlite3", repo),
        store=SQLiteRuntimeStore(assistant / "runtime.sqlite3"),
        skills=SkillsLoader(SKILLS),
        config=RuntimeConfig(
            router_model="deepseek-r1:8b",
            primary_model="deepseek-r1:8b",
            heavy_model="qwen3:8b",
            ollama_host="http://127.0.0.1:9",
        ),
        clock=lambda: NOW,
    )
    seen: list[str] = []

    class SwitchingAgent:
        def __init__(self) -> None:
            self.model: object = None

        def run(self, message: str, session_id: str | None = None) -> object:
            del message, session_id
            model_id = str(getattr(self.model, "id", ""))
            seen.append(model_id)
            if model_id == "qwen3:8b":
                return type("Out", (), {"content": "entendido"})()
            return type(
                "Out",
                (),
                {"content": "deepseek-r1:8b does not support tools (status code: 400)"},
            )()

    runtime.agent = SwitchingAgent()  # type: ignore[assignment]
    try:
        runtime.ensure_task("voz", "voz", now=NOW)
        result = runtime.run_turn(TurnRequest(task_id="voz", origin=TurnOrigin.USER, text="hola"))
        assert result.reply == "entendido"
        assert seen == ["deepseek-r1:8b", "qwen3:8b"]
    finally:
        runtime.memory.close()
        runtime.store.close()


def _runtime(
    tmp_path: Path,
    script: list[dict[str, object]] | None = None,
    *,
    model: ScriptedModel | None = None,
    max_autonomous_turns: int = 3,
) -> tuple[AssistantRuntime, ScriptedModel]:
    vault_root = tmp_path / "vault"
    assistant = tmp_path / ".assistant"
    vault_root.mkdir(exist_ok=True)
    repo = VaultRepository(vault_root, assistant)
    runtime_db, memory_db = runtime_paths(assistant)
    memory = MemoryEngine.open(memory_db, repo)
    store = SQLiteRuntimeStore(runtime_db)
    scripted = model or ScriptedModel(script=list(script or []))
    runtime = AssistantRuntime(
        vault=repo,
        memory=memory,
        store=store,
        skills=SkillsLoader(SKILLS),
        config=RuntimeConfig(max_autonomous_turns=max_autonomous_turns),
        model=scripted,
        clock=lambda: NOW,
    )
    return runtime, scripted


def _seed_memory(runtime: AssistantRuntime) -> None:
    for index in range(9):
        runtime.memory.record_semantic(
            SemanticRecord(
                fact_id=f"f{index}",
                namespace="session",
                scope="personal",
                category=SemanticCategory.FACT,
                text=f"hecho {index} memoria-poda",
                created_at=NOW.isoformat(timespec="seconds"),
            )
        )
    runtime.memory.record_semantic(
        SemanticRecord(
            fact_id="vencido",
            namespace="session",
            scope="personal",
            category=SemanticCategory.FACT,
            text="hecho vencido",
            created_at="2020-01-01T00:00:00+00:00",
            ttl_seconds=1,
        )
    )
    runtime.memory.record_tool_event(
        namespace="session",
        event_type=OperationalEventType.TOOL_REJECTED,
        text="restriccion-operativa-77",
        created_at=NOW,
    )


def _call(name: str, arguments: dict[str, object]) -> dict[str, object]:
    return {
        "id": name,
        "type": "function",
        "function": {"name": name, "arguments": json.dumps(arguments)},
    }


def _tool_names(agent: Agent) -> set[str]:
    names: set[str] = set()
    for tool in agent.tools or []:
        name = getattr(tool, "name", None) or getattr(tool, "__name__", "")
        names.add(str(name))
    return names


def _tables(path: Path, name: str) -> list[str]:
    connection = sqlite3.connect(path)
    try:
        rows = connection.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' AND name = ?",
            (name,),
        ).fetchall()
    finally:
        connection.close()
    return [str(row[0]) for row in rows]
