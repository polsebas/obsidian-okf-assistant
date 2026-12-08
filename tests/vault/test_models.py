"""T1: modelos congelados, concept_id y presencia de fixtures."""

from __future__ import annotations

from pathlib import Path

import pytest
from pydantic import ValidationError

from obsidian_okf_assistant.vault.errors import (
    VaultConflictError,
    VaultError,
    VaultPathError,
    VaultValidationError,
    VaultWriteError,
)
from obsidian_okf_assistant.vault.models import (
    ConceptChunk,
    DeleteRequest,
    DeleteResult,
    Link,
    LinkKind,
    Note,
    ValidationResult,
    WritePreview,
    WriteRequest,
    WriteResult,
    concept_id_from_source_path,
)

_FIXTURES = (
    "Inbox/idea-rapida.md",
    "projects/alpha.md",
    "projects/beta.md",
    "projects/ambos.md",
    "projects/con-links.md",
    "projects/duplicado.md",
)


def test_models_are_frozen() -> None:
    note = Note(source_path="nota.md", concept_id="nota", body="")
    chunk = ConceptChunk(
        concept_id="nota",
        chunk_id="nota#@e3b0c442",
        source_path="nota.md",
        heading_slug="",
        text="",
    )
    preview = WritePreview(
        source_path="nota.md",
        expected_sha256=None,
        proposed_sha256="abc",
        unified_diff="",
        payload_hash="def",
    )
    models = (
        note,
        Link(kind=LinkKind.WIKILINK, target="a", raw="[[a]]"),
        chunk,
        ValidationResult(valid=True),
        preview,
        WriteRequest(source_path="nota.md", content="x"),
        WriteResult(source_path="nota.md", unified_diff=""),
        DeleteRequest(source_path="nota.md", command_id="cmd1"),
        DeleteResult(source_path="nota.md", backup_path="b", trash_path="t", sha256="s"),
    )
    for model in models:
        assert model.model_config["frozen"] is True
        field_name = next(iter(type(model).model_fields))
        with pytest.raises(ValidationError):
            setattr(model, field_name, "mutado")


def test_expected_sha256_defaults_to_none() -> None:
    assert WriteRequest(source_path="nota.md", content="x").expected_sha256 is None
    assert DeleteRequest(source_path="nota.md", command_id="cmd1").expected_sha256 is None
    preview = WritePreview(
        source_path="nota.md",
        expected_sha256=None,
        proposed_sha256="a",
        unified_diff="",
        payload_hash="b",
    )
    assert preview.expected_sha256 is None


def test_errors_inherit_vault_error() -> None:
    assert VaultPathError.__mro__[1] is VaultError
    assert VaultValidationError.__mro__[1] is VaultError
    assert VaultWriteError.__mro__[1] is VaultError
    assert VaultConflictError.__mro__[1] is VaultError


def test_concept_id_strips_md_suffix_only() -> None:
    assert concept_id_from_source_path("projects/alpha.md") == "projects/alpha"
    assert concept_id_from_source_path("Inbox/idea-rapida.md") == "Inbox/idea-rapida"
    assert concept_id_from_source_path("projects/alpha/index.md") == "projects/alpha/index"


def test_concept_id_rejects_missing_suffix_and_empty_stem() -> None:
    with pytest.raises(VaultPathError):
        concept_id_from_source_path("nota.txt")
    with pytest.raises(VaultPathError):
        concept_id_from_source_path(".md")


@pytest.mark.parametrize(
    "source_path",
    ["projects/a#b.md", "a@b.md", "foo/../bar.md", "../x.md", "a/../../b.md"],
)
def test_concept_id_rejects_delimiters_and_parent_segments(source_path: str) -> None:
    with pytest.raises(VaultPathError):
        concept_id_from_source_path(source_path)


def test_fixtures_are_utf8_files(fixture_vault: Path) -> None:
    for relative in _FIXTURES:
        data = (fixture_vault / relative).read_bytes()
        data.decode("utf-8")
