"""Loop de polling. ``--once`` hace una pasada y sale."""

from __future__ import annotations

import argparse
import logging
import signal
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from types import FrameType
from typing import Protocol

import httpx

from obsidian_okf_assistant.agent.runtime import AssistantRuntime
from obsidian_okf_assistant.channels.cli.app import build_runtime
from obsidian_okf_assistant.channels.cli.config import CLIConfigError, CLISettings
from obsidian_okf_assistant.channels.messaging.config import (
    GitHubBridgeSettings,
    MessagingConfigError,
    TelegramBridgeSettings,
    load_telegram_settings_from_env,
)
from obsidian_okf_assistant.channels.messaging.formatting import sanitize_secret
from obsidian_okf_assistant.channels.messaging.github_issues import (
    GitHubBridgeError,
    GitHubIssuesBridge,
)
from obsidian_okf_assistant.channels.messaging.inbox_store import SQLiteInboxStore
from obsidian_okf_assistant.channels.messaging.telegram import (
    TelegramBridge,
    TelegramBridgeError,
)
from obsidian_okf_assistant.channels.messaging.voice import (
    FasterWhisperTranscriber,
    voice_backend_label,
)

_LOG = logging.getLogger("obsidian_okf_assistant.channels.messaging")
_POLL_ERRORS = (
    GitHubBridgeError,
    TelegramBridgeError,
    httpx.TimeoutException,
    httpx.NetworkError,
)
_AdapterName = str


class Poller(Protocol):
    def poll_once(self) -> object: ...


class _Slot:
    """Un puente y cuánto espera si el error no es transitorio."""

    def __init__(self, bridge: Poller, *, interval: float, token: str) -> None:
        self.bridge = bridge
        self.interval = interval
        self.token = token


def install_stop_signals(stop: threading.Event) -> None:
    """SIGINT y SIGTERM dejan de pedir otra vuelta."""

    def handler(signum: int, frame: FrameType | None) -> None:
        del signum, frame
        stop.set()

    signal.signal(signal.SIGINT, handler)
    signal.signal(signal.SIGTERM, handler)


def run_loop(
    bridge: Poller,
    *,
    once: bool,
    interval: float,
    token: str,
    sleep: Callable[[float], None] | None = None,
    stop: threading.Event | None = None,
    install_signals: bool = False,
    success_interval: float | None = None,
    vault_resync_interval: int = 300,
) -> None:
    """Reintenta 5xx, timeout y errores de red. El resto espera el intervalo."""
    pause = sleep or time.sleep
    halted = stop or threading.Event()
    if install_signals:
        install_stop_signals(halted)
    after_ok = interval if success_interval is None else success_interval
    delay = 2.0
    while not halted.is_set():
        try:
            bridge.poll_once()
            _maybe_sync(bridge, vault_resync_interval)
        except _POLL_ERRORS as exc:
            _LOG.warning("poll falló: %s", _redact(str(exc), (token,)))
            if not _transient(exc) or once:
                if once:
                    return
                pause(interval)
                continue
            pause(min(delay, 60.0))
            delay = min(delay * 2.0, 60.0)
            continue
        delay = 2.0
        if once or halted.is_set():
            return
        pause(after_ok)


def run_coordinated(
    slots: Sequence[_Slot],
    *,
    once: bool,
    pause_after: float,
    sleep: Callable[[float], None] | None = None,
    stop: threading.Event | None = None,
    install_signals: bool = False,
    lock: threading.Lock | None = None,
    vault_resync_interval: int = 300,
) -> None:
    """Una pasada por puente, en el mismo hilo, con el runtime bajo un candado.

    ``TelegramBridge.poll_once`` reclama los recordatorios vencidos adentro
    de ese candado, tanto en ``--adapter telegram`` como en ``--adapter all``.
    """
    pause = sleep or time.sleep
    halted = stop or threading.Event()
    if install_signals:
        install_stop_signals(halted)
    gate = lock or threading.Lock()
    secrets = tuple(slot.token for slot in slots if slot.token)
    delays = [2.0 for _ in slots]
    while not halted.is_set():
        for index, slot in enumerate(slots):
            if halted.is_set():
                return
            outcome = _locked_poll(slot.bridge, gate, secrets)
            if outcome == "ok":
                delays[index] = 2.0
                _maybe_sync(slot.bridge, vault_resync_interval)
                continue
            if once:
                continue
            if outcome == "transient":
                pause(min(delays[index], 60.0))
                delays[index] = min(delays[index] * 2.0, 60.0)
                continue
            pause(slot.interval)
        if once or halted.is_set():
            return
        pause(pause_after)


def _maybe_sync(bridge: object, interval: int) -> None:
    runtime = getattr(bridge, "runtime", None)
    sync = getattr(runtime, "maybe_sync_vault", None)
    if callable(sync):
        sync(interval_seconds=interval)


def main(
    argv: list[str] | None = None,
    *,
    cwd: Path | None = None,
    environ: dict[str, str] | None = None,
    opener: Callable[
        [GitHubBridgeSettings, CLISettings],
        tuple[AssistantRuntime, SQLiteInboxStore, GitHubIssuesBridge],
    ]
    | None = None,
    telegram_opener: Callable[
        [TelegramBridgeSettings, CLISettings],
        tuple[AssistantRuntime, SQLiteInboxStore, TelegramBridge],
    ]
    | None = None,
    all_opener: Callable[
        [GitHubBridgeSettings, TelegramBridgeSettings, CLISettings],
        tuple[AssistantRuntime, SQLiteInboxStore, GitHubIssuesBridge, TelegramBridge],
    ]
    | None = None,
) -> int:
    parser = argparse.ArgumentParser(prog="python -m obsidian_okf_assistant.channels.messaging")
    parser.add_argument("--once", action="store_true")
    parser.add_argument("--debug", action="store_true")
    parser.add_argument(
        "--adapter",
        choices=("github", "telegram", "all"),
        default=None,
        help="Sin flag: telegram si es el único configurado; si no, github.",
    )
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        code = exc.code
        return code if isinstance(code, int) else 1
    root = cwd or Path.cwd()
    secrets = _secrets_from_environ(environ)
    configure_messaging_logs(
        logging.DEBUG if bool(args.debug) else logging.INFO,
        secrets,
    )
    chosen = _choose_adapter(args.adapter if isinstance(args.adapter, str) else None, root, environ)
    try:
        cli = CLISettings.load(cwd=root, base=environ)
        cli.validate_paths()
        if chosen == "telegram":
            return _run_telegram(cli, root, environ, once=bool(args.once), opener=telegram_opener)
        if chosen == "all":
            return _run_all(
                cli,
                root,
                environ,
                once=bool(args.once),
                opener=all_opener,
            )
        return _run_github(cli, root, environ, once=bool(args.once), opener=opener)
    except (MessagingConfigError, CLIConfigError) as exc:
        _log_config(exc, environ)
        return 1


def _run_github(
    cli: CLISettings,
    root: Path,
    environ: Mapping[str, str] | None,
    *,
    once: bool,
    opener: Callable[
        [GitHubBridgeSettings, CLISettings],
        tuple[AssistantRuntime, SQLiteInboxStore, GitHubIssuesBridge],
    ]
    | None,
) -> int:
    settings = GitHubBridgeSettings.load(cwd=root, base=environ)
    _log_banner(
        adapters="github",
        poll_timeout=settings.poll_interval_seconds,
        allowlist=0,
        vault=cli.vault_root,
    )
    factory = opener or _open
    runtime, store, bridge = factory(settings, cli)
    try:
        run_loop(
            bridge,
            once=once,
            interval=float(settings.poll_interval_seconds),
            token=settings.token,
            install_signals=True,
            vault_resync_interval=cli.vault_resync_interval_seconds,
        )
    finally:
        _shutdown(runtime, store, bridge)
    return 0


def _run_telegram(
    cli: CLISettings,
    root: Path,
    environ: Mapping[str, str] | None,
    *,
    once: bool,
    opener: Callable[
        [TelegramBridgeSettings, CLISettings],
        tuple[AssistantRuntime, SQLiteInboxStore, TelegramBridge],
    ]
    | None,
) -> int:
    settings = load_telegram_settings_from_env(cwd=root, base=environ)
    _log_banner(
        adapters="telegram",
        poll_timeout=settings.poll_timeout_seconds,
        allowlist=len(settings.allowed_user_ids),
        vault=cli.vault_root,
    )
    factory = opener or _open_telegram
    runtime, store, bridge = factory(settings, cli)
    try:
        if isinstance(bridge, TelegramBridge):
            bridge.send_onboarding_opening()
        run_loop(
            bridge,
            once=once,
            interval=float(settings.poll_timeout_seconds),
            success_interval=0.0,
            token=settings.bot_token,
            install_signals=True,
            vault_resync_interval=cli.vault_resync_interval_seconds,
        )  # poll_once también despacha recordatorios vencidos
    finally:
        _shutdown(runtime, store, bridge)
    return 0


def _run_all(
    cli: CLISettings,
    root: Path,
    environ: Mapping[str, str] | None,
    *,
    once: bool,
    opener: Callable[
        [GitHubBridgeSettings, TelegramBridgeSettings, CLISettings],
        tuple[AssistantRuntime, SQLiteInboxStore, GitHubIssuesBridge, TelegramBridge],
    ]
    | None,
) -> int:
    github_settings = GitHubBridgeSettings.load(cwd=root, base=environ)
    telegram_settings = load_telegram_settings_from_env(cwd=root, base=environ)
    _log_banner(
        adapters="github,telegram",
        poll_timeout=telegram_settings.poll_timeout_seconds,
        allowlist=len(telegram_settings.allowed_user_ids),
        vault=cli.vault_root,
    )
    factory = opener or _open_all
    runtime, store, github, telegram = factory(github_settings, telegram_settings, cli)
    try:
        if isinstance(telegram, TelegramBridge):
            telegram.send_onboarding_opening()
        run_coordinated(
            (
                _Slot(
                    github,
                    interval=float(github_settings.poll_interval_seconds),
                    token=github_settings.token,
                ),
                _Slot(
                    telegram,
                    interval=float(telegram_settings.poll_timeout_seconds),
                    token=telegram_settings.bot_token,
                ),
            ),
            once=once,
            pause_after=float(github_settings.poll_interval_seconds),
            install_signals=True,
            vault_resync_interval=cli.vault_resync_interval_seconds,
        )
    finally:
        _shutdown(runtime, store, github, telegram)
    return 0


def _open(
    settings: GitHubBridgeSettings,
    cli: CLISettings,
) -> tuple[AssistantRuntime, SQLiteInboxStore, GitHubIssuesBridge]:
    runtime = build_runtime(cli, argparse.Namespace(session_id="github-bridge"))
    store = SQLiteInboxStore(settings.assistant_data_dir / "messaging.sqlite3")
    return runtime, store, GitHubIssuesBridge(settings, runtime, store)


def _open_telegram(
    settings: TelegramBridgeSettings,
    cli: CLISettings,
) -> tuple[AssistantRuntime, SQLiteInboxStore, TelegramBridge]:
    runtime = build_runtime(cli, argparse.Namespace(session_id="telegram-bridge"))
    store = SQLiteInboxStore(cli.assistant_data_dir / "messaging.sqlite3")
    bridge = TelegramBridge(
        settings,
        runtime,
        store,
        transcriber=FasterWhisperTranscriber(settings.voice_model),
    )
    return runtime, store, bridge


def _open_all(
    github_settings: GitHubBridgeSettings,
    telegram_settings: TelegramBridgeSettings,
    cli: CLISettings,
) -> tuple[AssistantRuntime, SQLiteInboxStore, GitHubIssuesBridge, TelegramBridge]:
    runtime = build_runtime(cli, argparse.Namespace(session_id="messaging-bridge"))
    store = SQLiteInboxStore(cli.assistant_data_dir / "messaging.sqlite3")
    github = GitHubIssuesBridge(github_settings, runtime, store)
    telegram = TelegramBridge(
        telegram_settings,
        runtime,
        store,
        transcriber=FasterWhisperTranscriber(telegram_settings.voice_model),
    )
    return runtime, store, github, telegram


def _choose_adapter(explicit: str | None, cwd: Path, base: Mapping[str, str] | None) -> _AdapterName:
    if explicit is not None:
        return explicit
    telegram_ready = _loads(lambda: load_telegram_settings_from_env(cwd=cwd, base=base))
    github_ready = _loads(lambda: GitHubBridgeSettings.load(cwd=cwd, base=base))
    if telegram_ready and not github_ready:
        return "telegram"
    return "github"


def _loads(loader: Callable[[], object]) -> bool:
    try:
        loader()
    except MessagingConfigError:
        return False
    return True


def _locked_poll(bridge: Poller, gate: threading.Lock, secrets: tuple[str, ...]) -> str:
    try:
        with gate:
            bridge.poll_once()
    except _POLL_ERRORS as exc:
        _LOG.warning("poll falló: %s", _redact(str(exc), secrets))
        if _transient(exc):
            return "transient"
        return "hard"
    return "ok"


def _shutdown(runtime: AssistantRuntime, store: SQLiteInboxStore, *bridges: object) -> None:
    for bridge in bridges:
        close = getattr(bridge, "close", None)
        if callable(close):
            close()
    store.close()
    runtime.memory.close()
    runtime.store.close()


class SecretRedactFilter(logging.Filter):
    """Quita tokens y ``/bot<token>/`` de cualquier logger, incluido httpx."""

    def __init__(self, secrets: tuple[str, ...]) -> None:
        super().__init__()
        self.secrets = secrets

    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.msg, str):
            record.msg = _redact(record.msg, self.secrets)
        if isinstance(record.args, tuple):
            record.args = tuple(
                _redact(arg, self.secrets) if isinstance(arg, str) else arg for arg in record.args
            )
        elif isinstance(record.args, dict):
            record.args = {
                key: _redact(value, self.secrets) if isinstance(value, str) else value
                for key, value in record.args.items()
            }
        return True


def configure_messaging_logs(level: int, secrets: tuple[str, ...]) -> None:
    """Consola del paquete a INFO (o DEBUG). No baja el nivel global ni el de httpx."""
    redact = SecretRedactFilter(secrets)
    package = logging.getLogger("obsidian_okf_assistant")
    package.setLevel(level)
    if not any(isinstance(handler, logging.StreamHandler) for handler in package.handlers):
        handler = logging.StreamHandler()
        handler.setFormatter(logging.Formatter("%(levelname)s %(name)s: %(message)s"))
        handler.setLevel(level)
        package.addHandler(handler)
    for name in (
        "obsidian_okf_assistant",
        "obsidian_okf_assistant.channels.messaging",
        "obsidian_okf_assistant.channels.messaging.telegram",
        "httpx",
        "httpcore",
    ):
        logging.getLogger(name).addFilter(redact)


def _secrets_from_environ(environ: Mapping[str, str] | None) -> tuple[str, ...]:
    if environ is None:
        return ()
    found: list[str] = []
    for key in ("GITHUB_BRIDGE_TOKEN", "TELEGRAM_BOT_TOKEN"):
        value = environ.get(key, "").strip()
        if value:
            found.append(value)
    return tuple(found)


def _log_banner(
    *,
    adapters: str,
    poll_timeout: int,
    allowlist: int,
    vault: Path,
) -> None:
    _LOG.info(
        "puente listo adapter=%s poll_timeout=%s allowlist=%s vault=%s voz=%s",
        adapters,
        poll_timeout,
        allowlist,
        vault,
        voice_backend_label(),
    )


def _log_config(exc: BaseException, environ: Mapping[str, str] | None) -> None:
    secrets: list[str] = []
    if environ is not None:
        for key in ("GITHUB_BRIDGE_TOKEN", "TELEGRAM_BOT_TOKEN"):
            value = environ.get(key, "").strip()
            if value:
                secrets.append(value)
    _LOG.error("%s", _redact(str(exc), tuple(secrets)))


def _redact(text: str, secrets: tuple[str, ...]) -> str:
    cleaned = sanitize_secret(text, "")
    for secret in secrets:
        cleaned = sanitize_secret(cleaned, secret)
    return cleaned


def _transient(exc: BaseException) -> bool:
    if isinstance(exc, (httpx.TimeoutException, httpx.NetworkError)):
        return True
    return bool(getattr(exc, "transient", False))


def run_attached(
    channel: str,
    runtime: AssistantRuntime,
    *,
    cli: CLISettings,
    lock: threading.Lock,
    cwd: Path,
    environ: Mapping[str, str] | None,
    stop: threading.Event,
) -> int:
    """Escucha con un runtime que ya existe. No lo cierra: lo cierra quien lo creó."""
    store = SQLiteInboxStore(cli.assistant_data_dir / "messaging.sqlite3")
    bridges: list[object] = []
    try:
        slots: list[_Slot] = []
        pause_after = 0.0
        if channel in {"telegram", "all"}:
            telegram_settings = load_telegram_settings_from_env(cwd=cwd, base=environ)
            telegram = TelegramBridge(
                telegram_settings,
                runtime,
                store,
                transcriber=FasterWhisperTranscriber(telegram_settings.voice_model),
            )
            bridges.append(telegram)
            slots.append(
                _Slot(
                    telegram,
                    interval=float(telegram_settings.poll_timeout_seconds),
                    token=telegram_settings.bot_token,
                )
            )
            with lock:
                telegram.send_onboarding_opening()
        if channel in {"github", "all"}:
            github_settings = GitHubBridgeSettings.load(cwd=cwd, base=environ)
            github = GitHubIssuesBridge(github_settings, runtime, store)
            bridges.append(github)
            slots.append(
                _Slot(
                    github,
                    interval=float(github_settings.poll_interval_seconds),
                    token=github_settings.token,
                )
            )
            pause_after = float(github_settings.poll_interval_seconds)
        if not slots:
            raise MessagingConfigError(f"canal desconocido: {channel}")
        run_coordinated(
            tuple(slots),
            once=False,
            pause_after=pause_after,
            stop=stop,
            install_signals=False,
            lock=lock,
            vault_resync_interval=cli.vault_resync_interval_seconds,
        )
    finally:
        for bridge in bridges:
            close = getattr(bridge, "close", None)
            if callable(close):
                close()
        store.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
