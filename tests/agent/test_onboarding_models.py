"""Borrador, válvula de repreguntas y lote determinista. Sin modelo."""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml
from pydantic import ValidationError

from obsidian_okf_assistant.agent.errors import AgentError
from obsidian_okf_assistant.agent.onboarding import (
    BLOCK_ORDER,
    DomainProfile,
    GoalEntry,
    GovernanceProfile,
    MethodologyProfile,
    OnboardingBlockId,
    OnboardingDraft,
    OnboardingPatch,
    OnboardingService,
    OnboardingStatus,
    OperationalRigidity,
    ProactivityLevel,
    RoutineProfile,
    StyleProfile,
    compile_artifacts,
)
from obsidian_okf_assistant.agent.state_store import SQLiteRuntimeStore


def test_slugs_and_required_fields_are_rejected() -> None:
    with pytest.raises(ValidationError):
        DomainProfile(slug="Trabajo", title="Trabajo")
    with pytest.raises(ValidationError):
        DomainProfile(slug="trabajo", title="")
    with pytest.raises(ValidationError):
        GoalEntry(slug="meta uno", statement="lanzar")
    with pytest.raises(ValidationError):
        MethodologyProfile(rigidity="libre")  # type: ignore[arg-type]


def test_a_patch_fills_several_blocks_and_skips_the_complete_ones(tmp_path: Path) -> None:
    service = OnboardingService(SQLiteRuntimeStore(tmp_path / "runtime.sqlite3"))
    try:
        observation = service.apply_patch(
            OnboardingPatch(
                domains=(DomainProfile(slug="trabajo", title="Trabajo"),),
                goals=(GoalEntry(slug="lanzar", statement="Lanzar el asistente"),),
                style=StyleProfile(tone="directo"),
            )
        )
        assert observation.current_block is OnboardingBlockId.METHODOLOGY
        assert observation.completed_blocks == (
            OnboardingBlockId.DOMAINS,
            OnboardingBlockId.GOALS,
            OnboardingBlockId.STYLE,
        )
        assert observation.action == "advance"
        assert observation.missing_fields == ("rigidity",)
        assert observation.ready_for_summary is False
        assert service.state().draft.domains[0].slug == "trabajo"
    finally:
        service.store.close()


def test_the_second_reask_closes_the_block_with_defaults(tmp_path: Path) -> None:
    service = OnboardingService(SQLiteRuntimeStore(tmp_path / "runtime.sqlite3"))
    try:
        first = service.apply_patch(OnboardingPatch(), increment_reask=True)
        assert first.action == "continue"
        assert first.reask_count.domains == 1
        assert first.current_block is OnboardingBlockId.DOMAINS
        second = service.apply_patch(OnboardingPatch(), increment_reask=True)
        assert second.action == "advance_with_defaults"
        assert second.reask_count.domains == 2
        assert second.current_block is OnboardingBlockId.METHODOLOGY
        assert OnboardingBlockId.DOMAINS in second.completed_blocks
        domain = service.state().draft.domains[0]
        assert domain.slug == "personal"
        assert domain.title == "TBD"
    finally:
        service.store.close()


def test_state_survives_reopen_and_compilation_is_stable(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GITHUB_BRIDGE_TOKEN", "ghp_super_secret")
    path = tmp_path / "runtime.sqlite3"
    service = OnboardingService(SQLiteRuntimeStore(path))
    try:
        observation = service.apply_patch(_full_patch())
        assert observation.ready_for_summary is True
        assert observation.action == "ready_for_summary"
        assert observation.completed_blocks == BLOCK_ORDER
        service.store.set_onboarding_status(OnboardingStatus.INTERVIEW_IN_PROGRESS)
    finally:
        service.store.close()

    reopened = SQLiteRuntimeStore(path)
    try:
        state = reopened.get_onboarding_state()
        assert state.status is OnboardingStatus.INTERVIEW_IN_PROGRESS
        assert state.current_block is OnboardingBlockId.GOVERNANCE
        assert state.draft.domains[0].slug == "trabajo"
        first = compile_artifacts(state.draft)
        second = OnboardingService(reopened).compile_artifacts(state.draft)
        assert first.payload_hash == second.payload_hash
        assert [item.path for item in first.notes] == [
            "_meta/domains.md",
            "_meta/goals.md",
            "_meta/routines.md",
            "_meta/profile.md",
        ]
        assert [item.name for item in first.yaml_files] == [
            "assistant.yaml",
            "vault_config.yaml",
            "governance.yaml",
        ]
        rendered = "\n".join(item.content for item in (*first.notes, *first.yaml_files))
        assert "ghp_super_secret" not in rendered
        assert "ghp_super_secret" not in first.unified_diff
        assert first.notes[0].content.startswith("---\ntype: note\n")
        loaded = yaml.safe_load(first.yaml_files[2].content)
        assert loaded["secrets_policy"]
        assert loaded["rigidity"] == "semi_structured"
        categories = {item.category.value for item in first.facts}
        assert categories == {
            "FACT",
            "DECISION",
            "USER_PREFERENCE",
            "POLICY_CONSTRAINT",
            "BUSINESS_CONSTRAINT",
        }
        assert all(item.authority == "user_onboarding" for item in first.facts)
        assert any(item.scope == "trabajo" for item in first.facts)
        profile = next(item.content for item in first.notes if item.path == "_meta/profile.md")
        assert "Proactividad: reactive" in profile
        assert "iniciativa propia" in profile
        assistant = yaml.safe_load(first.yaml_files[0].content)
        assert assistant["tone"] == "directo"
        assert assistant["language"] == "es"
        assert assistant["verbosity"] == "media"
        assert assistant["proactivity_level"] == "reactive"
        assert any("iniciativa propia" in item.text for item in first.facts)
    finally:
        reopened.close()


def test_style_reask_defaults_to_directo(tmp_path: Path) -> None:
    service = OnboardingService(SQLiteRuntimeStore(tmp_path / "runtime.sqlite3"))
    try:
        service.apply_patch(
            OnboardingPatch(
                domains=(DomainProfile(slug="casa", title="Casa"),),
                methodology=MethodologyProfile(rigidity=OperationalRigidity.SEMI_STRUCTURED),
                goals=(GoalEntry(slug="lista", statement="Tener la lista al día"),),
                routines=RoutineProfile(cadence="semanal"),
            )
        )
        service.apply_patch(OnboardingPatch(), increment_reask=True)
        closed = service.apply_patch(OnboardingPatch(), increment_reask=True)
        assert closed.action == "advance_with_defaults"
        style = service.state().draft.style
        assert style is not None
        assert style.tone == "directo"
        assert style.proactivity_level is ProactivityLevel.REACTIVE
    finally:
        service.store.close()


def test_style_defaults_to_reactive_and_the_patch_accepts_another_level() -> None:
    style = StyleProfile(tone="directo")
    assert style.proactivity_level is ProactivityLevel.REACTIVE
    patched = OnboardingPatch(
        style=StyleProfile(tone="directo", proactivity_level=ProactivityLevel.GENTLE)
    )
    assert patched.style is not None
    assert patched.style.proactivity_level is ProactivityLevel.GENTLE
    with pytest.raises(ValidationError):
        StyleProfile.model_validate({"tone": "directo", "proactivity_level": "ruidoso"})


def _full_patch() -> OnboardingPatch:
    return OnboardingPatch(
        domains=(DomainProfile(slug="trabajo", title="Trabajo", description="Proyectos"),),
        methodology=MethodologyProfile(
            rigidity=OperationalRigidity.SEMI_STRUCTURED,
            summary="Tableros semanales",
        ),
        goals=(GoalEntry(slug="lanzar", statement="Lanzar el asistente"),),
        routines=RoutineProfile(cadence="semanal", review="viernes", capture="inbox"),
        style=StyleProfile(tone="directo"),
        governance=GovernanceProfile(
            approval="human",
            constraints=("sin git en el vault",),
        ),
    )


def test_compile_refuses_an_incomplete_draft() -> None:
    with pytest.raises(AgentError, match="completo"):
        compile_artifacts(OnboardingDraft())
