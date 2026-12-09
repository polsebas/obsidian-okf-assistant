"""M4-T2: paneles puros sobre un Console grabado."""

from __future__ import annotations

from rich.console import Console

from obsidian_okf_assistant.agent.models import (
    ApprovalCard,
    MutationRecord,
    MutationStatus,
    RiskClass,
)
from obsidian_okf_assistant.channels.cli.render import (
    render_card,
    render_cards,
    render_error,
    render_skills,
    render_sync,
    render_unlinked,
)
from obsidian_okf_assistant.memory.models import SyncReport


def _console() -> Console:
    return Console(record=True, no_color=True, width=100)


def test_card_panel_keeps_the_diff_and_the_commands() -> None:
    console = _console()
    card = ApprovalCard(
        command_id="write-1",
        approved_payload_hash="abc",
        expected_sha256=None,
        unified_diff="--- a/nota.md\n+++ b/nota.md\n+hola\n",
        created_at="2026-12-09T15:00:00+00:00",
        expires_at="2026-12-10T15:00:00+00:00",
    )
    render_card(console, card, actor="cli-user")
    text = console.export_text()
    assert "write-1" in text
    assert "+hola" in text
    assert "assistant cards approve write-1 --actor cli-user" in text
    assert "assistant cards reject write-1 --actor cli-user" in text


def test_lists_sync_skills_and_redacted_errors() -> None:
    console = _console()
    render_cards(
        console,
        (
            ApprovalCard(
                command_id="pend-1",
                approved_payload_hash="abc",
                expected_sha256=None,
                unified_diff="diff",
                created_at="2026-12-09T15:00:00+00:00",
                expires_at="2026-12-10T15:00:00+00:00",
            ),
        ),
        (
            MutationRecord(
                command_id="unc-1",
                task_id="tarea",
                source_path="projects/nota.md",
                status=MutationStatus.UNCERTAIN,
                risk=RiskClass.HIGH,
                created_at="2026-12-09T15:00:00+00:00",
                updated_at="2026-12-09T15:00:00+00:00",
            ),
        ),
    )
    render_sync(console, SyncReport(added=1, updated=0, deleted=2))
    render_sync(console, SyncReport())
    render_unlinked(console, ())
    render_unlinked(console, ("Inbox/suelta.md",))
    render_skills(console, "")
    render_skills(console, "- vault-inbox-capture: captura")
    try:
        raise RuntimeError("token=super-secret-value")
    except RuntimeError as exc:
        render_error(console, exc, debug=False)
    quiet = console.export_text()
    assert "Pendientes" in quiet
    assert "Reconciliación" in quiet
    assert "unc-1" in quiet
    assert "Sync: +1 ~0 -2" in quiet
    assert quiet.count("Sync:") == 1
    assert "No hay notas sueltas." in quiet
    assert "Inbox/suelta.md" in quiet
    assert "No hay skills." in quiet
    assert "vault-inbox-capture" in quiet
    assert "Traceback" not in quiet
    assert "super-secret-value" not in quiet
    assert "[REDACTED]" in quiet

    debug = _console()
    try:
        raise RuntimeError("falló")
    except RuntimeError as exc:
        render_error(debug, exc, debug=True)
    assert "Traceback" in debug.export_text()
