"""Comandos y despacho de recordatorios. Sin red y sin modelo, salvo el guion."""

from __future__ import annotations

import json
import logging
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest

from obsidian_okf_assistant.agent.runtime import AssistantRuntime
from obsidian_okf_assistant.agent.skills_loader import SkillsLoader
from obsidian_okf_assistant.agent.state_store import SQLiteRuntimeStore
from obsidian_okf_assistant.agent.tasks_reminders import ReminderStatus
from obsidian_okf_assistant.channels.messaging.config import load_telegram_settings_from_env
from obsidian_okf_assistant.channels.messaging.inbox_store import SQLiteInboxStore
from obsidian_okf_assistant.channels.messaging.telegram import TelegramBridge
from obsidian_okf_assistant.memory.engine import MemoryEngine
from obsidian_okf_assistant.memory.models import OperationalEventType
from obsidian_okf_assistant.vault.repository import VaultRepository
from tests.channels.cli.harness import tool_call
from tests.channels.cli.scripted import ScriptedModel

TOKEN = "123456789:AAH-test-secret"
ZONE = "America/Argentina/Buenos_Aires"
SKILLS = Path(__file__).resolve().parents[3] / "skills"
START = datetime(2026, 12, 14, 15, 0, tzinfo=UTC)


class Api:
    def __init__(self, updates: list[dict[str, object]]) -> None:
        self.updates = updates
        self.sent: list[dict[str, object]] = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/getUpdates"):
            return httpx.Response(200, json={"ok": True, "result": list(self.updates)})
        if request.url.path.endswith("/sendMessage"):
            body = json.loads(request.read().decode("utf-8"))
            self.sent.append({str(key): value for key, value in body.items()})
            return httpx.Response(200, json={"ok": True, "result": {"message_id": len(self.sent)}})
        if request.url.path.endswith("/answerCallbackQuery"):
            return httpx.Response(200, json={"ok": True, "result": True})
        return httpx.Response(404, text="no")


def test_task_commands_skip_the_model_and_ignore_outsiders(tmp_path: Path) -> None:
    clock = {"now": START}
    runtime, model = _runtime(tmp_path, clock=lambda: clock["now"])
    runtime.tasks.add_task("alfa", "personal", actor="pablo")
    clock["now"] = START + timedelta(seconds=1)
    runtime.tasks.add_task("beta", "agip", actor="pablo")
    runtime.tasks.schedule_reminder(
        "llamar",
        "2099-01-01T13:00:00Z",
        target_channel="telegram",
        target_chat_id="42",
        scope="agip",
    )
    store = SQLiteInboxStore(tmp_path / ".assistant" / "messaging.sqlite3")
    api = Api(
        [
            _text(1, 99, "/tasks"),
            _text(2, 99, "/done 1"),
            _text(3, 99, "/reminders"),
            _text(4, 99, "/cancel R1"),
            _text(5, 42, "/tasks"),
            _text(6, 42, "/tasks agip"),
            _text(7, 42, "/done #2"),
            _text(8, 42, "/reminders"),
            _text(9, 42, "/cancel r1"),
        ]
    )
    bridge, client = _bridge(tmp_path, runtime, store, api)
    try:
        assert bridge.poll_once() == 9
        blob = "\n".join(str(item["text"]) for item in api.sent)
        assert "#1 [personal] alfa" in blob
        assert "#2 [agip] beta" in blob
        assert "Hecha #2 [agip] beta" in blob
        assert "R1 2099-01-01 10:00 [agip] llamar" in blob
        assert "Cancelado R1 [agip] llamar" in blob
        assert model.requests == []
        assert runtime.tasks.list_tasks("agip")[0].status.value == "done"
        assert runtime.tasks.list_reminders()[0].status is ReminderStatus.CANCELLED
    finally:
        _close(runtime, store, bridge, client)


def test_requested_reminder_is_delivered_once_with_the_original_time(tmp_path: Path) -> None:
    clock = {"now": START}
    model = ScriptedModel(
        script=[
            {
                "tool_calls": [
                    tool_call(
                        "schedule_reminder",
                        {
                            "message": "actualizar Linux",
                            "due_at": "2026-12-14T12:10:00",
                            "scope": "personal",
                        },
                    )
                ]
            },
            {"content": "listo"},
        ]
    )
    runtime, model = _runtime(tmp_path, model, clock=lambda: clock["now"])
    store = SQLiteInboxStore(tmp_path / ".assistant" / "messaging.sqlite3")
    api = Api([_text(1, 42, "recordame en 10 minutos actualizar Linux")])
    bridge, client = _bridge(tmp_path, runtime, store, api)
    try:
        assert bridge.poll_once() == 1
        saved = runtime.tasks.list_reminders()
        assert len(saved) == 1
        assert saved[0].target_channel == "telegram"
        assert saved[0].target_chat_id == "42"
        assert saved[0].due_at == "2026-12-14T15:10:00+00:00"
        assert saved[0].status is ReminderStatus.SCHEDULED
        clock["now"] = START + timedelta(minutes=40)
        api.updates = []
        api.sent.clear()
        assert bridge.poll_once() == 0
        assert len(api.sent) == 1
        assert api.sent[0]["chat_id"] == 42
        assert api.sent[0]["text"] == "Recordatorio (de las 12:10): actualizar Linux"
        events = runtime.memory.store.list_events("session")
        assert any(
            event.event_type is OperationalEventType.TOOL_SUCCEEDED
            and event.text == f"dispatch_reminder {saved[0].id}"
            for event in events
        )
        before = len(api.sent)
        assert bridge.poll_once() == 0
        assert len(api.sent) == before
        assert runtime.tasks.list_reminders()[0].status is ReminderStatus.FIRED
        assert len(model.requests) == 2
    finally:
        _close(runtime, store, bridge, client)


def test_day_old_reminder_expires_without_a_message(tmp_path: Path) -> None:
    clock = {"now": START}
    runtime, _model = _runtime(tmp_path, clock=lambda: clock["now"])
    runtime.tasks.schedule_reminder(
        "viejo",
        "2026-12-14T15:10:00Z",
        target_channel="telegram",
        target_chat_id="42",
    )
    clock["now"] = START + timedelta(hours=25)
    store = SQLiteInboxStore(tmp_path / ".assistant" / "messaging.sqlite3")
    api = Api([])
    bridge, client = _bridge(tmp_path, runtime, store, api)
    try:
        assert bridge.poll_once() == 0
        assert api.sent == []
        assert runtime.tasks.list_reminders()[0].status is ReminderStatus.EXPIRED
    finally:
        _close(runtime, store, bridge, client)


def test_transient_send_failure_retries_three_times_without_leaking_the_token(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    clock = {"now": START}
    runtime, _model = _runtime(tmp_path, clock=lambda: clock["now"])
    runtime.tasks.schedule_reminder(
        "reintentar",
        "2026-12-14T15:10:00Z",
        target_channel="telegram",
        target_chat_id="42",
    )
    clock["now"] = START + timedelta(minutes=30)
    store = SQLiteInboxStore(tmp_path / ".assistant" / "messaging.sqlite3")
    attempts = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/getUpdates"):
            return httpx.Response(200, json={"ok": True, "result": []})
        if request.url.path.endswith("/sendMessage"):
            attempts["n"] += 1
            raise httpx.ConnectError(str(request.url))
        return httpx.Response(404, text="no")

    client = httpx.Client(
        transport=httpx.MockTransport(handler),
        base_url="https://api.telegram.org",
    )
    bridge = TelegramBridge(
        _settings(tmp_path),
        runtime,
        store,
        client=client,
        transcriber=None,
    )
    try:
        with caplog.at_level(logging.WARNING):
            for _ in range(3):
                bridge.poll_once()
        assert attempts["n"] == 3
        assert runtime.tasks.list_reminders()[0].status is ReminderStatus.FAILED
        assert runtime.tasks.list_reminders()[0].attempts == 3
        bridge.poll_once()
        assert attempts["n"] == 3
        assert TOKEN not in caplog.text
        assert f"/bot{TOKEN}/" not in caplog.text
        assert "[REDACTED]" in caplog.text
    finally:
        _close(runtime, store, bridge, client)


def test_garbage_audio_does_not_call_the_runtime_and_dispatch_projects(
    tmp_path: Path,
) -> None:
    clock = {"now": START}
    runtime, model = _runtime(tmp_path, clock=lambda: clock["now"])
    runtime.tasks.schedule_reminder(
        "llamar",
        "2026-12-14T16:00:00Z",
        target_channel="telegram",
        target_chat_id="42",
    )
    clock["now"] = START + timedelta(hours=2)
    store = SQLiteInboxStore(tmp_path / ".assistant" / "messaging.sqlite3")

    class Heard:
        def transcribe(self, audio_path: Path, *, language: str | None = None) -> str:
            del audio_path, language
            return "Subtítulos por la comunidad de Amara.org"

    api = _FileApi([_voice(1, 42)])
    client = httpx.Client(transport=httpx.MockTransport(api.handler), base_url="https://api.telegram.org")
    bridge = TelegramBridge(
        _settings(tmp_path),  # type: ignore[arg-type]
        runtime,
        store,
        client=client,
        transcriber=Heard(),
    )
    try:
        assert bridge.poll_once() == 1
        assert model.requests == []
        assert any("repetís" in str(item.get("text", "")) for item in api.sent)
        note = tmp_path / "vault" / "_meta" / "recordatorios.md"
        assert note.is_file()
        assert "llamar" in note.read_text(encoding="utf-8")
    finally:
        _close(runtime, store, bridge, client)


def test_manual_note_shows_in_tasks_and_dispatches_to_the_last_chat(tmp_path: Path) -> None:
    clock = {"now": START}
    runtime, model = _runtime(tmp_path, clock=lambda: clock["now"])
    meta = tmp_path / "vault" / "_meta"
    meta.mkdir()
    (meta / "tareas.md").write_text(
        "---\ntype: index\ntitle: Tareas\n---\n\n## personal\n- [ ] Comprar pan\n\n## Historial\n",
        encoding="utf-8",
    )
    (meta / "recordatorios.md").write_text(
        "---\ntype: index\ntitle: Recordatorios\n---\n\n"
        "## Programados\n- [ ] 2026-12-14 11:00 — llamar\n\n## Historial\n",
        encoding="utf-8",
    )
    store = SQLiteInboxStore(tmp_path / ".assistant" / "messaging.sqlite3")
    api = Api([_text(1, 42, "/tasks")])
    bridge, client = _bridge(tmp_path, runtime, store, api)
    try:
        assert bridge.poll_once() == 1
        assert model.requests == []
        assert any("Comprar pan" in str(item.get("text", "")) for item in api.sent)
        assert any("llamar" in str(item.get("text", "")) for item in api.sent)
        note = (meta / "recordatorios.md").read_text(encoding="utf-8")
        assert "(enviado" in note
        assert "R1" in note
    finally:
        _close(runtime, store, bridge, client)


def test_manual_reminder_waits_until_a_chat_exists(
    tmp_path: Path,
    caplog: logging.LogCaptureFixture,
) -> None:
    runtime, _model = _runtime(tmp_path)
    meta = tmp_path / "vault" / "_meta"
    meta.mkdir()
    (meta / "recordatorios.md").write_text(
        "---\ntype: index\ntitle: Recordatorios\n---\n\n"
        "## Programados\n- [ ] 2026-12-14 11:00 — esperar\n\n## Historial\n",
        encoding="utf-8",
    )
    store = SQLiteInboxStore(tmp_path / ".assistant" / "messaging.sqlite3")
    api = Api([])
    bridge, client = _bridge(tmp_path, runtime, store, api)
    try:
        with caplog.at_level(logging.WARNING):
            assert bridge.poll_once() == 0
        assert api.sent == []
        assert "sin chat autorizado" in caplog.text
        note = (meta / "recordatorios.md").read_text(encoding="utf-8")
        assert "esperar" in note
        assert "(enviado" not in note
        assert "- [ ]" in note
    finally:
        _close(runtime, store, bridge, client)


def test_resync_runs_only_after_the_interval_when_dirty(tmp_path: Path) -> None:
    clock = {"now": START}
    runtime, _model = _runtime(tmp_path, clock=lambda: clock["now"])
    try:
        runtime.tasks.add_task("una", "personal")
        assert runtime.maybe_sync_vault(interval_seconds=300) is True
        runtime.tasks.add_task("dos", "personal")
        assert runtime.maybe_sync_vault(interval_seconds=300) is False
        clock["now"] = START + timedelta(seconds=300)
        assert runtime.maybe_sync_vault(interval_seconds=300) is True
        assert runtime.maybe_sync_vault(interval_seconds=300) is False
    finally:
        runtime.memory.close()
        runtime.store.close()


def test_runner_tick_resyncs_only_when_dirty_and_due(tmp_path: Path) -> None:
    from obsidian_okf_assistant.channels.messaging.__main__ import run_loop

    class Runtime:
        def __init__(self) -> None:
            self.seen: list[int] = []

        def maybe_sync_vault(self, interval_seconds: int = 300) -> bool:
            self.seen.append(interval_seconds)
            return False

    class Bridge:
        def __init__(self) -> None:
            self.runtime = Runtime()
            self.polls = 0

        def poll_once(self) -> int:
            self.polls += 1
            return 0

    bridge = Bridge()
    run_loop(bridge, once=True, interval=0.0, token="t", vault_resync_interval=300)  # type: ignore[arg-type]
    assert bridge.polls == 1
    assert bridge.runtime.seen == [300]


def _runtime(
    tmp_path: Path,
    model: ScriptedModel | None = None,
    *,
    clock: object | None = None,
) -> tuple[AssistantRuntime, ScriptedModel]:
    scripted = model or ScriptedModel(script=[])
    root = tmp_path / "vault"
    root.mkdir(parents=True, exist_ok=True)
    assistant = tmp_path / ".assistant"
    repository = VaultRepository(root, assistant)
    runtime = AssistantRuntime(
        vault=repository,
        memory=MemoryEngine.open(assistant / "memory.sqlite3", repository),
        store=SQLiteRuntimeStore(assistant / "runtime.sqlite3"),
        skills=SkillsLoader(SKILLS),
        model=scripted,
        clock_fn=clock if clock is not None else (lambda: START),
        timezone_name=ZONE,
    )
    return runtime, scripted


def _settings(tmp_path: Path) -> object:
    return load_telegram_settings_from_env(
        cwd=tmp_path,
        base={
            "TELEGRAM_BOT_TOKEN": TOKEN,
            "TELEGRAM_ALLOWED_USER_IDS": "42",
            "TELEGRAM_SCOPES": "",
        },
    )


def _bridge(
    tmp_path: Path,
    runtime: AssistantRuntime,
    store: SQLiteInboxStore,
    api: Api,
) -> tuple[TelegramBridge, httpx.Client]:
    client = httpx.Client(
        transport=httpx.MockTransport(api.handler),
        base_url="https://api.telegram.org",
    )
    bridge = TelegramBridge(
        _settings(tmp_path),  # type: ignore[arg-type]
        runtime,
        store,
        client=client,
        transcriber=None,
    )
    return bridge, client


class _FileApi(Api):
    def handler(self, request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/getFile"):
            return httpx.Response(200, json={"ok": True, "result": {"file_path": "voice/a.oga"}})
        if "/file/bot" in request.url.path:
            return httpx.Response(200, content=b"ogg")
        return super().handler(request)


def _voice(update_id: int, user_id: int) -> dict[str, object]:
    return {
        "update_id": update_id,
        "message": {
            "message_id": update_id,
            "from": {"id": user_id},
            "chat": {"id": user_id},
            "voice": {"file_id": "voice-1", "duration": 2, "file_size": 10},
        },
    }


def _text(update_id: int, user_id: int, text: str) -> dict[str, object]:
    return {
        "update_id": update_id,
        "message": {
            "message_id": update_id,
            "from": {"id": user_id},
            "chat": {"id": user_id},
            "text": text,
        },
    }


def _close(
    runtime: AssistantRuntime,
    store: SQLiteInboxStore,
    bridge: TelegramBridge,
    client: httpx.Client,
) -> None:
    bridge.close()
    client.close()
    store.close()
    runtime.memory.close()
    runtime.store.close()
