"""M3-T1: estados, transiciones y defaults del runtime."""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from obsidian_okf_assistant.agent.errors import (
    AgentError,
    ApprovalError,
    BudgetExceededError,
    InvalidStateTransitionError,
    PolicyDeniedError,
    SelfWaitError,
    SkillLoadError,
    UncertainMutationError,
)
from obsidian_okf_assistant.agent.models import (
    MUTATION_TRANSITIONS,
    TASK_TRANSITIONS,
    ApprovalCard,
    MutationStatus,
    RiskClass,
    RuntimeConfig,
    TaskStatus,
    TurnOrigin,
    TurnRequest,
    TurnResult,
    ensure_mutation_transition,
    ensure_task_transition,
)


def test_errors_inherit_in_parallel() -> None:
    for error in (
        PolicyDeniedError,
        ApprovalError,
        InvalidStateTransitionError,
        BudgetExceededError,
        UncertainMutationError,
        SelfWaitError,
        SkillLoadError,
    ):
        assert error.__mro__[1] is AgentError


def test_task_and_mutation_tables_reject_illegal_jumps() -> None:
    ensure_task_transition(TaskStatus.CREATED, TaskStatus.RUNNING)
    with pytest.raises(InvalidStateTransitionError):
        ensure_task_transition(TaskStatus.CREATED, TaskStatus.SUCCEEDED)
    ensure_mutation_transition(MutationStatus.CREATED, MutationStatus.PREPARED)
    with pytest.raises(InvalidStateTransitionError):
        ensure_mutation_transition(MutationStatus.CREATED, MutationStatus.DISPATCHED)
    assert MutationStatus.DISPATCHED not in MUTATION_TRANSITIONS[MutationStatus.CREATED]
    assert TaskStatus.RUNNING in TASK_TRANSITIONS[TaskStatus.CREATED]
    assert TASK_TRANSITIONS[TaskStatus.SUCCEEDED] == frozenset()
    assert MUTATION_TRANSITIONS[MutationStatus.COMPENSATED] == frozenset()


def test_runtime_defaults_and_frozen_records() -> None:
    config = RuntimeConfig()
    assert config.approval_ttl_seconds == 86400
    assert config.max_autonomous_turns == 3
    assert config.provider == "ollama"
    card = ApprovalCard(
        command_id="cmd-1",
        approved_payload_hash="abc",
        expected_sha256=None,
        unified_diff="diff",
        created_at="2026-12-09T12:00:00+00:00",
        expires_at="2026-12-10T12:00:00+00:00",
    )
    request = TurnRequest(task_id="t1", origin=TurnOrigin.USER, text="hola")
    result = TurnResult(task_id="t1", origin=TurnOrigin.AUTONOMOUS, text="sigo", autonomous_streak=1)
    for model in (config, card, request, result):
        assert model.model_config["frozen"] is True
        with pytest.raises(ValidationError):
            setattr(model, next(iter(type(model).model_fields)), "mutado")
    assert RiskClass.HIGH.value == "HIGH"
    assert card.consumed_at is None
