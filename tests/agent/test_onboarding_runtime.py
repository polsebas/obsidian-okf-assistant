"""Entrevista offline: arranque, pausa y tarjeta única del lote."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import yaml

from obsidian_okf_assistant.agent.models import RuntimeConfig, TurnOrigin, TurnRequest
from obsidian_okf_assistant.agent.onboarding import (
    DomainProfile,
    GoalEntry,
    GovernanceProfile,
    MethodologyProfile,
    OnboardingBlockId,
    OnboardingPatch,
    OnboardingService,
    OnboardingStatus,
    OperationalRigidity,
    RoutineProfile,
    StyleProfile,
)
from obsidian_okf_assistant.agent.runtime import AssistantRuntime
from obsidian_okf_assistant.agent.skills_loader import SkillsLoader
from obsidian_okf_assistant.agent.state_store import SQLiteRuntimeStore
from obsidian_okf_assistant.memory.engine import MemoryEngine
from obsidian_okf_assistant.memory.models import MemoryQuery
from obsidian_okf_assistant.vault.repository import VaultRepository
from tests.channels.cli.harness import tool_call
from tests.channels.cli.scripted import ScriptedModel

NOW = datetime(2026, 12, 11, 15, 0, tzinfo=UTC)
SKILLS = Path(__file__).resolve().parents[2] / "skills"
_INBOX = "---\ntype: note\n---\n\nPregunta suelta para después.\n"


def test_infra_ready_starts_the_interview_without_touching_the_static_prefix(tmp_path: Path) -> None:
    runtime, _model = _runtime(
        tmp_path,
        [{"content": "sigo en segundo plano"}, {"content": "arranco la entrevista"}],
    )
    try:
        prefix = runtime.static_prefix.encode()
        runtime.store.create_task("alta", "alta", NOW)
        runtime.store.set_onboarding_status(OnboardingStatus.INFRA_READY, NOW)
        background = runtime.run_turn(
            TurnRequest(task_id="alta", origin=TurnOrigin.AUTONOMOUS, text="sigo")
        )
        assert runtime.store.get_onboarding_state().status is OnboardingStatus.INFRA_READY
        assert "[ONBOARDING_STATE:" not in background.dynamic_block
        started = runtime.run_turn(TurnRequest(task_id="alta", origin=TurnOrigin.USER, text="hola"))
        assert runtime.store.get_onboarding_state().status is OnboardingStatus.INTERVIEW_IN_PROGRESS
        assert started.static_prefix.encode() == prefix
        assert runtime.static_prefix.encode() == prefix
        assert "[ONBOARDING_STATE:" not in started.static_prefix
        assert "current_block=domains" in started.dynamic_block
        assert "reask_count=0" in started.dynamic_block
        assert "onboarding-interview" in started.dynamic_block
    finally:
        _close(runtime)


def test_an_offtopic_note_does_not_move_the_checkpoint(tmp_path: Path) -> None:
    runtime, _model = _runtime(
        tmp_path,
        [
            {
                "tool_calls": [
                    tool_call(
                        "create_inbox_note",
                        {"source_path": "Inbox/pregunta.md", "content": _INBOX},
                    )
                ]
            },
            {"content": "la dejo en la bandeja y sigo"},
        ],
    )
    try:
        runtime.store.create_task("alta", "alta", NOW)
        OnboardingService(runtime.store).apply_patch(
            OnboardingPatch(domains=(DomainProfile(slug="trabajo", title="Trabajo"),))
        )
        runtime.store.set_onboarding_status(OnboardingStatus.INTERVIEW_IN_PROGRESS, NOW)
        before = runtime.store.get_onboarding_state()
        runtime.run_turn(TurnRequest(task_id="alta", origin=TurnOrigin.USER, text="¿y el clima?"))
        after = runtime.store.get_onboarding_state()
        assert after.current_block is OnboardingBlockId.METHODOLOGY
        assert after.current_block is before.current_block
        assert after.reask_count == before.reask_count
        assert after.draft == before.draft
        assert (tmp_path / "vault" / "Inbox" / "pregunta.md").is_file()
    finally:
        _close(runtime)


def test_a_reopened_runtime_resumes_the_same_block(tmp_path: Path) -> None:
    runtime, _model = _runtime(tmp_path, [])
    try:
        OnboardingService(runtime.store).apply_patch(
            OnboardingPatch(
                domains=(DomainProfile(slug="trabajo", title="Trabajo"),),
                methodology=MethodologyProfile(
                    rigidity=OperationalRigidity.SEMI_STRUCTURED,
                    summary="semanal",
                ),
            )
        )
        runtime.store.set_onboarding_status(OnboardingStatus.INTERVIEW_IN_PROGRESS, NOW)
        expected = runtime.store.get_onboarding_state().current_block
    finally:
        _close(runtime)

    resumed, _model = _runtime(tmp_path, [])
    try:
        state = resumed.store.get_onboarding_state()
        assert state.current_block is expected
        assert state.current_block is OnboardingBlockId.GOALS
        assert state.status is OnboardingStatus.INTERVIEW_IN_PROGRESS
        assert state.draft.methodology is not None
    finally:
        _close(resumed)


def test_the_batch_card_writes_only_after_approval(tmp_path: Path) -> None:
    runtime, _model = _runtime(
        tmp_path,
        [
            {
                "tool_calls": [
                    tool_call(
                        "propose_onboarding_commit",
                        {"task_id": "otro", "summary": "cerrar el alta"},
                    )
                ]
            },
            {"content": "queda la tarjeta"},
        ],
    )
    try:
        runtime.store.create_task("alta", "alta", NOW)
        OnboardingService(runtime.store).apply_patch(_full_patch())
        runtime.store.set_onboarding_status(OnboardingStatus.INTERVIEW_IN_PROGRESS, NOW)
        runtime.run_turn(TurnRequest(task_id="alta", origin=TurnOrigin.USER, text="cerremos"))
        pending = runtime.list_pending_cards(now=NOW)
        assert len(pending) == 1
        assert pending[0].operation == "onboarding_commit"
        assert runtime.store.get_mutation(pending[0].command_id).operation == "onboarding_commit"
        assert not (tmp_path / "vault" / "_meta" / "domains.md").exists()
        assert not (tmp_path / ".assistant" / "assistant.yaml").exists()
        approved = runtime.approve_card(pending[0].command_id, "pablo", now=NOW)
        assert approved.status.value == "SUCCEEDED"
        assert runtime.store.get_onboarding_state().status is OnboardingStatus.COMPLETED
        for name in ("domains.md", "goals.md", "routines.md", "profile.md"):
            assert (tmp_path / "vault" / "_meta" / name).is_file()
        for name in ("assistant.yaml", "vault_config.yaml", "governance.yaml"):
            assert (tmp_path / ".assistant" / name).is_file()
        found = runtime.memory.query(
            MemoryQuery(text="Trabajo", scopes=("trabajo",), include_vault=False)
        )
        assert any(item.scope == "trabajo" and "Trabajo" in item.text for item in found.facts)
        assert "ghp_" not in (tmp_path / ".assistant" / "governance.yaml").read_text(encoding="utf-8")
        profile = (tmp_path / "vault" / "_meta" / "profile.md").read_text(encoding="utf-8")
        assert "Proactividad: reactive" in profile
        assert "iniciativa propia" in profile
        assistant = yaml.safe_load(
            (tmp_path / ".assistant" / "assistant.yaml").read_text(encoding="utf-8")
        )
        assert assistant["proactivity_level"] == "reactive"
        assert assistant["tone"] == "directo"
        assert assistant["verbosity"] == "media"
    finally:
        _close(runtime)


def test_rejecting_the_batch_returns_to_the_interview(tmp_path: Path) -> None:
    runtime, _model = _runtime(
        tmp_path,
        [
            {
                "tool_calls": [
                    tool_call(
                        "propose_onboarding_commit",
                        {"task_id": "alta", "summary": "cerrar"},
                    )
                ]
            },
            {"content": "espero"},
        ],
    )
    try:
        runtime.store.create_task("alta", "alta", NOW)
        OnboardingService(runtime.store).apply_patch(_full_patch())
        runtime.store.set_onboarding_status(OnboardingStatus.INTERVIEW_IN_PROGRESS, NOW)
        runtime.run_turn(TurnRequest(task_id="alta", origin=TurnOrigin.USER, text="cerremos"))
        card = runtime.list_pending_cards(now=NOW)[0]
        rejected = runtime.reject_card(card.command_id, "pablo", "falta una meta", now=NOW)
        assert rejected.status.value == "REJECTED_NO_EFFECT"
        state = runtime.store.get_onboarding_state()
        assert state.status is OnboardingStatus.INTERVIEW_IN_PROGRESS
        assert state.draft.domains[0].slug == "trabajo"
        assert not (tmp_path / ".assistant" / "assistant.yaml").exists()
    finally:
        _close(runtime)


def _full_patch() -> OnboardingPatch:
    return OnboardingPatch(
        domains=(DomainProfile(slug="trabajo", title="Trabajo", description="Proyectos"),),
        methodology=MethodologyProfile(
            rigidity=OperationalRigidity.SEMI_STRUCTURED,
            summary="Tableros semanales",
        ),
        goals=(GoalEntry(slug="lanzar", statement="Lanzar el asistente"),),
        routines=RoutineProfile(cadence="semanal"),
        style=StyleProfile(tone="directo"),
        governance=GovernanceProfile(approval="human", constraints=("sin git en el vault",)),
    )


def _runtime(tmp_path: Path, script: list[dict[str, object]]) -> tuple[AssistantRuntime, ScriptedModel]:
    vault_root = tmp_path / "vault"
    assistant = tmp_path / ".assistant"
    vault_root.mkdir(parents=True, exist_ok=True)
    repository = VaultRepository(vault_root, assistant)
    memory = MemoryEngine.open(assistant / "memory.sqlite3", repository)
    store = SQLiteRuntimeStore(assistant / "runtime.sqlite3")
    model = ScriptedModel(script=list(script))
    runtime = AssistantRuntime(
        vault=repository,
        memory=memory,
        store=store,
        skills=SkillsLoader(SKILLS),
        config=RuntimeConfig(),
        model=model,
        clock=lambda: NOW,
    )
    return runtime, model


def _close(runtime: AssistantRuntime) -> None:
    runtime.memory.close()
    runtime.store.close()
