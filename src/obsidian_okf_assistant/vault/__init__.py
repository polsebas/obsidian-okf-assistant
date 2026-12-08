"""Vault OKF: parseo, validación, auditoría y escritura atómica."""

from __future__ import annotations

from obsidian_okf_assistant.vault.audit import audit_unlinked as audit_unlinked
from obsidian_okf_assistant.vault.chunks import build_chunks as build_chunks
from obsidian_okf_assistant.vault.errors import VaultConflictError as VaultConflictError
from obsidian_okf_assistant.vault.errors import VaultError as VaultError
from obsidian_okf_assistant.vault.errors import VaultPathError as VaultPathError
from obsidian_okf_assistant.vault.errors import VaultValidationError as VaultValidationError
from obsidian_okf_assistant.vault.errors import VaultWriteError as VaultWriteError
from obsidian_okf_assistant.vault.models import DeleteRequest as DeleteRequest
from obsidian_okf_assistant.vault.models import DeleteResult as DeleteResult
from obsidian_okf_assistant.vault.models import Note as Note
from obsidian_okf_assistant.vault.models import WritePreview as WritePreview
from obsidian_okf_assistant.vault.models import WriteRequest as WriteRequest
from obsidian_okf_assistant.vault.models import WriteResult as WriteResult
from obsidian_okf_assistant.vault.parse import parse_note as parse_note
from obsidian_okf_assistant.vault.repository import VaultRepository as VaultRepository
from obsidian_okf_assistant.vault.validate import ValidationEngine as ValidationEngine
from obsidian_okf_assistant.vault.write import preview_write as preview_write
from obsidian_okf_assistant.vault.write import write_note_atomic as write_note_atomic

__all__ = [
    "DeleteRequest",
    "DeleteResult",
    "Note",
    "ValidationEngine",
    "VaultConflictError",
    "VaultError",
    "VaultPathError",
    "VaultRepository",
    "VaultValidationError",
    "VaultWriteError",
    "WritePreview",
    "WriteRequest",
    "WriteResult",
    "audit_unlinked",
    "build_chunks",
    "parse_note",
    "preview_write",
    "write_note_atomic",
]
