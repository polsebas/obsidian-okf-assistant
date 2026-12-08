"""T4: escritura atómica, backup y precondición de WriteRequest."""

from __future__ import annotations

import hashlib
import os
from pathlib import Path

import pytest

from obsidian_okf_assistant.vault.errors import (
    VaultConflictError,
    VaultPathError,
    VaultValidationError,
    VaultWriteError,
)
from obsidian_okf_assistant.vault.models import WriteRequest
from obsidian_okf_assistant.vault.write import (
    _fsync_dir,
    preview_write,
    sha256_text,
    write_note_atomic,
)

_BODY = "---\ntype: note\n---\n\nhola\n"


def _layout(tmp_path: Path) -> tuple[Path, Path]:
    vault = tmp_path / "vault"
    assistant = tmp_path / ".assistant"
    vault.mkdir()
    return vault, assistant


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def test_create_publishes_without_backup(tmp_path: Path) -> None:
    vault, assistant = _layout(tmp_path)
    result = write_note_atomic(
        WriteRequest(source_path="Inbox/idea.md", content=_BODY),
        vault_root=vault,
        assistant_data_dir=assistant,
    )
    written = vault / "Inbox" / "idea.md"
    assert written.read_text(encoding="utf-8") == _BODY
    assert result.backup_path is None
    assert "hola" in result.unified_diff
    assert list(written.parent.glob("*.tmp")) == []


def test_update_keeps_byte_backup_and_diff(tmp_path: Path) -> None:
    vault, assistant = _layout(tmp_path)
    target = vault / "nested" / "note.md"
    target.parent.mkdir(parents=True)
    old = "---\ntype: note\n---\n\nviejo\n"
    target.write_text(old, encoding="utf-8")
    new = "---\ntype: note\n---\n\nnuevo\n"
    result = write_note_atomic(
        WriteRequest(source_path="nested/note.md", content=new, expected_sha256=_sha(old)),
        vault_root=vault,
        assistant_data_dir=assistant,
    )
    assert target.read_text(encoding="utf-8") == new
    assert result.backup_path is not None
    backup = Path(result.backup_path)
    assert backup.read_bytes() == old.encode("utf-8")
    assert "__nested__note.md" in backup.name
    assert "viejo" in result.unified_diff
    assert "nuevo" in result.unified_diff


def test_create_conflicts_when_the_file_exists(tmp_path: Path) -> None:
    vault, assistant = _layout(tmp_path)
    target = vault / "a.md"
    target.write_text(_BODY, encoding="utf-8")
    before = target.read_bytes()
    with pytest.raises(VaultConflictError):
        write_note_atomic(
            WriteRequest(source_path="a.md", content=_BODY),
            vault_root=vault,
            assistant_data_dir=assistant,
        )
    assert target.read_bytes() == before
    assert not (assistant / "backups").exists()


def test_update_conflicts_when_hash_or_file_is_missing(tmp_path: Path) -> None:
    vault, assistant = _layout(tmp_path)
    target = vault / "a.md"
    target.write_text(_BODY, encoding="utf-8")
    before = target.read_bytes()
    with pytest.raises(VaultConflictError):
        write_note_atomic(
            WriteRequest(source_path="a.md", content=_BODY, expected_sha256="0" * 64),
            vault_root=vault,
            assistant_data_dir=assistant,
        )
    with pytest.raises(VaultConflictError):
        write_note_atomic(
            WriteRequest(source_path="missing.md", content=_BODY, expected_sha256=_sha(_BODY)),
            vault_root=vault,
            assistant_data_dir=assistant,
        )
    assert target.read_bytes() == before
    assert not (vault / "missing.md").exists()
    assert not (assistant / "backups").exists()


def test_hidden_destination_is_rejected(tmp_path: Path) -> None:
    vault, assistant = _layout(tmp_path)
    with pytest.raises(VaultPathError):
        write_note_atomic(
            WriteRequest(source_path=".trash/a.md", content=_BODY),
            vault_root=vault,
            assistant_data_dir=assistant,
        )
    assert not (vault / ".trash" / "a.md").exists()


def test_invalid_note_does_not_create_a_file(tmp_path: Path) -> None:
    vault, assistant = _layout(tmp_path)
    with pytest.raises(VaultValidationError):
        write_note_atomic(
            WriteRequest(source_path="vacia.md", content="---\n---\n\nhola\n"),
            vault_root=vault,
            assistant_data_dir=assistant,
        )
    assert not (vault / "vacia.md").exists()


def test_replace_failure_leaves_no_temp_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    vault, assistant = _layout(tmp_path)
    target = vault / "a.md"
    target.write_text(_BODY, encoding="utf-8")
    before = target.read_bytes()
    import obsidian_okf_assistant.vault.write as write_mod

    real_replace = write_mod.os.replace

    def boom(src: str | os.PathLike[str], dst: str | os.PathLike[str]) -> None:
        if Path(dst).name == "a.md":
            raise OSError("simulated")
        real_replace(src, dst)

    monkeypatch.setattr(write_mod.os, "replace", boom)
    with pytest.raises(VaultWriteError):
        write_note_atomic(
            WriteRequest(source_path="a.md", content=_BODY, expected_sha256=_sha(_BODY)),
            vault_root=vault,
            assistant_data_dir=assistant,
        )
    assert target.read_bytes() == before
    assert list(vault.rglob("*.tmp")) == []
    backups = list((assistant / "backups").iterdir())
    assert len(backups) == 1
    assert backups[0].read_bytes() == before


def test_preview_matches_hashes_and_does_not_touch_disk(tmp_path: Path) -> None:
    vault, _assistant = _layout(tmp_path)
    content = _BODY
    before = list(vault.rglob("*"))
    preview = preview_write(
        WriteRequest(source_path="Inbox/idea.md", content=content),
        vault_root=vault,
    )
    assert preview.expected_sha256 is None
    assert preview.proposed_sha256 == sha256_text(content)
    payload = f"Inbox/idea.md\n\n{content}".encode()
    assert preview.payload_hash == hashlib.sha256(payload).hexdigest()
    assert "hola" in preview.unified_diff
    assert list(vault.rglob("*")) == before
    assert not (vault / "Inbox" / "idea.md").exists()


def test_update_of_non_utf8_bytes_is_rejected(tmp_path: Path) -> None:
    vault, assistant = _layout(tmp_path)
    target = vault / "a.md"
    payload = b"\xff\xfe"
    target.write_bytes(payload)
    digest = hashlib.sha256(payload).hexdigest()
    with pytest.raises(VaultValidationError):
        write_note_atomic(
            WriteRequest(source_path="a.md", content=_BODY, expected_sha256=digest),
            vault_root=vault,
            assistant_data_dir=assistant,
        )
    assert target.read_bytes() == payload


def test_surrogate_content_is_rejected(tmp_path: Path) -> None:
    vault, assistant = _layout(tmp_path)
    with pytest.raises(VaultValidationError):
        write_note_atomic(
            WriteRequest(source_path="a.md", content="\ud800"),
            vault_root=vault,
            assistant_data_dir=assistant,
        )
    assert not (vault / "a.md").exists()


def test_fsync_dir_swallows_oserror(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import obsidian_okf_assistant.vault.write as write_mod

    def boom(*_args: object, **_kwargs: object) -> int:
        raise OSError("no directory fd")

    monkeypatch.setattr(write_mod.os, "open", boom)
    _fsync_dir(tmp_path)


def test_fsync_failure_is_ignored(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import obsidian_okf_assistant.vault.write as write_mod

    def boom(_fd: int) -> None:
        raise OSError("fsync")

    monkeypatch.setattr(write_mod.os, "fsync", boom)
    _fsync_dir(tmp_path)
