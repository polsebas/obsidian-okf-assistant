"""Alta en tres pasos, offline, con un modelo scripted."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path

import yaml

from obsidian_okf_assistant.agent.models import TurnOrigin, TurnRequest
from obsidian_okf_assistant.agent.onboarding import (
    ASK_MORE,
    OPEN_QUESTION,
    OnboardingPhase,
    OnboardingState,
    OnboardingStatus,
    SchemaArea,
    SchemaDraft,
)
from obsidian_okf_assistant.agent.runtime import AssistantRuntime
from obsidian_okf_assistant.agent.skills_loader import SkillsLoader
from obsidian_okf_assistant.agent.state_store import SQLiteRuntimeStore
from obsidian_okf_assistant.memory.engine import MemoryEngine
from obsidian_okf_assistant.vault.repository import VaultRepository
from tests.channels.cli.harness import tool_call
from tests.channels.cli.scripted import ScriptedModel

NOW = datetime(2026, 12, 16, 15, 0, tzinfo=UTC)
SKILLS = Path(__file__).resolve().parents[2] / "skills"
_INBOX = "---\ntype: note\n---\n\nUna nota suelta.\n"


def test_a_greeting_asks_once_and_does_not_echo(tmp_path: Path) -> None:
    runtime, model = _runtime(tmp_path, [{"content": "sigo en segundo plano"}])
    try:
        prefix = runtime.static_prefix.encode()
        runtime.store.create_task("alta", "alta", NOW)
        runtime.store.set_onboarding_status(OnboardingStatus.INFRA_READY, NOW)
        background = runtime.run_turn(
            TurnRequest(task_id="alta", origin=TurnOrigin.AUTONOMOUS, text="sigo")
        )
        assert runtime.store.get_onboarding_state().status is OnboardingStatus.INFRA_READY
        assert "ONBOARDING_STATE" not in background.dynamic_block
        started = runtime.run_turn(TurnRequest(task_id="alta", origin=TurnOrigin.USER, text="hola"))
        state = runtime.store.get_onboarding_state()
        assert state.status is OnboardingStatus.INTERVIEW_IN_PROGRESS
        assert state.phase is OnboardingPhase.CAPTURING
        assert started.reply == OPEN_QUESTION
        assert "trabajos" in started.reply
        assert "audio" in started.reply
        assert started.reply.casefold().strip() != "hola"
        assert started.static_prefix.encode() == prefix
        assert "ONBOARDING_STATE" not in started.dynamic_block
        assert len(model.requests) == 1
    finally:
        _close(runtime)


def test_propose_revise_and_confirm_leave_one_card(tmp_path: Path) -> None:
    runtime, _model = _runtime(
        tmp_path,
        [
            {"content": _json("propose", ["tareas", "bugs"])},
            {"content": _json("revise", ["tareas"])},
            {"content": _json("confirm", ["tareas"])},
        ],
    )
    try:
        runtime.store.create_task("alta", "alta", NOW)
        runtime.store.set_onboarding_status(OnboardingStatus.INFRA_READY, NOW)
        first = runtime.run_turn(
            TurnRequest(task_id="alta", origin=TurnOrigin.USER, text="trabajo, tareas y bugs")
        )
        assert "📂 Trabajo" in first.reply
        assert "#bugs" in first.reply
        assert runtime.store.get_onboarding_state().phase is OnboardingPhase.REVIEWING
        second = runtime.run_turn(
            TurnRequest(task_id="alta", origin=TurnOrigin.USER, text="sacá bugs")
        )
        assert "#bugs" not in second.reply
        assert "#tareas" in second.reply
        third = runtime.run_turn(
            TurnRequest(task_id="alta", origin=TurnOrigin.USER, text="listo")
        )
        assert "tarjeta" in third.reply.casefold()
        assert not (tmp_path / "vault" / "_meta" / "schema.md").exists()
        assert not (tmp_path / ".assistant" / "assistant.yaml").exists()
        pending = runtime.list_pending_cards(now=NOW)
        assert len(pending) == 1
        assert pending[0].operation == "onboarding_commit"
        assert runtime.store.get_onboarding_state().status is OnboardingStatus.AWAITING_CONFIRMATION
    finally:
        _close(runtime)


def test_side_tasks_do_not_drop_the_draft(tmp_path: Path) -> None:
    runtime, _model = _runtime(
        tmp_path,
        [
            {"content": '{"action": "side_task"}'},
            {
                "tool_calls": [
                    tool_call(
                        "create_inbox_note",
                        {"source_path": "Inbox/suelta.md", "content": _INBOX},
                    )
                ]
            },
            {"content": "anotado"},
            {"content": '{"action": "side_task"}'},
            {
                "tool_calls": [
                    tool_call("add_task", {"title": "llamar", "scope": "trabajo"}),
                ]
            },
            {"content": "tarea lista"},
        ],
    )
    try:
        runtime.store.create_task("alta", "alta", NOW)
        runtime.store.set_onboarding_status(OnboardingStatus.INFRA_READY, NOW)
        captured = runtime.run_turn(
            TurnRequest(task_id="alta", origin=TurnOrigin.USER, text="anotá una nota suelta")
        )
        assert "esquema inicial" in captured.reply.casefold()
        assert (tmp_path / "vault" / "Inbox" / "suelta.md").is_file()
        state = runtime.store.get_onboarding_state()
        assert state.phase is OnboardingPhase.CAPTURING
        assert state.draft.areas == ()
        draft = SchemaDraft(areas=(SchemaArea(id="trabajo", label="Trabajo", tags=("tareas",)),))
        runtime.store.save_onboarding_state(
            OnboardingState(
                status=OnboardingStatus.INTERVIEW_IN_PROGRESS,
                phase=OnboardingPhase.REVIEWING,
                draft=draft,
                raw_inputs=("trabajo",),
            ),
            NOW,
        )
        reviewed = runtime.run_turn(
            TurnRequest(task_id="alta", origin=TurnOrigin.USER, text="agregá la tarea llamar")
        )
        assert "esquema inicial" in reviewed.reply.casefold()
        assert runtime.tasks.list_tasks()[0].title == "llamar"
        kept = runtime.store.get_onboarding_state()
        assert kept.phase is OnboardingPhase.REVIEWING
        assert kept.draft == draft
    finally:
        _close(runtime)


def test_the_schema_call_sends_messages_the_model_can_read(tmp_path: Path) -> None:
    class RoleModel(ScriptedModel):
        def invoke(self, messages: list[object], assistant_message: object, **kwargs: object) -> object:
            assert getattr(messages[0], "role", None) == "user"
            assert getattr(assistant_message, "role", None) == "assistant"
            return super().invoke(messages, assistant_message, **kwargs)

    runtime, _model = _runtime(tmp_path, [{"content": _json("ask_more", [])}])
    runtime.agent.model = RoleModel(script=[{"content": _json("ask_more", [])}])
    try:
        runtime.store.create_task("alta", "alta", NOW)
        runtime.store.set_onboarding_status(OnboardingStatus.INFRA_READY, NOW)
        result = runtime.run_turn(
            TurnRequest(task_id="alta", origin=TurnOrigin.USER, text="trabajo y tareas de la semana")
        )
        assert result.reply == ASK_MORE
        assert "espacio de trabajo" not in result.reply
    finally:
        _close(runtime)


def test_broken_json_retries_once_and_stays_put(tmp_path: Path) -> None:
    runtime, model = _runtime(tmp_path, [{"content": "no es json"}, {"content": "tampoco"}])
    try:
        runtime.store.create_task("alta", "alta", NOW)
        runtime.store.set_onboarding_status(OnboardingStatus.INFRA_READY, NOW)
        result = runtime.run_turn(
            TurnRequest(task_id="alta", origin=TurnOrigin.USER, text="quiero anotar el trabajo")
        )
        assert "un área" in result.reply
        state = runtime.store.get_onboarding_state()
        assert state.phase is OnboardingPhase.CAPTURING
        assert state.draft.areas == ()
        assert len(model.requests) == 2
    finally:
        _close(runtime)


def test_approve_writes_the_schema_and_reject_returns_to_review(tmp_path: Path) -> None:
    runtime, _model = _runtime(tmp_path, [{"content": _json("confirm", ["tareas"])}])
    try:
        runtime.store.create_task("alta", "alta", NOW)
        runtime.store.save_onboarding_state(
            OnboardingState(
                status=OnboardingStatus.INTERVIEW_IN_PROGRESS,
                phase=OnboardingPhase.REVIEWING,
                draft=SchemaDraft(
                    areas=(SchemaArea(id="trabajo", label="Trabajo", tags=("tareas",)),)
                ),
            ),
            NOW,
        )
        runtime.run_turn(TurnRequest(task_id="alta", origin=TurnOrigin.USER, text="listo"))
        assert not (tmp_path / "vault" / "_meta" / "schema.md").exists()
        card = runtime.list_pending_cards(now=NOW)[0]
        approved = runtime.approve_card(card.command_id, "pablo", now=NOW)
        assert approved.status.value == "SUCCEEDED"
        schema = tmp_path / "vault" / "_meta" / "schema.md"
        assistant = tmp_path / ".assistant" / "assistant.yaml"
        assert schema.is_file()
        assert "type: index" in schema.read_text(encoding="utf-8")
        loaded = yaml.safe_load(assistant.read_text(encoding="utf-8"))
        assert loaded["tone"] == "directo"
        assert loaded["proactivity_level"] == "reactive"
        assert runtime.store.get_onboarding_state().status is OnboardingStatus.COMPLETED
    finally:
        _close(runtime)


def test_reject_returns_to_review_with_the_same_draft(tmp_path: Path) -> None:
    runtime, _model = _runtime(tmp_path, [{"content": _json("confirm", ["tareas"])}])
    try:
        runtime.store.create_task("alta", "alta", NOW)
        draft = SchemaDraft(areas=(SchemaArea(id="trabajo", label="Trabajo", tags=("tareas",)),))
        runtime.store.save_onboarding_state(
            OnboardingState(
                status=OnboardingStatus.INTERVIEW_IN_PROGRESS,
                phase=OnboardingPhase.REVIEWING,
                draft=draft,
            ),
            NOW,
        )
        runtime.run_turn(TurnRequest(task_id="alta", origin=TurnOrigin.USER, text="listo"))
        card = runtime.list_pending_cards(now=NOW)[0]
        runtime.reject_card(card.command_id, "pablo", "mejor no", now=NOW)
        state = runtime.store.get_onboarding_state()
        assert state.status is OnboardingStatus.INTERVIEW_IN_PROGRESS
        assert state.phase is OnboardingPhase.REVIEWING
        assert state.draft == draft
        assert not (tmp_path / "vault" / "_meta" / "schema.md").exists()
    finally:
        _close(runtime)


def test_a_reopened_runtime_keeps_the_same_tree(tmp_path: Path) -> None:
    runtime, _model = _runtime(tmp_path, [])
    draft = SchemaDraft(areas=(SchemaArea(id="trabajo", label="Trabajo", tags=("tareas",)),))
    try:
        runtime.store.save_onboarding_state(
            OnboardingState(
                status=OnboardingStatus.INTERVIEW_IN_PROGRESS,
                phase=OnboardingPhase.REVIEWING,
                draft=draft,
                raw_inputs=("trabajo y tareas",),
            ),
            NOW,
        )
    finally:
        _close(runtime)
    resumed, _model = _runtime(tmp_path, [])
    try:
        state = resumed.store.get_onboarding_state()
        assert state.phase is OnboardingPhase.REVIEWING
        assert state.draft == draft
        assert state.raw_inputs == ("trabajo y tareas",)
    finally:
        _close(resumed)


def _json(action: str, tags: list[str]) -> str:
    return json.dumps(
        {
            "action": action,
            "areas": [{"label": "Trabajo", "tags": tags}],
            "relations": [],
        },
        ensure_ascii=False,
    )


def _runtime(tmp_path: Path, script: list[dict[str, object]]) -> tuple[AssistantRuntime, ScriptedModel]:
    vault = tmp_path / "vault"
    assistant = tmp_path / ".assistant"
    vault.mkdir(exist_ok=True)
    repository = VaultRepository(vault, assistant)
    memory = MemoryEngine.open(assistant / "memory.sqlite3", repository)
    store = SQLiteRuntimeStore(assistant / "runtime.sqlite3")
    model = ScriptedModel(script=list(script))
    runtime = AssistantRuntime(
        vault=repository,
        memory=memory,
        store=store,
        skills=SkillsLoader(SKILLS),
        model=model,
        clock=lambda: NOW,
    )
    return runtime, model


def _close(runtime: AssistantRuntime) -> None:
    runtime.memory.close()
    runtime.store.close()
