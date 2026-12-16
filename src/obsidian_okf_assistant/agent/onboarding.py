"""Borrador de onboarding y lote determinista. No escribe el vault al compilar."""

from __future__ import annotations

import difflib
import hashlib
import json
import os
import re
import tempfile
from datetime import datetime
from enum import StrEnum
from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, field_validator

from obsidian_okf_assistant.agent.errors import AgentError, ApprovalError
from obsidian_okf_assistant.agent.state_store import SQLiteRuntimeStore
from obsidian_okf_assistant.memory.engine import MemoryEngine
from obsidian_okf_assistant.memory.models import EvidenceRef, SemanticCategory, SemanticRecord
from obsidian_okf_assistant.vault.models import WriteRequest
from obsidian_okf_assistant.vault.repository import VaultRepository

MAX_REASKS = 2
ONBOARDING_SOURCE = "_meta/onboarding-bundle"
_SLUG = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
_SECRETS_POLICY = "Los secretos, tokens y contraseñas no se envían al modelo."
_AUTHORITY = "user_onboarding"
OnboardingAction = Literal["continue", "advance", "advance_with_defaults", "ready_for_summary"]


class OnboardingStatus(StrEnum):
    """Dónde está el alta. No es el estado de una tarea."""

    NOT_STARTED = "NOT_STARTED"
    INFRA_READY = "INFRA_READY"
    INTERVIEW_IN_PROGRESS = "INTERVIEW_IN_PROGRESS"
    AWAITING_CONFIRMATION = "AWAITING_CONFIRMATION"
    COMPLETED = "COMPLETED"


class OnboardingBlockId(StrEnum):
    """Bloques de la entrevista, en el orden en que se recorren."""

    DOMAINS = "domains"
    METHODOLOGY = "methodology"
    GOALS = "goals"
    ROUTINES = "routines"
    STYLE = "style"
    GOVERNANCE = "governance"


BLOCK_ORDER: tuple[OnboardingBlockId, ...] = (
    OnboardingBlockId.DOMAINS,
    OnboardingBlockId.METHODOLOGY,
    OnboardingBlockId.GOALS,
    OnboardingBlockId.ROUTINES,
    OnboardingBlockId.STYLE,
    OnboardingBlockId.GOVERNANCE,
)


class OperationalRigidity(StrEnum):
    """Madurez operativa que la entrevista diagnostica."""

    CHAOTIC = "chaotic"
    SEMI_STRUCTURED = "semi_structured"
    RIGID = "rigid"


class ProactivityLevel(StrEnum):
    """Cuánto propone el asistente sin que se lo pidan."""

    REACTIVE = "reactive"
    GENTLE = "gentle"
    ACCOUNTABILITY = "accountability"


_PROACTIVITY_LIMITS: dict[ProactivityLevel, str] = {
    ProactivityLevel.REACTIVE: (
        "No escribe ni ofrece nada por iniciativa propia, salvo un pedido o un recordatorio explícito."
    ),
    ProactivityLevel.GENTLE: "Puede sugerir un siguiente paso, sin escribir ni avisar por su cuenta.",
    ProactivityLevel.ACCOUNTABILITY: "Puede recordar lo ya acordado, sin inventar tareas nuevas.",
}


class DomainProfile(BaseModel):
    """Un ámbito de trabajo del usuario."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    slug: str
    title: str = Field(min_length=1)
    description: str = ""

    @field_validator("slug")
    @classmethod
    def _slug(cls, value: str) -> str:
        return _require_slug(value)


class MethodologyProfile(BaseModel):
    """Cómo trabaja hoy y qué rigidez propone el asistente."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    rigidity: OperationalRigidity
    summary: str = ""


class GoalEntry(BaseModel):
    """Una meta nombrada."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    slug: str
    statement: str = Field(min_length=1)
    horizon: str = "abierto"

    @field_validator("slug")
    @classmethod
    def _slug(cls, value: str) -> str:
        return _require_slug(value)


class RoutineProfile(BaseModel):
    """Cadencia de captura y revisión."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    cadence: str = Field(min_length=1)
    review: str = ""
    capture: str = ""


class StyleProfile(BaseModel):
    """Tono del asistente y cuánto propone sin que se lo pidan."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    tone: str = Field(min_length=1)
    language: str = "es"
    verbosity: str = "media"
    proactivity_level: ProactivityLevel = ProactivityLevel.REACTIVE


class GovernanceProfile(BaseModel):
    """Quién aprueba y qué no puede salir del vault."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    approval: str = Field(min_length=1)
    secrets_policy: str = _SECRETS_POLICY
    constraints: tuple[str, ...] = ()


class OnboardingDraft(BaseModel):
    """Lo que la entrevista ya entendió. Ausente no es lo mismo que vacío."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    domains: tuple[DomainProfile, ...] = ()
    methodology: MethodologyProfile | None = None
    goals: tuple[GoalEntry, ...] = ()
    routines: RoutineProfile | None = None
    style: StyleProfile | None = None
    governance: GovernanceProfile | None = None


class OnboardingPatch(BaseModel):
    """Bloques que este turno aporta. Los que no vienen no se tocan."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    domains: tuple[DomainProfile, ...] | None = None
    methodology: MethodologyProfile | None = None
    goals: tuple[GoalEntry, ...] | None = None
    routines: RoutineProfile | None = None
    style: StyleProfile | None = None
    governance: GovernanceProfile | None = None


class ReaskCount(BaseModel):
    """Repreguntas ya usadas, una por bloque."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    domains: int = 0
    methodology: int = 0
    goals: int = 0
    routines: int = 0
    style: int = 0
    governance: int = 0

    def value(self, block: OnboardingBlockId) -> int:
        counts = {
            OnboardingBlockId.DOMAINS: self.domains,
            OnboardingBlockId.METHODOLOGY: self.methodology,
            OnboardingBlockId.GOALS: self.goals,
            OnboardingBlockId.ROUTINES: self.routines,
            OnboardingBlockId.STYLE: self.style,
            OnboardingBlockId.GOVERNANCE: self.governance,
        }
        return counts[block]

    def incremented(self, block: OnboardingBlockId) -> ReaskCount:
        data = self.model_dump()
        data[block.value] = self.value(block) + 1
        return ReaskCount.model_validate(data)


class OnboardingState(BaseModel):
    """Fila única de ``onboarding_state``."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    status: OnboardingStatus = OnboardingStatus.NOT_STARTED
    draft: OnboardingDraft = Field(default_factory=OnboardingDraft)
    current_block: OnboardingBlockId = OnboardingBlockId.DOMAINS
    completed_blocks: tuple[OnboardingBlockId, ...] = ()
    reask_count: ReaskCount = Field(default_factory=ReaskCount)


class OnboardingProgressObservation(BaseModel):
    """Lo que el modelo recibe después de guardar el borrador."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    status: OnboardingStatus
    current_block: OnboardingBlockId
    completed_blocks: tuple[OnboardingBlockId, ...]
    missing_fields: tuple[str, ...]
    reask_count: ReaskCount
    ready_for_summary: bool
    action: OnboardingAction


class NoteFile(BaseModel):
    """Una nota del lote, todavía sin escribir."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    path: str
    content: str


class YamlFile(BaseModel):
    """Un YAML de ``.assistant/``, todavía sin escribir."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    name: str
    content: str


class SeedFact(BaseModel):
    """Hecho inicial. ``authority`` no sale de una variable de entorno."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    fact_id: str
    scope: str
    category: SemanticCategory
    text: str
    authority: str = _AUTHORITY


class OnboardingCommitBundle(BaseModel):
    """Lote listo para una sola tarjeta."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    notes: tuple[NoteFile, ...]
    yaml_files: tuple[YamlFile, ...]
    facts: tuple[SeedFact, ...]
    unified_diff: str
    payload_hash: str

    def canonical(self) -> dict[str, object]:
        return {
            "facts": [item.model_dump(mode="json") for item in self.facts],
            "notes": [item.model_dump(mode="json") for item in self.notes],
            "yaml": [item.model_dump(mode="json") for item in self.yaml_files],
        }


class OnboardingService:
    """Aplica el patch y compila. La escritura del lote no vive acá."""

    def __init__(self, store: SQLiteRuntimeStore) -> None:
        self.store = store

    def state(self) -> OnboardingState:
        return self.store.get_onboarding_state()

    def apply_patch(
        self,
        patch: OnboardingPatch,
        *,
        increment_reask: bool = False,
    ) -> OnboardingProgressObservation:
        current = self.state()
        nxt, observation = reduce_onboarding(
            current,
            patch,
            increment_reask=increment_reask,
        )
        self.store.save_onboarding_state(nxt)
        return observation

    def compile_artifacts(self, draft: OnboardingDraft) -> OnboardingCommitBundle:
        return compile_artifacts(draft)


def reduce_onboarding(
    state: OnboardingState,
    patch: OnboardingPatch,
    *,
    increment_reask: bool = False,
) -> tuple[OnboardingState, OnboardingProgressObservation]:
    """Actualiza cualquier bloque presente y avanza al primer hueco."""
    draft = _merge(state.draft, patch)
    counts = state.reask_count
    started = state.current_block
    used_defaults = False
    if increment_reask:
        counts = counts.incremented(started)
        if counts.value(started) >= MAX_REASKS and not _complete(draft, started):
            draft = _fill(draft, started)
            used_defaults = True
    completed = tuple(block for block in BLOCK_ORDER if _complete(draft, block))
    pending = [block for block in BLOCK_ORDER if block not in completed]
    ready = not pending
    current = BLOCK_ORDER[-1] if ready else pending[0]
    if used_defaults:
        action: OnboardingAction = "advance_with_defaults"
    elif ready:
        action = "ready_for_summary"
    elif current is not started:
        action = "advance"
    else:
        action = "continue"
    nxt = OnboardingState(
        status=state.status,
        draft=draft,
        current_block=current,
        completed_blocks=completed,
        reask_count=counts,
    )
    observation = OnboardingProgressObservation(
        status=state.status,
        current_block=current,
        completed_blocks=completed,
        missing_fields=_missing(draft, current),
        reask_count=counts,
        ready_for_summary=ready,
        action=action,
    )
    return nxt, observation


def compile_artifacts(draft: OnboardingDraft) -> OnboardingCommitBundle:
    """Mismos bytes para el mismo borrador. No lee el entorno."""
    if not draft_is_complete(draft):
        raise AgentError("el borrador no está completo")
    scope = _primary_scope(draft)
    notes = (
        NoteFile(path="_meta/domains.md", content=_domains_md(draft, scope)),
        NoteFile(path="_meta/goals.md", content=_goals_md(draft, scope)),
        NoteFile(path="_meta/routines.md", content=_routines_md(draft, scope)),
        NoteFile(path="_meta/profile.md", content=_profile_md(draft, scope)),
    )
    yaml_files = (
        YamlFile(name="assistant.yaml", content=_dump_yaml(_assistant_doc(draft))),
        YamlFile(name="vault_config.yaml", content=_dump_yaml(_vault_doc(draft))),
        YamlFile(name="governance.yaml", content=_dump_yaml(_governance_doc(draft))),
    )
    facts = tuple(sorted(_facts(draft, scope), key=lambda item: item.fact_id))
    bundle = OnboardingCommitBundle(
        notes=notes,
        yaml_files=yaml_files,
        facts=facts,
        unified_diff="",
        payload_hash="",
    )
    diff = _bundle_diff(bundle)
    digest = canonical_hash(bundle.canonical())
    return bundle.model_copy(update={"unified_diff": diff, "payload_hash": digest})


def draft_is_complete(draft: OnboardingDraft) -> bool:
    return all(_complete(draft, block) for block in BLOCK_ORDER)


def canonical_hash(canonical: dict[str, object]) -> str:
    raw = json.dumps(canonical, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def observation_json(observation: OnboardingProgressObservation) -> str:
    payload = {
        "action": observation.action,
        "completed_blocks": [item.value for item in observation.completed_blocks],
        "current_block": observation.current_block.value,
        "missing_fields": list(observation.missing_fields),
        "ok": True,
        "ready_for_summary": observation.ready_for_summary,
        "reask_count": observation.reask_count.model_dump(mode="json"),
        "status": observation.status.value,
    }
    return json.dumps(payload, ensure_ascii=False, sort_keys=True)


def render_onboarding_block(state: OnboardingState) -> str:
    """Entra al bloque dinámico. No se pega al prefijo estático."""
    missing = ",".join(_missing(state.draft, state.current_block))
    completed = ",".join(item.value for item in state.completed_blocks)
    line = (
        "[ONBOARDING_STATE: "
        f"status={state.status.value} "
        f"current_block={state.current_block.value} "
        f"completed={completed} "
        f"missing={missing} "
        f"reask_count={state.reask_count.value(state.current_block)}] "
        "Cargá la skill onboarding-interview con load_skill. "
        "No pidas secretos, tokens ni contraseñas."
    )
    if state.status is OnboardingStatus.AWAITING_CONFIRMATION:
        return f"{line} La tarjeta del lote espera aprobación humana."
    return line


def publish_onboarding_commit(
    vault: VaultRepository,
    memory: MemoryEngine,
    payload: dict[str, object],
    created_at: datetime,
) -> None:
    """Escribe el lote recién después de la tarjeta. Un fallo deja el consumo en UNCERTAIN."""
    canonical = payload.get("canonical")
    if not isinstance(canonical, dict):
        raise ApprovalError("falta canonical")
    for note in _rows(canonical.get("notes"), "notes"):
        vault.write_note_atomic(
            WriteRequest(
                source_path=_text(note, "path"),
                content=_text(note, "content"),
                expected_sha256=None,
            )
        )
    for document in _rows(canonical.get("yaml"), "yaml"):
        _write_yaml(vault.assistant_data_dir, document)
    stamp = _stamp(created_at)
    for fact in _rows(canonical.get("facts"), "facts"):
        memory.record_semantic(
            SemanticRecord(
                fact_id=_text(fact, "fact_id"),
                namespace="session",
                scope=_text(fact, "scope"),
                category=SemanticCategory(_text(fact, "category")),
                text=_text(fact, "text"),
                evidence=(
                    EvidenceRef(kind="authority", ref_id=_text(fact, "authority")),
                ),
                created_at=stamp,
            )
        )


def _merge(draft: OnboardingDraft, patch: OnboardingPatch) -> OnboardingDraft:
    data = draft.model_dump()
    data.update(patch.model_dump(exclude_none=True))
    return OnboardingDraft.model_validate(data)


def _complete(draft: OnboardingDraft, block: OnboardingBlockId) -> bool:
    if block is OnboardingBlockId.DOMAINS:
        return len(draft.domains) > 0
    if block is OnboardingBlockId.METHODOLOGY:
        return draft.methodology is not None
    if block is OnboardingBlockId.GOALS:
        return len(draft.goals) > 0
    if block is OnboardingBlockId.ROUTINES:
        return draft.routines is not None
    if block is OnboardingBlockId.STYLE:
        return draft.style is not None
    return draft.governance is not None


def _missing(draft: OnboardingDraft, block: OnboardingBlockId) -> tuple[str, ...]:
    if _complete(draft, block):
        return ()
    names = {
        OnboardingBlockId.DOMAINS: "domains",
        OnboardingBlockId.METHODOLOGY: "rigidity",
        OnboardingBlockId.GOALS: "statement",
        OnboardingBlockId.ROUTINES: "cadence",
        OnboardingBlockId.STYLE: "tone",
        OnboardingBlockId.GOVERNANCE: "approval",
    }
    return (names[block],)


def _fill(draft: OnboardingDraft, block: OnboardingBlockId) -> OnboardingDraft:
    if block is OnboardingBlockId.DOMAINS:
        return draft.model_copy(
            update={
                "domains": (
                    DomainProfile(slug="personal", title="TBD", description="TBD"),
                )
            }
        )
    if block is OnboardingBlockId.METHODOLOGY:
        return draft.model_copy(
            update={
                "methodology": MethodologyProfile(
                    rigidity=OperationalRigidity.SEMI_STRUCTURED,
                    summary="TBD",
                )
            }
        )
    if block is OnboardingBlockId.GOALS:
        return draft.model_copy(
            update={"goals": (GoalEntry(slug="pendiente", statement="TBD"),)}
        )
    if block is OnboardingBlockId.ROUTINES:
        return draft.model_copy(update={"routines": RoutineProfile(cadence="TBD")})
    if block is OnboardingBlockId.STYLE:
        return draft.model_copy(update={"style": StyleProfile(tone="directo")})
    return draft.model_copy(
        update={"governance": GovernanceProfile(approval="human", secrets_policy=_SECRETS_POLICY)}
    )


def _primary_scope(draft: OnboardingDraft) -> str:
    if draft.domains:
        return draft.domains[0].slug
    return "personal"


def _domains_md(draft: OnboardingDraft, scope: str) -> str:
    lines = [_front(scope), "# Dominios", ""]
    for domain in sorted(draft.domains, key=lambda item: item.slug):
        lines.extend([f"## {domain.title}", "", f"slug: {domain.slug}", "", domain.description, ""])
    return "\n".join(lines).rstrip() + "\n"


def _goals_md(draft: OnboardingDraft, scope: str) -> str:
    lines = [_front(scope), "# Metas", ""]
    for goal in sorted(draft.goals, key=lambda item: item.slug):
        lines.extend([f"## {goal.statement}", "", f"slug: {goal.slug}", f"horizonte: {goal.horizon}", ""])
    return "\n".join(lines).rstrip() + "\n"


def _routines_md(draft: OnboardingDraft, scope: str) -> str:
    routine = draft.routines
    if routine is None:
        raise AgentError("falta la rutina")
    body = "\n".join(
        [
            _front(scope),
            "# Rutinas",
            "",
            f"Cadencia: {routine.cadence}",
            f"Revisión: {routine.review}",
            f"Captura: {routine.capture}",
            "",
        ]
    )
    return body


def _profile_md(draft: OnboardingDraft, scope: str) -> str:
    method = draft.methodology
    style = draft.style
    governance = draft.governance
    if method is None or style is None or governance is None:
        raise AgentError("falta el perfil")
    constraints = "\n".join(f"- {item}" for item in governance.constraints) or "- ninguna"
    return (
        f"{_front(scope)}\n"
        "# Perfil\n\n"
        f"## Metodología\n\n{method.rigidity.value}\n\n{method.summary}\n\n"
        f"## Estilo\n\nTono: {style.tone}\nIdioma: {style.language}\n"
        f"Verbosidad: {style.verbosity}\n"
        f"Proactividad: {style.proactivity_level.value}\n\n"
        f"## Límites de interacción\n\n{_PROACTIVITY_LIMITS[style.proactivity_level]}\n\n"
        f"## Gobernanza\n\nAprobación: {governance.approval}\n"
        f"{governance.secrets_policy}\n\n{constraints}\n"
    )


def _assistant_doc(draft: OnboardingDraft) -> dict[str, object]:
    style = draft.style
    return {
        "domains": [item.slug for item in sorted(draft.domains, key=lambda item: item.slug)],
        "language": "es" if style is None else style.language,
        "proactivity_level": ProactivityLevel.REACTIVE.value
        if style is None
        else style.proactivity_level.value,
        "tone": "directo" if style is None else style.tone,
        "verbosity": "media" if style is None else style.verbosity,
        "version": "1.0",
    }


def _vault_doc(draft: OnboardingDraft) -> dict[str, object]:
    return {
        "domains": [
            {"description": item.description, "slug": item.slug, "title": item.title}
            for item in sorted(draft.domains, key=lambda item: item.slug)
        ]
    }


def _governance_doc(draft: OnboardingDraft) -> dict[str, object]:
    method = draft.methodology
    governance = draft.governance
    return {
        "approval": "human" if governance is None else governance.approval,
        "constraints": [] if governance is None else list(governance.constraints),
        "rigidity": "semi_structured" if method is None else method.rigidity.value,
        "secrets_policy": _SECRETS_POLICY if governance is None else governance.secrets_policy,
    }


def _style_preference(style: StyleProfile) -> str:
    limit = _PROACTIVITY_LIMITS[style.proactivity_level]
    return (
        f"Tono {style.tone}. Idioma {style.language}. "
        f"Verbosidad {style.verbosity}. Proactividad {style.proactivity_level.value}. {limit}"
    )


def _facts(draft: OnboardingDraft, scope: str) -> list[SeedFact]:
    found: list[SeedFact] = []
    for domain in draft.domains:
        found.append(
            SeedFact(
                fact_id=f"onboarding-domain-{domain.slug}",
                scope=domain.slug,
                category=SemanticCategory.FACT,
                text=f"Dominio {domain.title}: {domain.description}",
            )
        )
    method = draft.methodology
    if method is not None:
        found.append(
            SeedFact(
                fact_id="onboarding-methodology",
                scope=scope,
                category=SemanticCategory.DECISION,
                text=f"Metodología {method.rigidity.value}: {method.summary}",
            )
        )
    for goal in draft.goals:
        found.append(
            SeedFact(
                fact_id=f"onboarding-goal-{goal.slug}",
                scope=scope,
                category=SemanticCategory.FACT,
                text=f"Meta {goal.statement}",
            )
        )
    routine = draft.routines
    if routine is not None:
        found.append(
            SeedFact(
                fact_id="onboarding-routine",
                scope=scope,
                category=SemanticCategory.USER_PREFERENCE,
                text=f"Rutina {routine.cadence}. Revisión {routine.review}. Captura {routine.capture}.",
            )
        )
    style = draft.style
    if style is not None:
        found.append(
            SeedFact(
                fact_id="onboarding-style",
                scope=scope,
                category=SemanticCategory.USER_PREFERENCE,
                text=_style_preference(style),
            )
        )
    governance = draft.governance
    if governance is not None:
        found.append(
            SeedFact(
                fact_id="onboarding-governance",
                scope=scope,
                category=SemanticCategory.DECISION,
                text=f"La aprobación queda en {governance.approval}.",
            )
        )
        found.append(
            SeedFact(
                fact_id="onboarding-policy-secrets",
                scope=scope,
                category=SemanticCategory.POLICY_CONSTRAINT,
                text=governance.secrets_policy,
            )
        )
        for index, constraint in enumerate(governance.constraints, start=1):
            found.append(
                SeedFact(
                    fact_id=f"onboarding-constraint-{index}",
                    scope=scope,
                    category=SemanticCategory.BUSINESS_CONSTRAINT,
                    text=constraint,
                )
            )
    return found


def _bundle_diff(bundle: OnboardingCommitBundle) -> str:
    chunks: list[str] = []
    for note in bundle.notes:
        chunks.append(_diff(note.path, note.content))
    for document in bundle.yaml_files:
        chunks.append(_diff(f".assistant/{document.name}", document.content))
    return "".join(chunks)


def _diff(path: str, content: str) -> str:
    lines = difflib.unified_diff(
        [],
        content.splitlines(keepends=True),
        fromfile="/dev/null",
        tofile=path,
    )
    return "".join(lines)


def _front(scope: str) -> str:
    return f"---\ntype: note\nscope: {scope}\n---\n"


def _dump_yaml(document: dict[str, object]) -> str:
    rendered = yaml.safe_dump(document, allow_unicode=True, sort_keys=True)
    if not isinstance(rendered, str):
        raise AgentError("no se pudo serializar el yaml")
    if not rendered.endswith("\n"):
        return f"{rendered}\n"
    return rendered


def _write_yaml(directory: Path, document: dict[str, object]) -> None:
    name = _text(document, "name")
    if name != Path(name).name or not name.endswith(".yaml"):
        raise ApprovalError(f"yaml inválido: {name}")
    directory.mkdir(parents=True, exist_ok=True)
    _atomic_write(directory / name, _text(document, "content").encode("utf-8"))


def _atomic_write(destination: Path, data: bytes) -> None:
    destination.parent.mkdir(parents=True, exist_ok=True)
    fd, raw_name = tempfile.mkstemp(dir=destination.parent, prefix=".onboarding-", suffix=".tmp")
    tmp = Path(raw_name)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, destination)
    except OSError as exc:
        if tmp.exists():
            tmp.unlink()
        raise ApprovalError(f"no se pudo escribir {destination.name}") from exc


def _rows(value: object, label: str) -> list[dict[str, object]]:
    if not isinstance(value, list):
        raise ApprovalError(f"falta {label}")
    rows: list[dict[str, object]] = []
    for item in value:
        if not isinstance(item, dict):
            raise ApprovalError(f"{label} inválido")
        parsed: dict[str, object] = {}
        for key, inner in item.items():
            if not isinstance(key, str):
                raise ApprovalError(f"{label} inválido")
            parsed[key] = inner
        rows.append(parsed)
    return rows


def _text(row: dict[str, object], key: str) -> str:
    value = row.get(key)
    if not isinstance(value, str) or value == "":
        raise ApprovalError(f"falta {key}")
    return value


def _stamp(value: datetime) -> str:
    return value.isoformat(timespec="seconds")


def _require_slug(value: str) -> str:
    if _SLUG.fullmatch(value) is None:
        raise ValueError("slug inválido")
    return value
