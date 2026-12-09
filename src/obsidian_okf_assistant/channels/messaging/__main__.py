"""Loop de polling. ``--once`` hace una pasada y sale."""

from __future__ import annotations

import argparse
import logging
import signal
import threading
import time
from collections.abc import Callable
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
)
from obsidian_okf_assistant.channels.messaging.formatting import sanitize_secret
from obsidian_okf_assistant.channels.messaging.github_issues import (
    GitHubBridgeError,
    GitHubIssuesBridge,
)
from obsidian_okf_assistant.channels.messaging.inbox_store import SQLiteInboxStore

_LOG = logging.getLogger("obsidian_okf_assistant.channels.messaging")


class Poller(Protocol):
    def poll_once(self) -> object: ...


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
) -> None:
    """Reintenta 5xx, timeout y errores de red. El resto espera el intervalo."""
    pause = sleep or time.sleep
    halted = stop or threading.Event()
    if install_signals:
        install_stop_signals(halted)
    delay = 2.0
    while not halted.is_set():
        try:
            bridge.poll_once()
        except (GitHubBridgeError, httpx.TimeoutException, httpx.NetworkError) as exc:
            _LOG.warning("poll falló: %s", sanitize_secret(str(exc), token))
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
        pause(interval)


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
) -> int:
    parser = argparse.ArgumentParser(prog="python -m obsidian_okf_assistant.channels.messaging")
    parser.add_argument("--once", action="store_true")
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        code = exc.code
        return code if isinstance(code, int) else 1
    root = cwd or Path.cwd()
    try:
        settings = GitHubBridgeSettings.load(cwd=root, base=environ)
        cli = CLISettings.load(cwd=root, base=environ)
        cli.validate_paths()
    except (MessagingConfigError, CLIConfigError) as exc:
        _LOG.error("%s", sanitize_secret(str(exc), ""))
        return 1
    factory = opener or _open
    runtime, store, bridge = factory(settings, cli)
    try:
        run_loop(
            bridge,
            once=args.once,
            interval=float(settings.poll_interval_seconds),
            token=settings.token,
            install_signals=True,
        )
    finally:
        bridge.close()
        store.close()
        runtime.memory.close()
        runtime.store.close()
    return 0


def _open(
    settings: GitHubBridgeSettings,
    cli: CLISettings,
) -> tuple[AssistantRuntime, SQLiteInboxStore, GitHubIssuesBridge]:
    runtime = build_runtime(cli, argparse.Namespace(session_id="github-bridge"))
    store = SQLiteInboxStore(settings.assistant_data_dir / "messaging.sqlite3")
    return runtime, store, GitHubIssuesBridge(settings, runtime, store)


def _transient(exc: BaseException) -> bool:
    if isinstance(exc, (httpx.TimeoutException, httpx.NetworkError)):
        return True
    return bool(getattr(exc, "transient", False))


if __name__ == "__main__":
    raise SystemExit(main())
