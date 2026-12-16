"""Ciclo completo, offline: init, entrevista, pausa y tarjeta única."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path

from rich.console import Console

from obsidian_okf_assistant.agent.models import RuntimeConfig, TurnOrigin, TurnRequest
from obsidian_okf_assistant.agent.onboarding import OnboardingStatus
from obsidian_okf_assistant.agent.runtime import AssistantRuntime
from obsidian_okf_assistant.agent.skills_loader import SkillsLoader
from obsidian_okf_assistant.agent.state_store import SQLiteRuntimeStore
from obsidian_okf_assistant.channels.cli.init_wizard import run_init_wizard
from obsidian_okf_assistant.memory.engine import MemoryEngine
from obsidian_okf_assistant.vault.repository import VaultRepository
from tests.channels.cli.harness import tool_call
from tests.channels.cli.scripted import ScriptedModel

NOW = datetime(2026, 12, 11, 16, 0, tzinfo=UTC)
SKILLS = Path(__file__).resolve().parents[3] / "skills"
_INBOX = "---\ntype: note\n---\n\nUna pregunta para después.\n"


def test_init_then_interview_then_batch_approval(tmp_path: Path) -> None:
    code = run_init_wizard(
        console=Console(record=True, no_color=True, width=120),
        input_fn=_answers("notes"),
        secret_fn=lambda _prompt: "",
        ollama_probe_fn=lambda _host: (False, ()),
        github_probe_fn=lambda _token, _repo: False,
        env_path=tmp_path / ".env",
        cwd=tmp_path,
        environ={},
        home=tmp_path / "home",
    )
    assert code == 0
    store = SQLiteRuntimeStore(tmp_path / ".assistant" / "runtime.sqlite3")
    try:
        assert store.get_onboarding_state().status is OnboardingStatus.INFRA_READY
    finally:
        store.close()

    runtime = _runtime(
        tmp_path,
        [
            {"content": '{"action": "side_task"}'},
            {
                "tool_calls": [
                    tool_call(
                        "create_inbox_note",
                        {"source_path": "Inbox/desvio.md", "content": _INBOX},
                    )
                ]
            },
            {"content": "anotado"},
            {
                "content": json.dumps(
                    {
                        "action": "propose",
                        "areas": [{"label": "Trabajo", "tags": ["tareas"]}],
                        "relations": [],
                    }
                )
            },
            {"content": '{"action": "confirm", "areas": [], "relations": []}'},
        ],
    )
    try:
        runtime.store.create_task("alta", "alta", NOW)
        runtime.run_turn(TurnRequest(task_id="alta", origin=TurnOrigin.USER, text="anotá esto"))
        assert (tmp_path / "notes" / "Inbox" / "desvio.md").is_file()
        runtime.run_turn(
            TurnRequest(task_id="alta", origin=TurnOrigin.USER, text="trabajo y tareas")
        )
        runtime.run_turn(TurnRequest(task_id="alta", origin=TurnOrigin.USER, text="listo"))
        pending = runtime.list_pending_cards(now=NOW)
        assert len(pending) == 1
        assert pending[0].operation == "onboarding_commit"
        assert not (tmp_path / "notes" / "_meta" / "schema.md").exists()
        approved = runtime.approve_card(pending[0].command_id, "pablo", now=NOW)
        assert approved.status.value == "SUCCEEDED"
        assert runtime.store.get_onboarding_state().status is OnboardingStatus.COMPLETED
        assert (tmp_path / "notes" / "_meta" / "schema.md").is_file()
        assert (tmp_path / ".assistant" / "assistant.yaml").is_file()
    finally:
        _close(runtime)


def _answers(vault: str) -> object:
    table = {
        "carpeta de notas": "n",
        "Dónde está": vault,
        "pido permiso": "",
        "elegir los modelos": "n",
        "GitHub ahora": "n",
        "Telegram ahora": "n",
    }

    def answer(prompt: str) -> str:
        for key, value in table.items():
            if key in prompt:
                return value
        raise AssertionError(prompt)

    return answer


def _runtime(tmp_path: Path, script: list[dict[str, object]]) -> AssistantRuntime:
    vault = tmp_path / "notes"
    assistant = tmp_path / ".assistant"
    repository = VaultRepository(vault, assistant)
    memory = MemoryEngine.open(assistant / "memory.sqlite3", repository)
    store = SQLiteRuntimeStore(assistant / "runtime.sqlite3")
    return AssistantRuntime(
        vault=repository,
        memory=memory,
        store=store,
        skills=SkillsLoader(SKILLS),
        config=RuntimeConfig(),
        model=ScriptedModel(script=list(script)),
        clock=lambda: NOW,
    )


def _close(runtime: AssistantRuntime) -> None:
    runtime.memory.close()
    runtime.store.close()
