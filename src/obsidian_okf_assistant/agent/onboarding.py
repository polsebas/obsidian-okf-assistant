"""Alta en tres pasos. Python guarda el texto y normaliza el esquema."""

from __future__ import annotations

import difflib
import hashlib
import json
import os
import re
import tempfile
import unicodedata
from enum import StrEnum
from pathlib import Path

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from obsidian_okf_assistant.agent.errors import ApprovalError
from obsidian_okf_assistant.vault.models import WriteRequest
from obsidian_okf_assistant.vault.parse import parse_text
from obsidian_okf_assistant.vault.repository import VaultRepository
from obsidian_okf_assistant.vault.validate import ValidationEngine

SCHEMA_PATH = "_meta/schema.md"
OPEN_QUESTION = (
    "¡Hola! Antes de empezar, armemos juntos tu espacio de trabajo en un minuto. "
    "Podés responderme con un audio corto o por texto, sin preocuparte por el orden.\n\n"
    "Contame brevemente cómo se reparte tu semana:\n"
    "• Qué trabajos, clientes, estudios u obligaciones fijas tenés hoy "
    "(si tenés más de un trabajo o proyecto, nombrá cada uno por separado).\n"
    "• Qué temas personales o de casa querés llevar aparte.\n"
    "• 2 o 3 cosas concretas que solés necesitar anotar o recordar "
    "(por ejemplo: pendientes de un trabajo, seguimientos, trámites, ideas o recordatorios).\n\n"
    "Con eso te armo un primer esquema ordenado para que lo revises y ajustemos lo que haga falta."
)
ASK_MORE = (
    "Me quedó corto para armar el esquema. "
    "Nombrá cada trabajo o proyecto por separado, "
    "qué temas de casa querés aparte, "
    "y dos o tres cosas concretas que anotar o recordar."
)
RESUME_LINE = "Cuando quieras, seguimos con el esquema inicial."
CLARIFY_MESSAGE = "No pude armar el esquema con eso. Nombrá un área y un ejemplo de nota."
CARD_MESSAGE = "Quedó la tarjeta para guardar el esquema."
WAITING_MESSAGE = "Ya armé el esquema. Cuando apruebes la tarjeta, queda guardado."
ASSISTANT_DEFAULTS: dict[str, str] = {"proactivity_level": "reactive", "tone": "directo"}
_MAX_AREAS = 8
_MAX_TAGS = 8
_MAX_RELATIONS = 12
_SLUG_CHARS = re.compile(r"[^a-z0-9]+")
_GREETINGS = frozenset(
    {
        "hola",
        "holis",
        "hey",
        "hi",
        "hello",
        "buenas",
        "buen dia",
        "buenos dias",
        "buenas tardes",
        "buenas noches",
        "que tal",
    }
)
_CAPTURE_ACTIONS = frozenset({"propose", "ask_more", "side_task"})
_REVIEW_ACTIONS = frozenset({"confirm", "revise", "side_task"})


class OnboardingStatus(StrEnum):
    """Dónde está el alta. No es el estado de una tarea."""

    NOT_STARTED = "NOT_STARTED"
    INFRA_READY = "INFRA_READY"
    INTERVIEW_IN_PROGRESS = "INTERVIEW_IN_PROGRESS"
    AWAITING_CONFIRMATION = "AWAITING_CONFIRMATION"
    COMPLETED = "COMPLETED"


class OnboardingPhase(StrEnum):
    """Paso de la fase B. Lo conduce Python."""

    CAPTURING = "capturing"
    REVIEWING = "reviewing"


class SchemaArea(BaseModel):
    """Un área del esquema, con sus tags ya normalizados."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    id: str
    label: str
    tags: tuple[str, ...] = ()


class SchemaRelation(BaseModel):
    """Relación entre dos tags o áreas que ya están en el borrador."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    source: str
    target: str
    note: str = ""


class SchemaDraft(BaseModel):
    """Borrador que se le muestra a la persona."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    areas: tuple[SchemaArea, ...] = ()
    relations: tuple[SchemaRelation, ...] = ()


class OnboardingState(BaseModel):
    """Fila única de ``onboarding_state``."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    status: OnboardingStatus = OnboardingStatus.NOT_STARTED
    phase: OnboardingPhase = OnboardingPhase.CAPTURING
    raw_inputs: tuple[str, ...] = ()
    draft: SchemaDraft = Field(default_factory=SchemaDraft)
    pending_card_id: str | None = None


class OnboardingCommitBundle(BaseModel):
    """Lote de la tarjeta. Todavía no se escribe."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    schema_markdown: str
    assistant_yaml_updates: dict[str, str]
    summary: str

    def canonical(self) -> dict[str, object]:
        return {
            "assistant_yaml_updates": dict(sorted(self.assistant_yaml_updates.items())),
            "schema_markdown": self.schema_markdown,
            "summary": self.summary,
        }


def normalize_slug(text: str) -> str:
    """Minúsculas, sin acentos, solo ``[a-z0-9-]``."""
    ascii_text = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode("ascii")
    cleaned = _SLUG_CHARS.sub("-", ascii_text.casefold()).strip("-")
    return cleaned


def normalize_schema_draft(raw_areas: object, raw_relations: object) -> SchemaDraft:
    """Deduplica, descarta extremos inválidos y aplica los topes."""
    areas: list[SchemaArea] = []
    seen_ids: set[str] = set()
    if isinstance(raw_areas, list):
        for item in raw_areas:
            area = _area_from(item)
            if area is None or area.id in seen_ids or len(areas) >= _MAX_AREAS:
                continue
            seen_ids.add(area.id)
            areas.append(area)
    known = set(seen_ids)
    for area in areas:
        known.update(area.tags)
    relations: list[SchemaRelation] = []
    seen_pairs: set[tuple[str, str]] = set()
    if isinstance(raw_relations, list):
        for item in raw_relations:
            relation = _relation_from(item, known)
            if relation is None or len(relations) >= _MAX_RELATIONS:
                continue
            pair = (relation.source, relation.target)
            if pair in seen_pairs:
                continue
            seen_pairs.add(pair)
            relations.append(relation)
    return SchemaDraft(areas=tuple(areas), relations=tuple(relations))


def render_schema_tree(draft: SchemaDraft) -> str:
    """Árbol en texto plano. Sin jerga de archivos ni de configuración."""
    lines = ["Esquema inicial propuesto para tus notas:", ""]
    if not draft.areas:
        lines.append("Todavía no hay áreas.")
        lines.append("")
    for area in draft.areas:
        lines.append(f"📂 {area.label}")
        if not area.tags:
            lines.append("  • sin temas")
        for tag in area.tags:
            others = _related_labels(draft, tag)
            if others:
                joined = ", ".join(f"#{item}" for item in others)
                lines.append(f"  • #{tag}  ↔  relacionado con {joined}")
            else:
                lines.append(f"  • #{tag}")
        lines.append("")
    lines.append("¿Qué sacarías, agregarías o cambiarías? Si te cierra así, decime 'listo'.")
    return "\n".join(lines)


def compile_onboarding_bundle(draft: SchemaDraft) -> OnboardingCommitBundle:
    """Arma la nota semilla y los dos ajustes de tono. No escribe."""
    markdown = _schema_markdown(draft)
    ValidationEngine().require(parse_text(SCHEMA_PATH, markdown))
    labels = ", ".join(area.label for area in draft.areas) or "sin áreas"
    return OnboardingCommitBundle(
        schema_markdown=markdown,
        assistant_yaml_updates=dict(ASSISTANT_DEFAULTS),
        summary=f"Esquema inicial: {labels}",
    )


def canonical_hash(canonical: dict[str, object]) -> str:
    raw = json.dumps(canonical, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def coerce_stored_onboarding(raw: str) -> OnboardingState:
    """Un JSON de los seis bloques no rompe la lectura."""
    try:
        return OnboardingState.model_validate_json(raw)
    except ValidationError:
        if _stored_status(raw) is OnboardingStatus.COMPLETED:
            return OnboardingState(
                status=OnboardingStatus.COMPLETED,
                phase=OnboardingPhase.REVIEWING,
            )
        return OnboardingState(
            status=OnboardingStatus.INFRA_READY,
            phase=OnboardingPhase.CAPTURING,
        )


def onboarding_opening(state: OnboardingState) -> str:
    """Primer mensaje del puente. No usa el modelo."""
    if state.status is OnboardingStatus.AWAITING_CONFIRMATION:
        return WAITING_MESSAGE
    if state.phase is OnboardingPhase.REVIEWING and state.draft.areas:
        return render_schema_tree(state.draft)
    return OPEN_QUESTION


def is_short_greeting(text: str) -> bool:
    folded = _plain(text)
    return folded in _GREETINGS


def parse_schema_json(raw: str, *, reviewing: bool) -> dict[str, object] | None:
    """Acepta el objeto del modelo si la acción corresponde a la fase."""
    text = _unwrap_json(raw)
    try:
        loaded = json.loads(text)
    except json.JSONDecodeError:
        return None
    if not isinstance(loaded, dict):
        return None
    action = loaded.get("action")
    allowed = _REVIEW_ACTIONS if reviewing else _CAPTURE_ACTIONS
    if not isinstance(action, str) or action not in allowed:
        return None
    parsed: dict[str, object] = {}
    for key, value in loaded.items():
        if isinstance(key, str):
            parsed[key] = value
    return parsed


def publish_schema_commit(vault: VaultRepository, payload: dict[str, object]) -> None:
    """Escribe la nota y los dos ajustes. Lo llama la tarjeta, no el modelo."""
    content = _required(payload, "schema_markdown")
    updates = payload.get("assistant_yaml_updates")
    if not isinstance(updates, dict):
        raise ApprovalError("faltan los ajustes de assistant.yaml")
    expected = payload.get("expected_sha256")
    expected_hash = expected if isinstance(expected, str) and expected != "" else None
    vault.write_note_atomic(
        WriteRequest(
            source_path=SCHEMA_PATH,
            content=content,
            expected_sha256=expected_hash,
        )
    )
    clean = {
        str(key): str(value)
        for key, value in updates.items()
        if isinstance(key, str) and isinstance(value, str)
    }
    _merge_assistant_yaml(vault.assistant_data_dir / "assistant.yaml", clean)


def schema_diff(vault: VaultRepository, content: str) -> tuple[str, str | None]:
    """Diff contra el archivo actual y su hash, si existe."""
    destination = vault.vault_root / SCHEMA_PATH
    if destination.is_file():
        current = destination.read_text(encoding="utf-8")
        expected = hashlib.sha256(destination.read_bytes()).hexdigest()
    else:
        current = ""
        expected = None
    diff = "".join(
        difflib.unified_diff(
            current.splitlines(keepends=True),
            content.splitlines(keepends=True),
            fromfile=SCHEMA_PATH,
            tofile=SCHEMA_PATH,
        )
    )
    return diff, expected


def _area_from(item: object) -> SchemaArea | None:
    if isinstance(item, str):
        label = item.strip()
        slug = normalize_slug(label)
        if slug == "" or label == "":
            return None
        return SchemaArea(id=slug, label=label, tags=())
    if not isinstance(item, dict):
        return None
    label = _first_text(item, ("label", "nombre", "name", "title", "id"))
    slug = normalize_slug(_first_text(item, ("id", "slug")) or label)
    if slug == "" or label == "":
        return None
    tags: list[str] = []
    raw_tags = item.get("tags", item.get("temas", ()))
    if isinstance(raw_tags, list):
        for tag in raw_tags:
            if not isinstance(tag, str):
                continue
            cleaned = normalize_slug(tag.lstrip("#"))
            if cleaned == "" or cleaned in tags or len(tags) >= _MAX_TAGS:
                continue
            tags.append(cleaned)
    return SchemaArea(id=slug, label=label, tags=tuple(tags))


def _relation_from(item: object, known: set[str]) -> SchemaRelation | None:
    if not isinstance(item, dict):
        return None
    source = normalize_slug(_first_text(item, ("source", "from", "origen")))
    target = normalize_slug(_first_text(item, ("target", "to", "destino")))
    if source == "" or target == "" or source == target:
        return None
    if source not in known or target not in known:
        return None
    return SchemaRelation(
        source=source,
        target=target,
        note=_first_text(item, ("note", "nota")),
    )


def _related_labels(draft: SchemaDraft, tag: str) -> tuple[str, ...]:
    found: list[str] = []
    for relation in draft.relations:
        other = ""
        if relation.source == tag:
            other = relation.target
        elif relation.target == tag:
            other = relation.source
        if other and other not in found:
            found.append(other)
    return tuple(found)


def _schema_markdown(draft: SchemaDraft) -> str:
    tags: list[str] = []
    for area in draft.areas:
        for tag in area.tags:
            if tag not in tags:
                tags.append(tag)
    front = yaml.safe_dump(
        {"type": "index", "tags": tags},
        allow_unicode=True,
        sort_keys=False,
    ).strip()
    lines = ["---", front, "---", "", "# Esquema", ""]
    for area in draft.areas:
        lines.extend([f"## {area.label}", ""])
        for tag in area.tags:
            lines.append(f"#{tag}")
        if area.tags:
            lines.append("")
    if draft.relations:
        lines.extend(["## Relaciones", ""])
        for relation in draft.relations:
            note = f" {relation.note}" if relation.note else ""
            lines.append(f"#{relation.source} se relaciona con [[{relation.target}]].{note}")
        lines.append("")
    return "\n".join(lines)


def _unwrap_json(raw: str) -> str:
    text = raw.strip()
    if text.startswith("```"):
        lines = [line for line in text.splitlines() if not line.strip().startswith("```")]
        text = "\n".join(lines).strip()
    start = text.find("{")
    end = text.rfind("}")
    if start >= 0 and end > start:
        return text[start : end + 1]
    return text


def _stored_status(raw: str) -> OnboardingStatus | None:
    try:
        loaded = json.loads(raw)
    except json.JSONDecodeError:
        return None
    if not isinstance(loaded, dict):
        return None
    status = loaded.get("status")
    if not isinstance(status, str):
        return None
    try:
        return OnboardingStatus(status)
    except ValueError:
        return None


def _plain(text: str) -> str:
    ascii_text = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode("ascii")
    cleaned = "".join(char if char.isalnum() or char.isspace() else " " for char in ascii_text)
    return " ".join(cleaned.casefold().split())


def _first_text(raw: dict[str, object], keys: tuple[str, ...]) -> str:
    for key in keys:
        value = raw.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return ""


def _required(payload: dict[str, object], key: str) -> str:
    value = payload.get(key)
    if not isinstance(value, str) or value == "":
        raise ApprovalError(f"falta {key}")
    return value


def _merge_assistant_yaml(path: Path, updates: dict[str, str]) -> None:
    current: dict[str, object] = {}
    if path.is_file():
        loaded = yaml.safe_load(path.read_text(encoding="utf-8"))
        if isinstance(loaded, dict):
            for key, value in loaded.items():
                if isinstance(key, str):
                    current[key] = value
    for key, value in updates.items():
        current[key] = value
    text = yaml.safe_dump(current, allow_unicode=True, sort_keys=True)
    _atomic_write(path, text)


def _atomic_write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            handle.write(text)
        os.replace(temporary, path)
    except OSError as exc:
        if Path(temporary).exists():
            Path(temporary).unlink()
        raise ApprovalError(f"no se pudo escribir {path.name}") from exc
