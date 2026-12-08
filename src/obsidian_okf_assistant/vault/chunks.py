"""Corte de notas en ``ConceptChunk`` por encabezados ATX."""

from __future__ import annotations

import hashlib
import re
import unicodedata

from obsidian_okf_assistant.vault.models import ConceptChunk, Note

_ATX = re.compile(r"^(#{1,6})[ \t]+(.+?)\s*$")
_TRAILING_HASHES = re.compile(r"[ \t]+#+\s*$")
_FENCE = re.compile(r"^( {0,3})(`{3,}|~{3,})(.*)$")


def heading_slug(heading: str) -> str:
    """Slug del encabezado según la spec: casefold, ``_`` y espacios a ``-``."""
    folded = heading.casefold()
    translated = []
    for char in folded:
        if char == "_" or char.isspace():
            translated.append("-")
        elif char == "-" or char.isalpha() or char.isdigit():
            translated.append(char)
    slug = "".join(translated)
    return re.sub(r"-{2,}", "-", slug).strip("-")


def normalize_chunk_text(text: str) -> str:
    """NFC, LF, sin espacios finales ni líneas en blanco en los extremos."""
    normalized = unicodedata.normalize("NFC", text).replace("\r\n", "\n").replace("\r", "\n")
    lines = [line.rstrip(" \t") for line in normalized.split("\n")]
    start = 0
    end = len(lines)
    while start < end and lines[start] == "":
        start += 1
    while end > start and lines[end - 1] == "":
        end -= 1
    return "\n".join(lines[start:end])


def build_chunks(note: Note) -> tuple[ConceptChunk, ...]:
    """Parte ``note.body`` en chunks. No escribe y no mira el disco."""
    sections = _sections(note.body)
    has_heading = any(heading is not None for heading, _lines in sections)
    pieces: list[tuple[str, str]] = []
    for heading, lines in sections:
        text = normalize_chunk_text("\n".join(lines))
        if heading is None:
            if text == "" and has_heading:
                continue
            slug = ""
        else:
            slug = heading_slug(heading)
        pieces.append((slug, text))

    counts: dict[tuple[str, str], int] = {}
    chunks: list[ConceptChunk] = []
    for slug, text in pieces:
        key = (slug, text)
        counts[key] = counts.get(key, 0) + 1
        occurrence = counts[key]
        digest = hashlib.sha256(text.encode("utf-8")).hexdigest()[:8]
        chunk_id = f"{note.concept_id}#{slug}@{digest}"
        if occurrence > 1:
            chunk_id = f"{chunk_id}-{occurrence}"
        chunks.append(
            ConceptChunk(
                concept_id=note.concept_id,
                chunk_id=chunk_id,
                source_path=note.source_path,
                heading_slug=slug,
                text=text,
            )
        )
    return tuple(chunks)


def _sections(body: str) -> list[tuple[str | None, list[str]]]:
    sections: list[tuple[str | None, list[str]]] = [(None, [])]
    in_fence = False
    fence_char = ""
    fence_len = 0
    for line in body.split("\n"):
        if in_fence:
            sections[-1][1].append(line)
            if _closes_fence(line, fence_char, fence_len):
                in_fence = False
            continue
        opener = _FENCE.match(line)
        if opener is not None:
            marker = opener.group(2)
            fence_char = marker[0]
            fence_len = len(marker)
            in_fence = True
            sections[-1][1].append(line)
            continue
        heading = _heading_text(line)
        if heading is not None:
            sections.append((heading, []))
            continue
        sections[-1][1].append(line)
    return sections


def _heading_text(line: str) -> str | None:
    match = _ATX.match(line)
    if match is None:
        return None
    return _TRAILING_HASHES.sub("", match.group(2)).strip()


def _closes_fence(line: str, fence_char: str, fence_len: int) -> bool:
    match = _FENCE.match(line)
    if match is None:
        return False
    marker = match.group(2)
    info = match.group(3)
    return marker[0] == fence_char and len(marker) >= fence_len and info.strip() == ""
