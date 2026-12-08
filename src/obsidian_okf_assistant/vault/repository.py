"""Fachada del vault. Delega en parseo, validación, chunks, auditoría y escritura."""

from __future__ import annotations

from pathlib import Path

from obsidian_okf_assistant.vault.audit import audit_unlinked
from obsidian_okf_assistant.vault.chunks import build_chunks
from obsidian_okf_assistant.vault.models import (
    ConceptChunk,
    DeleteRequest,
    DeleteResult,
    Note,
    ValidationResult,
    WritePreview,
    WriteRequest,
    WriteResult,
)
from obsidian_okf_assistant.vault.parse import parse_note
from obsidian_okf_assistant.vault.validate import ValidationEngine
from obsidian_okf_assistant.vault.write import delete_note
from obsidian_okf_assistant.vault.write import preview_write as build_preview
from obsidian_okf_assistant.vault.write import write_note_atomic as publish_note


class VaultRepository:
    """Operaciones del módulo sobre un vault y un directorio ``.assistant``."""

    def __init__(self, vault_root: Path, assistant_data_dir: Path) -> None:
        self.vault_root = vault_root
        self.assistant_data_dir = assistant_data_dir
        self.engine = ValidationEngine()

    def parse_note(self, relative_path: Path) -> Note:
        return parse_note(self.vault_root, relative_path)

    def validate(self, note: Note) -> ValidationResult:
        return self.engine.validate(note)

    def validate_file(self, relative_path: Path) -> ValidationResult:
        return self.engine.validate_file(self.vault_root, relative_path)

    def build_chunks(self, note: Note) -> tuple[ConceptChunk, ...]:
        return build_chunks(note)

    def audit_unlinked(self) -> tuple[str, ...]:
        return audit_unlinked(self.vault_root)

    def preview_write(self, request: WriteRequest) -> WritePreview:
        return build_preview(request, vault_root=self.vault_root)

    def write_note_atomic(self, request: WriteRequest) -> WriteResult:
        return publish_note(
            request,
            vault_root=self.vault_root,
            assistant_data_dir=self.assistant_data_dir,
        )

    def delete(self, request: DeleteRequest) -> DeleteResult:
        return delete_note(
            request,
            vault_root=self.vault_root,
            assistant_data_dir=self.assistant_data_dir,
        )
