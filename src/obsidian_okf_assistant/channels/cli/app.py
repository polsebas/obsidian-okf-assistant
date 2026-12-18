"""Despacho de ``assistant``. El vault se toca solo a través del runtime."""

from __future__ import annotations

import argparse
import os
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import TYPE_CHECKING, Protocol

from rich.console import Console

from obsidian_okf_assistant.agent.errors import AgentError
from obsidian_okf_assistant.agent.models import (
    ApprovalCard,
    MutationRecord,
    RuntimeConfig,
    TaskRecord,
    TurnOrigin,
    TurnRequest,
    TurnResult,
)
from obsidian_okf_assistant.agent.note_orchestration import OrganizeReport
from obsidian_okf_assistant.agent.runtime import AssistantRuntime
from obsidian_okf_assistant.agent.skills_loader import SkillsLoader
from obsidian_okf_assistant.agent.state_store import SQLiteRuntimeStore
from obsidian_okf_assistant.agent.tasks_reminders import (
    TaskReminderService,
    format_reminder_list,
    format_task_list,
    resolve_reminder_ref,
    resolve_task_ref,
)
from obsidian_okf_assistant.channels.cli.config import CLIConfigError, CLISettings
from obsidian_okf_assistant.channels.cli.init_wizard import (
    probe_github,
    probe_ollama,
    run_init_wizard,
)
from obsidian_okf_assistant.channels.cli.render import (
    render_card,
    render_cards,
    render_error,
    render_help,
    render_mutation,
    render_reply,
    render_skills,
    render_sync,
    render_unlinked,
)
from obsidian_okf_assistant.memory.engine import MemoryEngine
from obsidian_okf_assistant.memory.errors import MemoryError
from obsidian_okf_assistant.memory.models import SyncReport
from obsidian_okf_assistant.vault.errors import VaultError
from obsidian_okf_assistant.vault.repository import VaultRepository

if TYPE_CHECKING:
    from obsidian_okf_assistant.channels.messaging.telegram import (
        HandshakeReport,
        HandshakeRequest,
    )

_ACTOR = "cli-user"


class ChannelRuntime(Protocol):
    """Lo que el canal usa del runtime. Los tests pueden sustituirlo."""

    vault: VaultRepository
    skills: SkillsLoader

    def sync_vault(self) -> SyncReport:
        """Sincroniza el vault y devuelve el reporte."""

    def ensure_task(self, task_id: str, title: str) -> TaskRecord:
        """Abre la tarea del chat si todavía no existe."""

    def run_turn(self, request: TurnRequest) -> TurnResult:
        """Ejecuta un turno de origen humano."""

    def list_pending_cards(self) -> tuple[ApprovalCard, ...]:
        """Tarjetas PREPARED vigentes."""

    def list_reconciling_mutations(self) -> tuple[MutationRecord, ...]:
        """Mutaciones UNCERTAIN o MANUAL_REVIEW."""

    def get_card(self, command_id: str) -> ApprovalCard:
        """Una tarjeta, aunque ya no esté pendiente."""

    def approve_card(self, command_id: str, actor: str) -> MutationRecord:
        """Consume la tarjeta y ejecuta la mutación."""

    def reject_card(self, command_id: str, actor: str, reason: str = "") -> MutationRecord:
        """Rechaza sin tocar el disco."""

    def reconcile_uncertain(self, command_id: str) -> MutationRecord:
        """Lee el disco y cierra la mutación incierta."""

    def plan_inbox_organization(
        self,
        limit: int = 10,
        *,
        dry_run: bool = False,
    ) -> OrganizeReport:
        """Clasifica Inbox/ y, si no es un ensayo, deja una tarjeta por nota."""

    tasks: TaskReminderService
    timezone_name: str


RuntimeFactory = Callable[[CLISettings, argparse.Namespace], ChannelRuntime]


def main(
    argv: list[str] | None = None,
    *,
    console: Console | None = None,
    runtime_factory: RuntimeFactory | None = None,
    cwd: Path | None = None,
    environ: Mapping[str, str] | None = None,
    read_line: Callable[[], str] | None = None,
) -> int:
    """Punto de entrada. ``0`` éxito, ``1`` dominio o configuración, ``2`` argumentos."""
    output = console or Console()
    parser = build_parser()
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        return _status(exc.code)
    root = cwd or Path.cwd()
    if args.command == "start":
        from obsidian_okf_assistant.channels.cli.start import run_start

        return run_start(
            args,
            console=output,
            cwd=root,
            environ=dict(environ or os.environ),
            read_line=read_line,
            install_signals=True,
        )
    if args.command == "init":
        try:
            return _init_command(args, output, root, environ)
        except (CLIConfigError, OSError) as exc:
            render_error(output, exc, debug=bool(getattr(args, "debug", False)))
            return 1
    if args.command == "telegram-check":
        try:
            return _telegram_check_command(args, output, root, environ)
        except (CLIConfigError, OSError) as exc:
            render_error(output, exc, debug=bool(getattr(args, "debug", False)))
            return 1
    try:
        settings = CLISettings.load(cwd=root, base=environ)
        settings.validate_paths()
        factory = runtime_factory or build_runtime
        runtime = factory(settings, args)
        return _dispatch(args, runtime, output, read_line)
    except (CLIConfigError, AgentError, MemoryError, VaultError, OSError) as exc:
        render_error(output, exc, debug=bool(getattr(args, "debug", False)))
        return 1


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="assistant")
    parser.add_argument("--debug", action="store_true")
    commands = parser.add_subparsers(dest="command", required=True)
    start = commands.add_parser("start", help="Levanta el canal activo y la API local")
    start.add_argument("--env-file", default=".env")
    start.add_argument(
        "--channel",
        choices=("auto", "telegram", "github", "all", "chat"),
        default="auto",
    )
    start.add_argument("--no-api", action="store_true")
    start.add_argument("--check-only", action="store_true")
    init = commands.add_parser("init", help="Prepara carpetas y deja el alta en INFRA_READY")
    init.add_argument("--reset-interview", action="store_true")
    init.add_argument("--env-file", default=None)
    check = commands.add_parser(
        "telegram-check",
        help="Prueba ida y vuelta con Telegram y puede anotar tu número",
    )
    check.add_argument("--env-file", default=None)
    check.add_argument("--timeout", type=int, default=30)
    check.add_argument("--clear-webhook", action="store_true")
    commands.add_parser("sync", help="Sincroniza el vault con la memoria")
    commands.add_parser("audit", help="Lista notas sin enlaces de entrada")
    commands.add_parser("skills", help="Muestra el catálogo de skills")
    cards = commands.add_parser("cards", help="Tarjetas de aprobación")
    card_commands = cards.add_subparsers(dest="cards_command", required=True)
    card_commands.add_parser("list", help="Pendientes y reconciliaciones")
    show = card_commands.add_parser("show", help="Muestra una tarjeta")
    show.add_argument("command_id")
    approve = card_commands.add_parser("approve", help="Aprueba y ejecuta")
    approve.add_argument("command_id")
    approve.add_argument("--actor", default=_ACTOR)
    reject = card_commands.add_parser("reject", help="Rechaza sin escribir")
    reject.add_argument("command_id")
    reject.add_argument("--reason", default="")
    reject.add_argument("--actor", default=_ACTOR)
    reconcile = card_commands.add_parser("reconcile", help="Relee el disco")
    reconcile.add_argument("command_id")
    chat = commands.add_parser("chat", help="Un turno o el REPL")
    chat.add_argument("--session-id", default="cli-default")
    chat.add_argument("--message", default=None)
    chat.add_argument("--no-sync", action="store_true")
    chat.add_argument("--scope", action="append", default=None)
    chat.add_argument("--actor", default=_ACTOR)
    tasks = commands.add_parser("tasks", help="Pendientes locales, sin el modelo")
    task_commands = tasks.add_subparsers(dest="tasks_command", required=True)
    task_list = task_commands.add_parser("list", help="Lista pendientes")
    task_list.add_argument("--scope", default=None)
    task_list.add_argument("--all", action="store_true")
    task_add = task_commands.add_parser("add", help="Anota un pendiente")
    task_add.add_argument("title")
    task_add.add_argument("--scope", default="personal")
    task_done = task_commands.add_parser("done", help="Marca un pendiente como hecho")
    task_done.add_argument("task_id")
    reminders = commands.add_parser("reminders", help="Recordatorios locales, sin el modelo")
    reminder_commands = reminders.add_subparsers(dest="reminders_command", required=True)
    reminder_list = reminder_commands.add_parser("list", help="Lista recordatorios")
    reminder_list.add_argument("--all", action="store_true")
    reminder_cancel = reminder_commands.add_parser("cancel", help="Cancela un recordatorio activo")
    reminder_cancel.add_argument("reminder_id")
    organize = commands.add_parser("organize", help="Propone ordenar Inbox/")
    organize.add_argument("--dry-run", action="store_true")
    organize.add_argument("--limit", type=int, default=10)
    return parser


def _telegram_check_command(
    args: argparse.Namespace,
    console: Console,
    cwd: Path,
    environ: Mapping[str, str] | None,
    handshake_fn: Callable[[HandshakeRequest], HandshakeReport] | None = None,
) -> int:
    """Misma prueba que el alta. No abre el modelo."""
    from obsidian_okf_assistant.channels.cli.init_wizard import (
        _atomic_write,
        _clean_secret,
        _merge_env,
        _parse_env,
        _read_env,
    )
    from obsidian_okf_assistant.channels.messaging.telegram import (
        HandshakeRequest,
        execute_handshake,
    )

    env_path = _env_file(args, cwd)
    merged = dict(os.environ if environ is None else environ)
    for key, value in _parse_env(_read_env(env_path)).items():
        merged.setdefault(key, value)
    token = _clean_secret(merged.get("TELEGRAM_BOT_TOKEN", ""))
    if token == "":
        console.print("Falta el token de Telegram en .env.")
        return 1
    raw_ids = merged.get("TELEGRAM_ALLOWED_USER_IDS", "")
    expected = tuple(int(part) for part in raw_ids.split(",") if part.strip().isdigit())
    timeout = int(args.timeout) if int(args.timeout) > 0 else 30
    assistant = Path(merged.get("ASSISTANT_DATA_DIR", ".assistant"))
    if not assistant.is_absolute():
        assistant = cwd / assistant
    assistant.mkdir(parents=True, exist_ok=True)
    store_path = assistant / "messaging.sqlite3"
    request = HandshakeRequest(
        token=token,
        expected_user_ids=expected,
        clear_webhook=bool(args.clear_webhook),
        timeout_seconds=timeout,
        roundtrip=True,
    )
    runner = handshake_fn or (lambda item: execute_handshake(item, store_path))
    report = runner(request)
    if report.webhook_url and not report.webhook_cleared and not args.clear_webhook:
        console.print("Hay un webhook activo. Volvé a correr con --clear-webhook para sacarlo.")
        return 1
    detected = report.detected_user_id
    if report.ok and detected is not None and not expected:
        text = _merge_env(_read_env(env_path), {"TELEGRAM_ALLOWED_USER_IDS": str(detected)})
        _atomic_write(env_path, text.encode("utf-8"), 0o600)
        console.print(f"Anoté tu número {detected}.")
    if report.ok:
        who = f"@{report.bot_username}" if report.bot_username else "el bot"
        console.print(f"{who} respondió. La conexión de ida y vuelta está bien.")
        return 0
    if report.mismatch and detected is not None:
        console.print(f"El mensaje llegó del número {detected}, que no está en la lista.")
    else:
        console.print("No se pudo verificar el bot.")
    return 1


def _env_file(args: argparse.Namespace, cwd: Path) -> Path:
    raw = getattr(args, "env_file", None)
    path = cwd / ".env" if raw is None else Path(str(raw))
    if not path.is_absolute():
        return cwd / path
    return path


def _init_command(
    args: argparse.Namespace,
    console: Console,
    cwd: Path,
    environ: Mapping[str, str] | None,
) -> int:
    import getpass

    raw = args.env_file
    env_path = cwd / ".env" if raw is None else Path(str(raw))
    if not env_path.is_absolute():
        env_path = cwd / env_path
    base = dict(os.environ if environ is None else environ)
    return run_init_wizard(
        console=console,
        input_fn=lambda prompt: console.input(prompt),
        secret_fn=getpass.getpass,
        ollama_probe_fn=probe_ollama,
        github_probe_fn=probe_github,
        env_path=env_path,
        reset_interview=bool(args.reset_interview),
        cwd=cwd,
        environ=base,
    )


def build_runtime(settings: CLISettings, args: argparse.Namespace) -> AssistantRuntime:
    """Arma el runtime real. Los tests inyectan otro factory."""
    vault = VaultRepository(settings.vault_root, settings.assistant_data_dir)
    memory = MemoryEngine.open(settings.assistant_data_dir / "memory.sqlite3", vault)
    store = SQLiteRuntimeStore(settings.assistant_data_dir / "runtime.sqlite3")
    return AssistantRuntime(
        vault=vault,
        memory=memory,
        store=store,
        skills=SkillsLoader(settings.skills_root),
        config=RuntimeConfig(
            approval_ttl_seconds=settings.approval_ttl_seconds,
            max_autonomous_turns=settings.max_autonomous_turns,
            provider=settings.provider,
            ollama_host=settings.ollama_host,
            router_model=settings.router_model,
            primary_model=settings.primary_model,
            heavy_model=settings.heavy_model,
            ollama_think=settings.ollama_think,
            llm_base_url=settings.llm_base_url,
            llm_api_key=settings.llm_api_key,
        ),
        timezone_name=settings.timezone_name,
        inbox_mode=settings.inbox_mode,
        session_id=str(getattr(args, "session_id", "cli-default")),
    )


def _dispatch(
    args: argparse.Namespace,
    runtime: ChannelRuntime,
    console: Console,
    read_line: Callable[[], str] | None,
) -> int:
    command = str(args.command)
    if command == "sync":
        render_sync(console, runtime.sync_vault())
        return 0
    if command == "audit":
        render_unlinked(console, runtime.vault.audit_unlinked())
        return 0
    if command == "skills":
        render_skills(console, runtime.skills.render_level1_catalog())
        return 0
    if command == "cards":
        return _cards(args, runtime, console)
    if command == "chat":
        return _chat(args, runtime, console, read_line)
    if command == "tasks":
        return _tasks(args, runtime, console)
    if command == "reminders":
        return _reminders(args, runtime, console)
    if command == "organize":
        return _organize(args, runtime, console)
    render_error(console, CLIConfigError("comando desconocido"))
    return 2


def _plain(console: Console, text: str) -> None:
    console.print(text, markup=False)


def _tasks(args: argparse.Namespace, runtime: ChannelRuntime, console: Console) -> int:
    action = str(args.tasks_command)
    if action == "list":
        scope = None if args.scope is None else str(args.scope)
        _plain(
            console,
            format_task_list(
                runtime.tasks.list_tasks(),
                scope=scope,
                show_all=bool(args.all),
            ),
        )
        return 0
    if action == "add":
        created = runtime.tasks.add_task(str(args.title), str(args.scope), actor=_ACTOR)
        number, _task = resolve_task_ref(runtime.tasks.list_tasks(), created.id)
        _plain(console, f"#{number} [{created.scope}] {created.title}")
        return 0
    if action == "done":
        try:
            number, task = resolve_task_ref(runtime.tasks.list_tasks(), str(args.task_id))
            runtime.tasks.complete_task(task.id)
        except AgentError as exc:
            render_error(console, exc)
            return 1
        _plain(console, f"Hecha #{number} [{task.scope}] {task.title}")
        return 0
    render_error(console, CLIConfigError("comando desconocido"))
    return 2


def _reminders(args: argparse.Namespace, runtime: ChannelRuntime, console: Console) -> int:
    action = str(args.reminders_command)
    if action == "list":
        _plain(
            console,
            format_reminder_list(
                runtime.tasks.list_reminders(),
                runtime.timezone_name,
                show_all=bool(args.all),
            ),
        )
        return 0
    if action == "cancel":
        try:
            number, reminder = resolve_reminder_ref(
                runtime.tasks.list_reminders(),
                str(args.reminder_id),
            )
            runtime.tasks.cancel_reminder(reminder.id)
        except AgentError as exc:
            render_error(console, exc)
            return 1
        _plain(console, f"Cancelado R{number} [{reminder.scope}] {reminder.message}")
        return 0
    render_error(console, CLIConfigError("comando desconocido"))
    return 2


def _organize(args: argparse.Namespace, runtime: ChannelRuntime, console: Console) -> int:
    limit = int(args.limit)
    report = runtime.plan_inbox_organization(limit=limit, dry_run=bool(args.dry_run))
    if not report.items:
        _plain(console, "Inbox está vacío, no hay notas para ordenar.")
        return 0
    for item in report.items:
        if item.disposition == "keep_in_inbox":
            _plain(console, f"queda en Inbox/: {item.source_path}")
            continue
        arrow = item.destination_path or ""
        _plain(console, f"{item.disposition} {item.source_path} -> {arrow}")
        if item.command_id is not None:
            render_card(console, runtime.get_card(item.command_id), actor=_ACTOR)
    return 0


def _cards(args: argparse.Namespace, runtime: ChannelRuntime, console: Console) -> int:
    action = str(args.cards_command)
    if action == "list":
        render_cards(console, runtime.list_pending_cards(), runtime.list_reconciling_mutations())
        return 0
    command_id = str(args.command_id)
    if action == "show":
        render_card(console, runtime.get_card(command_id), actor=_ACTOR)
        return 0
    if action == "approve":
        render_mutation(console, runtime.approve_card(command_id, str(args.actor)))
        return 0
    if action == "reject":
        record = runtime.reject_card(command_id, str(args.actor), str(args.reason))
        render_mutation(console, record)
        return 0
    if action == "reconcile":
        render_mutation(console, runtime.reconcile_uncertain(command_id))
        return 0
    render_error(console, CLIConfigError("comando desconocido"))
    return 2


def _chat(
    args: argparse.Namespace,
    runtime: ChannelRuntime,
    console: Console,
    read_line: Callable[[], str] | None,
) -> int:
    if not bool(args.no_sync):
        render_sync(console, runtime.sync_vault())
    session_id = str(args.session_id)
    actor = str(args.actor)
    scopes = _scopes(args.scope)
    runtime.ensure_task(session_id, "chat")
    if args.message is not None:
        _turn(runtime, console, session_id, str(args.message), actor, scopes)
        return 0
    reader = read_line or (lambda: console.input("> "))
    while True:
        try:
            line = reader()
        except EOFError:
            return 0
        text = line.strip()
        if text == "":
            continue
        if text.startswith("/"):
            if _slash(text, runtime, console, actor) == "exit":
                return 0
            continue
        try:
            _turn(runtime, console, session_id, text, actor, scopes)
        except (CLIConfigError, AgentError, MemoryError, VaultError, OSError) as exc:
            render_error(console, exc)
    return 0


def _turn(
    runtime: ChannelRuntime,
    console: Console,
    session_id: str,
    text: str,
    actor: str,
    scopes: tuple[str, ...] | None,
) -> None:
    before = {card.command_id for card in runtime.list_pending_cards()}
    result = runtime.run_turn(
        TurnRequest(task_id=session_id, origin=TurnOrigin.USER, text=text, scopes=scopes)
    )
    render_reply(console, result.reply)
    for card in runtime.list_pending_cards():
        if card.command_id not in before:
            render_card(console, card, actor=actor)


def _slash(text: str, runtime: ChannelRuntime, console: Console, actor: str) -> str:
    parts = text.split(maxsplit=2)
    head = parts[0]
    try:
        if head == "/exit":
            return "exit"
        if head == "/help":
            render_help(console)
            return "ok"
        if head == "/sync":
            render_sync(console, runtime.sync_vault())
            return "ok"
        if head == "/audit":
            render_unlinked(console, runtime.vault.audit_unlinked())
            return "ok"
        if head == "/cards":
            render_cards(console, runtime.list_pending_cards(), runtime.list_reconciling_mutations())
            return "ok"
        if head == "/approve" and len(parts) >= 2:
            render_mutation(console, runtime.approve_card(parts[1], actor))
            return "ok"
        if head == "/reject" and len(parts) >= 2:
            reason = parts[2] if len(parts) == 3 else ""
            render_mutation(console, runtime.reject_card(parts[1], actor, reason))
            return "ok"
        if head == "/reconcile" and len(parts) >= 2:
            render_mutation(console, runtime.reconcile_uncertain(parts[1]))
            return "ok"
        render_error(console, CLIConfigError("comando local desconocido"))
    except (CLIConfigError, AgentError, MemoryError, VaultError, OSError) as exc:
        render_error(console, exc)
    return "ok"


def _scopes(value: object) -> tuple[str, ...] | None:
    if not isinstance(value, list) or not value:
        return None
    return tuple(str(item) for item in value)


def _status(code: object) -> int:
    if code is None or code == 0:
        return 0
    if isinstance(code, int):
        return code
    return 1
