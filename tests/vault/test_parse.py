"""T2: frontmatter, links y lectura que no muta el archivo."""

from __future__ import annotations

import logging
from pathlib import Path

import pytest

from obsidian_okf_assistant.vault.errors import VaultPathError
from obsidian_okf_assistant.vault.models import LinkKind
from obsidian_okf_assistant.vault.parse import MISSING_FRONTMATTER, parse_note


def test_alpha_parses_type_and_concept_id(fixture_vault: Path) -> None:
    note = parse_note(fixture_vault, Path("projects/alpha.md"))
    assert note.type == "project"
    assert note.tipo is None
    assert note.concept_id == "projects/alpha"
    assert note.frontmatter_present is True
    assert note.warnings == ()


def test_beta_parses_tipo(fixture_vault: Path) -> None:
    note = parse_note(fixture_vault, Path("projects/beta.md"))
    assert note.tipo == "referencia"
    assert note.type is None
    assert note.concept_id == "projects/beta"


def test_ambos_keeps_type_and_tipo(fixture_vault: Path) -> None:
    note = parse_note(fixture_vault, Path("projects/ambos.md"))
    assert note.type == "project"
    assert note.tipo == "referencia"


def test_missing_frontmatter_warns_and_does_not_write(
    fixture_vault: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    path = fixture_vault / "Inbox" / "idea-rapida.md"
    before = path.read_bytes()
    with caplog.at_level(logging.WARNING, logger="obsidian_okf_assistant.vault"):
        note = parse_note(fixture_vault, Path("Inbox/idea-rapida.md"))
    assert path.read_bytes() == before
    assert note.type == "note"
    assert note.tipo is None
    assert note.concept_id == "Inbox/idea-rapida"
    assert MISSING_FRONTMATTER in note.warnings
    assert any(
        record.levelno == logging.WARNING and MISSING_FRONTMATTER in record.message
        for record in caplog.records
    )


def test_con_links_extracts_markdown_wikilink_and_embed(fixture_vault: Path) -> None:
    note = parse_note(fixture_vault, Path("projects/con-links.md"))
    extracted = [(link.kind, link.target) for link in note.links]
    assert (LinkKind.MARKDOWN, "alpha.md") in extracted
    assert (LinkKind.MARKDOWN, "https://example.com/a") in extracted
    assert (LinkKind.WIKILINK, "beta") in extracted
    assert (LinkKind.EMBED, "otros/gamma") in extracted


def test_parser_reports_unreadable_files(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    vault = tmp_path / "vault"
    vault.mkdir()
    target = vault / "a.md"
    target.write_text("hola\n", encoding="utf-8")

    def boom(self: Path) -> bytes:
        raise OSError("denied")

    monkeypatch.setattr(Path, "read_bytes", boom)
    with pytest.raises(VaultPathError):
        parse_note(vault, Path("a.md"))


def test_parser_does_not_inject_uuid(fixture_vault: Path) -> None:
    path = fixture_vault / "projects" / "alpha.md"
    before = path.read_bytes()
    note = parse_note(fixture_vault, Path("projects/alpha.md"))
    assert path.read_bytes() == before
    assert "uuid" not in note.model_dump_json().lower()
