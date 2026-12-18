"""Ajustes de la prueba en vivo: observación, hash congelado y respuesta no vacía."""

from __future__ import annotations

import hashlib
import json
from datetime import UTC, datetime
from pathlib import Path

import pytest

from obsidian_okf_assistant.agent.errors import BudgetExceededError
from obsidian_okf_assistant.agent.models import MutationStatus, TurnOrigin, TurnRequest
from obsidian_okf_assistant.agent.runtime import AssistantRuntime
from obsidian_okf_assistant.agent.skills_loader import SkillsLoader
from obsidian_okf_assistant.agent.state_store import SQLiteRuntimeStore
from obsidian_okf_assistant.memory.engine import MemoryEngine
from obsidian_okf_assistant.memory.errors import MemoryPersistenceError
from obsidian_okf_assistant.vault.repository import VaultRepository
from tests.channels.cli.harness import tool_call
from tests.channels.cli.scripted import ScriptedModel

_NOW = datetime(2026, 12, 9, 16, 0, tzinfo=UTC)
_NOTE = "---\ntype: note\n---\n\nProbar el plugin.\n"


def test_read_note_accepts_a_concept_id_and_clips_a_long_body(tmp_path: Path) -> None:
    runtime = _runtime(tmp_path, ScriptedModel(script=[]))
    try:
        note = tmp_path / "vault" / "HIP" / "Referencias"
        note.mkdir(parents=True)
        body = "kernel " * 3000
        (note / "parche.md").write_text(f"---\ntype: note\n---\n\n{body}\n", encoding="utf-8")
        tools = {tool.__name__: tool for tool in runtime.tools}
        text = tools["read_note"]("HIP/Referencias/parche")
        assert "source_path: HIP/Referencias/parche.md" in text
        assert "recorte" in text
        assert len(text) < len(body)
    finally:
        _close(runtime)


def test_inbox_rejection_returns_a_hint_and_the_retry_writes(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    runtime = _runtime(
        tmp_path,
        ScriptedModel(
            script=[
                {"tool_calls": [_call("create_inbox_note", {"source_path": "projects/fuera.md", "content": _NOTE})]},
                {"tool_calls": [_call("create_inbox_note", {"source_path": "Inbox/nota-rapida.md", "content": _NOTE})]},
                {"content": "listo"},
            ]
        ),
    )
    try:
        tools = {tool.__name__: tool for tool in runtime.tools}
        with caplog.at_level("INFO", logger="obsidian_okf_assistant.agent"):
            raw = tools["create_inbox_note"]("notas/suelta.md", _NOTE)
        observed = json.loads(raw)
        assert observed["ok"] is False
        assert observed["error_code"] == "POLICY_DENIED"
        assert observed["hint"] == (
            "Usa una ruta bajo Inbox/ terminada en .md, por ejemplo: Inbox/nota-rapida.md"
        )
        assert any(record.levelname == "WARNING" for record in caplog.records)
        result = runtime.run_turn(TurnRequest(task_id="tarea", origin=TurnOrigin.USER, text="capturá"))
        assert result.reply == "listo"
        assert (tmp_path / "vault" / "Inbox" / "nota-rapida.md").is_file()
        assert not (tmp_path / "vault" / "projects" / "fuera.md").exists()
    finally:
        _close(runtime)


def test_missing_evidence_returns_an_observation(tmp_path: Path) -> None:
    runtime = _runtime(tmp_path, ScriptedModel(script=[]))
    try:
        tools = {tool.__name__: tool for tool in runtime.tools}
        raw = tools["expand_evidence"](
            "AGIP/Referencias/ahip-reinicio-wsfir-antes-de-parchear-kernel-prod-linux-01"
        )
        observed = json.loads(raw)
        assert observed["ok"] is False
        assert observed["error_code"] == "MEMORY"
        assert "read_note" in observed["hint"]
    finally:
        _close(runtime)


def test_budget_and_ledger_errors_escape_the_tool_wrapper(tmp_path: Path) -> None:
    runtime = _runtime(tmp_path, ScriptedModel(script=[]))
    try:
        create = next(tool for tool in runtime.tools if tool.__name__ == "create_inbox_note")

        def budget(name: str, payload: dict[str, object]) -> str:
            del name, payload
            raise BudgetExceededError("tope")

        def ledger(name: str, payload: dict[str, object]) -> str:
            del name, payload
            raise MemoryPersistenceError("ledger")

        runtime.gateway.invoke = budget  # type: ignore[method-assign]
        with pytest.raises(BudgetExceededError):
            create("Inbox/a.md", _NOTE)
        runtime.gateway.invoke = ledger  # type: ignore[method-assign]
        with pytest.raises(MemoryPersistenceError):
            create("Inbox/a.md", _NOTE)
    finally:
        _close(runtime)


def test_propose_write_freezes_the_current_hash_and_conflicts_later(tmp_path: Path) -> None:
    note = tmp_path / "vault" / "projects" / "alpha.md"
    note.parent.mkdir(parents=True)
    note.write_text("texto viejo\n", encoding="utf-8")
    original = hashlib.sha256(note.read_bytes()).hexdigest()
    runtime = _runtime(
        tmp_path,
        ScriptedModel(
            script=[
                {
                    "tool_calls": [
                        _call(
                            "propose_write",
                            {
                                "task_id": "tarea",
                                "source_path": "projects/alpha.md",
                                "content": "---\ntype: note\n---\n\ntexto nuevo\n",
                                "summary": "actualizar",
                            },
                        )
                    ]
                },
                {"content": ""},
            ]
        ),
    )
    try:
        result = runtime.run_turn(TurnRequest(task_id="tarea", origin=TurnOrigin.USER, text="editá"))
        pending = runtime.list_pending_cards()
        assert len(pending) == 1
        assert pending[0].expected_sha256 == original
        assert result.reply != ""
        assert "projects/alpha.md" in result.reply
        assert pending[0].command_id in result.reply
        note.write_text("edición manual\n", encoding="utf-8")
        rejected = runtime.approve_card(pending[0].command_id, "pablo")
        assert rejected.status is MutationStatus.REJECTED_NO_EFFECT
        assert note.read_text(encoding="utf-8") == "edición manual\n"
    finally:
        _close(runtime)


def test_empty_model_reply_reports_the_last_rejection_or_a_diagnosis(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    denied = _runtime(
        tmp_path,
        ScriptedModel(
            script=[
                {"tool_calls": [_call("create_inbox_note", {"source_path": "afuera.md", "content": _NOTE})]},
                {"content": ""},
            ]
        ),
    )
    try:
        result = denied.run_turn(TurnRequest(task_id="tarea", origin=TurnOrigin.USER, text="capturá"))
        assert result.reply != ""
        assert "Inbox/nota-rapida.md" in result.reply
        assert "create_inbox_note" in result.reply
    finally:
        _close(denied)

    silent = _runtime(tmp_path / "silencio", ScriptedModel(script=[{"content": ""}]))
    try:
        with caplog.at_level("WARNING", logger="obsidian_okf_assistant.agent"):
            result = silent.run_turn(TurnRequest(task_id="tarea", origin=TurnOrigin.USER, text="hola"))
        assert result.reply != ""
        assert "No hay datos nuevos" in result.reply
        assert any("task_id=tarea" in record.message for record in caplog.records)
    finally:
        _close(silent)


def _call(name: str, arguments: dict[str, object]) -> dict[str, object]:
    return tool_call(name, arguments)


def _runtime(tmp_path: Path, model: ScriptedModel) -> AssistantRuntime:
    root = tmp_path / "vault"
    root.mkdir(parents=True, exist_ok=True)
    assistant = tmp_path / ".assistant"
    repo = VaultRepository(root, assistant)
    memory = MemoryEngine.open(assistant / "memory.sqlite3", repo)
    store = SQLiteRuntimeStore(assistant / "runtime.sqlite3")
    store.create_task("tarea", "tarea", _NOW)
    skills = tmp_path / "skills"
    skills.mkdir(exist_ok=True)
    return AssistantRuntime(
        vault=repo,
        memory=memory,
        store=store,
        skills=SkillsLoader(skills),
        model=model,
        session_id="tarea",
        clock=lambda: _NOW,
    )


def _close(runtime: AssistantRuntime) -> None:
    runtime.memory.close()
    runtime.store.close()
