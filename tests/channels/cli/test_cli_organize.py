"""assistant organize. Sin red."""

from __future__ import annotations

import json
from pathlib import Path

from rich.console import Console

from obsidian_okf_assistant.channels.cli.app import main
from tests.channels.cli.harness import SKILLS, open_runtime
from tests.channels.cli.scripted import ScriptedModel

SCHEMA = "---\ntype: index\ntags: [desarrollo]\n---\n\n## Trabajo\n\n#desarrollo\n\n[[Trabajo/_index]]\n"


def test_dry_run_prints_the_plan_without_cards(tmp_path: Path) -> None:
    env = _env(tmp_path)
    inbox = tmp_path / "vault" / "Inbox"
    inbox.mkdir()
    (inbox / "suelta.md").write_text("---\ntype: note\n---\n\nMOVER-ESTA\n", encoding="utf-8")
    (inbox / "duda.md").write_text("---\ntype: note\n---\n\nDUDOSA\n", encoding="utf-8")
    holder: dict[str, object] = {}
    screen = Console(record=True, no_color=True, width=100)
    code = main(
        ["organize", "--dry-run", "--limit", "10"],
        console=screen,
        cwd=tmp_path,
        environ=env,
        runtime_factory=_factory(holder),
    )
    try:
        assert code == 0
        text = screen.export_text()
        assert "move Inbox/suelta.md -> Trabajo/Notas/mover.md" in text
        assert "queda en Inbox/: Inbox/duda.md" in text
        assert "ApprovalCard" not in text
        runtime = holder["runtime"]
        assert runtime.list_pending_cards() == ()  # type: ignore[attr-defined]
    finally:
        _close(holder)


def test_organize_renders_one_card_per_actionable_note(tmp_path: Path) -> None:
    env = _env(tmp_path)
    inbox = tmp_path / "vault" / "Inbox"
    inbox.mkdir()
    (inbox / "suelta.md").write_text("---\ntype: note\n---\n\nMOVER-ESTA\n", encoding="utf-8")
    holder: dict[str, object] = {}
    screen = Console(record=True, no_color=True, width=120)
    code = main(
        ["organize"],
        console=screen,
        cwd=tmp_path,
        environ=env,
        runtime_factory=_factory(holder),
    )
    try:
        assert code == 0
        text = screen.export_text()
        assert "ApprovalCard" in text
        assert "assistant cards approve" in text
        runtime = holder["runtime"]
        assert len(runtime.list_pending_cards()) == 1  # type: ignore[attr-defined]
    finally:
        _close(holder)


def _env(tmp_path: Path) -> dict[str, str]:
    vault = tmp_path / "vault"
    vault.mkdir()
    meta = vault / "_meta"
    meta.mkdir()
    (meta / "schema.md").write_text(SCHEMA, encoding="utf-8")
    return {
        "OKF_VAULT_ROOT": str(vault),
        "ASSISTANT_DATA_DIR": str(tmp_path / ".assistant"),
        "OKF_SKILLS_ROOT": str(SKILLS),
    }


def _factory(holder: dict[str, object]):
    def factory(settings, args):  # type: ignore[no-untyped-def]
        runtime = open_runtime(settings, args, ScriptedModel(script=[]))
        runtime.orchestrator.classify_fn = _script
        holder["runtime"] = runtime
        return runtime

    return factory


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
            "related_concepts": [],
            "confidence": "low",
            "body": "dejar",
        }
    return json.dumps(payload)


def _close(holder: dict[str, object]) -> None:
    runtime = holder.get("runtime")
    if runtime is None:
        return
    runtime.memory.close()  # type: ignore[attr-defined]
    runtime.store.close()  # type: ignore[attr-defined]
