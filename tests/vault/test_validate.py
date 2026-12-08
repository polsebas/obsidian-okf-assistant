"""T3: ValidationEngine acepta notas implícitas y rechaza el borde, sin escribir."""

from __future__ import annotations

from pathlib import Path

from obsidian_okf_assistant.vault.models import Note
from obsidian_okf_assistant.vault.parse import MISSING_FRONTMATTER, parse_note
from obsidian_okf_assistant.vault.validate import ValidationEngine

_ENGINE = ValidationEngine()


def _put(root: Path, relative: str, data: bytes) -> Path:
    path = root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


def test_implicit_note_passes_and_file_is_unchanged(fixture_vault: Path) -> None:
    path = fixture_vault / "Inbox" / "idea-rapida.md"
    before = path.read_bytes()
    note = parse_note(fixture_vault, Path("Inbox/idea-rapida.md"))
    result = _ENGINE.validate(note)
    assert result.valid is True
    assert result.errors == ()
    assert note.type == "note"
    assert MISSING_FRONTMATTER in note.warnings
    assert path.read_bytes() == before


def test_empty_frontmatter_is_rejected(tmp_path: Path) -> None:
    vault = tmp_path / "vault"
    path = _put(vault, "vacia.md", b"---\n---\n\nhola\n")
    before = path.read_bytes()
    result = _ENGINE.validate_file(vault, Path("vacia.md"))
    assert result.valid is False
    assert any("type" in error for error in result.errors)
    assert path.read_bytes() == before


def test_non_string_type_is_rejected_even_with_tipo(tmp_path: Path) -> None:
    vault = tmp_path / "vault"
    _put(vault, "mala.md", b"---\ntype: 1\ntipo: referencia\n---\n\nhola\n")
    result = _ENGINE.validate_file(vault, Path("mala.md"))
    assert result.valid is False
    assert any("type" in error for error in result.errors)


def test_invalid_yaml_frontmatter_is_rejected(tmp_path: Path) -> None:
    vault = tmp_path / "vault"
    path = _put(vault, "rota.md", b"---\ntype: [\n---\n\nhola\n")
    before = path.read_bytes()
    result = _ENGINE.validate_file(vault, Path("rota.md"))
    assert result.valid is False
    assert path.read_bytes() == before


def test_path_rules_reject_without_touching_disk(tmp_path: Path) -> None:
    for source in ("../fuera.md", "a#b.md", "a@b.md", "/tmp/fuera.md"):
        note = Note(source_path=source, concept_id="x", body="hola", type="note")
        result = _ENGINE.validate(note)
        assert result.valid is False
    assert list(tmp_path.iterdir()) == []


def test_nul_and_non_utf8_are_rejected(tmp_path: Path) -> None:
    vault = tmp_path / "vault"
    nul = _put(vault, "nul.md", b"---\ntype: note\n---\n\nhola\x00\n")
    binary = _put(vault, "bin.md", b"\xff\xfe")
    nul_before = nul.read_bytes()
    binary_before = binary.read_bytes()
    assert _ENGINE.validate_file(vault, Path("nul.md")).valid is False
    binary_result = _ENGINE.validate_file(vault, Path("bin.md"))
    assert binary_result.valid is False
    assert any("UTF-8" in error for error in binary_result.errors)
    assert nul.read_bytes() == nul_before
    assert binary.read_bytes() == binary_before


def test_missing_file_and_inconsistent_implicit_type_are_rejected(tmp_path: Path) -> None:
    vault = tmp_path / "vault"
    vault.mkdir()
    missing = _ENGINE.validate_file(vault, Path("missing.md"))
    assert missing.valid is False
    note = Note(source_path="a.md", concept_id="a", body="hola", type=None)
    assert _ENGINE.validate(note).valid is False


def test_non_string_tipo_and_broken_frontmatter_are_rejected(tmp_path: Path) -> None:
    vault = tmp_path / "vault"
    _put(vault, "tipo.md", b"---\ntype: note\ntipo: 1\n---\n\nhola\n")
    _put(vault, "lista.md", b"---\n- uno\n---\n\nhola\n")
    _put(vault, "abierto.md", b"---\ntype: note\nhola\n")
    assert _ENGINE.validate_file(vault, Path("tipo.md")).valid is False
    assert _ENGINE.validate_file(vault, Path("lista.md")).valid is False
    assert _ENGINE.validate_file(vault, Path("abierto.md")).valid is False


def test_symlink_outside_the_vault_is_rejected(tmp_path: Path) -> None:
    outside = tmp_path / "outside.md"
    outside.write_text("---\ntype: note\n---\n\nx\n", encoding="utf-8")
    vault = tmp_path / "vault"
    vault.mkdir()
    (vault / "link.md").symlink_to(outside)
    result = _ENGINE.validate_file(vault, Path("link.md"))
    assert result.valid is False
    assert any("fuera del vault" in error for error in result.errors)
    assert outside.read_text(encoding="utf-8").endswith("x\n")
