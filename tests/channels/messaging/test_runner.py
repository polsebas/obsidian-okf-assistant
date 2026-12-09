"""Loop, señales y redacción del token en el log."""

from __future__ import annotations

import logging
import signal
import threading
from pathlib import Path

import httpx
import pytest

from obsidian_okf_assistant.channels.messaging.__main__ import install_stop_signals, main, run_loop
from obsidian_okf_assistant.channels.messaging.github_issues import GitHubBridgeError

TOKEN = "ghp_test_token_value"


def test_once_does_not_sleep() -> None:
    calls = {"n": 0}

    class Once:
        def poll_once(self) -> None:
            calls["n"] += 1

    slept: list[float] = []
    run_loop(Once(), once=True, interval=45, token=TOKEN, sleep=slept.append)
    assert calls["n"] == 1
    assert slept == []


def test_transient_errors_back_off_and_hide_the_token(caplog: pytest.LogCaptureFixture) -> None:
    stop = threading.Event()

    class Net:
        def __init__(self) -> None:
            self.calls = 0

        def poll_once(self) -> None:
            self.calls += 1
            if self.calls == 7:
                stop.set()
                return
            if self.calls % 2 == 0:
                raise GitHubBridgeError(f"github 500 {TOKEN}", transient=True)
            raise httpx.ConnectError(f"dns {TOKEN}")

    slept: list[float] = []
    with caplog.at_level(logging.WARNING, logger="obsidian_okf_assistant.channels.messaging"):
        run_loop(
            Net(),
            once=False,
            interval=45,
            token=TOKEN,
            sleep=slept.append,
            stop=stop,
        )
    assert slept == [2.0, 4.0, 8.0, 16.0, 32.0, 60.0]
    assert TOKEN not in caplog.text
    assert "[REDACTED]" in caplog.text


def test_a_hard_error_waits_the_interval_and_signals_stop_the_loop() -> None:
    stop = threading.Event()

    class Hard:
        def __init__(self) -> None:
            self.calls = 0

        def poll_once(self) -> None:
            self.calls += 1
            if self.calls == 2:
                stop.set()
                return
            raise GitHubBridgeError("github 401", transient=False)

    slept: list[float] = []
    run_loop(Hard(), once=False, interval=9, token=TOKEN, sleep=slept.append, stop=stop)
    assert slept == [9.0]

    previous_int = signal.getsignal(signal.SIGINT)
    previous_term = signal.getsignal(signal.SIGTERM)
    try:
        flagged = threading.Event()
        install_stop_signals(flagged)
        handler = signal.getsignal(signal.SIGTERM)
        assert callable(handler)
        handler(signal.SIGTERM, None)
        assert flagged.is_set()
    finally:
        signal.signal(signal.SIGINT, previous_int)
        signal.signal(signal.SIGTERM, previous_term)


def test_once_logs_a_transient_failure_without_retrying(caplog: pytest.LogCaptureFixture) -> None:
    class Boom:
        def poll_once(self) -> None:
            raise httpx.TimeoutException(TOKEN)

    slept: list[float] = []
    with caplog.at_level(logging.WARNING, logger="obsidian_okf_assistant.channels.messaging"):
        run_loop(Boom(), once=True, interval=45, token=TOKEN, sleep=slept.append)
    assert slept == []
    assert TOKEN not in caplog.text
    assert "[REDACTED]" in caplog.text


def test_main_refuses_to_start_and_can_run_one_pass(tmp_path: Path) -> None:
    assert main(["--once"], cwd=tmp_path, environ={}) == 1
    assert main(["--no-existe"], cwd=tmp_path, environ={}) == 2
    vault = tmp_path / "vault"
    vault.mkdir()
    closed: list[str] = []

    class Part:
        def close(self) -> None:
            closed.append("part")

    class Runtime:
        def __init__(self) -> None:
            self.memory = Part()
            self.store = Part()

    class Bridge:
        def poll_once(self) -> None:
            closed.append("poll")

        def close(self) -> None:
            closed.append("bridge")

    def opener(settings: object, cli: object) -> tuple[Runtime, Part, Bridge]:
        del settings, cli
        return Runtime(), Part(), Bridge()

    previous_int = signal.getsignal(signal.SIGINT)
    previous_term = signal.getsignal(signal.SIGTERM)
    try:
        code = main(
            ["--once"],
            cwd=tmp_path,
            environ={
                "OKF_VAULT_ROOT": str(vault),
                "ASSISTANT_DATA_DIR": str(tmp_path / ".assistant"),
                "OKF_SKILLS_ROOT": str(tmp_path),
                "GITHUB_BRIDGE_TOKEN": TOKEN,
                "GITHUB_BRIDGE_REPO": "acme/notes",
                "GITHUB_BRIDGE_ALLOWED_AUTHORS": "pablo",
            },
            opener=opener,  # type: ignore[arg-type]
        )
    finally:
        signal.signal(signal.SIGINT, previous_int)
        signal.signal(signal.SIGTERM, previous_term)
    assert code == 0
    assert closed == ["poll", "bridge", "part", "part", "part"]
