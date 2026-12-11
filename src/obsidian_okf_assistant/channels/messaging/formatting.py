"""Comentarios del puente. El token y ``/bot<token>/`` no salen en el texto."""

from __future__ import annotations

import re
from collections.abc import Sequence

from obsidian_okf_assistant.agent.models import ApprovalCard, MutationRecord
from obsidian_okf_assistant.memory.models import PruningReport, SyncReport

BOT_MARKER = "<!-- obsidian-okf-assistant -->"
DIFF_LIMIT = 6000
TELEGRAM_TEXT_LIMIT = 4096
_CALLBACK_LIMIT = 64
_TEXT_MARK = "...[TRUNCATED]"
_DIFF_MARK = "...[DIFF TRUNCATED]"
_BOT_PATH = re.compile(r"/bot[^/\s]+/")


def sanitize_secret(text: str, secret: str) -> str:
    """Saca el secreto y cualquier segmento ``/bot<token>/``."""
    cleaned = text.replace(secret, "[REDACTED]") if secret else text
    return _BOT_PATH.sub("/bot[REDACTED]/", cleaned)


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


def format_telegram_reply(text: str, *, max_chars: int = TELEGRAM_TEXT_LIMIT) -> str:
    """Texto plano que entra en un mensaje de Telegram."""
    body = text.strip() or "Sin texto."
    return _clip(body, max_chars, _TEXT_MARK)


def format_telegram_card(
    card: ApprovalCard,
    *,
    source_path: str = "",
    summary: str = "",
    max_chars: int = TELEGRAM_TEXT_LIMIT,
) -> str:
    """Tarjeta con operación, path, resumen y diff. El diff se corta si no entra."""
    diff = card.unified_diff
    chosen = summary.strip() or _summary_line(diff)
    if chosen and diff.startswith(f"{chosen}\n"):
        diff = diff[len(chosen) + 1 :]
    path = source_path.strip() or _path_line(diff)
    lines = [
        f"Tarjeta `{card.command_id}`",
        f"operación: {card.operation}",
        f"path: {path}",
    ]
    if chosen:
        lines.append(f"resumen: {chosen}")
    lines.append("")
    head = "\n".join(lines)
    if len(head) >= max_chars:
        return _clip(head, max_chars, _DIFF_MARK)
    room = max_chars - len(head)
    if len(diff) <= room:
        return head + diff
    return head + _clip(diff, room, _DIFF_MARK)


def build_telegram_card_keyboard(
    command_id: str,
    *,
    uncertain: bool = False,
) -> dict[str, object]:
    """Botones ``ap:`` / ``rj:`` y, si hace falta, ``rc:``. Tope de 64 bytes."""
    row: list[dict[str, str]] = [
        {"text": "Aprobar", "callback_data": _callback_data("ap", command_id)},
        {"text": "Rechazar", "callback_data": _callback_data("rj", command_id)},
    ]
    if uncertain:
        row.append({"text": "Reconciliar", "callback_data": _callback_data("rc", command_id)})
    return {"inline_keyboard": [row]}


def _clip(text: str, max_chars: int, marker: str) -> str:
    if max_chars <= 0:
        return ""
    if len(text) <= max_chars:
        return text
    if max_chars <= len(marker):
        return marker[:max_chars]
    return text[: max_chars - len(marker)] + marker


def _callback_data(prefix: str, command_id: str) -> str:
    data = f"{prefix}:{command_id}"
    if len(data.encode("utf-8")) > _CALLBACK_LIMIT:
        raise ValueError("callback_data supera 64 bytes")
    return data


def _summary_line(diff: str) -> str:
    line = diff.split("\n", 1)[0].strip()
    if line == "" or line.startswith(("---", "+++", "@@", "diff ", "Index:")):
        return ""
    return line


def _path_line(diff: str) -> str:
    for line in diff.splitlines():
        if not line.startswith("--- "):
            continue
        name = line[4:].strip().removeprefix("a/")
        if name not in {"", "/dev/null"}:
            return name
    return "(sin path)"


def _pruned(report: PruningReport) -> bool:
    return (
        report.omitted_by_ttl > 0
        or report.omitted_by_topk_facts > 0
        or report.omitted_by_topk_passages > 0
    )
