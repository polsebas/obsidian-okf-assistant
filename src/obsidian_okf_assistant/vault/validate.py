"""ValidationEngine: rechaza notas inválidas sin escribir."""

from __future__ import annotations

from pathlib import Path

from obsidian_okf_assistant.vault.errors import VaultPathError, VaultValidationError
from obsidian_okf_assistant.vault.models import Note, ValidationResult, concept_id_from_source_path
from obsidian_okf_assistant.vault.parse import parse_text, resolve_inside_vault


class ValidationEngine:
    """Reglas de borde del vault. No corrige ni escribe archivos."""

    def validate(self, note: Note) -> ValidationResult:
        """Acepta ``type='note'`` implícito. Rechaza frontmatter vacío o inválido."""
        errors: list[str] = []
        errors.extend(_path_errors(note.source_path))
        if "\x00" in note.body:
            errors.append("byte NUL")
        if note.frontmatter_present:
            if note.invalid_fields:
                fields = ", ".join(note.invalid_fields)
                errors.append(f"type/tipo no es un string no vacío: {fields}")
            if note.type is None and note.tipo is None:
                errors.append("frontmatter sin type ni tipo")
        elif note.type != "note":
            errors.append("nota sin frontmatter debe tener type=note")
        return ValidationResult(valid=not errors, errors=tuple(errors))

    def validate_file(self, vault_root: Path, relative_path: Path) -> ValidationResult:
        """Lee bytes del archivo y aplica las reglas, sin modificarlo."""
        source_path = relative_path.as_posix()
        try:
            file_path = resolve_inside_vault(vault_root, source_path)
        except VaultPathError as exc:
            return ValidationResult(valid=False, errors=(str(exc),))
        if not file_path.is_file():
            return ValidationResult(valid=False, errors=("no es un archivo",))
        data = file_path.read_bytes()
        errors: list[str] = []
        if b"\x00" in data:
            errors.append("byte NUL")
        try:
            text = data.decode("utf-8")
        except UnicodeDecodeError:
            errors.append("no es UTF-8")
            return ValidationResult(valid=False, errors=tuple(errors))
        try:
            note = parse_text(source_path, text)
        except VaultValidationError as exc:
            errors.append(str(exc))
            return ValidationResult(valid=False, errors=tuple(errors))
        merged = tuple(dict.fromkeys((*errors, *self.validate(note).errors)))
        return ValidationResult(valid=not merged, errors=merged)

    def require(self, note: Note) -> None:
        """Levanta ``VaultValidationError`` si ``validate`` no cierra."""
        result = self.validate(note)
        if not result.valid:
            raise VaultValidationError("; ".join(result.errors))


def _path_errors(source_path: str) -> tuple[str, ...]:
    try:
        concept_id_from_source_path(source_path)
    except VaultPathError as exc:
        return (str(exc),)
    return ()
