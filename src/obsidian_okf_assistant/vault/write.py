"""Escritura atómica, preview y borrado hacia ``.trash``. Sin papelera del SO."""

from __future__ import annotations

import difflib
import hashlib
import os
import re
import tempfile
from datetime import UTC, datetime
from pathlib import Path

from obsidian_okf_assistant.vault.errors import (
    VaultConflictError,
    VaultPathError,
    VaultValidationError,
    VaultWriteError,
)
from obsidian_okf_assistant.vault.models import (
    DeleteRequest,
    DeleteResult,
    Note,
    WritePreview,
    WriteRequest,
    WriteResult,
)
from obsidian_okf_assistant.vault.parse import parse_text, resolve_inside_vault
from obsidian_okf_assistant.vault.validate import ValidationEngine

_COMMAND_ID = re.compile(r"^[A-Za-z0-9._-]+$")
_ENGINE = ValidationEngine()


def preview_write(request: WriteRequest, *, vault_root: Path) -> WritePreview:
    """Valida y calcula diff y hashes. No crea ni modifica archivos."""
    _ensure_mutable(vault_root, request.source_path)
    note = _note_from_request(request)
    _ENGINE.require(note)
    current = _precondition_bytes(vault_root, request.source_path, request.expected_sha256)
    old = "" if current is None else _decode_utf8(current)
    return WritePreview(
        source_path=request.source_path,
        expected_sha256=request.expected_sha256,
        proposed_sha256=sha256_text(request.content),
        unified_diff=_unified(request.source_path, old, request.content),
        payload_hash=_payload_hash(request.source_path, request.expected_sha256, request.content),
    )


def write_note_atomic(
    request: WriteRequest,
    *,
    vault_root: Path,
    assistant_data_dir: Path,
) -> WriteResult:
    """Publica con backup, temporal, ``fsync`` y ``os.replace``."""
    destination = _ensure_mutable(vault_root, request.source_path)
    note = _note_from_request(request)
    _ENGINE.require(note)
    current = _precondition_bytes(vault_root, request.source_path, request.expected_sha256)
    old = "" if current is None else _decode_utf8(current)
    backup_path: Path | None = None
    if current is not None:
        backup_path = _write_update_backup(assistant_data_dir, request.source_path, current)
    _atomic_write(destination, request.content.encode("utf-8"))
    return WriteResult(
        source_path=request.source_path,
        unified_diff=_unified(request.source_path, old, request.content),
        backup_path=None if backup_path is None else backup_path.as_posix(),
    )


def delete_note(
    request: DeleteRequest,
    *,
    vault_root: Path,
    assistant_data_dir: Path,
) -> DeleteResult:
    """Backup verificado y movimiento a ``.trash/<source_path>``."""
    _require_command_id(request.command_id)
    source = _ensure_mutable(vault_root, request.source_path)
    source_bytes = _delete_precondition(source, request.expected_sha256)
    backup = assistant_data_dir / "backups" / request.command_id / request.source_path
    _atomic_write(backup, source_bytes)
    seen = _read_bytes(backup)
    if hashlib.sha256(seen).digest() != hashlib.sha256(source_bytes).digest():
        backup.unlink(missing_ok=True)
        raise VaultWriteError("backup no verificado")
    trash = _trash_path(vault_root, request.source_path)
    if trash.exists():
        raise VaultWriteError(f"la papelera ya tiene {request.source_path}")
    trash.parent.mkdir(parents=True, exist_ok=True)
    os.replace(source, trash)
    _fsync_dir(trash.parent)
    return DeleteResult(
        source_path=request.source_path,
        backup_path=backup.as_posix(),
        trash_path=trash.as_posix(),
        sha256=hashlib.sha256(source_bytes).hexdigest(),
    )


def sha256_text(content: str) -> str:
    """SHA-256 hexadecimal de los bytes UTF-8 del texto."""
    return hashlib.sha256(content.encode("utf-8")).hexdigest()


def _note_from_request(request: WriteRequest) -> Note:
    try:
        request.content.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise VaultValidationError("el contenido no es UTF-8") from exc
    return parse_text(request.source_path, request.content)


def _precondition_bytes(vault_root: Path, source_path: str, expected: str | None) -> bytes | None:
    path = resolve_inside_vault(vault_root, source_path)
    current = _read_bytes(path) if path.is_file() else None
    if expected is None:
        if current is not None:
            raise VaultConflictError("se esperaba un archivo nuevo")
        return None
    if current is None:
        raise VaultConflictError("el archivo no existe")
    if hashlib.sha256(current).hexdigest() != expected:
        raise VaultConflictError("sha256 distinto")
    return current


def _delete_precondition(source: Path, expected: str | None) -> bytes:
    if not source.is_file():
        if expected is None:
            raise VaultPathError("la nota no existe")
        raise VaultConflictError("el archivo no existe")
    current = _read_bytes(source)
    if expected is not None and hashlib.sha256(current).hexdigest() != expected:
        raise VaultConflictError("sha256 distinto")
    return current


def _write_update_backup(assistant_data_dir: Path, source_path: str, current: bytes) -> Path:
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%S%fZ")
    name = f"{stamp}__{source_path.replace('/', '__')}"
    backup = assistant_data_dir / "backups" / name
    _atomic_write(backup, current)
    return backup


def _atomic_write(destination: Path, data: bytes) -> None:
    destination.parent.mkdir(parents=True, exist_ok=True)
    fd, raw_name = tempfile.mkstemp(dir=destination.parent, prefix=".note-", suffix=".tmp")
    tmp = Path(raw_name)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, destination)
    except OSError as exc:
        if tmp.exists():
            tmp.unlink()
        raise VaultWriteError(f"no se pudo publicar {destination}") from exc
    _fsync_dir(destination.parent)


def _fsync_dir(directory: Path) -> None:
    flags = os.O_RDONLY
    if hasattr(os, "O_DIRECTORY"):
        flags |= os.O_DIRECTORY
    try:
        fd = os.open(directory, flags)
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        return
    finally:
        os.close(fd)


def _ensure_mutable(vault_root: Path, source_path: str) -> Path:
    if any(part.startswith(".") for part in source_path.split("/")):
        raise VaultPathError(f"directorio oculto: {source_path}")
    return resolve_inside_vault(vault_root, source_path)


def _trash_path(vault_root: Path, source_path: str) -> Path:
    return vault_root.resolve() / ".trash" / source_path


def _require_command_id(command_id: str) -> None:
    if command_id in {".", ".."} or _COMMAND_ID.fullmatch(command_id) is None:
        raise VaultWriteError(f"command_id inválido: {command_id}")


def _read_bytes(path: Path) -> bytes:
    return path.read_bytes()


def _decode_utf8(data: bytes) -> str:
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise VaultValidationError("el archivo actual no es UTF-8") from exc


def _unified(source_path: str, old: str, new: str) -> str:
    diff = difflib.unified_diff(
        old.splitlines(keepends=True),
        new.splitlines(keepends=True),
        fromfile=source_path,
        tofile=source_path,
    )
    return "".join(diff)


def _payload_hash(source_path: str, expected: str | None, content: str) -> str:
    raw = f"{source_path}\n{expected or ''}\n{content}".encode()
    return hashlib.sha256(raw).hexdigest()
