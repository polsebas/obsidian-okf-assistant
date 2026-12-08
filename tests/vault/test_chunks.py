"""T2: chunk_id, duplicados exactos y encabezados dentro de un bloque cercado."""

from __future__ import annotations

import hashlib
from pathlib import Path

from obsidian_okf_assistant.vault.chunks import build_chunks
from obsidian_okf_assistant.vault.models import Note
from obsidian_okf_assistant.vault.parse import parse_note


def _digest(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:8]


def _note(body: str, concept_id: str = "projects/alpha") -> Note:
    return Note(
        source_path=f"{concept_id}.md",
        concept_id=concept_id,
        body=body,
        frontmatter_present=True,
        type="project",
    )


def test_duplicado_suffix_uses_normalized_text(fixture_vault: Path) -> None:
    note = parse_note(fixture_vault, Path("projects/duplicado.md"))
    chunks = build_chunks(note)
    assert len(chunks) == 2
    assert chunks[0].text == "mismo cuerpo"
    assert chunks[1].text == "mismo cuerpo"
    base = f"projects/duplicado#repetido@{_digest('mismo cuerpo')}"
    assert chunks[0].chunk_id == base
    assert chunks[1].chunk_id == f"{base}-2"
    assert chunks[0].concept_id == "projects/duplicado"


def test_chunk_ids_follow_the_formula(fixture_vault: Path) -> None:
    note = parse_note(fixture_vault, Path("Inbox/idea-rapida.md"))
    chunks = build_chunks(note)
    assert [chunk.heading_slug for chunk in chunks] == ["", "contexto", "siguiente-paso"]
    assert "no-es-encabezado" not in {chunk.heading_slug for chunk in chunks}
    for chunk in chunks:
        base = f"{note.concept_id}#{chunk.heading_slug}@{_digest(chunk.text)}"
        assert chunk.chunk_id == base


def test_distinct_text_under_same_heading_has_no_suffix() -> None:
    chunks = build_chunks(_note("## Uno\n\nalpha\n\n## Uno\n\nbeta\n"))
    assert [chunk.heading_slug for chunk in chunks] == ["uno", "uno"]
    assert chunks[0].text == "alpha"
    assert chunks[1].text == "beta"
    assert not chunks[0].chunk_id.endswith("-2")
    assert not chunks[1].chunk_id.endswith("-2")
    assert chunks[0].chunk_id != chunks[1].chunk_id


def test_empty_preamble_is_omitted_when_there_is_a_heading() -> None:
    chunks = build_chunks(_note("## Solo\n\ntexto\n"))
    assert [chunk.heading_slug for chunk in chunks] == ["solo"]
    assert chunks[0].text == "texto"


def test_note_without_heading_is_one_chunk() -> None:
    chunks = build_chunks(_note("solo texto\n"))
    assert len(chunks) == 1
    assert chunks[0].heading_slug == ""
    assert chunks[0].chunk_id == f"projects/alpha#@{_digest('solo texto')}"


def test_empty_heading_body_still_emits_a_chunk() -> None:
    chunks = build_chunks(_note("## Vacio\n\n## Otro\n\ntexto\n"))
    assert [chunk.heading_slug for chunk in chunks] == ["vacio", "otro"]
    assert chunks[0].text == ""
    assert chunks[0].chunk_id == f"projects/alpha#vacio@{_digest('')}"


def test_crlf_and_trailing_spaces_normalize() -> None:
    chunks = build_chunks(_note("## Titulo\r\n\r\nlinea  \r\n"))
    assert chunks[0].text == "linea"
    assert chunks[0].chunk_id == f"projects/alpha#titulo@{_digest('linea')}"
