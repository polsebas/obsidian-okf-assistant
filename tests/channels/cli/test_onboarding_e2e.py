"""Ciclo completo, offline: init, entrevista, pausa y tarjeta única."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

from rich.console import Console

from obsidian_okf_assistant.agent.models import RuntimeConfig, TurnOrigin, TurnRequest
from obsidian_okf_assistant.agent.onboarding import (
    DomainProfile,
    GoalEntry,
    GovernanceProfile,
    MethodologyProfile,
    OnboardingBlockId,
    OnboardingPatch,
    OnboardingStatus,
    OperationalRigidity,
    RoutineProfile,
    StyleProfile,
)
from obsidian_okf_assistant.agent.runtime import AssistantRuntime
from obsidian_okf_assistant.agent.skills_loader import SkillsLoader
from obsidian_okf_assistant.agent.state_store import SQLiteRuntimeStore
from obsidian_okf_assistant.channels.cli.init_wizard import run_init_wizard
from obsidian_okf_assistant.memory.engine import MemoryEngine
from obsidian_okf_assistant.memory.models import MemoryQuery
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
            {
                "tool_calls": [
                    tool_call(
                        "save_onboarding_progress",
                        {"patch_json": _partial().model_dump_json(), "increment_reask": False},
                    ),
                    tool_call(
                        "create_inbox_note",
                        {"source_path": "Inbox/desvio.md", "content": _INBOX},
                    ),
                ]
            },
            {"content": "sigo en metodología"},
        ],
    )
    try:
        runtime.store.create_task("alta", "alta", NOW)
        runtime.run_turn(TurnRequest(task_id="alta", origin=TurnOrigin.USER, text="hola"))
        state = runtime.store.get_onboarding_state()
        assert state.status is OnboardingStatus.INTERVIEW_IN_PROGRESS
        assert state.current_block is OnboardingBlockId.METHODOLOGY
        assert state.reask_count.methodology == 0
        assert (tmp_path / "notes" / "Inbox" / "desvio.md").is_file()
    finally:
        _close(runtime)

    resumed = _runtime(
        tmp_path,
        [
            {
                "tool_calls": [
                    tool_call(
                        "save_onboarding_progress",
                        {"patch_json": _rest().model_dump_json(), "increment_reask": False},
                    )
                ]
            },
            {"content": "completo"},
            {
                "tool_calls": [
                    tool_call(
                        "propose_onboarding_commit",
                        {"task_id": "alta", "summary": "cerrar el alta"},
                    )
                ]
            },
            {"content": "queda la tarjeta"},
        ],
    )
    try:
        assert resumed.store.get_onboarding_state().current_block is OnboardingBlockId.METHODOLOGY
        resumed.run_turn(TurnRequest(task_id="alta", origin=TurnOrigin.USER, text="sigo"))
        assert resumed.store.get_onboarding_state().current_block is OnboardingBlockId.GOVERNANCE
        resumed.run_turn(TurnRequest(task_id="alta", origin=TurnOrigin.USER, text="cerremos"))
        pending = resumed.list_pending_cards(now=NOW)
        assert len(pending) == 1
        assert pending[0].operation == "onboarding_commit"
        assert not (tmp_path / "notes" / "_meta" / "domains.md").exists()
        approved = resumed.approve_card(pending[0].command_id, "pablo", now=NOW)
        assert approved.status.value == "SUCCEEDED"
        assert resumed.store.get_onboarding_state().status is OnboardingStatus.COMPLETED
        for name in ("domains.md", "goals.md", "routines.md", "profile.md"):
            assert (tmp_path / "notes" / "_meta" / name).is_file()
        for name in ("assistant.yaml", "vault_config.yaml", "governance.yaml"):
            assert (tmp_path / ".assistant" / name).is_file()
        found = resumed.memory.query(
            MemoryQuery(text="Trabajo", scopes=("trabajo",), include_vault=False)
        )
        assert any(item.scope == "trabajo" and "Trabajo" in item.text for item in found.facts)
    finally:
        _close(resumed)


def _partial() -> OnboardingPatch:
    return OnboardingPatch(
        domains=(DomainProfile(slug="trabajo", title="Trabajo", description="Proyectos"),),
        goals=(GoalEntry(slug="lanzar", statement="Lanzar el asistente"),),
        style=StyleProfile(tone="directo"),
    )


def _rest() -> OnboardingPatch:
    return OnboardingPatch(
        methodology=MethodologyProfile(
            rigidity=OperationalRigidity.SEMI_STRUCTURED,
            summary="Tableros semanales",
        ),
        routines=RoutineProfile(cadence="semanal"),
        governance=GovernanceProfile(approval="human", constraints=("sin git en el vault",)),
    )


def _answers(vault: str) -> object:
    table = {
        "Modelos (router": "",
        "Obsidian": "n",
        "Ruta del vault": vault,
        "GitHub Issues": "n",
        "puente de Telegram": "n",
        "Perfil de gobernanza": "",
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
