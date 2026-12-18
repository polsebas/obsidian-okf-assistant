"""Ruteo de notas. El modelo propone JSON y Python decide la ruta."""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Callable
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path
from typing import Literal, Protocol
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import yaml
from pydantic import BaseModel, ConfigDict

from obsidian_okf_assistant.agent.errors import AgentError
from obsidian_okf_assistant.agent.models import ApprovalCard
from obsidian_okf_assistant.agent.onboarding import normalize_slug
from obsidian_okf_assistant.agent.schema_catalog import (
    NOTE_TYPE_FOLDERS,
    SchemaCatalog,
    materialize_area_scaffolding,
    refresh_area_index,
)
from obsidian_okf_assistant.memory.engine import MemoryEngine
from obsidian_okf_assistant.memory.models import MemoryQuery
from obsidian_okf_assistant.memory.redaction import redact_and_truncate
from obsidian_okf_assistant.vault.models import WriteRequest
from obsidian_okf_assistant.vault.parse import resolve_inside_vault
from obsidian_okf_assistant.vault.repository import VaultRepository

_WIKILINK = re.compile(r"!?\[\[[^\]]+\]\]")
_MAX_CANDIDATES = 5


class NoteType(StrEnum):
    """Tipo de nota. La carpeta sale de ``NOTE_TYPE_FOLDERS``."""

    NOTE = "note"
    PROJECT = "project"
    REFERENCE = "reference"
    MEETING = "meeting"
    DECISION = "decision"


class RouteConfidence(StrEnum):
    """Alta escribe en el área. Baja cae en ``Inbox/``."""

    HIGH = "high"
    LOW = "low"


class CandidateNote(BaseModel):
    """Nota ya indexada que el plan puede citar."""

    model_config = ConfigDict(frozen=True)

    concept_id: str
    source_path: str
    title: str
    note_type: str
    tags: tuple[str, ...] = ()
    snippet: str = ""


class NoteRoutePlan(BaseModel):
    """Plan ya recortado por Python."""

    model_config = ConfigDict(frozen=True)

    action: Literal["create", "append"]
    target_concept_id: str | None = None
    area_id: str | None = None
    note_type: NoteType = NoteType.NOTE
    title: str
    tags: tuple[str, ...] = ()
    related_concepts: tuple[str, ...] = ()
    confidence: RouteConfidence = RouteConfidence.LOW
    body: str
    new_tags: tuple[str, ...] = ()


class OrganizeItem(BaseModel):
    """Una nota de ``Inbox/`` y qué se propone hacer."""

    model_config = ConfigDict(frozen=True)

    source_path: str
    disposition: Literal["move", "merge", "keep_in_inbox"]
    destination_path: str | None = None
    command_id: str | None = None
    title: str = ""
    tags: tuple[str, ...] = ()
    related_concepts: tuple[str, ...] = ()


class OrganizeReport(BaseModel):
    """Resultado de ``/organize``."""

    model_config = ConfigDict(frozen=True)

    items: tuple[OrganizeItem, ...] = ()


class _MoveCards(Protocol):
    def prepare_write(self, task_id: str, request: WriteRequest, summary: str) -> ApprovalCard:
        """Tarjeta de escritura."""

    def prepare_move(
        self,
        task_id: str,
        *,
        source_path: str,
        destination_path: str,
        content: str,
        area_id: str,
        summary: str,
    ) -> ApprovalCard:
        """Tarjeta para sacar una nota de ``Inbox/``."""

    def prepare_merge(
        self,
        task_id: str,
        *,
        source_path: str,
        destination_path: str,
        content: str,
        area_id: str,
        summary: str,
    ) -> ApprovalCard:
        """Tarjeta para anexar y archivar el origen."""


class NoteOrchestrator:
    """Clasifica, escribe o deja la tarjeta. No inventa enlaces."""

    def __init__(
        self,
        *,
        vault: VaultRepository,
        memory: MemoryEngine,
        classify_fn: Callable[[str], str],
        approvals: _MoveCards,
        mark_dirty: Callable[[], None],
        ensure_task: Callable[[str, str], None] | None = None,
        clock_fn: Callable[[], datetime] | None = None,
        timezone_name: str = "UTC",
    ) -> None:
        self.vault = vault
        self.memory = memory
        self.classify_fn = classify_fn
        self.approvals = approvals
        self.mark_dirty = mark_dirty
        self.ensure_task = ensure_task
        self._clock = clock_fn or (lambda: datetime.now(UTC))
        self.timezone_name = timezone_name

    def capture(
        self,
        content: str,
        title_hint: str | None,
        *,
        task_id: str,
        inbox_mode: str,
    ) -> str:
        clean = redact_and_truncate(content).text.strip()
        if clean == "":
            raise AgentError("el texto está vacío")
        catalog = SchemaCatalog.load(self.vault.vault_root)
        candidates = retrieve_candidates(self.memory, self.vault.vault_root, clean, None)
        plan = classify_note(
            clean,
            catalog,
            candidates,
            self.classify_fn,
            title_hint=title_hint,
        )
        if plan.action == "append" and plan.target_concept_id is not None:
            target = _candidate(candidates, plan.target_concept_id)
            if target is not None:
                return self._append(task_id, plan, target)
        path, markdown = render_note_markdown(
            plan,
            candidates,
            vault_root=self.vault.vault_root,
            created_at=self._stamp(),
        )
        if inbox_mode == "approval_gated":
            card = self.approvals.prepare_write(
                task_id,
                WriteRequest(source_path=path, content=markdown, expected_sha256=None),
                f"crear {path}",
            )
            return f"PREPARED {card.command_id}\n{_facts(plan, path)}"
        self._write_new(catalog, path, markdown)
        return _facts(plan, path, created=True)

    def plan_inbox_organization(
        self,
        *,
        limit: int = 10,
        dry_run: bool = False,
        task_id: str,
    ) -> OrganizeReport:
        catalog = SchemaCatalog.load(self.vault.vault_root)
        items: list[OrganizeItem] = []
        for source_path in _inbox_notes(self.vault.vault_root, limit):
            raw = _read(self.vault.vault_root, source_path)
            concept = source_path.removesuffix(".md")
            clean = redact_and_truncate(raw).text.strip() or raw.strip()
            candidates = retrieve_candidates(
                self.memory,
                self.vault.vault_root,
                clean,
                concept,
            )
            plan = classify_note(clean, catalog, candidates, self.classify_fn, title_hint=None)
            items.append(
                self._organize_one(
                    catalog,
                    source_path,
                    plan,
                    candidates,
                    dry_run=dry_run,
                    task_id=self._task_for(source_path, task_id),
                )
            )
        return OrganizeReport(items=tuple(items))

    def _append(self, task_id: str, plan: NoteRoutePlan, target: CandidateNote) -> str:
        current = _read(self.vault.vault_root, target.source_path)
        updated = build_append_markdown(current, plan, self._day())
        expected = hashlib.sha256(current.encode("utf-8")).hexdigest()
        card = self.approvals.prepare_write(
            task_id,
            WriteRequest(
                source_path=target.source_path,
                content=updated,
                expected_sha256=expected,
            ),
            f"anexar en {target.source_path}",
        )
        return f"PREPARED {card.command_id}\n{_facts(plan, target.source_path)}"

    def _write_new(self, catalog: SchemaCatalog, path: str, markdown: str) -> None:
        area = catalog.area_for_path(path)
        if area is not None:
            materialize_area_scaffolding(self.vault.vault_root, catalog)
        self.vault.write_note_atomic(
            WriteRequest(source_path=path, content=markdown, expected_sha256=None)
        )
        if area is not None:
            refresh_area_index(self.vault.vault_root, area)
        self.mark_dirty()

    def _organize_one(
        self,
        catalog: SchemaCatalog,
        source_path: str,
        plan: NoteRoutePlan,
        candidates: tuple[CandidateNote, ...],
        *,
        dry_run: bool,
        task_id: str,
    ) -> OrganizeItem:
        if plan.confidence is RouteConfidence.LOW or (
            plan.action == "create" and plan.area_id is None
        ):
            return OrganizeItem(source_path=source_path, disposition="keep_in_inbox", title=plan.title)
        if plan.action == "append" and plan.target_concept_id is not None:
            target = _candidate(candidates, plan.target_concept_id)
            if target is None:
                return OrganizeItem(
                    source_path=source_path,
                    disposition="keep_in_inbox",
                    title=plan.title,
                )
            current = _read(self.vault.vault_root, target.source_path)
            content = build_append_markdown(current, plan, self._day())
            area = catalog.area_for_path(target.source_path)
            area_id = area.id if area is not None else (plan.area_id or "")
            command_id = None
            if not dry_run and area_id:
                card = self.approvals.prepare_merge(
                    task_id,
                    source_path=source_path,
                    destination_path=target.source_path,
                    content=content,
                    area_id=area_id,
                    summary=f"fusionar {source_path} en {target.source_path}",
                )
                command_id = card.command_id
            return OrganizeItem(
                source_path=source_path,
                disposition="merge",
                destination_path=target.source_path,
                command_id=command_id,
                title=plan.title,
                tags=plan.tags,
                related_concepts=plan.related_concepts,
            )
        area = catalog.area_by_id(plan.area_id or "")
        if area is None:
            return OrganizeItem(source_path=source_path, disposition="keep_in_inbox", title=plan.title)
        path, content = render_note_markdown(
            plan,
            candidates,
            vault_root=self.vault.vault_root,
            created_at=self._stamp(),
        )
        command_id = None
        if not dry_run:
            card = self.approvals.prepare_move(
                task_id,
                source_path=source_path,
                destination_path=path,
                content=content,
                area_id=area.id,
                summary=f"mover {source_path} a {path}",
            )
            command_id = card.command_id
        return OrganizeItem(
            source_path=source_path,
            disposition="move",
            destination_path=path,
            command_id=command_id,
            title=plan.title,
            tags=plan.tags,
            related_concepts=plan.related_concepts,
        )

    def _task_for(self, source_path: str, fallback: str) -> str:
        slug = normalize_slug(source_path) or fallback
        task_id = f"org-{slug}"
        if self.ensure_task is not None:
            self.ensure_task(task_id, source_path)
        return task_id

    def _stamp(self) -> str:
        return _as_utc(self._clock()).isoformat(timespec="seconds")

    def _day(self) -> str:
        try:
            zone = ZoneInfo(self.timezone_name)
        except ZoneInfoNotFoundError:
            zone = ZoneInfo("UTC")
        return _as_utc(self._clock()).astimezone(zone).strftime("%Y-%m-%d")


def retrieve_candidates(
    memory: MemoryEngine,
    vault_root: Path,
    text: str,
    exclude_concept_id: str | None,
) -> tuple[CandidateNote, ...]:
    """Hasta cinco notas distintas del namespace ``vault``."""
    found = memory.query(
        MemoryQuery(
            text=text or "nota",
            namespace="vault",
            include_session=False,
            top_k_passages=8,
            top_k_facts=4,
        )
    )
    chosen: list[CandidateNote] = []
    seen: set[str] = set()
    for passage in found.passages:
        concept = passage.concept_id
        if concept == "" or concept == exclude_concept_id or concept in seen:
            continue
        if not passage.source_path.endswith(".md"):
            continue
        seen.add(concept)
        chosen.append(_candidate_from_disk(vault_root, passage.source_path, passage.text))
        if len(chosen) >= _MAX_CANDIDATES:
            break
    return tuple(chosen)


def classify_note(
    text: str,
    catalog: SchemaCatalog,
    candidates: tuple[CandidateNote, ...],
    classify_fn: Callable[[str], str],
    *,
    title_hint: str | None,
) -> NoteRoutePlan:
    """Una llamada JSON y, si hace falta, un reintento. Después recorta."""
    raw = classify_fn(_prompt(text, catalog, candidates, title_hint))
    parsed = _parse_plan(raw)
    if parsed is None:
        parsed = _parse_plan(classify_fn(_repair_prompt(text, raw)))
    if parsed is None:
        parsed = _fallback(text, title_hint)
    return _sanitize(parsed, text, catalog, candidates, title_hint)


def render_note_markdown(
    plan: NoteRoutePlan,
    candidates: tuple[CandidateNote, ...],
    *,
    vault_root: Path,
    created_at: str,
) -> tuple[str, str]:
    """Ruta y texto. Alta confianza va al área; el resto, a ``Inbox/``."""
    catalog = SchemaCatalog.load(vault_root)
    area = catalog.area_by_id(plan.area_id) if plan.area_id else None
    high = plan.confidence is RouteConfidence.HIGH and area is not None
    if high and area is not None:
        folder = f"{area.folder_name}/{NOTE_TYPE_FOLDERS[plan.note_type.value]}"
        scope = area.id
    else:
        folder = "Inbox"
        scope = "personal"
    path = _unique_path(vault_root, folder, normalize_slug(plan.title) or "nota")
    content = _render_body(plan, candidates, scope=scope, created_at=created_at)
    return path, content


def build_append_markdown(current: str, plan: NoteRoutePlan, day: str) -> str:
    """Agrega una sección al final y deja el frontmatter como estaba."""
    section = f"## {day} — {plan.title}\n\n{plan.body.strip()}\n"
    base = current if current.endswith("\n") else f"{current}\n"
    return f"{base}\n{section}"


def _sanitize(
    plan: NoteRoutePlan,
    original: str,
    catalog: SchemaCatalog,
    candidates: tuple[CandidateNote, ...],
    title_hint: str | None,
) -> NoteRoutePlan:
    known = {item.concept_id for item in candidates}
    tags: list[str] = []
    for tag in plan.tags:
        slug = normalize_slug(tag.lstrip("#"))
        if slug and slug not in tags:
            tags.append(slug)
    related = tuple(concept for concept in plan.related_concepts if concept in known)
    action: Literal["create", "append"] = plan.action
    target = plan.target_concept_id
    if target not in known:
        action = "create"
        target = None
    area_id = plan.area_id if catalog.area_by_id(plan.area_id or "") is not None else None
    confidence = plan.confidence
    if area_id is None:
        confidence = RouteConfidence.LOW
    title = plan.title.strip() or (title_hint or "").strip() or _title_from(original)
    body = _WIKILINK.sub("", plan.body).strip() or _WIKILINK.sub("", original).strip()
    new_tags = tuple(tag for tag in tags if tag not in catalog.all_tags)
    return plan.model_copy(
        update={
            "action": action,
            "target_concept_id": target,
            "area_id": area_id,
            "title": title,
            "tags": tuple(tags),
            "related_concepts": related,
            "confidence": confidence,
            "body": body,
            "new_tags": new_tags,
        }
    )


def _parse_plan(raw: str) -> NoteRoutePlan | None:
    text = raw.strip()
    if text.startswith("```"):
        lines = [line for line in text.splitlines() if not line.strip().startswith("```")]
        text = "\n".join(lines).strip()
    start = text.find("{")
    end = text.rfind("}")
    if start < 0 or end <= start:
        return None
    try:
        loaded = json.loads(text[start : end + 1])
    except json.JSONDecodeError:
        return None
    if not isinstance(loaded, dict):
        return None
    action = loaded.get("action")
    if action not in {"create", "append"}:
        action = "create"
    confidence = loaded.get("confidence")
    if confidence not in {"high", "low"}:
        confidence = "low"
    note_type = loaded.get("note_type")
    if note_type not in {item.value for item in NoteType}:
        note_type = NoteType.NOTE.value
    target = loaded.get("target_concept_id")
    area = loaded.get("area_id")
    title = loaded.get("title")
    body = loaded.get("body")
    return NoteRoutePlan(
        action="append" if action == "append" else "create",
        target_concept_id=target if isinstance(target, str) and target.strip() else None,
        area_id=area if isinstance(area, str) and area.strip() else None,
        note_type=NoteType(str(note_type)),
        title=title.strip() if isinstance(title, str) else "",
        tags=_string_tuple(loaded.get("tags")),
        related_concepts=_string_tuple(loaded.get("related_concepts")),
        confidence=RouteConfidence(str(confidence)),
        body=body if isinstance(body, str) else "",
    )


def _fallback(text: str, title_hint: str | None) -> NoteRoutePlan:
    return NoteRoutePlan(
        action="create",
        note_type=NoteType.NOTE,
        title=(title_hint or "").strip() or _title_from(text),
        confidence=RouteConfidence.LOW,
        body=_WIKILINK.sub("", text).strip(),
    )


def _prompt(
    text: str,
    catalog: SchemaCatalog,
    candidates: tuple[CandidateNote, ...],
    title_hint: str | None,
) -> str:
    areas = [
        {"id": area.id, "label": area.label, "tags": list(area.tags)} for area in catalog.areas
    ]
    known = [
        {"concept_id": item.concept_id, "title": item.title, "source_path": item.source_path}
        for item in candidates
    ]
    return (
        "Devolvé solo un objeto JSON con action, target_concept_id, area_id, note_type, "
        "title, tags, related_concepts, confidence y body. "
        "related_concepts y target_concept_id solo pueden ser concept_id de candidates. "
        "note_type es note, project, reference, meeting o decision. "
        "confidence es high o low.\n"
        f"title_hint: {title_hint or ''}\n"
        f"areas: {json.dumps(areas, ensure_ascii=False)}\n"
        f"candidates: {json.dumps(known, ensure_ascii=False)}\n"
        f"TEXTO:\n{text}"
    )


def _repair_prompt(text: str, raw: str) -> str:
    return (
        "El JSON anterior no se pudo leer. Devolvé solo el objeto, sin texto alrededor.\n"
        f"RESPUESTA:\n{raw}\nTEXTO:\n{text}"
    )


def _render_body(
    plan: NoteRoutePlan,
    candidates: tuple[CandidateNote, ...],
    *,
    scope: str,
    created_at: str,
) -> str:
    front = yaml.safe_dump(
        {
            "type": plan.note_type.value,
            "scope": scope,
            "tags": list(plan.tags),
            "created_at": created_at,
        },
        allow_unicode=True,
        sort_keys=False,
    ).strip()
    section = {
        NoteType.PROJECT: "Objetivo",
        NoteType.REFERENCE: "Resumen",
        NoteType.MEETING: "Notas",
        NoteType.DECISION: "Decisión",
    }.get(plan.note_type)
    lines = [f"# {plan.title}", ""]
    if section is not None:
        lines.extend([f"## {section}", ""])
    lines.extend([plan.body.strip(), ""])
    if plan.related_concepts:
        lines.extend(["## Relacionados", ""])
        for concept in plan.related_concepts:
            match = _candidate(candidates, concept)
            label = match.title if match is not None else concept
            lines.append(f"- [[{concept}|{label}]]")
        lines.append("")
    return f"---\n{front}\n---\n\n" + "\n".join(lines)


def _facts(plan: NoteRoutePlan, path: str, *, created: bool = False) -> str:
    lines = []
    if created:
        lines.append(f"created {path}")
    lines.extend(
        [
            f"source_path: {path}",
            f"area_id: {plan.area_id or ''}",
            f"note_type: {plan.note_type.value}",
            f"tags: {', '.join(plan.tags)}",
            f"new_tags: {', '.join(plan.new_tags)}",
            f"related_concepts: {', '.join(plan.related_concepts)}",
        ]
    )
    if plan.new_tags:
        named = ", ".join(f"`#{tag}`" for tag in plan.new_tags)
        lines.append(
            f"Agregué el tag nuevo {named}; si querés fijarlo sumalo a `_meta/schema.md`"
        )
    return "\n".join(lines)


def _candidate(candidates: tuple[CandidateNote, ...], concept_id: str) -> CandidateNote | None:
    for item in candidates:
        if item.concept_id == concept_id:
            return item
    return None


def _candidate_from_disk(vault_root: Path, source_path: str, snippet: str) -> CandidateNote:
    title = Path(source_path).stem
    note_type = NoteType.NOTE.value
    tags: tuple[str, ...] = ()
    try:
        text = _read(vault_root, source_path)
    except OSError:
        text = ""
    if text.startswith("---\n"):
        end = text.find("\n---", 4)
        if end > 0:
            try:
                loaded = yaml.safe_load(text[4:end])
            except yaml.YAMLError:
                loaded = None
            if isinstance(loaded, dict):
                raw_title = loaded.get("title")
                if isinstance(raw_title, str) and raw_title.strip():
                    title = raw_title.strip()
                raw_type = loaded.get("type")
                if isinstance(raw_type, str) and raw_type in {item.value for item in NoteType}:
                    note_type = raw_type
                raw_tags = loaded.get("tags")
                if isinstance(raw_tags, list):
                    tags = tuple(str(item) for item in raw_tags if isinstance(item, str))
    return CandidateNote(
        concept_id=source_path.removesuffix(".md"),
        source_path=source_path,
        title=title,
        note_type=note_type,
        tags=tags,
        snippet=" ".join(snippet.split())[:180],
    )


def _unique_path(vault_root: Path, folder: str, slug: str) -> str:
    stem = slug or "nota"
    candidate = f"{folder}/{stem}.md"
    if not (vault_root / candidate).is_file():
        return candidate
    number = 2
    while (vault_root / f"{folder}/{stem}-{number}.md").is_file():
        number += 1
    return f"{folder}/{stem}-{number}.md"


def _inbox_notes(vault_root: Path, limit: int) -> tuple[str, ...]:
    folder = vault_root / "Inbox"
    if limit < 1 or not folder.is_dir():
        return ()
    found: list[str] = []
    for path in sorted(folder.rglob("*.md")):
        relative = path.relative_to(vault_root).as_posix()
        if any(part.startswith(".") for part in relative.split("/")):
            continue
        found.append(relative)
        if len(found) >= limit:
            break
    return tuple(found)


def _read(vault_root: Path, source_path: str) -> str:
    return resolve_inside_vault(vault_root, source_path).read_text(encoding="utf-8")


def _string_tuple(value: object) -> tuple[str, ...]:
    if not isinstance(value, list):
        return ()
    return tuple(item.strip() for item in value if isinstance(item, str) and item.strip())


def _title_from(text: str) -> str:
    for line in text.splitlines():
        cleaned = line.strip().lstrip("#").strip()
        if cleaned:
            return cleaned[:80]
    return "nota"


def _as_utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)
