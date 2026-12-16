"""Pendientes, catch-up de 24 h y reloj fuera del prefijo estático."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from obsidian_okf_assistant.agent.errors import AgentError, PolicyDeniedError
from obsidian_okf_assistant.agent.models import RiskClass, TurnOrigin, TurnRequest
from obsidian_okf_assistant.agent.policy import AddTaskPayload, ListTasksPayload
from obsidian_okf_assistant.agent.runtime import AssistantRuntime
from obsidian_okf_assistant.agent.skills_loader import SkillsLoader
from obsidian_okf_assistant.agent.state_store import SQLiteRuntimeStore
from obsidian_okf_assistant.agent.tasks_reminders import (
    ReminderStatus,
    TaskReminderService,
    UserTaskStatus,
)
from obsidian_okf_assistant.memory.engine import MemoryEngine
from obsidian_okf_assistant.memory.models import OperationalEventType
from obsidian_okf_assistant.vault.repository import VaultRepository
from tests.channels.cli.scripted import ScriptedModel

NOW = datetime(2026, 12, 14, 15, 0, tzinfo=UTC)
ZONE = "America/Argentina/Buenos_Aires"
SKILLS = Path(__file__).resolve().parents[2] / "skills"
SECRET = "ghp_" + ("a" * 20)


def test_tasks_stay_in_scope_and_secrets_do_not_land_in_sqlite(tmp_path: Path) -> None:
    store = SQLiteRuntimeStore(tmp_path / "runtime.sqlite3")
    try:
        service = TaskReminderService(store, clock_fn=lambda: NOW, default_timezone="UTC")
        work = service.add_task("comprar café", "work", actor="pablo")
        hidden = service.add_task(f"token {SECRET}", "personal", notes=f"sk-{SECRET}")
        assert work.status is UserTaskStatus.PENDING
        assert SECRET not in hidden.title
        assert "[REDACTED]" in hidden.title
        assert SECRET not in hidden.notes
        assert [item.id for item in service.list_tasks("work")] == [work.id]
        done = service.complete_task(work.id)
        assert done.status is UserTaskStatus.DONE
        assert done.completed_at == "2026-12-14T15:00:00+00:00"
        with pytest.raises(AgentError, match="pendiente"):
            service.complete_task(work.id)
    finally:
        store.close()

    reopened = SQLiteRuntimeStore(tmp_path / "runtime.sqlite3")
    try:
        again = TaskReminderService(reopened, clock_fn=lambda: NOW, default_timezone="UTC")
        personal = again.list_tasks("personal")
        assert len(personal) == 1
        assert SECRET not in personal[0].title
        raw = reopened._conn.execute("SELECT title, notes FROM user_tasks").fetchall()
        blob = " ".join(str(cell) for row in raw for cell in row)
        assert SECRET not in blob
    finally:
        reopened.close()


def test_naive_local_time_is_stored_in_utc_and_the_past_is_rejected(tmp_path: Path) -> None:
    store = SQLiteRuntimeStore(tmp_path / "runtime.sqlite3")
    try:
        service = TaskReminderService(store, clock_fn=lambda: NOW, default_timezone=ZONE)
        record = service.schedule_reminder(
            f"avisar {SECRET}",
            "2026-12-14T18:00:00",
            target_channel="telegram",
            target_chat_id="42",
            scope="work",
        )
        assert record.due_at == "2026-12-14T21:00:00+00:00"
        assert record.timezone == ZONE
        assert SECRET not in record.message
        assert [item.id for item in service.list_reminders("work")] == [record.id]
        assert service.list_reminders("personal") == ()
        with pytest.raises(AgentError, match="futuro"):
            service.schedule_reminder(
                "tarde",
                "2026-12-14T10:00:00",
                target_channel="telegram",
                target_chat_id="42",
            )
        cancelled = service.cancel_reminder(record.id)
        assert cancelled.status is ReminderStatus.CANCELLED
        with pytest.raises(AgentError, match="programado"):
            service.cancel_reminder(record.id)
    finally:
        store.close()


def test_catchup_under_a_day_fires_once_and_a_day_late_expires(tmp_path: Path) -> None:
    store = SQLiteRuntimeStore(tmp_path / "runtime.sqlite3")
    moments = {"now": datetime(2026, 12, 14, 12, 0, tzinfo=UTC)}
    try:
        service = TaskReminderService(
            store,
            clock_fn=lambda: moments["now"],
            default_timezone="UTC",
        )
        soon = service.schedule_reminder(
            "pronto",
            "2026-12-14T13:00:00Z",
            target_channel="telegram",
            target_chat_id="9",
        )
        other = service.schedule_reminder(
            "en la cli",
            "2026-12-14T13:00:00Z",
            target_channel="cli",
            target_chat_id="local",
        )
        moments["now"] = datetime(2026, 12, 14, 15, 0, tzinfo=UTC)
        claimed = store.claim_due_reminders(moments["now"])
        assert [item.id for item in claimed] == [soon.id]
        assert claimed[0].status is ReminderStatus.SCHEDULED
        assert claimed[0].due_at == "2026-12-14T13:00:00+00:00"
        fired = store.mark_reminder_fired(soon.id, moments["now"])
        assert fired.status is ReminderStatus.FIRED
        assert store.claim_due_reminders(moments["now"]) == ()

        late = service.schedule_reminder(
            "mañana",
            "2026-12-14T16:00:00Z",
            target_channel="telegram",
            target_chat_id="9",
        )
        moments["now"] = datetime(2026, 12, 15, 16, 0, tzinfo=UTC)
        assert store.claim_due_reminders(moments["now"]) == ()
        stored = {item.id: item.status for item in store.list_reminders()}
        assert stored[late.id] is ReminderStatus.EXPIRED
        assert stored[other.id] is ReminderStatus.SCHEDULED
        assert stored[soon.id] is ReminderStatus.FIRED
    finally:
        store.close()


def test_three_delivery_failures_mark_the_reminder_failed(tmp_path: Path) -> None:
    store = SQLiteRuntimeStore(tmp_path / "runtime.sqlite3")
    moments = {"now": datetime(2026, 12, 14, 12, 0, tzinfo=UTC)}
    try:
        service = TaskReminderService(store, clock_fn=lambda: moments["now"], default_timezone="UTC")
        reminder = service.schedule_reminder(
            "reintentar",
            "2026-12-14T12:30:00Z",
            target_channel="telegram",
            target_chat_id="9",
        )
        moments["now"] = datetime(2026, 12, 14, 13, 0, tzinfo=UTC)
        for expected in (1, 2):
            failed = store.record_reminder_delivery_failure(reminder.id)
            assert failed.attempts == expected
            assert failed.status is ReminderStatus.SCHEDULED
            assert [item.id for item in store.claim_due_reminders(moments["now"])] == [reminder.id]
        last = store.record_reminder_delivery_failure(reminder.id)
        assert last.attempts == 3
        assert last.status is ReminderStatus.FAILED
        assert store.claim_due_reminders(moments["now"]) == ()
    finally:
        store.close()


def test_gateway_resolves_human_refs_and_internal_ids(tmp_path: Path) -> None:
    vault = tmp_path / "vault"
    vault.mkdir()
    assistant = tmp_path / ".assistant"
    repository = VaultRepository(vault, assistant)
    memory = MemoryEngine.open(assistant / "memory.sqlite3", repository)
    store = SQLiteRuntimeStore(assistant / "runtime.sqlite3")
    moments = {"now": datetime(2026, 12, 14, 12, 0, tzinfo=UTC)}
    runtime = AssistantRuntime(
        vault=repository,
        memory=memory,
        store=store,
        skills=SkillsLoader(SKILLS),
        model=ScriptedModel(script=[]),
        clock_fn=lambda: moments["now"],
        timezone_name="UTC",
    )
    try:
        titles = ("alfa", "beta", "gamma")
        created: list[str] = []
        for title in titles:
            text = runtime.gateway.invoke("add_task", {"title": title, "scope": "casa"})
            created.append(text.split()[1])
            moments["now"] += timedelta(seconds=1)
        assert runtime.gateway.invoke("complete_task", {"task_id": "1"}) == f"done {created[0]}"
        assert runtime.gateway.invoke("complete_task", {"task_id": "#1"}) == f"done {created[1]}"
        assert runtime.gateway.invoke("complete_task", {"task_id": created[2]}) == f"done {created[2]}"
        assert [item.status for item in runtime.tasks.list_tasks()] == [UserTaskStatus.DONE] * 3

        reminder_ids: list[str] = []
        for index, message in enumerate(("uno", "dos", "tres", "cuatro"), start=18):
            text = runtime.gateway.invoke(
                "schedule_reminder",
                {
                    "message": message,
                    "due_at": f"2026-12-14T{index}:00:00Z",
                    "scope": "casa",
                    "target_channel": "telegram",
                    "target_chat_id": "7",
                },
            )
            reminder_ids.append(text.split()[1])
        assert (
            runtime.gateway.invoke("cancel_reminder", {"reminder_id": "1"})
            == f"cancelled {reminder_ids[0]}"
        )
        assert (
            runtime.gateway.invoke("cancel_reminder", {"reminder_id": "R1"})
            == f"cancelled {reminder_ids[1]}"
        )
        assert (
            runtime.gateway.invoke("cancel_reminder", {"reminder_id": "r1"})
            == f"cancelled {reminder_ids[2]}"
        )
        assert (
            runtime.gateway.invoke("cancel_reminder", {"reminder_id": reminder_ids[3]})
            == f"cancelled {reminder_ids[3]}"
        )
    finally:
        runtime.memory.close()
        runtime.store.close()


def test_tools_hit_the_ledger_and_the_clock_stays_out_of_the_static_prefix(tmp_path: Path) -> None:
    vault = tmp_path / "vault"
    vault.mkdir()
    assistant = tmp_path / ".assistant"
    repository = VaultRepository(vault, assistant)
    memory = MemoryEngine.open(assistant / "memory.sqlite3", repository)
    store = SQLiteRuntimeStore(assistant / "runtime.sqlite3")
    times = [
        datetime(2026, 12, 14, 12, 0, tzinfo=UTC),
        datetime(2026, 12, 14, 18, 30, tzinfo=UTC),
    ]
    cursor = {"index": 0}
    runtime = AssistantRuntime(
        vault=repository,
        memory=memory,
        store=store,
        skills=SkillsLoader(SKILLS),
        model=ScriptedModel(script=[{"content": "uno"}, {"content": "dos"}]),
        clock_fn=lambda: times[cursor["index"]],
        timezone_name=ZONE,
    )
    try:
        listed = runtime.policy.evaluate("list_tasks", ListTasksPayload())
        added = runtime.policy.evaluate("add_task", AddTaskPayload(title="leche", scope="personal"))
        assert listed.risk is RiskClass.LOW
        assert added.risk is RiskClass.MEDIUM
        created = runtime.gateway.invoke("add_task", {"title": "leche", "scope": "personal"})
        assert created.startswith("pending task-")
        events = runtime.memory.store.list_events("session")
        assert any(
            event.event_type is OperationalEventType.TOOL_INVOKED and event.text == "add_task"
            for event in events
        )
        assert any(
            event.event_type is OperationalEventType.TOOL_SUCCEEDED and event.text == "add_task"
            for event in events
        )
        assert runtime.list_pending_cards() == ()
        with pytest.raises(PolicyDeniedError, match="canal"):
            runtime.gateway.invoke(
                "schedule_reminder",
                {"message": "hola", "due_at": "2026-12-14T20:00:00Z"},
            )

        runtime.ensure_task("consulta", "consultar")
        first = runtime.run_turn(
            TurnRequest(task_id="consulta", origin=TurnOrigin.USER, text="qué hora es")
        )
        cursor["index"] = 1
        second = runtime.run_turn(
            TurnRequest(
                task_id="consulta",
                origin=TurnOrigin.USER,
                text="avisame",
                target_channel="telegram",
                target_chat_id="42",
            )
        )
        assert first.static_prefix.encode() == second.static_prefix.encode()
        assert "2026-12-14" not in first.static_prefix
        assert "[CURRENT_TIME: 2026-12-14T09:00:00-03:00 (America/Argentina/Buenos_Aires)]" in (
            first.dynamic_block
        )
        assert "[CURRENT_TIME: 2026-12-14T15:30:00-03:00 (America/Argentina/Buenos_Aires)]" in (
            second.dynamic_block
        )
        assert "[CHANNEL: target_channel=telegram target_chat_id=42]" in second.dynamic_block
        assert "target_channel" not in first.dynamic_block
        assert "task-and-reminders" in first.static_prefix
    finally:
        runtime.memory.close()
        runtime.store.close()
