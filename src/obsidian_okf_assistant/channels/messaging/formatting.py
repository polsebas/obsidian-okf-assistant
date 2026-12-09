"""Comentarios del puente. El token no sale en el texto."""

from __future__ import annotations

from collections.abc import Sequence

from obsidian_okf_assistant.agent.models import ApprovalCard, MutationRecord
from obsidian_okf_assistant.memory.models import PruningReport, SyncReport

BOT_MARKER = "<!-- obsidian-okf-assistant -->"
DIFF_LIMIT = 6000


def sanitize_secret(text: str, secret: str) -> str:
    """Saca el PAT del texto. Un secreto vacío no toca nada."""
    if secret == "":
        return text
    return text.replace(secret, "[REDACTED]")


def finish(body: str) -> str:
    """Cierra el comentario con el marcador que el poll siguiente ignora."""
    return f"{body.rstrip()}\n\n{BOT_MARKER}\n"


def format_turn(
    reply: str,
    sources: Sequence[tuple[str | None, str]],
    pruning: PruningReport,
) -> str:
    lines = [reply.rstrip() or "Sin texto."]
    if _pruned(pruning):
        lines.append(
            "Memoria recortada: "
            f"ttl={pruning.omitted_by_ttl} "
            f"hechos={pruning.omitted_by_topk_facts} "
            f"pasajes={pruning.omitted_by_topk_passages}."
        )
    if sources:
        lines.append("Fuentes:")
        for path, excerpt in sources:
            where = path or "(sin path)"
            lines.append(f"- {where}: {excerpt}")
    return finish("\n\n".join(lines))


def format_card(card: ApprovalCard, source_path: str, *, diff_limit: int = DIFF_LIMIT) -> str:
    diff = card.unified_diff
    if len(diff) > diff_limit:
        diff = diff[:diff_limit] + "\n...[TRUNCATED]"
    body = (
        f"Tarjeta `{card.command_id}` para `{source_path}`.\n\n"
        f"```diff\n{diff}\n```\n\n"
        f"/approve {card.command_id}\n"
        f"/reject {card.command_id} [motivo]"
    )
    return finish(body)


def format_reconcile_hint(command_id: str, source_path: str) -> str:
    return finish(
        f"Mutación incierta en `{source_path}`.\n\n/reconcile {command_id}"
    )


def format_cards(
    pending: Sequence[ApprovalCard],
    reconciling: Sequence[MutationRecord],
) -> str:
    lines = ["Tarjetas pendientes:"]
    if not pending:
        lines.append("- ninguna")
    for card in pending:
        lines.append(f"- `{card.command_id}` vence {card.expires_at}")
    lines.append("")
    lines.append("Reconciliación:")
    if not reconciling:
        lines.append("- ninguna")
    for item in reconciling:
        lines.append(f"- `{item.command_id}` {item.status.value} `{item.source_path}`")
        lines.append(f"  /reconcile {item.command_id}")
    return finish("\n".join(lines))


def format_sync(report: SyncReport) -> str:
    return finish(
        f"Sync +{report.added} ~{report.updated} -{report.deleted} ={report.unchanged}"
    )


def format_audit(paths: Sequence[str]) -> str:
    if not paths:
        return finish("No hay notas sueltas.")
    lines = ["Notas sin enlaces de entrada:"]
    lines.extend(f"- {path}" for path in paths)
    return finish("\n".join(lines))


def format_error(message: str, *, secret: str) -> str:
    return finish(f"error: {sanitize_secret(message, secret)}")


def _pruned(report: PruningReport) -> bool:
    return (
        report.omitted_by_ttl > 0
        or report.omitted_by_topk_facts > 0
        or report.omitted_by_topk_passages > 0
    )
