"""Pendientes, catch-up de 24 h y reloj fuera del prefijo estático."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from obsidian_okf_assistant.agent.errors import AgentError, PolicyDeniedError
from obsidian_okf_assistant.agent.models import RiskClass, TurnOrigin, TurnRequest
from obsidian_okf_assistant.agent.onboarding import OnboardingStatus
from obsidian_okf_assistant.agent.policy import AddTaskPayload, ListTasksPayload
from obsidian_okf_assistant.agent.runtime import AssistantRuntime
from obsidian_okf_assistant.agent.skills_loader import SkillsLoader
from obsidian_okf_assistant.agent.state_store import SQLiteRuntimeStore
from obsidian_okf_assistant.agent.tasks_reminders import (
    ReminderStatus,
    TaskReminderService,
    UserTaskStatus,
    is_reminder_cancellation,
    parse_time_expression,
)
from obsidian_okf_assistant.agent.vault_ops_store import REMINDERS_PATH, TASKS_PATH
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


def test_projection_and_date_only_reminder_do_not_call_the_model(tmp_path: Path) -> None:
    assert parse_time_expression("a las 9") == (9, 0)
    assert parse_time_expression("9:30") == (9, 30)
    assert parse_time_expression("3 de la tarde") == (15, 0)
    assert parse_time_expression("mediodía") == (12, 0)
    assert parse_time_expression("medianoche") == (0, 0)
    assert is_reminder_cancellation("olvidate") is True
    clock = {"now": NOW}
    runtime, model = _runtime(tmp_path, clock=lambda: clock["now"])
    try:
        created = runtime.tasks.add_task("subir versión", "trabajo", notes="detalle")
        runtime.tasks.complete_task(created.id)
        tasks = (tmp_path / "vault" / TASKS_PATH).read_text(encoding="utf-8")
        assert "## Historial" in tasks
        assert "subir versión" in tasks
        held = runtime.tasks.schedule_reminder(
            "subir versión",
            "2026-12-17",
            target_channel="telegram",
            target_chat_id="42",
            scope="trabajo",
        )
        assert held.status == "needs_time"
        assert runtime.tasks.list_reminders() == ()
        runtime.store.set_onboarding_status(OnboardingStatus.COMPLETED, NOW)
        answer = runtime.run_turn(
            TurnRequest(
                task_id="consulta",
                origin=TurnOrigin.USER,
                text="a las 9",
                target_channel="telegram",
                target_chat_id="42",
            )
        )
        assert model.requests == []
        assert "2026-12-17" in answer.reply
        assert "09:00" in answer.reply
        assert len(runtime.tasks.list_tasks()) == 1
        reminders = (tmp_path / "vault" / REMINDERS_PATH).read_text(encoding="utf-8")
        assert "R1" in reminders
        assert runtime.tasks.list_reminders("trabajo")[0].message == "subir versión"
        assert runtime.tasks.list_reminders("otro") == ()
        assert runtime.store.get_active_pending_reminder("user", "42", NOW) is None
    finally:
        runtime.memory.close()
        runtime.store.close()


def test_time_parser_and_rejected_inputs(tmp_path: Path) -> None:
    assert parse_time_expression("a las 14hs") == (14, 0)
    assert parse_time_expression("09:15") == (9, 15)
    assert parse_time_expression("8 de la noche") == (20, 0)
    assert parse_time_expression("12 de la mañana") == (0, 0)
    assert parse_time_expression("sin hora") is None
    assert parse_time_expression("99:00") is None
    store = SQLiteRuntimeStore(tmp_path / "runtime.sqlite3")
    try:
        service = TaskReminderService(store, clock_fn=lambda: datetime(2026, 12, 14, 15, 0), default_timezone=ZONE)
        with pytest.raises(AgentError, match="futuro"):
            service.schedule_reminder(
                "tarde",
                "2026-12-13",
                target_channel="telegram",
                target_chat_id="42",
            )
        with pytest.raises(AgentError, match="canal"):
            service.schedule_reminder("hola", "2026-12-20", target_channel=" ", target_chat_id="")
        with pytest.raises(AgentError, match="vacío"):
            service.add_task("   ", "casa")
        with pytest.raises(AgentError, match="scope"):
            service.add_task("leche", " ")
        with pytest.raises(AgentError, match="actor"):
            service.add_task("leche", "casa", actor=" ")
        with pytest.raises(AgentError, match="zona"):
            service.schedule_reminder(
                "hola",
                "2026-12-20T18:00:00",
                target_channel="telegram",
                target_chat_id="42",
                timezone="No/Existe",
            )
        with pytest.raises(AgentError, match="ISO-8601"):
            service.schedule_reminder(
                "hola",
                "mañana",
                target_channel="telegram",
                target_chat_id="42",
            )
    finally:
        store.close()


def test_sqlite_service_still_claims_and_rejects_blank_refs(tmp_path: Path) -> None:
    store = SQLiteRuntimeStore(tmp_path / "runtime.sqlite3")
    try:
        service = TaskReminderService(store, clock_fn=lambda: NOW, default_timezone="UTC")
        service.migrate_legacy_sqlite_if_needed()
        with pytest.raises(AgentError, match="id de la tarea"):
            service.complete_task(" ")
        with pytest.raises(AgentError, match="id del recordatorio"):
            service.cancel_reminder(" ")
        with pytest.raises(AgentError, match="canal"):
            service.schedule_reminder(
                "hola",
                "2026-12-20T18:00:00Z",
                target_channel=" ",
                target_chat_id="",
            )
        reminder = service.schedule_reminder(
            "ping",
            "2026-12-14T16:00:00Z",
            target_channel="telegram",
            target_chat_id="7",
        )
        claimed = service.claim_due_reminders(NOW + timedelta(hours=2))
        assert [item.id for item in claimed] == [reminder.id]
        failed = service.record_reminder_delivery_failure(reminder.id)
        assert failed.attempts == 1
        fired = service.mark_reminder_fired(reminder.id, NOW + timedelta(hours=2))
        assert fired.status is ReminderStatus.FIRED
    finally:
        store.close()


def test_vault_survives_a_new_sqlite_file(tmp_path: Path) -> None:
    clock = {"now": NOW}
    runtime, _model = _runtime(tmp_path, clock=lambda: clock["now"])
    runtime.tasks.add_task("pan", "personal")
    runtime.tasks.schedule_reminder(
        "horno",
        "2026-12-20T12:00:00",
        target_channel="telegram",
        target_chat_id="42",
    )
    runtime.memory.close()
    runtime.store.close()
    assistant = tmp_path / ".assistant"
    for path in assistant.glob("runtime.sqlite3*"):
        path.unlink()
    reopened, _again = _runtime(tmp_path, clock=lambda: clock["now"])
    try:
        assert reopened.tasks.list_tasks()[0].title == "pan"
        saved = reopened.tasks.list_reminders()
        assert saved[0].message == "horno"
        assert saved[0].due_at == "2026-12-20T15:00:00+00:00"
        note = (tmp_path / "vault" / REMINDERS_PATH).read_text(encoding="utf-8")
        assert "R1" in note
        assert "horno" in note
    finally:
        reopened.memory.close()
        reopened.store.close()


def test_legacy_rows_migrate_once_and_the_vault_wins(tmp_path: Path) -> None:
    assistant = tmp_path / ".assistant"
    vault = tmp_path / "vault"
    vault.mkdir()
    store = SQLiteRuntimeStore(assistant / "runtime.sqlite3")
    service = TaskReminderService(store, clock_fn=lambda: NOW, default_timezone=ZONE)
    try:
        service.add_task("legacy", "personal", notes="nota")
        service.schedule_reminder(
            "avisar",
            "2026-12-20T12:00:00",
            target_channel="telegram",
            target_chat_id="9",
            scope="personal",
        )
    finally:
        store.close()
    runtime, _model = _runtime(tmp_path, clock=lambda: NOW)
    try:
        assert runtime.tasks.list_tasks()[0].title == "legacy"
        assert "nota" in (vault / TASKS_PATH).read_text(encoding="utf-8")
        assert runtime.tasks.list_reminders()[0].target_chat_id == "9"
        tasks = vault / TASKS_PATH
        tasks.write_text(tasks.read_text(encoding="utf-8").replace("legacy", "editada"), encoding="utf-8")
    finally:
        runtime.memory.close()
        runtime.store.close()
    again, _model = _runtime(tmp_path, clock=lambda: NOW)
    try:
        assert again.tasks.list_tasks()[0].title == "editada"
        assert "legacy" not in (vault / TASKS_PATH).read_text(encoding="utf-8")
    finally:
        again.memory.close()
        again.store.close()


def test_existing_note_is_not_replaced_by_sqlite(tmp_path: Path) -> None:
    assistant = tmp_path / ".assistant"
    vault = tmp_path / "vault"
    meta = vault / "_meta"
    meta.mkdir(parents=True)
    (meta / "tareas.md").write_text(
        "---\ntype: index\ntitle: Tareas\n---\n\n## personal\n- [ ] #1 Manual\n\n## Historial\n",
        encoding="utf-8",
    )
    store = SQLiteRuntimeStore(assistant / "runtime.sqlite3")
    service = TaskReminderService(store, clock_fn=lambda: NOW, default_timezone="UTC")
    try:
        service.add_task("legacy", "personal")
    finally:
        store.close()
    runtime, _model = _runtime(tmp_path, clock=lambda: NOW)
    try:
        text = (meta / "tareas.md").read_text(encoding="utf-8")
        assert "Manual" in text
        assert "legacy" not in text
        assert runtime.tasks.list_tasks()[0].title == "Manual"
    finally:
        runtime.memory.close()
        runtime.store.close()


def test_date_only_can_be_cancelled_or_expire(tmp_path: Path) -> None:
    clock = {"now": NOW}
    runtime, model = _runtime(
        tmp_path,
        clock=lambda: clock["now"],
    )
    model.script.append({"content": "seguí"})
    try:
        runtime.store.set_onboarding_status(OnboardingStatus.COMPLETED, NOW)
        runtime.tasks.add_task("informe", "personal")
        runtime.tasks.schedule_reminder(
            "informe",
            "2026-12-17",
            target_channel="telegram",
            target_chat_id="42",
        )
        answer = runtime.run_turn(
            TurnRequest(
                task_id="consulta",
                origin=TurnOrigin.USER,
                text="cancelá",
                target_channel="telegram",
                target_chat_id="42",
            )
        )
        assert answer.reply == "Listo, no te aviso."
        assert runtime.tasks.list_reminders() == ()
        assert model.requests == []
        runtime.tasks.schedule_reminder(
            "informe",
            "2026-12-17",
            target_channel="telegram",
            target_chat_id="42",
        )
        clock["now"] = NOW + timedelta(minutes=31)
        follow = runtime.run_turn(
            TurnRequest(
                task_id="consulta",
                origin=TurnOrigin.USER,
                text="a las 9",
                target_channel="telegram",
                target_chat_id="42",
            )
        )
        assert follow.reply == "seguí"
        assert runtime.tasks.list_reminders() == ()
        assert len(runtime.tasks.list_tasks()) == 1
    finally:
        runtime.memory.close()
        runtime.store.close()


def _runtime(tmp_path: Path, *, clock: object) -> tuple[AssistantRuntime, ScriptedModel]:
    root = tmp_path / "vault"
    root.mkdir(parents=True, exist_ok=True)
    assistant = tmp_path / ".assistant"
    repository = VaultRepository(root, assistant)
    model = ScriptedModel(script=[])
    runtime = AssistantRuntime(
        vault=repository,
        memory=MemoryEngine.open(assistant / "memory.sqlite3", repository),
        store=SQLiteRuntimeStore(assistant / "runtime.sqlite3"),
        skills=SkillsLoader(SKILLS),
        model=model,
        clock_fn=clock,  # type: ignore[arg-type]
        timezone_name=ZONE,
    )
    runtime.ensure_task("consulta", "consultar")
    return runtime, model
