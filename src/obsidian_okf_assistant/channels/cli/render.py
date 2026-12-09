"""Paneles del canal. No abren el vault ni el runtime."""

from __future__ import annotations

import traceback

from rich.console import Console
from rich.panel import Panel
from rich.syntax import Syntax
from rich.table import Table

from obsidian_okf_assistant.agent.models import ApprovalCard, MutationRecord
from obsidian_okf_assistant.memory.models import SyncReport
from obsidian_okf_assistant.memory.redaction import redact_secrets

_HELP = """\
/help
/sync
/audit
/cards
/approve <command_id>
/reject <command_id> [motivo]
/reconcile <command_id>
/exit
"""


def render_card(console: Console, card: ApprovalCard, *, actor: str) -> None:
    """Tarjeta aparte del chat, con el diff exacto y los comandos."""
    console.print(
        Panel(
            Syntax(card.unified_diff, "diff", theme="ansi_dark"),
            title=f"ApprovalCard {card.command_id}",
        )
    )
    console.print(
        f"assistant cards approve {card.command_id} --actor {actor}",
        markup=False,
    )
    console.print(
        f"assistant cards reject {card.command_id} --actor {actor}",
        markup=False,
    )


def render_cards(
    console: Console,
    pending: tuple[ApprovalCard, ...],
    reconciling: tuple[MutationRecord, ...],
) -> None:
    """Pendientes en PREPARED y mutaciones que esperan lectura del disco."""
    waiting = Table(title="Pendientes")
    waiting.add_column("command_id")
    waiting.add_column("vence")
    for card in pending:
        waiting.add_row(card.command_id, card.expires_at)
    console.print(waiting)
    review = Table(title="Reconciliación")
    review.add_column("command_id")
    review.add_column("estado")
    review.add_column("path")
    for item in reconciling:
        review.add_row(item.command_id, item.status.value, item.source_path)
    console.print(review)


def render_sync(console: Console, report: SyncReport) -> None:
    """Resumen breve solo cuando el sync movió algo."""
    if report.added == 0 and report.updated == 0 and report.deleted == 0:
        return
    console.print(
        f"Sync: +{report.added} ~{report.updated} -{report.deleted}",
        markup=False,
    )


def render_unlinked(console: Console, paths: tuple[str, ...]) -> None:
    if not paths:
        console.print("No hay notas sueltas.", markup=False)
        return
    for path in paths:
        console.print(path, markup=False)


def render_skills(console: Console, catalog: str) -> None:
    text = catalog if catalog.strip() else "No hay skills."
    console.print(Panel(text, title="Skills"))


def render_reply(console: Console, reply: str) -> None:
    if reply:
        console.print(reply, markup=False)


def render_mutation(console: Console, record: MutationRecord) -> None:
    console.print(
        f"{record.command_id} {record.status.value} {record.source_path}",
        markup=False,
    )


def render_help(console: Console) -> None:
    console.print(_HELP, markup=False)


def render_error(console: Console, exc: BaseException, *, debug: bool = False) -> None:
    """Una línea redactada. La traza solo con debug, y también redactada."""
    message, _count = redact_secrets(str(exc))
    console.print(f"error: {exc.__class__.__name__}: {message}", markup=False)
    if debug:
        trace, _ignored = redact_secrets(traceback.format_exc())
        console.print(trace, markup=False)
