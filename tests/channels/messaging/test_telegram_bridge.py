"""Puente de Telegram sin red. El modelo y la voz son falsos."""

from __future__ import annotations

import hashlib
import json
import logging
from datetime import UTC, datetime
from pathlib import Path

import httpx
import pytest

from obsidian_okf_assistant.agent.errors import ApprovalError
from obsidian_okf_assistant.agent.models import MutationStatus, TurnRequest, TurnResult
from obsidian_okf_assistant.agent.onboarding import OnboardingStatus
from obsidian_okf_assistant.agent.runtime import AssistantRuntime
from obsidian_okf_assistant.agent.skills_loader import SkillsLoader
from obsidian_okf_assistant.agent.state_store import SQLiteRuntimeStore
from obsidian_okf_assistant.channels.messaging.config import (
    TELEGRAM_PROVENANCE,
    MessagingConfigError,
    TelegramBridgeSettings,
    load_telegram_settings_from_env,
)
from obsidian_okf_assistant.channels.messaging.inbox_store import SQLiteInboxStore
from obsidian_okf_assistant.channels.messaging.telegram import (
    ADAPTER,
    CONFIRMATION_TEXT,
    TelegramBridge,
    TelegramBridgeError,
    run_telegram_handshake,
)
from obsidian_okf_assistant.channels.messaging.voice import (
    VoiceTranscriptionError,
    VoiceUnavailableError,
)
from obsidian_okf_assistant.memory.engine import MemoryEngine
from obsidian_okf_assistant.memory.errors import MemoryError
from obsidian_okf_assistant.vault.models import WriteRequest
from obsidian_okf_assistant.vault.repository import VaultRepository
from tests.channels.cli.harness import tool_call
from tests.channels.cli.scripted import ScriptedModel

TOKEN = "123456789:AAH-test-secret"
_ORIGINAL = "---\ntype: project\n---\n\n# Alpha\n"
_UPDATED = "---\ntype: project\n---\n\n# Alpha\n\n## Próximos pasos\n"
_SKILLS = Path(__file__).resolve().parents[3] / "skills"


class FakeTranscriber:
    def __init__(self, text: str) -> None:
        self.text = text
        self.paths: list[Path] = []
        self.languages: list[str | None] = []

    def transcribe(self, audio_path: Path, *, language: str | None = None) -> str:
        assert audio_path.is_file()
        self.paths.append(audio_path)
        self.languages.append(language)
        return self.text


class Api:
    def __init__(self, updates: list[dict[str, object]]) -> None:
        self.updates = updates
        self.sent: list[dict[str, object]] = []
        self.answers: list[dict[str, object]] = []
        self.paths: list[str] = []
        self.offsets: list[str | None] = []
        self.file_mode = "ok"

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.paths.append(request.url.path)
        if request.url.path.endswith("/getUpdates"):
            self.offsets.append(request.url.params.get("offset"))
            return httpx.Response(200, json={"ok": True, "result": list(self.updates)})
        if request.url.path.endswith("/getFile"):
            if self.file_mode == "bad-result":
                return httpx.Response(200, json={"ok": True, "result": "nope"})
            if self.file_mode == "dotdot":
                return httpx.Response(
                    200,
                    json={"ok": True, "result": {"file_path": "../x.oga"}},
                )
            if self.file_mode == "slash":
                return httpx.Response(
                    200,
                    json={"ok": True, "result": {"file_path": "a//b.oga"}},
                )
            if self.file_mode == "absolute":
                return httpx.Response(
                    200,
                    json={"ok": True, "result": {"file_path": "/tmp/secret.oga"}},
                )
            return httpx.Response(
                200,
                json={"ok": True, "result": {"file_id": "fid", "file_path": "voice/note.oga"}},
            )
        if "/file/bot" in request.url.path:
            return httpx.Response(200, content=b"OggSfake")
        if request.url.path.endswith("/sendMessage"):
            body = json.loads(request.read().decode("utf-8"))
            self.sent.append({str(key): value for key, value in body.items()})
            return httpx.Response(200, json={"ok": True, "result": {"message_id": len(self.sent)}})
        if request.url.path.endswith("/answerCallbackQuery"):
            body = json.loads(request.read().decode("utf-8"))
            self.answers.append({str(key): value for key, value in body.items()})
            return httpx.Response(200, json={"ok": True, "result": True})
        return httpx.Response(404, text="no")


def test_settings_fail_closed_when_token_or_allowlist_is_empty(tmp_path: Path) -> None:
    with pytest.raises(MessagingConfigError, match="TELEGRAM_BOT_TOKEN") as missing_token:
        load_telegram_settings_from_env(
            cwd=tmp_path,
            base={"TELEGRAM_BOT_TOKEN": "", "TELEGRAM_ALLOWED_USER_IDS": "42"},
        )
    assert TOKEN not in str(missing_token.value)
    with pytest.raises(MessagingConfigError, match="ALLOWED") as missing_ids:
        load_telegram_settings_from_env(
            cwd=tmp_path,
            base={"TELEGRAM_BOT_TOKEN": TOKEN, "TELEGRAM_ALLOWED_USER_IDS": " "},
        )
    assert TOKEN not in str(missing_ids.value)
    with pytest.raises(MessagingConfigError, match="ALLOWED"):
        load_telegram_settings_from_env(
            cwd=tmp_path,
            base={"TELEGRAM_BOT_TOKEN": TOKEN, "TELEGRAM_ALLOWED_USER_IDS": "no"},
        )


def test_outsider_is_ignored_on_text_voice_and_callback(tmp_path: Path) -> None:
    runtime, model = _runtime(tmp_path, ScriptedModel(script=[{"content": "no"}]))
    store = SQLiteInboxStore(tmp_path / ".assistant" / "messaging.sqlite3")
    api = Api(
        [
            _text(1, 99, "hola"),
            _voice(2, 99, duration=3, file_size=20),
            _callback(3, "cb-out", "ap:write-1", 99),
        ]
    )
    bridge, client = _open(tmp_path, runtime, store, api, FakeTranscriber("secreto"))
    try:
        assert bridge.poll_once() == 3
        assert not any(path.endswith("/getFile") or "/file/bot" in path for path in api.paths)
        assert api.sent == []
        assert api.answers == []
        assert model.requests == []
    finally:
        _close(runtime, store, bridge, client)


def test_voice_turn_opens_onboarding_and_the_card_approves_once(tmp_path: Path) -> None:
    note = tmp_path / "vault" / "projects" / "alpha.md"
    note.parent.mkdir(parents=True, exist_ok=True)
    note.write_text(_ORIGINAL, encoding="utf-8")
    model = ScriptedModel(
        script=[
            {"content": '{"action": "side_task"}'},
            {
                "tool_calls": [
                    tool_call(
                        "propose_write",
                        {
                            "task_id": "tg-42",
                            "source_path": "projects/alpha.md",
                            "content": _UPDATED,
                            "summary": "pasos",
                        },
                    )
                ]
            },
            {"content": f"listo {TOKEN}"},
        ]
    )
    runtime, model = _runtime(tmp_path, model)
    runtime.store.set_onboarding_status(OnboardingStatus.INFRA_READY, datetime.now(UTC))
    seen: list[TurnResult] = []
    original = runtime.run_turn

    def spy(request: TurnRequest) -> TurnResult:
        assert request.scopes is None
        assert request.task_id == "tg-42"
        result = original(request)
        seen.append(result)
        return result

    runtime.run_turn = spy  # type: ignore[method-assign]
    store = SQLiteInboxStore(tmp_path / ".assistant" / "messaging.sqlite3")
    voice = FakeTranscriber("Agregá próximos pasos")
    api = Api([_voice(1, 42, duration=4, file_size=120)])
    bridge, client = _open(tmp_path, runtime, store, api, voice)
    try:
        assert bridge.poll_once() == 1
        assert voice.languages == ["es"]
        assert voice.paths[0].suffix == ".oga"
        assert not voice.paths[0].exists()
        assert len(seen) == 1
        assert "ONBOARDING_STATE" not in seen[0].dynamic_block
        assert runtime.store.get_onboarding_state().status is OnboardingStatus.INTERVIEW_IN_PROGRESS
        assert runtime.store.get_onboarding_state().status is OnboardingStatus.INTERVIEW_IN_PROGRESS
        assert runtime.store.get_task("tg-42").title == TELEGRAM_PROVENANCE
        blob = json.dumps(api.sent, ensure_ascii=False)
        assert TOKEN not in blob
        assert "[REDACTED]" in blob
        assert "pasos" in blob
        card = next(item for item in api.sent if "reply_markup" in item)
        markup = card["reply_markup"]
        assert isinstance(markup, dict)
        row = markup["inline_keyboard"]
        assert isinstance(row, list)
        buttons = row[0]
        assert isinstance(buttons, list)
        approve = str(buttons[0]["callback_data"])
        reject = str(buttons[1]["callback_data"])
        assert approve.startswith("ap:")
        assert reject.startswith("rj:")
        assert len(approve.encode("utf-8")) <= 64
        command_id = approve.split(":", 1)[1]
        assert note.read_text(encoding="utf-8") == _ORIGINAL
        api.updates = [_callback(2, "cb-1", approve, 42)]
        assert bridge.poll_once() == 1
        assert api.offsets[-1] == "2"
        assert note.read_text(encoding="utf-8") == _UPDATED
        assert any("Aprobado" in str(item["text"]) and command_id in str(item["text"]) for item in api.sent)
        assert api.answers
        sent_before = len(api.sent)
        api.updates = [_callback(3, "cb-2", approve, 42)]
        assert bridge.poll_once() == 1
        assert any("ya fue usada" in str(item["text"]) for item in api.sent[sent_before:])
        assert note.read_text(encoding="utf-8") == _UPDATED
        assert hashlib.sha256(note.read_bytes()).hexdigest()
    finally:
        _close(runtime, store, bridge, client)


def test_reject_uncertain_and_reconcile(tmp_path: Path) -> None:
    runtime, model = _runtime(tmp_path, ScriptedModel(script=[]))
    queda = tmp_path / "vault" / "projects" / "queda.md"
    corte = tmp_path / "vault" / "projects" / "corte.md"
    queda.parent.mkdir(parents=True, exist_ok=True)
    queda.write_text("queda\n", encoding="utf-8")
    corte.write_text("antes\n", encoding="utf-8")
    runtime.ensure_task("tg-reject", TELEGRAM_PROVENANCE)
    runtime.ensure_task("tg-cut", TELEGRAM_PROVENANCE)
    rejected = runtime.approvals.prepare_write(
        "tg-reject",
        WriteRequest(
            source_path="projects/queda.md",
            content="no\n",
            expected_sha256=hashlib.sha256(queda.read_bytes()).hexdigest(),
        ),
        "no",
    )
    prepared = runtime.approvals.prepare_write(
        "tg-cut",
        WriteRequest(
            source_path="projects/corte.md",
            content="despues\n",
            expected_sha256=hashlib.sha256(corte.read_bytes()).hexdigest(),
        ),
        "corte",
    )

    def boom(request: WriteRequest) -> object:
        del request
        raise OSError("disco lleno")

    runtime.vault.write_note_atomic = boom  # type: ignore[method-assign]
    store = SQLiteInboxStore(tmp_path / ".assistant" / "messaging.sqlite3")
    api = Api(
        [
            _callback(1, "cb-rj", f"rj:{rejected.command_id}", 42),
            _callback(2, "cb-ap", f"ap:{prepared.command_id}", 42),
        ]
    )
    bridge, client = _open(tmp_path, runtime, store, api, None)
    try:
        assert bridge.poll_once() == 2
        blob = json.dumps(api.sent, ensure_ascii=False)
        assert f"Rechazado `{rejected.command_id}`" in blob
        assert "efecto incierto" in blob
        assert f"rc:{prepared.command_id}" in blob
        assert queda.read_text(encoding="utf-8") == "queda\n"
        assert corte.read_text(encoding="utf-8") == "antes\n"
        assert runtime.store.get_mutation(rejected.command_id).status is MutationStatus.REJECTED_NO_EFFECT
        assert runtime.store.get_mutation(prepared.command_id).status is MutationStatus.UNCERTAIN
        assert len(api.answers) == 2
        assert model.requests == []
        api.updates = [_callback(3, "cb-rc", f"rc:{prepared.command_id}", 42)]
        assert bridge.poll_once() == 1
        assert any(
            "Reconciliado" in str(item["text"]) and "REJECTED_NO_EFFECT" in str(item["text"])
            for item in api.sent
        )
        assert runtime.store.get_mutation(prepared.command_id).status is MutationStatus.REJECTED_NO_EFFECT
        assert model.requests == []
    finally:
        _close(runtime, store, bridge, client)


def test_processed_ids_survive_a_restart(tmp_path: Path) -> None:
    runtime, model = _runtime(tmp_path, ScriptedModel(script=[{"content": "eco"}]))
    path = tmp_path / ".assistant" / "messaging.sqlite3"
    store = SQLiteInboxStore(path)
    api = Api([_text(8, 42, "hola")])
    bridge, client = _open(tmp_path, runtime, store, api, None)
    try:
        assert bridge.poll_once() == 1
        assert len(model.requests) == 1
        assert store.get_cursor(ADAPTER) == "9"
    finally:
        bridge.close()
        client.close()
        store.close()

    store = SQLiteInboxStore(path)
    api.updates = [_text(8, 42, "hola")]
    bridge, client = _open(tmp_path, runtime, store, api, None)
    try:
        assert bridge.poll_once() == 0
        assert len(model.requests) == 1
        assert len(api.sent) == 1
        note = tmp_path / "vault" / "projects" / "alpha.md"
        note.parent.mkdir(parents=True, exist_ok=True)
        note.write_text("uno\n", encoding="utf-8")
        runtime.ensure_task("tg-dup", TELEGRAM_PROVENANCE)
        card = runtime.approvals.prepare_write(
            "tg-dup",
            WriteRequest(
                source_path="projects/alpha.md",
                content="dos\n",
                expected_sha256=hashlib.sha256(note.read_bytes()).hexdigest(),
            ),
            "dup",
        )
        api.updates = [_callback(9, "cb-same", f"ap:{card.command_id}", 42)]
        assert bridge.poll_once() == 1
        assert note.read_text(encoding="utf-8") == "dos\n"
        approved = len(api.sent)
        api.updates = [_callback(10, "cb-same", f"ap:{card.command_id}", 42)]
        assert bridge.poll_once() == 0
        assert len(api.sent) == approved
        assert note.read_text(encoding="utf-8") == "dos\n"
    finally:
        _close(runtime, store, bridge, client)


def test_http_error_log_does_not_leak_the_bot_token(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.WARNING)
    runtime, _model = _runtime(tmp_path, ScriptedModel(script=[]))
    store = SQLiteInboxStore(tmp_path / ".assistant" / "messaging.sqlite3")
    seen = {"url": ""}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["url"] = str(request.url)
        raise httpx.ConnectError(str(request.url))

    settings = load_telegram_settings_from_env(
        cwd=tmp_path,
        base={
            "TELEGRAM_BOT_TOKEN": TOKEN,
            "TELEGRAM_ALLOWED_USER_IDS": "42",
            "TELEGRAM_SCOPES": "",
        },
    )
    client = httpx.Client(transport=httpx.MockTransport(handler), base_url="https://api.telegram.org")
    bridge = TelegramBridge(settings, runtime, store, client=client, transcriber=None)
    try:
        with pytest.raises(TelegramBridgeError) as failure:
            bridge.poll_once()
        assert TOKEN in seen["url"]
        assert f"/bot{TOKEN}/getUpdates" in seen["url"]
        assert TOKEN not in str(failure.value)
        assert f"/bot{TOKEN}/" not in str(failure.value)
        assert "/bot[REDACTED]/" in str(failure.value)
        assert failure.value.transient is True
        assert TOKEN not in caplog.text
        assert f"/bot{TOKEN}/" not in caplog.text
        assert "[REDACTED]" in caplog.text
    finally:
        bridge.close()
        client.close()
        store.close()
        runtime.memory.close()
        runtime.store.close()


def test_commands_limits_and_missing_voice_do_not_call_the_model(tmp_path: Path) -> None:
    runtime, model = _runtime(tmp_path, ScriptedModel(script=[{"content": "no debería"}]))
    note = tmp_path / "vault" / "projects" / "suelta.md"
    note.parent.mkdir(parents=True, exist_ok=True)
    note.write_text("sola\n", encoding="utf-8")
    runtime.ensure_task("tg-card", TELEGRAM_PROVENANCE)
    card = runtime.approvals.prepare_write(
        "tg-card",
        WriteRequest(
            source_path="projects/suelta.md",
            content="otra\n",
            expected_sha256=hashlib.sha256(note.read_bytes()).hexdigest(),
        ),
        "lista",
    )
    store = SQLiteInboxStore(tmp_path / ".assistant" / "messaging.sqlite3")
    api = Api(
        [
            _text(1, 42, "/start"),
            _text(2, 42, "/help@okf_bot"),
            _text(3, 42, "/sync"),
            _text(4, 42, "/audit"),
            _text(5, 42, "/cards"),
            _voice(6, 42, duration=999, file_size=10),
            _voice(7, 42, duration=2, file_size=10),
            _audio(8, 42),
        ]
    )

    class Empty:
        def transcribe(self, audio_path: Path, *, language: str | None = None) -> str:
            del audio_path, language
            return "   "

    class Unavailable:
        def transcribe(self, audio_path: Path, *, language: str | None = None) -> str:
            del audio_path, language
            raise VoiceUnavailableError("sin extra")

    bridge, client = _open(tmp_path, runtime, store, api, None)
    try:
        assert bridge.poll_once() == 8
        assert model.requests == []
        blob = "\n".join(str(item["text"]) for item in api.sent)
        assert "Asistente OKF" in blob
        assert "Sync " in blob
        assert "suelta.md" in blob
        assert card.command_id in blob
        assert "supera el límite" in blob
        assert "uv sync --extra voice" in blob
        assert not any(path.endswith("/getFile") for path in api.paths)

        api.paths.clear()
        api.sent.clear()
        api.updates = [_voice(9, 42, duration=2, file_size=10), _audio(10, 42)]
        bridge = TelegramBridge(
            _settings(tmp_path),
            runtime,
            store,
            client=client,
            transcriber=Empty(),
        )
        assert bridge.poll_once() == 2
        assert model.requests == []
        assert any(path.endswith("/getFile") for path in api.paths)
        assert any("No pude sacar texto" in str(item["text"]) for item in api.sent)

        api.updates = [_voice(11, 42, duration=2, file_size=10)]
        bridge = TelegramBridge(
            _settings(tmp_path),
            runtime,
            store,
            client=client,
            transcriber=Unavailable(),
        )
        assert bridge.poll_once() == 1
        assert model.requests == []
        assert any("uv sync --extra voice" in str(item["text"]) for item in api.sent)
    finally:
        _close(runtime, store, bridge, client)


def test_onboarding_opening_is_sent_once_and_not_repeated_after_an_error(
    tmp_path: Path,
) -> None:
    runtime, _model = _runtime(
        tmp_path,
        ScriptedModel(
            script=[
                {
                    "content": (
                        '{"action":"propose","areas":[{"label":"Trabajo","tags":["casa"]}],'
                        '"relations":[]}'
                    )
                }
            ]
        ),
    )
    runtime.store.set_onboarding_status(OnboardingStatus.INFRA_READY, datetime.now(UTC))
    store = SQLiteInboxStore(tmp_path / ".assistant" / "messaging.sqlite3")
    api = Api([_text(1, 42, "trabajo y casa")])
    bridge, client = _open(tmp_path, runtime, store, api, None)
    try:
        assert bridge.send_onboarding_opening() == 1
        assert (
            runtime.store.get_onboarding_state().status is OnboardingStatus.INTERVIEW_IN_PROGRESS
        )
        assert "espacio de trabajo" in str(api.sent[0]["text"])
        assert bridge.send_onboarding_opening() == 0
        assert len(api.sent) == 1
        assert bridge.poll_once() == 1
        answer = str(api.sent[-1]["text"])
        assert "📂 Trabajo" in answer
        assert "#casa" in answer
        state = runtime.store.get_onboarding_state()
        assert state.draft.areas[0].id == "trabajo"
        assert state.draft.areas[0].tags == ("casa",)
    finally:
        _close(runtime, store, bridge, client)


def test_a_voice_decode_error_does_not_kill_the_poll(tmp_path: Path) -> None:
    runtime, model = _runtime(tmp_path, ScriptedModel(script=[]))
    store = SQLiteInboxStore(tmp_path / ".assistant" / "messaging.sqlite3")
    api = Api([_voice(1, 42, duration=2, file_size=10)])

    class Broken:
        def transcribe(self, audio_path: Path, *, language: str | None = None) -> str:
            del audio_path, language
            raise TypeError("metadata_errors")

    bridge, client = _open(tmp_path, runtime, store, api, Broken())
    try:
        assert bridge.poll_once() == 1
        assert model.requests == []
        assert any("No pude transcribir" in str(item["text"]) for item in api.sent)
    finally:
        _close(runtime, store, bridge, client)


def test_optimistic_conflict_is_a_clean_notice(tmp_path: Path) -> None:
    runtime, _model = _runtime(tmp_path, ScriptedModel(script=[]))
    note = tmp_path / "vault" / "projects" / "alpha.md"
    note.parent.mkdir(parents=True, exist_ok=True)
    note.write_text("viejo\n", encoding="utf-8")
    runtime.ensure_task("tg-conflict", TELEGRAM_PROVENANCE)
    card = runtime.approvals.prepare_write(
        "tg-conflict",
        WriteRequest(
            source_path="projects/alpha.md",
            content="nuevo\n",
            expected_sha256=hashlib.sha256(note.read_bytes()).hexdigest(),
        ),
        "cambio",
    )
    note.write_text("cambió en el medio\n", encoding="utf-8")
    store = SQLiteInboxStore(tmp_path / ".assistant" / "messaging.sqlite3")
    api = Api([_callback(1, "cb-conflict", f"ap:{card.command_id}", 42)])
    bridge, client = _open(tmp_path, runtime, store, api, None)
    try:
        assert bridge.poll_once() == 1
        assert any("Conflicto optimista" in str(item["text"]) for item in api.sent)
        assert note.read_text(encoding="utf-8") == "cambió en el medio\n"
        assert runtime.store.get_mutation(card.command_id).status is MutationStatus.REJECTED_NO_EFFECT
    finally:
        _close(runtime, store, bridge, client)


def test_odd_updates_http_errors_and_owned_client_stay_closed(tmp_path: Path) -> None:
    runtime, _model = _runtime(tmp_path, ScriptedModel(script=[{"content": "ok"}]))
    store = SQLiteInboxStore(tmp_path / ".assistant" / "messaging.sqlite3")
    owned = TelegramBridge(_settings(tmp_path), runtime, store)
    owned.close()
    store.set_cursor(ADAPTER, "nope")

    class Broken:
        def transcribe(self, audio_path: Path, *, language: str | None = None) -> str:
            del audio_path, language
            raise VoiceTranscriptionError(f"ruido {TOKEN}")

    api = Api([])
    bridge, client = _open(tmp_path, runtime, store, api, Broken())
    note = tmp_path / "vault" / "projects" / "queda.md"
    original_approve = runtime.approve_card
    try:
        api.updates = [
            {"update_id": "no"},
            {"update_id": 1, "message": "no es un objeto"},
            {"update_id": 2, "message": {"chat": {"id": 42}, "text": "sin from"}},
            {"update_id": 3, "message": {"from": {"id": "42"}, "chat": {"id": 42}, "text": "id"}},
            {"update_id": 4, "message": {"from": {"id": 42}, "text": "sin chat"}},
            {
                "update_id": 5,
                "message": {"from": {"id": 42}, "chat": {"id": "42"}, "text": "chat"},
            },
            {"update_id": 6, "message": {"from": {"id": 42}, "chat": {"id": 42}, "text": "   "}},
            {"update_id": 7, "message": {"from": {"id": 42}, "chat": {"id": 42}, "text": "/nope"}},
            {"update_id": 8, "message": {"from": {"id": 42}, "chat": {"id": 42}, "text": "/audit"}},
            {"update_id": 9, "message": {"from": {"id": 42}, "chat": {"id": 42}, "text": "/cards"}},
            {
                "update_id": 10,
                "message": {
                    "from": {"id": 42},
                    "chat": {"id": 42},
                    "voice": {"file_id": "   ", "duration": 1, "file_size": "10"},
                },
            },
        ]
        assert bridge.poll_once() == 10
        assert api.offsets[-1] is None
        blob = "\n".join(str(item["text"]) for item in api.sent)
        assert "ok" in blob
        assert "No hay notas sueltas." in blob
        assert "ninguna" in blob
        assert "No pude leer ese audio." in blob
        store.set_cursor(ADAPTER, "-3")
        note.parent.mkdir(parents=True, exist_ok=True)
        note.write_text("queda\n", encoding="utf-8")
        runtime.ensure_task("tg-edge", TELEGRAM_PROVENANCE)
        fresh = runtime.approvals.prepare_write(
            "tg-edge",
            WriteRequest(
                source_path="projects/queda.md",
                content="nueva\n",
                expected_sha256=hashlib.sha256(note.read_bytes()).hexdigest(),
            ),
            "edge",
        )
        runtime.ensure_task("tg-expire", TELEGRAM_PROVENANCE)
        expired = runtime.approvals.prepare_write(
            "tg-expire",
            WriteRequest(
                source_path="projects/queda.md",
                content="otra\n",
                expected_sha256=hashlib.sha256(note.read_bytes()).hexdigest(),
            ),
            "vence",
        )
        api.updates = [
            _callback(20, "cb-rc", f"rc:{fresh.command_id}", 42),
            _callback(21, "cb-space", "ap:con espacio", 42),
            _callback(22, "cb-long", f"ap:{'a' * 70}", 42),
            {"update_id": 23, "callback_query": {"from": {"id": 42}, "data": "nope"}},
            _voice(24, 42, duration=1, file_size=8),
        ]
        assert bridge.poll_once() == 5
        assert api.offsets[-1] is None
        noticed = "\n".join(str(item["text"]) for item in api.sent)
        assert "no está para reconciliar" in noticed
        assert "No entendí ese botón." in noticed
        assert TOKEN not in noticed
        assert "ruido" in noticed
        assert "[REDACTED]" in noticed

        def fail_write(request: WriteRequest) -> object:
            del request
            raise OSError("disco")

        runtime.vault.write_note_atomic = fail_write  # type: ignore[method-assign]
        api.sent.clear()
        api.updates = [
            _callback(30, "cb-uncertain", f"ap:{fresh.command_id}", 42),
            _text(31, 42, "/cards"),
        ]
        assert bridge.poll_once() == 2
        listed = "\n".join(str(item["text"]) for item in api.sent)
        assert "efecto incierto" in listed
        assert "UNCERTAIN" in listed
        runtime.approvals._clock = lambda: datetime(2099, 1, 1, tzinfo=UTC)
        api.updates = [_callback(32, "cb-old", f"ap:{expired.command_id}", 42)]
        assert bridge.poll_once() == 1
        assert any("vencida" in str(item["text"]) for item in api.sent)
        api.updates = [_callback(43, "cb-rj-old", f"rj:{expired.command_id}", 42)]
        assert bridge.poll_once() == 1
        assert any("ya fue usada" in str(item["text"]) for item in api.sent)

        def missing(command_id: str, actor: str, now: object = None) -> object:
            del command_id, actor, now
            raise ApprovalError("y" * 300)

        runtime.approve_card = missing  # type: ignore[method-assign]
        api.answers.clear()
        api.updates = [_callback(33, "cb-long-text", "ap:cualquiera", 42)]
        assert bridge.poll_once() == 1
        assert api.answers
        assert str(api.answers[-1]["text"]).endswith("…")
        assert len(str(api.answers[-1]["text"])) <= 180

        def memory_boom(command_id: str, actor: str, now: object = None) -> object:
            del command_id, actor, now
            raise MemoryError(f"ledger {TOKEN}")

        runtime.approve_card = memory_boom  # type: ignore[method-assign]
        api.sent.clear()
        api.updates = [_callback(34, "cb-mem", "ap:cualquiera", 42)]
        assert bridge.poll_once() == 1
        assert TOKEN not in json.dumps(api.sent)
        assert "ledger" in json.dumps(api.sent)

        def sync_boom() -> object:
            raise MemoryError(f"sync {TOKEN}")

        runtime.sync_vault = sync_boom  # type: ignore[method-assign]
        api.updates = [_text(35, 42, "/sync")]
        assert bridge.poll_once() == 1
        assert TOKEN not in json.dumps(api.sent)

        api.file_mode = "bad-result"
        api.updates = [_voice(36, 42, duration=1, file_size=8)]
        with pytest.raises(TelegramBridgeError, match="getFile"):
            bridge.poll_once()
        api.file_mode = "dotdot"
        api.updates = [_voice(37, 42, duration=1, file_size=8)]
        with pytest.raises(TelegramBridgeError, match="file_path"):
            bridge.poll_once()
        api.file_mode = "slash"
        api.updates = [_voice(38, 42, duration=1, file_size=8)]
        with pytest.raises(TelegramBridgeError, match="file_path"):
            bridge.poll_once()
        api.file_mode = "absolute"
        api.updates = [_voice(39, 42, duration=1, file_size=8)]
        with pytest.raises(TelegramBridgeError, match="file_path"):
            bridge.poll_once()
        runtime.approve_card = original_approve  # type: ignore[method-assign]
        api.sent.clear()
        api.updates = [
            _callback(40, "cb-miss-ap", "ap:no-existe", 42),
            _callback(41, "cb-miss-rj", "rj:no-existe", 42),
            _callback(42, "cb-miss-rc", "rc:no-existe", 42),
        ]
        assert bridge.poll_once() == 3
        found = [str(item["text"]) for item in api.sent]
        assert found.count("No encontré esa tarjeta.") == 3
    finally:
        _close(runtime, store, bridge, client)

    _http_statuses(tmp_path, runtime)


def _http_statuses(tmp_path: Path, runtime: AssistantRuntime) -> None:
    cases: tuple[tuple[httpx.Response, bool, str], ...] = (
        (httpx.Response(500, text=f"up {TOKEN}"), True, "500"),
        (httpx.Response(404, text=f"no {TOKEN}"), False, "404"),
        (httpx.Response(200, text=f"not-json {TOKEN}"), False, ""),
        (httpx.Response(200, json={"ok": False, "description": f"fallo {TOKEN}"}), False, "fallo"),
        (httpx.Response(200, json=[]), False, "inesperada"),
        (httpx.Response(200, json={"ok": True, "result": {"no": 1}}), False, "inesperada"),
    )
    for response, transient, snippet in cases:
        store = SQLiteInboxStore(tmp_path / ".assistant" / "messaging-http.sqlite3")

        def handler(request: httpx.Request, response: httpx.Response = response) -> httpx.Response:
            del request
            return response

        client = httpx.Client(
            transport=httpx.MockTransport(handler),
            base_url="https://api.telegram.org",
        )
        bridge = TelegramBridge(_settings(tmp_path), runtime, store, client=client)
        try:
            with pytest.raises(TelegramBridgeError) as failure:
                bridge.poll_once()
            assert TOKEN not in str(failure.value)
            assert f"/bot{TOKEN}/" not in str(failure.value)
            assert failure.value.transient is transient
            if snippet:
                assert snippet in str(failure.value)
        finally:
            bridge.close()
            client.close()
            store.close()


def _runtime(tmp_path: Path, model: ScriptedModel) -> tuple[AssistantRuntime, ScriptedModel]:
    root = tmp_path / "vault"
    root.mkdir(parents=True, exist_ok=True)
    (root / "projects").mkdir(exist_ok=True)
    assistant = tmp_path / ".assistant"
    repository = VaultRepository(root, assistant)
    memory = MemoryEngine.open(assistant / "memory.sqlite3", repository)
    state = SQLiteRuntimeStore(assistant / "runtime.sqlite3")
    runtime = AssistantRuntime(
        vault=repository,
        memory=memory,
        store=state,
        skills=SkillsLoader(_SKILLS),
        model=model,
        session_id="telegram-bridge",
    )
    return runtime, model


def _settings(tmp_path: Path) -> TelegramBridgeSettings:
    return load_telegram_settings_from_env(
        cwd=tmp_path,
        base={
            "TELEGRAM_BOT_TOKEN": TOKEN,
            "TELEGRAM_ALLOWED_USER_IDS": "42",
            "TELEGRAM_SCOPES": "",
        },
    )


def _open(
    tmp_path: Path,
    runtime: AssistantRuntime,
    store: SQLiteInboxStore,
    api: Api,
    transcriber: object,
) -> tuple[TelegramBridge, httpx.Client]:
    client = httpx.Client(
        transport=httpx.MockTransport(api.handler),
        base_url="https://api.telegram.org",
    )
    settings = load_telegram_settings_from_env(
        cwd=tmp_path,
        base={
            "TELEGRAM_BOT_TOKEN": TOKEN,
            "TELEGRAM_ALLOWED_USER_IDS": "42",
            "TELEGRAM_SCOPES": "",
        },
    )
    bridge = TelegramBridge(
        settings,
        runtime,
        store,
        client=client,
        transcriber=transcriber,  # type: ignore[arg-type]
    )
    return bridge, client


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


def _voice(update_id: int, user_id: int, *, duration: int, file_size: int) -> dict[str, object]:
    return {
        "update_id": update_id,
        "message": {
            "message_id": update_id,
            "from": {"id": user_id},
            "chat": {"id": user_id},
            "voice": {
                "file_id": f"voice-{update_id}",
                "duration": duration,
                "file_size": file_size,
            },
        },
    }


def _audio(update_id: int, user_id: int) -> dict[str, object]:
    return {
        "update_id": update_id,
        "message": {
            "message_id": update_id,
            "from": {"id": user_id},
            "chat": {"id": user_id},
            "audio": {"file_id": f"audio-{update_id}", "duration": 2, "file_size": 10},
        },
    }


def _callback(update_id: int, callback_id: str, data: str, user_id: int) -> dict[str, object]:
    return {
        "update_id": update_id,
        "callback_query": {
            "id": callback_id,
            "from": {"id": user_id},
            "data": data,
            "message": {
                "message_id": update_id,
                "chat": {"id": user_id},
                "text": "tarjeta",
            },
        },
    }


def test_handshake_reports_and_clears_an_active_webhook(tmp_path: Path) -> None:
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.path.split("/")[-1])
        if request.url.path.endswith("/getMe"):
            return httpx.Response(200, json={"ok": True, "result": {"id": 7, "username": "okf_bot"}})
        if request.url.path.endswith("/getWebhookInfo"):
            return httpx.Response(200, json={"ok": True, "result": {"url": "https://example.test/hook"}})
        if request.url.path.endswith("/deleteWebhook"):
            body = json.loads(request.content.decode("utf-8"))
            assert body == {"drop_pending_updates": False}
            return httpx.Response(200, json={"ok": True, "result": True})
        return httpx.Response(404, text=TOKEN)

    store = SQLiteInboxStore(tmp_path / "messaging.sqlite3")
    client = httpx.Client(transport=httpx.MockTransport(handler), base_url="https://api.telegram.org")
    try:
        blocked = run_telegram_handshake(
            token=TOKEN,
            store=store,
            client=client,
            roundtrip=False,
        )
        assert blocked.ok is False
        assert blocked.webhook_url == "https://example.test/hook"
        assert "deleteWebhook" not in calls
        cleared = run_telegram_handshake(
            token=TOKEN,
            store=store,
            client=client,
            clear_webhook=True,
            roundtrip=False,
        )
        assert cleared.ok is True
        assert cleared.webhook_cleared is True
        assert cleared.bot_username == "okf_bot"
        assert "deleteWebhook" in calls
        assert TOKEN not in "".join(calls)
    finally:
        client.close()
        store.close()


def test_handshake_roundtrip_confirms_and_does_not_replay(tmp_path: Path) -> None:
    sent: list[dict[str, object]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/getMe"):
            return httpx.Response(200, json={"ok": True, "result": {"id": 7, "username": "okf_bot"}})
        if request.url.path.endswith("/getWebhookInfo"):
            return httpx.Response(200, json={"ok": True, "result": {"url": ""}})
        if request.url.path.endswith("/getUpdates"):
            if request.url.params.get("offset"):
                return httpx.Response(200, json={"ok": True, "result": []})
            return httpx.Response(200, json={"ok": True, "result": [_text(4, 42, "hola")]})
        if request.url.path.endswith("/sendMessage"):
            body = json.loads(request.content.decode("utf-8"))
            sent.append({str(key): value for key, value in body.items()})
            return httpx.Response(200, json={"ok": True, "result": {"message_id": 1}})
        return httpx.Response(404, text="no")

    runtime, _model = _runtime(tmp_path, ScriptedModel(script=[{"content": "no"}]))
    store = SQLiteInboxStore(tmp_path / ".assistant" / "messaging.sqlite3")
    client = httpx.Client(transport=httpx.MockTransport(handler), base_url="https://api.telegram.org")
    try:
        report = run_telegram_handshake(
            token=TOKEN,
            store=store,
            client=client,
            expected_user_ids=(),
            timeout_seconds=1,
        )
        assert report.ok is True
        assert report.detected_user_id == 42
        assert report.chat_id == 42
        assert sent == [{"chat_id": 42, "text": CONFIRMATION_TEXT}]
        assert store.get_cursor(ADAPTER) == "5"
        assert store.is_processed(ADAPTER, "update:4")
        bridge = TelegramBridge(
            load_telegram_settings_from_env(
                cwd=tmp_path,
                base={"TELEGRAM_BOT_TOKEN": TOKEN, "TELEGRAM_ALLOWED_USER_IDS": "42"},
            ),
            runtime,
            store,
            client=client,
            transcriber=None,
        )
        assert bridge.poll_once() == 0
        assert sent == [{"chat_id": 42, "text": CONFIRMATION_TEXT}]
        assert TOKEN not in json.dumps(sent)
    finally:
        client.close()
        store.close()
        runtime.memory.close()
        runtime.store.close()


def test_outsider_logs_a_warning_without_the_token(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.WARNING)
    runtime, _model = _runtime(tmp_path, ScriptedModel(script=[]))
    store = SQLiteInboxStore(tmp_path / ".assistant" / "messaging.sqlite3")
    api = Api([_text(1, 99, f"hola {TOKEN}")])
    bridge, client = _open(tmp_path, runtime, store, api, None)
    try:
        assert bridge.poll_once() == 1
    finally:
        _close(runtime, store, bridge, client)
    assert "ignorado message user_id=99" in caplog.text
    assert TOKEN not in caplog.text
    assert f"/bot{TOKEN}/" not in caplog.text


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
