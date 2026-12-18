"""/organize en Telegram. Sin red."""

from __future__ import annotations

import json
from pathlib import Path

import httpx

from obsidian_okf_assistant.agent.runtime import AssistantRuntime
from obsidian_okf_assistant.agent.skills_loader import SkillsLoader
from obsidian_okf_assistant.agent.state_store import SQLiteRuntimeStore
from obsidian_okf_assistant.channels.messaging.config import load_telegram_settings_from_env
from obsidian_okf_assistant.channels.messaging.inbox_store import SQLiteInboxStore
from obsidian_okf_assistant.channels.messaging.telegram import TelegramBridge
from obsidian_okf_assistant.memory.engine import MemoryEngine
from obsidian_okf_assistant.vault.repository import VaultRepository
from tests.channels.cli.scripted import ScriptedModel

TOKEN = "123456789:AAH-test-secret"
SKILLS = Path(__file__).resolve().parents[3] / "skills"
SCHEMA = "---\ntype: index\ntags: [desarrollo]\n---\n\n## Trabajo\n\n#desarrollo\n\n[[Trabajo/_index]]\n"


def test_empty_inbox_does_not_open_a_card(tmp_path: Path) -> None:
    runtime = _runtime(tmp_path)
    store = SQLiteInboxStore(tmp_path / ".assistant" / "messaging.sqlite3")
    api = _Api([_text(1, 42, "/organize")])
    bridge, client = _bridge(tmp_path, runtime, store, api)
    try:
        assert bridge.poll_once() == 1
        assert api.sent[0]["text"] == "Inbox está vacío, no hay notas para ordenar."
        assert "reply_markup" not in api.sent[0]
    finally:
        _close(runtime, store, bridge, client)


def test_organize_sends_one_card_per_actionable_note(tmp_path: Path) -> None:
    runtime = _runtime(tmp_path)
    inbox = tmp_path / "vault" / "Inbox"
    inbox.mkdir()
    (inbox / "mover.md").write_text("---\ntype: note\n---\n\nMOVER-ESTA\n", encoding="utf-8")
    (inbox / "duda.md").write_text("---\ntype: note\n---\n\nDUDOSA\n", encoding="utf-8")
    store = SQLiteInboxStore(tmp_path / ".assistant" / "messaging.sqlite3")
    api = _Api([_text(1, 42, "/organize")])
    bridge, client = _bridge(tmp_path, runtime, store, api)
    try:
        assert bridge.poll_once() == 1
        texts = [str(item.get("text", "")) for item in api.sent]
        assert any("Inbox/mover.md" in text and "Trabajo/Notas/mover.md" in text for text in texts)
        assert any("baja confianza" in text and "Inbox/duda.md" in text for text in texts)
        cards = [item for item in api.sent if "reply_markup" in item]
        assert len(cards) == 1
        keyboard = cards[0]["reply_markup"]
        assert isinstance(keyboard, dict)
        buttons = keyboard["inline_keyboard"][0]
        assert buttons[0]["callback_data"].startswith("ap:")
        assert buttons[1]["callback_data"].startswith("rj:")
    finally:
        _close(runtime, store, bridge, client)


class _Api:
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
        return httpx.Response(404, text="no")


def _runtime(tmp_path: Path) -> AssistantRuntime:
    vault = tmp_path / "vault"
    vault.mkdir()
    meta = vault / "_meta"
    meta.mkdir()
    (meta / "schema.md").write_text(SCHEMA, encoding="utf-8")
    assistant = tmp_path / ".assistant"
    repository = VaultRepository(vault, assistant)
    runtime = AssistantRuntime(
        vault=repository,
        memory=MemoryEngine.open(assistant / "memory.sqlite3", repository),
        store=SQLiteRuntimeStore(assistant / "runtime.sqlite3"),
        skills=SkillsLoader(SKILLS),
        model=ScriptedModel(script=[]),
        timezone_name="UTC",
    )
    runtime.orchestrator.classify_fn = _script
    return runtime


def _script(prompt: str) -> str:
    if "MOVER-ESTA" in prompt:
        payload = {
            "action": "create",
            "area_id": "trabajo",
            "note_type": "note",
            "title": "Mover",
            "tags": ["desarrollo"],
            "related_concepts": [],
            "confidence": "high",
            "body": "al área",
        }
    else:
        payload = {
            "action": "create",
            "area_id": "trabajo",
            "note_type": "note",
            "title": "Duda",
            "tags": [],
            "confidence": "low",
            "body": "dejar",
        }
    return json.dumps(payload)


def _bridge(
    tmp_path: Path,
    runtime: AssistantRuntime,
    store: SQLiteInboxStore,
    api: _Api,
) -> tuple[TelegramBridge, httpx.Client]:
    settings = load_telegram_settings_from_env(
        cwd=tmp_path,
        base={
            "TELEGRAM_BOT_TOKEN": TOKEN,
            "TELEGRAM_ALLOWED_USER_IDS": "42",
            "TELEGRAM_SCOPES": "",
        },
    )
    client = httpx.Client(transport=httpx.MockTransport(api.handler), base_url="https://api.telegram.org")
    bridge = TelegramBridge(settings, runtime, store, client=client, transcriber=None)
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
