"""Modelos congelados del vault. Sin IO."""

from __future__ import annotations

from enum import StrEnum

from pydantic import BaseModel, ConfigDict

from obsidian_okf_assistant.vault.errors import VaultPathError

_MD_SUFFIX = ".md"


class LinkKind(StrEnum):
    """Clase de link saliente."""

    MARKDOWN = "markdown"
    WIKILINK = "wikilink"
    EMBED = "embed"


class Link(BaseModel):
    """Link extraído del cuerpo. ``target`` no incluye alias ni ancla en wikilinks."""

    model_config = ConfigDict(frozen=True)

    kind: LinkKind
    target: str
    raw: str


class Note(BaseModel):
    """Nota leída. ``tipo`` ausente se representa con ``None``."""

    model_config = ConfigDict(frozen=True)

    source_path: str
    concept_id: str
    body: str
    frontmatter_present: bool = False
    type: str | None = None
    tipo: str | None = None
    links: tuple[Link, ...] = ()
    warnings: tuple[str, ...] = ()
    invalid_fields: tuple[str, ...] = ()


class ConceptChunk(BaseModel):
    """Trozo direccionable. ``text`` ya está normalizado."""

    model_config = ConfigDict(frozen=True)

    concept_id: str
    chunk_id: str
    source_path: str
    heading_slug: str
    text: str


class ValidationResult(BaseModel):
    """Resultado de ``ValidationEngine``. Lo llena T3."""

    model_config = ConfigDict(frozen=True)

    valid: bool
    errors: tuple[str, ...] = ()


class WritePreview(BaseModel):
    """Diff y hashes de una escritura que todavía no tocó el disco."""

    model_config = ConfigDict(frozen=True)

    source_path: str
    expected_sha256: str | None
    proposed_sha256: str
    unified_diff: str
    payload_hash: str


class WriteRequest(BaseModel):
    """Pedido de escritura. ``content`` es el texto completo de la nota."""

    model_config = ConfigDict(frozen=True)

    source_path: str
    content: str
    expected_sha256: str | None = None


class WriteResult(BaseModel):
    """Nota publicada. ``backup_path`` vacío si el archivo era nuevo."""

    model_config = ConfigDict(frozen=True)

    source_path: str
    unified_diff: str
    backup_path: str | None = None


class DeleteRequest(BaseModel):
    """Pedido de borrado. ``command_id`` lo emite la compuerta de aprobación."""

    model_config = ConfigDict(frozen=True)

    source_path: str
    command_id: str
    expected_sha256: str | None = None


class DeleteResult(BaseModel):
    """Nota movida a la papelera, con el backup ya verificado."""

    model_config = ConfigDict(frozen=True)

    source_path: str
    backup_path: str
    trash_path: str
    sha256: str


def concept_id_from_source_path(source_path: str) -> str:
    """Path relativo POSIX sin el sufijo ``.md``. Sin prefijo."""
    if (
        source_path == ""
        or source_path != source_path.strip()
        or source_path.startswith("/")
        or "\\" in source_path
    ):
        raise VaultPathError(f"path no relativo POSIX: {source_path!r}")
    if "#" in source_path or "@" in source_path:
        raise VaultPathError(f"path con delimitador de chunk_id: {source_path!r}")
    parts = source_path.split("/")
    if any(part in {"", ".", ".."} for part in parts):
        raise VaultPathError(f"path inválido: {source_path!r}")
    if not source_path.endswith(_MD_SUFFIX):
        raise VaultPathError(f"la nota tiene que terminar en .md: {source_path!r}")
    concept_id = source_path[: -len(_MD_SUFFIX)]
    if concept_id == "" or concept_id.endswith("/"):
        raise VaultPathError(f"concept_id vacío: {source_path!r}")
    return concept_id
