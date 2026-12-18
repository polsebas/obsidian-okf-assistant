"""Renombre de un área, una nota o un tag. El plan no toca el disco."""

from __future__ import annotations

import difflib
import hashlib
import os
import re
import tempfile
from enum import StrEnum
from pathlib import Path
from typing import Protocol

import yaml
from pydantic import BaseModel, ConfigDict

from obsidian_okf_assistant.agent.errors import AgentError
from obsidian_okf_assistant.agent.onboarding import normalize_slug
from obsidian_okf_assistant.agent.schema_catalog import (
    INDEX_END,
    INDEX_NAME,
    INDEX_START,
    NOTE_TYPE_FOLDERS,
    SCHEMA_PATH,
    SchemaCatalog,
    safe_folder_name,
)
from obsidian_okf_assistant.vault.errors import (
    VaultConflictError,
    VaultPathError,
    VaultValidationError,
)
from obsidian_okf_assistant.vault.parse import parse_text
from obsidian_okf_assistant.vault.validate import ValidationEngine

_RESERVED = frozenset({".assistant", ".trash", ".obsidian", "_meta"})
_WIKI = re.compile(r"\[\[([^\]|#\n]+)(#[^\]|\n]*)?(\|[^\]]*)?\]\]")
_MARKDOWN = re.compile(r"\[([^\]]*)\]\(([^)\s]+)\)")
_TASKS = "_meta/tareas.md"
_REMINDERS = "_meta/recordatorios.md"


class RenameKind(StrEnum):
    """Cómo interpretar el nombre viejo."""

    AUTO = "auto"
    AREA = "area"
    NOTE = "note"
    TAG = "tag"


class PlannedFileMove(BaseModel):
    """Un `.md` que cambia de path."""

    model_config = ConfigDict(frozen=True)

    old_path: str
    new_path: str
    expected_sha256: str
    new_content: str


class PlannedFileUpdate(BaseModel):
    """Un `.md` que se queda y cambia de texto."""

    model_config = ConfigDict(frozen=True)

    path: str
    expected_sha256: str
    new_content: str


class RenamePlan(BaseModel):
    """Todo lo que la tarjeta va a aplicar, todavía sin escribir."""

    model_config = ConfigDict(frozen=True)

    kind: RenameKind
    old_name: str
    new_name: str
    summary: str
    unified_diff: str
    file_moves: tuple[PlannedFileMove, ...] = ()
    file_updates: tuple[PlannedFileUpdate, ...] = ()
    old_area_dir: str | None = None
    scope_rename: tuple[str, str] | None = None
    source_path: str = ""

    def canonical(self) -> dict[str, object]:
        return {
            "file_moves": [
                {
                    "expected_sha256": item.expected_sha256,
                    "new_content": item.new_content,
                    "new_path": item.new_path,
                    "old_path": item.old_path,
                }
                for item in self.file_moves
            ],
            "file_updates": [
                {
                    "expected_sha256": item.expected_sha256,
                    "new_content": item.new_content,
                    "path": item.path,
                }
                for item in self.file_updates
            ],
            "kind": self.kind.value,
            "new_name": self.new_name,
            "old_area_dir": self.old_area_dir,
            "old_name": self.old_name,
            "scope_rename": list(self.scope_rename) if self.scope_rename else None,
            "source_path": self.source_path,
        }

    def touched_paths(self) -> tuple[str, ...]:
        found: list[str] = []
        for item in self.file_moves:
            for path in (item.old_path, item.new_path):
                if path not in found:
                    found.append(path)
        for update in self.file_updates:
            if update.path not in found:
                found.append(update.path)
        return tuple(found)


class RenameRolledBack(AgentError):
    """El disco volvió al backup. La mutación no queda incierta."""


class RenameRollbackFailed(AgentError):
    """No se pudo restaurar. Hay que mirar el vault a mano."""


class RenameIOFault(Protocol):
    """Gancho de prueba. En producción no se usa."""

    def on_write(self, relative: str) -> None:
        """Antes de escribir un destino."""

    def on_restore(self, relative: str) -> None:
        """Antes de copiar un backup de vuelta."""


def build_rename_plan(
    vault_root: Path,
    old_name: str,
    new_name: str,
    kind: RenameKind | str = RenameKind.AUTO,
) -> RenamePlan:
    """Arma el plan. No escribe archivos."""
    mode = _kind(kind)
    _reject_destination(new_name)
    texts = _read_notes(vault_root)
    resolved = _resolve(vault_root, texts, old_name.strip(), mode)
    new_label = new_name.strip()
    if resolved.mode == "area":
        return _plan_area(vault_root, texts, resolved, new_label)
    if resolved.mode == "note":
        return _plan_note(vault_root, texts, resolved, new_label)
    return _plan_tag(vault_root, texts, resolved, new_label)


def execute_rename_plan(
    vault_root: Path,
    assistant_dir: Path,
    plan: RenamePlan,
    command_id: str,
    *,
    rename_scope: object | None = None,
    rename_pending: object | None = None,
    fault: RenameIOFault | None = None,
) -> None:
    """Aplica el plan. Si falla, restaura el backup."""
    _verify_plan(vault_root, plan)
    originals = _backup(vault_root, assistant_dir, plan, command_id)
    written: list[str] = []
    try:
        for move in plan.file_moves:
            if move.old_path != move.new_path and _same(move.old_path, move.new_path):
                if _rename_case(vault_root, move.old_path, move.new_path, move.new_content, fault):
                    written.append(move.new_path)
                continue
            _atomic_write(vault_root, move.new_path, move.new_content, fault)
            written.append(move.new_path)
        for update in plan.file_updates:
            _atomic_write(vault_root, update.path, update.new_content, fault)
        for move in plan.file_moves:
            if _same(move.old_path, move.new_path):
                continue
            (vault_root / move.old_path).unlink(missing_ok=True)
        if plan.old_area_dir:
            _prune_empty(vault_root / plan.old_area_dir)
        if plan.scope_rename is not None:
            old_scope, new_scope = plan.scope_rename
            if callable(rename_scope):
                rename_scope(old_scope, new_scope)
            if callable(rename_pending):
                rename_pending(old_scope, new_scope)
    except (RenameRolledBack, RenameRollbackFailed, VaultConflictError):
        raise
    except (OSError, VaultValidationError, VaultPathError) as exc:
        try:
            _restore(vault_root, originals, written, fault)
        except (OSError, VaultPathError) as restore_error:
            raise RenameRollbackFailed(str(restore_error)) from exc
        raise RenameRolledBack("se revirtió el renombre") from exc


def rebase_rename_plan(vault_root: Path, plan: RenamePlan) -> RenamePlan:
    """Rearma índices y esquema si otra tarjeta ya los cambió.

    Los archivos movidos conservan el hash aprobado. Si uno de esos cambió
    en disco, el chequeo optimista sigue frenando la tarjeta.
    """
    drifted = {
        update.path
        for update in plan.file_updates
        if _is_derived(update.path) and _file_sha(vault_root, update.path) != update.expected_sha256
    }
    if not drifted:
        return plan
    try:
        fresh = build_rename_plan(vault_root, plan.old_name, plan.new_name, plan.kind)
    except AgentError:
        return plan
    approved_moves = {(item.old_path, item.new_path) for item in plan.file_moves}
    fresh_moves = {(item.old_path, item.new_path) for item in fresh.file_moves}
    if approved_moves != fresh_moves:
        return plan
    fresh_updates = {item.path: item for item in fresh.file_updates}
    kept: list[PlannedFileUpdate] = []
    for update in plan.file_updates:
        if update.path not in drifted:
            kept.append(update)
            continue
        replacement = fresh_updates.get(update.path)
        if replacement is not None:
            kept.append(replacement)
    return plan.model_copy(update={"file_updates": tuple(kept)})


def plan_digest(plan: RenamePlan) -> str:
    import json

    raw = json.dumps(plan.canonical(), ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def paths_in_rename_payload(payload: object) -> tuple[str, ...]:
    if not isinstance(payload, dict):
        return ()
    raw_plan = payload.get("plan")
    if not isinstance(raw_plan, dict):
        return ()
    try:
        return RenamePlan.model_validate(raw_plan).touched_paths()
    except ValueError:
        return ()


class _Target(BaseModel):
    model_config = ConfigDict(frozen=True)

    mode: str
    folder: str = ""
    slug: str = ""
    label: str = ""
    note_path: str = ""
    tag: str = ""


def _plan_area(
    vault_root: Path,
    texts: dict[str, str],
    target: _Target,
    new_label: str,
) -> RenamePlan:
    folder = safe_folder_name(new_label, normalize_slug(new_label))
    new_slug = normalize_slug(folder)
    if new_slug == "":
        raise AgentError("el nombre nuevo no sirve como área")
    _reject_destination(folder)
    if (vault_root / folder).exists() and not _same(folder, target.folder):
        raise AgentError(f"ya existe {folder}")
    move_map = {
        path: f"{folder}{path[len(target.folder):]}"
        for path in texts
        if path == f"{target.folder}/{INDEX_NAME}" or path.startswith(f"{target.folder}/")
    }
    for new_path in move_map.values():
        _reject_destination(new_path)
        old_path = _inverse(move_map, new_path)
        if (vault_root / new_path).exists() and not _same(old_path, new_path):
            raise AgentError(f"ya existe {new_path}")
    rewritten = _rewrite_tree(
        texts,
        move_map,
        area_slug=(target.slug, new_slug),
        stem_map={},
        folder_pair=(target.folder, folder),
    )
    index_path = f"{folder}/{INDEX_NAME}"
    base = rewritten.get(index_path, _fresh_index(folder, new_slug))
    rewritten[index_path] = _fill_index(base, folder, new_slug, rewritten)
    if index_path not in move_map and f"{target.folder}/{INDEX_NAME}" in texts:
        move_map[f"{target.folder}/{INDEX_NAME}"] = index_path
    schema_source = rewritten.get(SCHEMA_PATH, texts.get(SCHEMA_PATH, ""))
    schema_source = _rewrite_links(schema_source, SCHEMA_PATH, SCHEMA_PATH, move_map, {}, (target.folder, folder))
    schema = _rewrite_schema(schema_source, target, folder, new_slug)
    if schema:
        rewritten[SCHEMA_PATH] = schema
    _rewrite_ops(rewritten, texts, target.slug, new_slug, folder_pair=(target.folder, folder))
    return _assemble(
        vault_root,
        texts,
        rewritten,
        move_map,
        kind=RenameKind.AREA,
        old_name=target.folder,
        new_name=folder,
        old_area_dir=target.folder,
        scope_rename=(target.slug, new_slug),
        source_path=f"{target.folder}/{INDEX_NAME}",
        summary=f"Renombrar el área {target.folder} a {folder}.",
    )


def _plan_note(
    vault_root: Path,
    texts: dict[str, str],
    target: _Target,
    new_label: str,
) -> RenamePlan:
    old_path = target.note_path
    new_path = _note_destination(old_path, new_label)
    _reject_destination(new_path)
    if (vault_root / new_path).exists() and not _same(old_path, new_path):
        raise AgentError(f"ya existe {new_path}")
    move_map = {old_path: new_path}
    stem = Path(old_path).stem
    stem_map = {stem: new_path.removesuffix(".md")} if _stem_is_unique(texts, stem) else {}
    rewritten = _rewrite_tree(texts, move_map, area_slug=None, stem_map=stem_map, folder_pair=None)
    old_stem_title = stem.replace("-", " ")
    current = rewritten[new_path]
    rewritten[new_path] = _retitle(current, old_stem_title, Path(new_path).stem.replace("-", " "))
    area = _area_folder(vault_root, new_path)
    if area is not None:
        index_path = f"{area}/{INDEX_NAME}"
        if index_path in rewritten:
            rewritten[index_path] = _fill_index(rewritten[index_path], area, _area_scope(vault_root, area), rewritten)
    _rewrite_ops(rewritten, texts, stem, Path(new_path).stem)
    return _assemble(
        vault_root,
        texts,
        rewritten,
        move_map,
        kind=RenameKind.NOTE,
        old_name=old_path,
        new_name=new_path,
        old_area_dir=None,
        scope_rename=None,
        source_path=old_path,
        summary=f"Renombrar la nota {old_path} a {new_path}.",
    )


def _plan_tag(
    vault_root: Path,
    texts: dict[str, str],
    target: _Target,
    new_label: str,
) -> RenamePlan:
    new_tag = normalize_slug(new_label.lstrip("#"))
    if new_tag == "":
        raise AgentError("el tag nuevo está vacío")
    rewritten: dict[str, str] = {}
    for path, text in texts.items():
        if path in {SCHEMA_PATH, _TASKS, _REMINDERS}:
            continue
        updated = _retarget_tags(text, target.tag, new_tag)
        if updated != text:
            rewritten[path] = updated
    if SCHEMA_PATH in texts:
        rewritten[SCHEMA_PATH] = _replace_tag_text(_retarget_tags(texts[SCHEMA_PATH], target.tag, new_tag), target.tag, new_tag)
    _rewrite_ops(rewritten, texts, target.tag, new_tag)
    return _assemble(
        vault_root,
        texts,
        rewritten,
        {},
        kind=RenameKind.TAG,
        old_name=target.tag,
        new_name=new_tag,
        old_area_dir=None,
        scope_rename=None,
        source_path=SCHEMA_PATH if SCHEMA_PATH in texts else next(iter(rewritten), SCHEMA_PATH),
        summary=f"Renombrar el tag {target.tag} a {new_tag}.",
    )


def _assemble(
    vault_root: Path,
    originals: dict[str, str],
    rewritten: dict[str, str],
    move_map: dict[str, str],
    *,
    kind: RenameKind,
    old_name: str,
    new_name: str,
    old_area_dir: str | None,
    scope_rename: tuple[str, str] | None,
    source_path: str,
    summary: str,
) -> RenamePlan:
    moves: list[PlannedFileMove] = []
    updates: list[PlannedFileUpdate] = []
    diffs: list[str] = []
    for old_path, new_path in sorted(move_map.items()):
        content = rewritten.get(new_path, originals[old_path])
        _require_note(new_path, content)
        digest = _sha_text(originals[old_path])
        moves.append(
            PlannedFileMove(
                old_path=old_path,
                new_path=new_path,
                expected_sha256=digest,
                new_content=content,
            )
        )
        diffs.append(_unified(old_path, originals[old_path], content))
    for path, content in sorted(rewritten.items()):
        if path in move_map.values() or path in move_map:
            continue
        if path not in originals or content == originals[path]:
            continue
        _require_note(path, content)
        updates.append(
            PlannedFileUpdate(
                path=path,
                expected_sha256=_sha_text(originals[path]),
                new_content=content,
            )
        )
        diffs.append(_unified(path, originals[path], content))
    if not moves and not updates:
        raise AgentError("el renombre no cambia ningún archivo")
    return RenamePlan(
        kind=kind,
        old_name=old_name,
        new_name=new_name,
        summary=summary,
        unified_diff="".join(diffs),
        file_moves=tuple(moves),
        file_updates=tuple(updates),
        old_area_dir=old_area_dir,
        scope_rename=scope_rename,
        source_path=source_path,
    )


def _rewrite_tree(
    texts: dict[str, str],
    move_map: dict[str, str],
    *,
    area_slug: tuple[str, str] | None,
    stem_map: dict[str, str],
    folder_pair: tuple[str, str] | None,
) -> dict[str, str]:
    rewritten: dict[str, str] = {}
    for path, text in texts.items():
        if path in {SCHEMA_PATH, _TASKS, _REMINDERS}:
            continue
        destination = move_map.get(path, path)
        updated = _rewrite_links(text, path, destination, move_map, stem_map, folder_pair)
        if area_slug is not None:
            updated = _retarget_scope(updated, area_slug[0], area_slug[1])
        if updated != text or destination != path:
            rewritten[destination] = updated
    return rewritten


def _rewrite_ops(
    rewritten: dict[str, str],
    texts: dict[str, str],
    old: str,
    new: str,
    folder_pair: tuple[str, str] | None = None,
) -> None:
    for path in (_TASKS, _REMINDERS):
        if path not in texts:
            continue
        text = texts[path]
        if folder_pair is not None:
            text = _rewrite_links(text, path, path, {}, {}, folder_pair)
        rewritten[path] = _replace_word(text, old, new)


def _resolve(vault_root: Path, texts: dict[str, str], old_name: str, kind: RenameKind) -> _Target:
    area = _match_area(vault_root, old_name)
    note = _match_note(texts, old_name)
    tag = _match_tag(texts, old_name)
    if kind is RenameKind.AREA:
        if area is None:
            raise AgentError(f"no hay un área {old_name}")
        return area
    if kind is RenameKind.NOTE:
        return _require_note_target(note, old_name)
    if kind is RenameKind.TAG:
        if tag is None:
            raise AgentError(f"no hay un tag {old_name}")
        return tag
    if area is not None:
        return area
    if note is not None:
        return _require_note_target(note, old_name)
    if tag is not None:
        return tag
    raise AgentError(f"no encontré {old_name}")


def _require_note_target(found: _Target | AgentError | None, old_name: str) -> _Target:
    if isinstance(found, AgentError):
        raise found
    if found is None:
        raise AgentError(f"no hay una nota {old_name}")
    return found


def _match_area(vault_root: Path, old_name: str) -> _Target | None:
    needle = old_name.casefold()
    slug = normalize_slug(old_name)
    catalog = SchemaCatalog.load(vault_root)
    for area in catalog.areas:
        if needle in {area.folder_name.casefold(), area.label.casefold(), area.id.casefold()} or (
            slug != "" and slug == area.id
        ):
            return _Target(mode="area", folder=area.folder_name, slug=area.id, label=area.label)
    root = vault_root.resolve()
    if not root.is_dir():
        return None
    for child in root.iterdir():
        if not child.is_dir() or child.name.startswith("."):
            continue
        if needle == child.name.casefold() and (child / INDEX_NAME).is_file():
            return _Target(
                mode="area",
                folder=child.name,
                slug=normalize_slug(child.name),
                label=child.name,
            )
    return None


def _match_note(texts: dict[str, str], old_name: str) -> _Target | AgentError | None:
    cleaned = old_name.strip().removesuffix(".md")
    direct = old_name if old_name.endswith(".md") else f"{cleaned}.md"
    visible = {path: text for path, text in texts.items() if not path.startswith("_meta/")}
    if direct in visible:
        return _Target(mode="note", note_path=direct)
    concept_hits = [path for path in visible if path.removesuffix(".md") == cleaned]
    if len(concept_hits) == 1:
        return _Target(mode="note", note_path=concept_hits[0])
    stem = Path(cleaned).name
    stem_hits = [path for path in visible if Path(path).stem.casefold() == stem.casefold()]
    if len(stem_hits) == 1:
        return _Target(mode="note", note_path=stem_hits[0])
    if len(stem_hits) > 1:
        listed = ", ".join(sorted(stem_hits))
        return AgentError(f"hay más de una nota {old_name}: {listed}")
    return None


def _match_tag(texts: dict[str, str], old_name: str) -> _Target | None:
    slug = normalize_slug(old_name.lstrip("#"))
    if slug == "":
        return None
    for path, text in texts.items():
        if _has_tag(text, slug) or (path == SCHEMA_PATH and _schema_mentions(text, slug)):
            return _Target(mode="tag", tag=slug)
    return None


def _schema_mentions(text: str, slug: str) -> bool:
    if slug == "":
        return False
    return re.search(rf"(?i)(?<!\w){re.escape(slug)}(?!\w)", text) is not None


def _has_tag(text: str, slug: str) -> bool:
    front, _body = _front(text)
    if front is None:
        return False
    try:
        loaded = yaml.safe_load(front)
    except yaml.YAMLError:
        return False
    if not isinstance(loaded, dict):
        return False
    raw = loaded.get("tags", ())
    if isinstance(raw, str):
        raw = [raw]
    if not isinstance(raw, list):
        return False
    return any(isinstance(item, str) and normalize_slug(item) == slug for item in raw)


def _note_destination(old_path: str, new_label: str) -> str:
    cleaned = new_label.strip()
    if "/" in cleaned or cleaned.endswith(".md"):
        path = cleaned if cleaned.endswith(".md") else f"{cleaned}.md"
        return path
    parent = old_path.rsplit("/", 1)[0] if "/" in old_path else ""
    stem = normalize_slug(cleaned) or cleaned
    name = f"{stem}.md"
    return f"{parent}/{name}" if parent else name


def _rewrite_links(
    text: str,
    source_old: str,
    source_new: str,
    move_map: dict[str, str],
    stem_map: dict[str, str],
    folder_pair: tuple[str, str] | None,
) -> str:
    spans = _fences(text)

    def wiki(match: re.Match[str]) -> str:
        if _inside(match.start(), spans):
            return match.group(0)
        mapped = _map_concept(match.group(1).strip(), move_map, stem_map, folder_pair)
        if mapped is None:
            return match.group(0)
        anchor = match.group(2) or ""
        alias = match.group(3) or ""
        return f"[[{mapped}{anchor}{alias}]]"

    def markdown(match: re.Match[str]) -> str:
        if _inside(match.start(), spans):
            return match.group(0)
        label, raw = match.group(1), match.group(2)
        resolved = _resolve_link(source_old, raw)
        if resolved is None:
            return match.group(0)
        mapped = move_map.get(resolved)
        if mapped is None and folder_pair is not None:
            old_folder, new_folder = folder_pair
            if resolved == f"{old_folder}.md" or resolved.startswith(f"{old_folder}/"):
                mapped = f"{new_folder}{resolved[len(old_folder):]}"
        if mapped is None:
            return match.group(0)
        suffix = ""
        if "#" in raw:
            suffix = raw[raw.find("#") :]
        relative = _relative(source_new, mapped)
        return f"[{label}]({relative}{suffix})"

    return _MARKDOWN.sub(markdown, _WIKI.sub(wiki, text))


def _map_concept(
    concept: str,
    move_map: dict[str, str],
    stem_map: dict[str, str],
    folder_pair: tuple[str, str] | None,
) -> str | None:
    cleaned = concept.removesuffix(".md")
    md = f"{cleaned}.md"
    if md in move_map:
        return move_map[md].removesuffix(".md")
    if folder_pair is not None:
        old_folder, new_folder = folder_pair
        if cleaned == old_folder or cleaned.startswith(f"{old_folder}/"):
            return f"{new_folder}{cleaned[len(old_folder):]}"
    stem = cleaned.rsplit("/", 1)[-1]
    if stem in stem_map and (cleaned == stem or cleaned.endswith(f"/{stem}")):
        return stem_map[stem]
    return None


def _retarget_scope(text: str, old_slug: str, new_slug: str) -> str:
    front, body = _front(text)
    if front is None:
        return text
    try:
        loaded = yaml.safe_load(front)
    except yaml.YAMLError:
        return text
    if not isinstance(loaded, dict):
        return text
    changed = False
    scope = loaded.get("scope")
    if isinstance(scope, str) and (normalize_slug(scope) == old_slug or scope.casefold() == old_slug):
        loaded["scope"] = new_slug
        changed = True
    tags = loaded.get("tags")
    if isinstance(tags, list):
        swapped = _swap_tags(tags, old_slug, new_slug)
        if swapped != tags:
            loaded["tags"] = swapped
            changed = True
    if not changed:
        return text
    return _join_front(loaded, body)


def _retarget_tags(text: str, old_tag: str, new_tag: str) -> str:
    front, body = _front(text)
    if front is None:
        return text
    try:
        loaded = yaml.safe_load(front)
    except yaml.YAMLError:
        return text
    if not isinstance(loaded, dict) or not isinstance(loaded.get("tags"), list):
        return text
    tags = loaded["tags"]
    if not isinstance(tags, list):
        return text
    swapped = _swap_tags(tags, old_tag, new_tag)
    if swapped == tags:
        return text
    loaded["tags"] = swapped
    return _join_front(loaded, body)


def _swap_tags(tags: list[object], old_tag: str, new_tag: str) -> list[object]:
    found: list[object] = []
    for item in tags:
        value: object = new_tag if isinstance(item, str) and normalize_slug(item) == old_tag else item
        if value not in found:
            found.append(value)
    return found


def _retitle(text: str, old_title: str, new_title: str) -> str:
    front, body = _front(text)
    if front is None:
        return text
    try:
        loaded = yaml.safe_load(front)
    except yaml.YAMLError:
        return text
    if not isinstance(loaded, dict):
        return text
    title = loaded.get("title")
    if not isinstance(title, str):
        return text
    if title.casefold() not in {old_title.casefold(), old_title.replace(" ", "-").casefold()}:
        return text
    loaded["title"] = new_title
    return _join_front(loaded, body)


def _rewrite_schema(text: str, target: _Target, folder: str, new_slug: str) -> str:
    if text == "":
        return text
    front, body = _front(text)
    if front is not None:
        text = _retarget_tags(_retarget_scope(text, target.slug, new_slug), target.slug, new_slug)
        front, body = _front(text)
    body_text = body if front is not None else text
    lines: list[str] = []
    for line in body_text.splitlines():
        if line.startswith("## ") and line[3:].strip().casefold() in {
            target.label.casefold(),
            target.folder.casefold(),
        }:
            lines.append(f"## {folder}")
            continue
        lines.append(_replace_tag_text(line, target.slug, new_slug))
    rewritten = "\n".join(lines)
    if body_text.endswith("\n"):
        rewritten += "\n"
    if front is None:
        return rewritten
    return _join_raw(front, rewritten if rewritten.startswith("\n") else f"\n{rewritten}")


def _replace_tag_text(text: str, old_tag: str, new_tag: str) -> str:
    text = _replace_word(text, old_tag, new_tag)
    return text.replace(f"#{old_tag}", f"#{new_tag}")


def _replace_word(text: str, old: str, new: str) -> str:
    if old == "":
        return text
    pattern = re.compile(rf"(?i)(?<!\w){re.escape(old)}(?!\w)")
    return pattern.sub(new, text)


def _fill_index(text: str, folder: str, scope: str, files: dict[str, str]) -> str:
    updated = _set_title_scope(text, folder, scope)
    block = _index_block(folder, files)
    return _replace_block(updated, block)


def _index_block(folder: str, files: dict[str, str]) -> str:
    groups: dict[str, list[str]] = {}
    prefix = f"{folder}/"
    for path, content in sorted(files.items()):
        if not path.startswith(prefix) or path.endswith(f"/{INDEX_NAME}"):
            continue
        relative = path[len(prefix) :]
        group = relative.split("/", 1)[0] if "/" in relative else "Raíz"
        if "/" not in relative:
            group = "Raíz"
        title = _title_of(content, Path(path).stem)
        groups.setdefault(group, []).append(f"- [[{path.removesuffix('.md')}|{title}]]")
    lines = [INDEX_START]
    ordered = [name for name in NOTE_TYPE_FOLDERS.values() if name in groups]
    ordered.extend(sorted(name for name in groups if name not in ordered))
    for group in ordered:
        lines.append(f"## {group}")
        lines.extend(groups[group])
        lines.append("")
    if lines[-1] == "":
        lines.pop()
    lines.append(INDEX_END)
    return "\n".join(lines)


def _set_title_scope(text: str, title: str, scope: str) -> str:
    front, body = _front(text)
    if front is None:
        return _fresh_index(title, scope) if INDEX_START not in text else text
    try:
        loaded = yaml.safe_load(front)
    except yaml.YAMLError:
        loaded = {}
    if not isinstance(loaded, dict):
        loaded = {}
    loaded["type"] = loaded.get("type") or "index"
    loaded["title"] = title
    loaded["scope"] = scope
    return _join_front(loaded, body)


def _fresh_index(title: str, scope: str) -> str:
    front = yaml.safe_dump(
        {"type": "index", "title": title, "scope": scope},
        allow_unicode=True,
        sort_keys=False,
    ).strip()
    return f"---\n{front}\n---\n\n{INDEX_START}\n{INDEX_END}\n"


def _replace_block(current: str, block: str) -> str:
    start = current.find(INDEX_START)
    end = current.find(INDEX_END)
    if start < 0 or end < start:
        suffix = "" if current.endswith("\n") else "\n"
        return f"{current}{suffix}\n{block}\n"
    return f"{current[:start]}{block}{current[end + len(INDEX_END):]}"


def _title_of(text: str, stem: str) -> str:
    front, body = _front(text)
    if front is not None:
        try:
            loaded = yaml.safe_load(front)
        except yaml.YAMLError:
            loaded = None
        if isinstance(loaded, dict) and isinstance(loaded.get("title"), str) and loaded["title"].strip():
            return " ".join(str(loaded["title"]).split())
    for line in body.splitlines():
        if line.startswith("# "):
            heading = line[2:].strip()
            if heading:
                return heading
    return stem


def _read_notes(vault_root: Path) -> dict[str, str]:
    found: dict[str, str] = {}
    root = vault_root.resolve()
    if not root.is_dir():
        return found
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [name for name in dirnames if not name.startswith(".")]
        for name in filenames:
            if name.startswith(".") or not name.endswith(".md"):
                continue
            path = Path(dirpath) / name
            relative = path.resolve().relative_to(root).as_posix()
            if any(part.startswith(".") for part in relative.split("/")):
                continue
            found[relative] = path.read_text(encoding="utf-8")
    return found


def _verify_plan(vault_root: Path, plan: RenamePlan) -> None:
    for move in plan.file_moves:
        _expect(vault_root, move.old_path, move.expected_sha256)
        if not _same(move.old_path, move.new_path) and (vault_root / move.new_path).exists():
            raise VaultConflictError(f"ya existe {move.new_path}")
    for update in plan.file_updates:
        _expect(vault_root, update.path, update.expected_sha256)


def _expect(vault_root: Path, relative: str, expected: str) -> None:
    path = vault_root / relative
    if not path.is_file():
        raise VaultConflictError(f"no está {relative}")
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    if digest != expected:
        raise VaultConflictError(f"sha256 distinto en {relative}")


def _backup(
    vault_root: Path,
    assistant_dir: Path,
    plan: RenamePlan,
    command_id: str,
) -> dict[str, bytes]:
    originals: dict[str, bytes] = {}
    paths = [item.old_path for item in plan.file_moves]
    paths.extend(item.path for item in plan.file_updates)
    for relative in dict.fromkeys(paths):
        data = (vault_root / relative).read_bytes()
        destination = assistant_dir / "backups" / command_id / relative
        destination.parent.mkdir(parents=True, exist_ok=True)
        _write_bytes(destination, data)
        seen = destination.read_bytes()
        if hashlib.sha256(seen).digest() != hashlib.sha256(data).digest():
            raise OSError(f"backup no verificado: {relative}")
        originals[relative] = data
    return originals


def _restore(
    vault_root: Path,
    originals: dict[str, bytes],
    written: list[str],
    fault: RenameIOFault | None,
) -> None:
    for relative in written:
        path = vault_root / relative
        if path.is_file() and relative not in originals:
            path.unlink()
    for relative, data in originals.items():
        if fault is not None:
            fault.on_restore(relative)
        destination = vault_root / relative
        destination.parent.mkdir(parents=True, exist_ok=True)
        _write_bytes(destination, data)


def _rename_case(
    vault_root: Path,
    old_path: str,
    new_path: str,
    content: str,
    fault: RenameIOFault | None,
) -> bool:
    """Cambia solo el casing. Devuelve True si el destino es otro archivo."""
    if fault is not None:
        fault.on_write(new_path)
    _require_note(new_path, content)
    destination = vault_root / new_path
    destination.parent.mkdir(parents=True, exist_ok=True)
    temporary = destination.with_name(f".{destination.name}.case")
    _write_bytes(temporary, content.encode("utf-8"))
    os.replace(temporary, destination)
    old = vault_root / old_path
    distinct = old.exists() and old.resolve() != destination.resolve()
    if distinct:
        old.unlink()
    return distinct


def _atomic_write(
    vault_root: Path,
    relative: str,
    content: str,
    fault: RenameIOFault | None,
) -> None:
    if fault is not None:
        fault.on_write(relative)
    _require_note(relative, content)
    destination = vault_root / relative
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


def _prune_empty(folder: Path) -> None:
    if not folder.is_dir():
        return
    for dirpath, dirnames, filenames in os.walk(folder, topdown=False):
        path = Path(dirpath)
        if filenames or dirnames:
            continue
        if path == folder:
            continue
        path.rmdir()
    if folder.is_dir() and not any(folder.iterdir()):
        folder.rmdir()


def _reject_destination(name: str) -> None:
    cleaned = name.strip()
    if cleaned == "":
        raise AgentError("el nombre nuevo está vacío")
    if "\\" in cleaned or cleaned.startswith("/"):
        raise AgentError(f"el destino no es relativo: {cleaned}")
    parts = cleaned.split("/")
    if any(part in {"", ".", ".."} for part in parts):
        raise AgentError(f"el destino no es seguro: {cleaned}")
    if "#" in cleaned or "@" in cleaned:
        raise AgentError(f"el destino tiene un delimitador: {cleaned}")
    if any(part.startswith(".") for part in parts):
        raise AgentError(f"el destino está oculto: {cleaned}")
    if parts[0] in _RESERVED:
        raise AgentError(f"el destino está reservado: {cleaned}")


def _kind(value: RenameKind | str) -> RenameKind:
    if isinstance(value, RenameKind):
        return value
    try:
        return RenameKind(value)
    except ValueError as exc:
        raise AgentError(f"kind desconocido: {value}") from exc


def _require_note(relative: str, content: str) -> None:
    try:
        ValidationEngine().require(parse_text(relative, content))
    except (VaultPathError, VaultValidationError) as exc:
        raise AgentError(f"la nota {relative} no pasa la validación: {exc}") from exc


def _front(text: str) -> tuple[str | None, str]:
    if not text.startswith("---\n"):
        return None, text
    end = text.find("\n---", 4)
    if end < 0:
        return None, text
    return text[4:end], text[end + 4 :]


def _join_front(loaded: dict[str, object], body: str) -> str:
    dumped = yaml.safe_dump(loaded, allow_unicode=True, sort_keys=False).strip()
    rest = body if body.startswith("\n") else f"\n{body}"
    return f"---\n{dumped}\n---{rest}"


def _join_raw(front: str, body: str) -> str:
    rest = body if body.startswith("\n") else f"\n{body}"
    return f"---\n{front.strip()}\n---{rest}"


def _fences(text: str) -> tuple[tuple[int, int], ...]:
    spans: list[tuple[int, int]] = []
    offset = 0
    marker: str | None = None
    start = 0
    for line in text.splitlines(keepends=True):
        stripped = line.lstrip()
        if marker is None and stripped.startswith(("```", "~~~")):
            marker = stripped[:3]
            start = offset
        elif marker is not None and stripped.startswith(marker):
            spans.append((start, offset + len(line)))
            marker = None
        offset += len(line)
    if marker is not None:
        spans.append((start, len(text)))
    return tuple(spans)


def _inside(pos: int, spans: tuple[tuple[int, int], ...]) -> bool:
    return any(start <= pos < end for start, end in spans)


def _resolve_link(source: str, target: str) -> str | None:
    raw = target.split("#", 1)[0].split("?", 1)[0].strip()
    if not raw.endswith(".md") or "://" in raw:
        return None
    parts = source.rsplit("/", 1)[0].split("/") if "/" in source else []
    parts = [part for part in parts if part]
    for part in raw.split("/"):
        if part in {"", "."}:
            continue
        if part == "..":
            if not parts:
                return None
            parts.pop()
            continue
        parts.append(part)
    return "/".join(parts)


def _relative(source: str, target: str) -> str:
    origin = source.rsplit("/", 1)[0].split("/") if "/" in source else []
    origin = [part for part in origin if part]
    dest = target.split("/")
    shared = 0
    while shared < len(origin) and shared < len(dest) and origin[shared] == dest[shared]:
        shared += 1
    hops = [".."] * (len(origin) - shared)
    return "/".join([*hops, *dest[shared:]]) or dest[-1]


def _stem_is_unique(texts: dict[str, str], stem: str) -> bool:
    hits = [
        path
        for path in texts
        if not path.startswith("_meta/") and Path(path).stem.casefold() == stem.casefold()
    ]
    return len(hits) == 1


def _area_folder(vault_root: Path, note_path: str) -> str | None:
    folder = note_path.split("/", 1)[0]
    if (vault_root / folder / INDEX_NAME).is_file() or SchemaCatalog.load(vault_root).area_for_path(note_path):
        return folder
    return None


def _area_scope(vault_root: Path, folder: str) -> str:
    catalog = SchemaCatalog.load(vault_root)
    for area in catalog.areas:
        if area.folder_name == folder:
            return area.id
    return normalize_slug(folder)


def _inverse(mapping: dict[str, str], new_path: str) -> str:
    for old, new in mapping.items():
        if new == new_path:
            return old
    return new_path


def _same(left: str, right: str) -> bool:
    return left.casefold() == right.casefold()


def _is_derived(path: str) -> bool:
    return path in {SCHEMA_PATH, _TASKS, _REMINDERS} or path.endswith(f"/{INDEX_NAME}")


def _file_sha(vault_root: Path, relative: str) -> str | None:
    path = vault_root / relative
    if not path.is_file():
        return None
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _sha_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _unified(path: str, old: str, new: str) -> str:
    return "".join(
        difflib.unified_diff(
            old.splitlines(keepends=True),
            new.splitlines(keepends=True),
            fromfile=path,
            tofile=path,
        )
    )


def _write_bytes(destination: Path, data: bytes) -> None:
    descriptor, temporary = tempfile.mkstemp(
        dir=destination.parent,
        prefix=f".{destination.name}.",
        suffix=".tmp",
    )
    try:
        with os.fdopen(descriptor, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, destination)
    except OSError:
        if Path(temporary).exists():
            Path(temporary).unlink()
        raise
