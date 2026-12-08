"""T4: fachada, preview y borrado con backup verificado."""

from __future__ import annotations

import hashlib
from pathlib import Path

import pytest

from obsidian_okf_assistant.vault import ValidationEngine, VaultRepository, write_note_atomic
from obsidian_okf_assistant.vault.audit import audit_unlinked
from obsidian_okf_assistant.vault.errors import VaultConflictError, VaultPathError, VaultWriteError
from obsidian_okf_assistant.vault.models import DeleteRequest, WriteRequest

_BODY = "---\ntype: note\n---\n\nhola\n"


def _repo(tmp_path: Path) -> tuple[VaultRepository, Path, Path]:
    vault = tmp_path / "vault"
    assistant = tmp_path / ".assistant"
    vault.mkdir()
    (vault / "a.md").write_text(_BODY, encoding="utf-8")
    return VaultRepository(vault, assistant), vault, assistant


def test_repository_delegates_read_side(tmp_path: Path) -> None:
    repo, vault, _assistant = _repo(tmp_path)
    note = repo.parse_note(Path("a.md"))
    assert repo.validate(note).valid is True
    assert repo.validate_file(Path("a.md")).valid is True
    chunks = repo.build_chunks(note)
    assert chunks[0].concept_id == "a"
    assert repo.audit_unlinked() == ("a.md",)
    assert repo.audit_unlinked() == audit_unlinked(vault)
    assert isinstance(repo.engine, ValidationEngine)
    assert write_note_atomic.__name__ == "write_note_atomic"


def test_preview_conflict_does_not_write(tmp_path: Path) -> None:
    repo, vault, assistant = _repo(tmp_path)
    before = (vault / "a.md").read_bytes()
    with pytest.raises(VaultConflictError):
        repo.preview_write(WriteRequest(source_path="a.md", content=_BODY))
    assert (vault / "a.md").read_bytes() == before
    assert not assistant.exists()


def test_delete_without_hash_moves_existing_file_to_trash(tmp_path: Path) -> None:
    repo, vault, assistant = _repo(tmp_path)
    original = (vault / "nested" / "note.md")
    original.parent.mkdir()
    payload = b"hola\n"
    original.write_bytes(payload)
    result = repo.delete(DeleteRequest(source_path="nested/note.md", command_id="cmd_01"))
    trash = Path(result.trash_path)
    backup = Path(result.backup_path)
    assert not original.exists()
    assert trash.read_bytes() == payload
    assert backup.read_bytes() == payload
    assert result.sha256 == hashlib.sha256(payload).hexdigest()
    assert trash == (vault / ".trash" / "nested" / "note.md").resolve()
    assert backup == (assistant / "backups" / "cmd_01" / "nested" / "note.md").resolve()


def test_delete_hash_must_match_when_present(tmp_path: Path) -> None:
    repo, vault, assistant = _repo(tmp_path)
    source = vault / "a.md"
    payload = source.read_bytes()
    with pytest.raises(VaultConflictError):
        repo.delete(DeleteRequest(source_path="a.md", command_id="cmd_01", expected_sha256="ab"))
    assert source.read_bytes() == payload
    assert not (assistant / "backups").exists()
    assert not (vault / ".trash").exists()
    digest = hashlib.sha256(payload).hexdigest()
    repo.delete(DeleteRequest(source_path="a.md", command_id="cmd_02", expected_sha256=digest))
    assert not source.exists()
    assert (vault / ".trash" / "a.md").read_bytes() == payload


def test_repository_write_creates_through_the_facade(tmp_path: Path) -> None:
    repo, vault, _assistant = _repo(tmp_path)
    result = repo.write_note_atomic(WriteRequest(source_path="b.md", content=_BODY))
    assert (vault / "b.md").read_text(encoding="utf-8") == _BODY
    assert result.backup_path is None


def test_delete_without_hash_requires_the_file(tmp_path: Path) -> None:
    repo, _vault, assistant = _repo(tmp_path)
    with pytest.raises(VaultPathError):
        repo.delete(DeleteRequest(source_path="missing.md", command_id="cmd_01"))
    assert not (assistant / "backups").exists()


def test_delete_hash_of_a_missing_file_conflicts(tmp_path: Path) -> None:
    repo, _vault, assistant = _repo(tmp_path)
    with pytest.raises(VaultConflictError):
        repo.delete(
            DeleteRequest(source_path="missing.md", command_id="cmd_01", expected_sha256="ab")
        )
    assert not (assistant / "backups").exists()


@pytest.mark.parametrize("command_id", ["../x", ".", "..", "", "a/b", "con espacio"])
def test_invalid_command_id_does_not_move_the_file(tmp_path: Path, command_id: str) -> None:
    repo, vault, assistant = _repo(tmp_path)
    before = (vault / "a.md").read_bytes()
    with pytest.raises(VaultWriteError):
        repo.delete(DeleteRequest(source_path="a.md", command_id=command_id))
    assert (vault / "a.md").read_bytes() == before
    assert not (assistant / "backups").exists()
    assert not (vault / ".trash").exists()


def test_existing_trash_keeps_source_and_backup(tmp_path: Path) -> None:
    repo, vault, assistant = _repo(tmp_path)
    source = vault / "a.md"
    original = source.read_bytes()
    trash = vault / ".trash" / "a.md"
    trash.parent.mkdir()
    trash.write_bytes(b"already")
    with pytest.raises(VaultWriteError):
        repo.delete(DeleteRequest(source_path="a.md", command_id="cmd_01"))
    assert source.read_bytes() == original
    assert trash.read_bytes() == b"already"
    backup = assistant / "backups" / "cmd_01" / "a.md"
    assert backup.read_bytes() == original


def test_backup_mismatch_does_not_touch_source_or_trash(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo, vault, _assistant = _repo(tmp_path)
    source = vault / "a.md"
    original = source.read_bytes()
    import obsidian_okf_assistant.vault.write as write_mod

    real_read = write_mod._read_bytes

    def tamper(path: Path) -> bytes:
        data = real_read(path)
        if "backups" in path.parts:
            return data + b"x"
        return data

    monkeypatch.setattr(write_mod, "_read_bytes", tamper)
    with pytest.raises(VaultWriteError):
        repo.delete(DeleteRequest(source_path="a.md", command_id="cmd_01"))
    assert source.read_bytes() == original
    assert not (vault / ".trash").exists()
