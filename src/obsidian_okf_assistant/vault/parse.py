"""Lectura de notas: frontmatter YAML, links y wikilinks. No escribe."""

from __future__ import annotations

import logging
import re
from pathlib import Path

import yaml
from frontmatter.default_handlers import YAMLHandler

from obsidian_okf_assistant.vault.errors import VaultPathError, VaultValidationError
from obsidian_okf_assistant.vault.models import Link, LinkKind, Note, concept_id_from_source_path

MISSING_FRONTMATTER = "MISSING_FRONTMATTER"
_LOGGER = logging.getLogger("obsidian_okf_assistant.vault")
_WIKILINK = re.compile(r"(!?)\[\[([^\]\n]+)\]\]")
_MARKDOWN_LINK = re.compile(r"(?<!!)\[([^\]\n]*)\]\(([^)\n]+)\)")


def parse_note(vault_root: Path, relative_path: Path) -> Note:
    """Lee una nota. Sin frontmatter asigna ``type='note'`` y emite WARNING."""
    source_path = relative_path.as_posix()
    file_path = resolve_inside_vault(vault_root, source_path)
    return parse_text(source_path, _read_utf8(file_path))


def parse_text(source_path: str, text: str) -> Note:
    """Arma una ``Note`` desde texto ya leído, sin tocar el disco."""
    concept_id = concept_id_from_source_path(source_path)
    present, metadata, body = _split_frontmatter(text)
    warnings: tuple[str, ...] = ()
    invalid: list[str] = []
    if present:
        note_type, type_invalid = _optional_string(metadata, "type")
        tipo, tipo_invalid = _optional_string(metadata, "tipo")
        if type_invalid:
            invalid.append("type")
        if tipo_invalid:
            invalid.append("tipo")
    else:
        note_type = "note"
        tipo = None
        warnings = (MISSING_FRONTMATTER,)
        _LOGGER.warning("MISSING_FRONTMATTER source_path=%s", source_path)
    return Note(
        source_path=source_path,
        concept_id=concept_id,
        body=body,
        frontmatter_present=present,
        type=note_type,
        tipo=tipo,
        links=extract_links(body),
        warnings=warnings,
        invalid_fields=tuple(invalid),
    )


def resolve_inside_vault(vault_root: Path, source_path: str) -> Path:
    """Resuelve ``source_path`` y exige que el resultado quede dentro del vault."""
    concept_id_from_source_path(source_path)
    root = vault_root.resolve()
    candidate = (root / source_path).resolve()
    try:
        candidate.relative_to(root)
    except ValueError as exc:
        raise VaultPathError(f"fuera del vault: {source_path}") from exc
    return candidate


def extract_links(body: str) -> tuple[Link, ...]:
    """Links de markdown, wikilinks y embeds, en orden de aparición."""
    found: list[tuple[int, Link]] = []
    for match in _WIKILINK.finditer(body):
        inner = match.group(2).split("|", 1)[0]
        target = inner.split("#", 1)[0].strip()
        kind = LinkKind.EMBED if match.group(1) == "!" else LinkKind.WIKILINK
        found.append((match.start(), Link(kind=kind, target=target, raw=match.group(0))))
    for match in _MARKDOWN_LINK.finditer(body):
        found.append(
            (
                match.start(),
                Link(kind=LinkKind.MARKDOWN, target=match.group(2).strip(), raw=match.group(0)),
            )
        )
    found.sort(key=lambda item: item[0])
    return tuple(link for _, link in found)


def _read_utf8(path: Path) -> str:
    try:
        data = path.read_bytes()
    except OSError as exc:
        raise VaultPathError(f"no se pudo leer {path}") from exc
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise VaultPathError(f"la nota no es UTF-8: {path}") from exc


def _split_frontmatter(text: str) -> tuple[bool, dict[str, object], str]:
    handler = YAMLHandler()
    if not handler.detect(text):
        return False, {}, text
    try:
        raw_fm, content = handler.split(text)
    except ValueError as exc:
        raise VaultValidationError("frontmatter YAML sin cierre") from exc
    metadata = _load_mapping(raw_fm)
    return True, metadata, content


def _load_mapping(raw_fm: str) -> dict[str, object]:
    try:
        loaded: object = yaml.safe_load(raw_fm)
    except yaml.YAMLError as exc:
        raise VaultValidationError("frontmatter YAML inválido") from exc
    if loaded is None:
        return {}
    if not isinstance(loaded, dict):
        raise VaultValidationError("frontmatter YAML no es un mapping")
    metadata: dict[str, object] = {}
    for key, value in loaded.items():
        if not isinstance(key, str):
            raise VaultValidationError("clave de frontmatter inválida")
        metadata[key] = value
    return metadata


def _optional_string(metadata: dict[str, object], key: str) -> tuple[str | None, bool]:
    if key not in metadata:
        return None, False
    value = metadata[key]
    if isinstance(value, str) and value != "":
        return value, False
    return None, True
