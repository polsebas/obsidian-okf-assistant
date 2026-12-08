"""Auditoría de notas sin links resueltos. Solo lectura."""

from __future__ import annotations

import os
import re
from pathlib import Path

from obsidian_okf_assistant.vault.errors import VaultPathError, VaultValidationError
from obsidian_okf_assistant.vault.models import LinkKind, Note
from obsidian_okf_assistant.vault.parse import parse_note

_SCHEME = re.compile(r"^[A-Za-z][A-Za-z0-9+.-]*:")


def audit_unlinked(vault_root: Path) -> tuple[str, ...]:
    """Paths POSIX ordenados de notas sin salida y sin entradas resueltas."""
    parsed = _read_notes(vault_root)
    note_set = set(parsed)
    outbound: set[str] = set()
    inbound: set[str] = set()
    for source, note in parsed.items():
        for link in note.links:
            resolved = _resolved_target(source, link.kind, link.target, note_set)
            if resolved is None and not _counts_as_outbound(link.kind, link.target):
                continue
            if _counts_as_outbound(link.kind, link.target):
                outbound.add(source)
            if resolved is not None:
                inbound.add(resolved)
    unlinked = [path for path in parsed if path not in outbound and path not in inbound]
    return tuple(sorted(unlinked))


def _read_notes(vault_root: Path) -> dict[str, Note]:
    parsed: dict[str, Note] = {}
    root = vault_root.resolve()
    for relative in _visible_notes(root):
        try:
            parsed[relative] = parse_note(root, Path(relative))
        except (VaultPathError, VaultValidationError):
            continue
    return parsed


def _visible_notes(root: Path) -> tuple[str, ...]:
    found: list[str] = []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [name for name in dirnames if not name.startswith(".")]
        for name in filenames:
            if name.startswith(".") or not name.endswith(".md"):
                continue
            try:
                relative = (Path(dirpath) / name).resolve().relative_to(root).as_posix()
            except ValueError:
                continue
            if _has_hidden_segment(relative):
                continue
            found.append(relative)
    return tuple(found)


def _has_hidden_segment(relative: str) -> bool:
    return any(part.startswith(".") for part in relative.split("/"))


def _counts_as_outbound(kind: LinkKind, target: str) -> bool:
    if kind in {LinkKind.WIKILINK, LinkKind.EMBED}:
        return True
    return kind is LinkKind.MARKDOWN and _markdown_note_target(target) is not None


def _resolved_target(
    source: str,
    kind: LinkKind,
    target: str,
    notes: set[str],
) -> str | None:
    if kind in {LinkKind.WIKILINK, LinkKind.EMBED}:
        return _resolve_wikilink(target, notes)
    if kind is LinkKind.MARKDOWN:
        return _resolve_markdown(source, target, notes)
    return None


def _markdown_note_target(target: str) -> str | None:
    if _SCHEME.match(target):
        return None
    base = target.split("#", 1)[0].split("?", 1)[0].strip()
    if not base.endswith(".md"):
        return None
    return base


def _resolve_markdown(source: str, target: str, notes: set[str]) -> str | None:
    raw = _markdown_note_target(target)
    if raw is None:
        return None
    parent = source.rsplit("/", 1)[0] if "/" in source else ""
    joined = f"{parent}/{raw}" if parent else raw
    normalized = _normalize_md(joined)
    if normalized is None or normalized not in notes:
        return None
    return normalized


def _resolve_wikilink(target: str, notes: set[str]) -> str | None:
    """Path con ``/`` matchea un concept_id. Un nombre suelto matchea el stem, si es único."""
    cleaned = target.strip()
    if cleaned == "":
        return None
    key = cleaned.removesuffix(".md")
    by_concept = {path.removesuffix(".md"): path for path in notes}
    if "/" in key:
        return by_concept.get(key)
    stem_hits = [path for path in notes if Path(path).stem == Path(key).name]
    if len(stem_hits) == 1:
        return stem_hits[0]
    return None


def _normalize_md(path: str) -> str | None:
    parts: list[str] = []
    for part in path.split("/"):
        if part in {"", "."}:
            continue
        if part == "..":
            if not parts:
                return None
            parts.pop()
            continue
        if part.startswith("."):
            return None
        parts.append(part)
    if not parts:
        return None
    normalized = "/".join(parts)
    if not normalized.endswith(".md"):
        return None
    return normalized
