"""El agente no borra frontmatter ni crea notas nuevas sin él."""

from __future__ import annotations

import json
from pathlib import Path

from obsidian_okf_assistant.agent.tools import build_agent_tools
from tests.agent.test_tool_feedback import _close, _runtime
from tests.channels.cli.scripted import ScriptedModel

_ALPHA = "---\ntype: project\n---\n\n# Alpha\n\nProyecto alpha.\n"
_KEPT = "---\ntype: project\n---\n\n# Alpha\n\nProyecto alpha.\n\n## Próximos pasos\n"
_BARE = "Una idea suelta.\n"
_NEW = "---\ntype: note\n---\n\nProbar el plugin hoy.\n"


def test_read_note_returns_the_raw_frontmatter(tmp_path: Path) -> None:
    runtime = _runtime(tmp_path, ScriptedModel(script=[]))
    try:
        alpha = tmp_path / "vault" / "projects" / "alpha.md"
        alpha.parent.mkdir(parents=True)
        alpha.write_text(_ALPHA, encoding="utf-8")
        tools = {tool.__name__: tool for tool in build_agent_tools(runtime.gateway)}
        text = tools["read_note"]("projects/alpha.md")
        assert "source_path: projects/alpha.md" in text
        assert "concept_id: projects/alpha" in text
        assert "---\ntype: project\n---" in text
        assert "# Alpha" in text
    finally:
        _close(runtime)


def test_propose_write_keeps_existing_frontmatter_and_allows_bare_notes(tmp_path: Path) -> None:
    runtime = _runtime(tmp_path, ScriptedModel(script=[]))
    try:
        alpha = tmp_path / "vault" / "projects" / "alpha.md"
        alpha.parent.mkdir(parents=True)
        alpha.write_text(_ALPHA, encoding="utf-8")
        idea = tmp_path / "vault" / "Inbox" / "idea-rapida.md"
        idea.parent.mkdir(parents=True)
        idea.write_text(_BARE, encoding="utf-8")
        tools = {tool.__name__: tool for tool in runtime.tools}
        rejected = json.loads(
            tools["propose_write"]("tarea", "projects/alpha.md", "# Alpha\n\nsin frontmatter\n", "editar")
        )
        assert rejected["ok"] is False
        assert rejected["error_code"] == "VALIDATION_ERROR"
        assert "preservarlo completo" in rejected["hint"]
        assert runtime.list_pending_cards() == ()
        assert alpha.read_text(encoding="utf-8") == _ALPHA
        prepared = tools["propose_write"]("tarea", "projects/alpha.md", _KEPT, "editar")
        assert prepared.startswith("PREPARED ")
        inherited = tools["propose_write"](
            "tarea",
            "Inbox/idea-rapida.md",
            "Una idea suelta.\n\nSiguiente paso.\n",
            "editar",
        )
        assert inherited.startswith("PREPARED ")
    finally:
        _close(runtime)


def test_create_inbox_note_requires_frontmatter(tmp_path: Path) -> None:
    runtime = _runtime(tmp_path, ScriptedModel(script=[]))
    try:
        create = next(tool for tool in runtime.tools if tool.__name__ == "create_inbox_note")
        rejected = json.loads(create("Inbox/mi-idea.md", "Probar el plugin hoy.\n"))
        assert rejected["ok"] is False
        assert rejected["error_code"] == "VALIDATION_ERROR"
        assert "---\ntype: note\n---" in rejected["hint"]
        assert not (tmp_path / "vault" / "Inbox" / "mi-idea.md").exists()
        created = create("Inbox/mi-idea.md", _NEW)
        assert created == "created Inbox/mi-idea.md"
        assert (tmp_path / "vault" / "Inbox" / "mi-idea.md").read_text(encoding="utf-8") == _NEW
    finally:
        _close(runtime)
