"""Catálogo ejecutable de ``_meta/schema.md`` y el índice de cada área."""

from __future__ import annotations

import os
import tempfile
from pathlib import Path

import yaml
from pydantic import BaseModel, ConfigDict

from obsidian_okf_assistant.agent.onboarding import normalize_slug
from obsidian_okf_assistant.vault.errors import VaultPathError, VaultValidationError
from obsidian_okf_assistant.vault.parse import parse_text

NOTE_TYPE_FOLDERS: dict[str, str] = {
    "project": "Proyectos",
    "reference": "Referencias",
    "meeting": "Reuniones",
    "decision": "Decisiones",
    "note": "Notas",
}
SCHEMA_PATH = "_meta/schema.md"
INDEX_NAME = "_index.md"
INDEX_START = "<!-- assistant:index:start -->"
INDEX_END = "<!-- assistant:index:end -->"
_SKIP_HEADINGS = frozenset({"relaciones", "esquema"})
_FOLDER_ORDER = tuple(NOTE_TYPE_FOLDERS.values())


class SchemaCatalogArea(BaseModel):
    """Un área materializable. ``folder_name`` es seguro para el disco."""

    model_config = ConfigDict(frozen=True)

    id: str
    label: str
    folder_name: str
    tags: tuple[str, ...] = ()


class SchemaCatalog(BaseModel):
    """Áreas y el conjunto de tags ya declarados."""

    model_config = ConfigDict(frozen=True)

    areas: tuple[SchemaCatalogArea, ...] = ()
    all_tags: frozenset[str] = frozenset()

    @staticmethod
    def load(vault_root: Path) -> SchemaCatalog:
        """Lee el esquema. Sin archivo, o si no se puede leer, devuelve uno vacío."""
        path = vault_root / SCHEMA_PATH
        if not path.is_file():
            return SchemaCatalog()
        try:
            text = path.read_text(encoding="utf-8")
        except (OSError, UnicodeError):
            return SchemaCatalog()
        return _parse_schema(text)

    def area_by_id(self, area_id: str) -> SchemaCatalogArea | None:
        for area in self.areas:
            if area.id == area_id:
                return area
        return None

    def area_for_path(self, source_path: str) -> SchemaCatalogArea | None:
        head = source_path.split("/", 1)[0]
        for area in self.areas:
            if area.folder_name == head:
                return area
        return None


def materialize_area_scaffolding(vault_root: Path, catalog: SchemaCatalog) -> tuple[str, ...]:
    """Crea carpeta e índice de cada área si todavía no existen."""
    created: list[str] = []
    for area in catalog.areas:
        folder = vault_root / area.folder_name
        if not folder.is_dir():
            folder.mkdir(parents=True, exist_ok=True)
            created.append(f"{area.folder_name}/")
        index = folder / INDEX_NAME
        if index.is_file():
            continue
        relative = f"{area.folder_name}/{INDEX_NAME}"
        _publish(vault_root, relative, _fresh_index(area))
        created.append(relative)
    return tuple(created)


def refresh_area_index(vault_root: Path, area: SchemaCatalogArea) -> bool:
    """Reescribe solo el bloque automático del índice."""
    relative = f"{area.folder_name}/{INDEX_NAME}"
    path = vault_root / area.folder_name / INDEX_NAME
    if not path.is_file():
        return False
    try:
        current = path.read_text(encoding="utf-8")
    except (OSError, UnicodeError):
        return False
    updated = _replace_block(current, _index_block(vault_root, area))
    if updated == current:
        return False
    _publish(vault_root, relative, updated)
    return True


def safe_folder_name(label: str, fallback: str) -> str:
    """Nombre de carpeta legible, sin separadores ni un punto al inicio."""
    chars: list[str] = []
    for char in label.strip():
        if char in "/\\#@:*?\"<>|" or ord(char) < 32:
            chars.append(" ")
        else:
            chars.append(char)
    cleaned = " ".join("".join(chars).replace("..", " ").split())
    while cleaned.startswith("."):
        cleaned = cleaned[1:].lstrip()
    if cleaned in {"", ".", ".."}:
        cleaned = fallback.strip() or "area"
    return cleaned


def _parse_schema(text: str) -> SchemaCatalog:
    front_tags, body = _split(text)
    areas: list[SchemaCatalogArea] = []
    seen_ids: set[str] = set()
    seen_folders: set[str] = set()
    label = ""
    bucket: list[str] = []
    skipped = False

    def flush() -> None:
        if label == "" or skipped:
            return
        area = _area(label, bucket, seen_ids, seen_folders)
        if area is None:
            return
        areas.append(area)
        seen_ids.add(area.id)
        seen_folders.add(area.folder_name)

    for line in body.splitlines():
        if line.startswith("## "):
            flush()
            label = line[3:].strip()
            bucket = []
            skipped = label.casefold() in _SKIP_HEADINGS
            continue
        tag = _tag_line(line)
        if tag is not None and not skipped:
            bucket.append(tag)
    flush()
    tags = set(front_tags)
    for area in areas:
        tags.update(area.tags)
    return SchemaCatalog(areas=tuple(areas), all_tags=frozenset(tags))


def _area(
    label: str,
    tags: list[str],
    seen_ids: set[str],
    seen_folders: set[str],
) -> SchemaCatalogArea | None:
    base = normalize_slug(label)
    if base == "":
        return None
    area_id = base
    suffix = 2
    while area_id in seen_ids:
        area_id = f"{base}-{suffix}"
        suffix += 1
    folder = safe_folder_name(label, area_id)
    folder_base = folder
    suffix = 2
    while folder in seen_folders:
        folder = f"{folder_base} {suffix}"
        suffix += 1
    unique: list[str] = []
    for tag in tags:
        if tag not in unique:
            unique.append(tag)
    return SchemaCatalogArea(
        id=area_id,
        label=label,
        folder_name=folder,
        tags=tuple(unique),
    )


def _tag_line(line: str) -> str | None:
    text = line.strip()
    if text.startswith(("- ", "* ")):
        text = text[2:].strip()
    if not text.startswith("#") or text.startswith("##"):
        return None
    slug = normalize_slug(text.lstrip("#"))
    if slug == "":
        return None
    return slug


def _split(text: str) -> tuple[tuple[str, ...], str]:
    if not text.startswith("---\n"):
        return (), text
    end = text.find("\n---", 4)
    if end < 0:
        return (), text
    raw = text[4:end]
    body = text[end + 4 :].removeprefix("\n")
    try:
        loaded = yaml.safe_load(raw)
    except yaml.YAMLError:
        return (), body
    tags: list[str] = []
    if isinstance(loaded, dict):
        raw_tags = loaded.get("tags", ())
        if isinstance(raw_tags, list):
            for item in raw_tags:
                if not isinstance(item, str):
                    continue
                slug = normalize_slug(item.lstrip("#"))
                if slug and slug not in tags:
                    tags.append(slug)
    return tuple(tags), body


def _fresh_index(area: SchemaCatalogArea) -> str:
    front = yaml.safe_dump(
        {"type": "index", "title": area.label, "scope": area.id},
        allow_unicode=True,
        sort_keys=False,
    ).strip()
    block = f"{INDEX_START}\n{INDEX_END}"
    return f"---\n{front}\n---\n\n{block}\n"


def _index_block(vault_root: Path, area: SchemaCatalogArea) -> str:
    groups: dict[str, list[str]] = {}
    root = vault_root / area.folder_name
    if not root.is_dir():
        return f"{INDEX_START}\n{INDEX_END}"
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(name for name in dirnames if not name.startswith("."))
        for name in sorted(filenames):
            if name.startswith(".") or not name.endswith(".md") or name == INDEX_NAME:
                continue
            path = Path(dirpath) / name
            relative = path.relative_to(vault_root).as_posix()
            group = path.parent.name if path.parent != root else "Raíz"
            title = _note_title(path, name)
            groups.setdefault(group, []).append(f"- [[{relative[:-3]}|{title}]]")
    lines = [INDEX_START]
    ordered = [name for name in _FOLDER_ORDER if name in groups]
    ordered.extend(sorted(name for name in groups if name not in ordered))
    for group in ordered:
        lines.append(f"## {group}")
        lines.extend(groups[group])
        lines.append("")
    if lines[-1] == "":
        lines.pop()
    lines.append(INDEX_END)
    return "\n".join(lines)


def _note_title(path: Path, filename: str) -> str:
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeError):
        return filename.removesuffix(".md")
    _tags, body = _split(text)
    if text.startswith("---\n"):
        end = text.find("\n---", 4)
        if end > 0:
            try:
                loaded = yaml.safe_load(text[4:end])
            except yaml.YAMLError:
                loaded = None
            if isinstance(loaded, dict):
                title = loaded.get("title")
                if isinstance(title, str) and title.strip():
                    return " ".join(title.split())
    for line in body.splitlines():
        if line.startswith("# "):
            heading = line[2:].strip()
            if heading:
                return heading
    return filename.removesuffix(".md")


def _replace_block(current: str, block: str) -> str:
    start = current.find(INDEX_START)
    end = current.find(INDEX_END)
    if start < 0 or end < start:
        suffix = "" if current.endswith("\n") else "\n"
        return f"{current}{suffix}\n{block}\n"
    close = end + len(INDEX_END)
    return f"{current[:start]}{block}{current[close:]}"


def _publish(vault_root: Path, relative: str, content: str) -> None:
    from obsidian_okf_assistant.vault.validate import ValidationEngine

    destination = vault_root / relative
    if ".." in Path(relative).parts or relative.startswith("/"):
        raise VaultPathError(f"path inválido: {relative}")
    ValidationEngine().require(parse_text(relative, content))
    destination.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary = tempfile.mkstemp(
        dir=destination.parent,
        prefix=f".{destination.name}.",
        suffix=".tmp",
    )
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, destination)
    except OSError:
        if Path(temporary).exists():
            Path(temporary).unlink()
        raise
    except VaultValidationError:
        if Path(temporary).exists():
            Path(temporary).unlink()
        raise
