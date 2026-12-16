"""Loop, señales y redacción del token en el log."""

from __future__ import annotations

import logging
import signal
import threading
from pathlib import Path

import httpx
import pytest

from obsidian_okf_assistant.channels.cli.config import CLISettings
from obsidian_okf_assistant.channels.messaging.__main__ import (
    _open,
    _open_all,
    _open_telegram,
    _Slot,
    install_stop_signals,
    main,
    run_coordinated,
    run_loop,
)
from obsidian_okf_assistant.channels.messaging.config import (
    GitHubBridgeSettings,
    load_telegram_settings_from_env,
)
from obsidian_okf_assistant.channels.messaging.github_issues import GitHubBridgeError
from obsidian_okf_assistant.channels.messaging.telegram import TelegramBridgeError
from obsidian_okf_assistant.channels.messaging.voice import FasterWhisperTranscriber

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


def test_telegram_once_all_once_and_backoff_hide_the_bot_token(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    bot = "123456789:AAH-test-secret"
    vault = tmp_path / "vault"
    vault.mkdir()
    base = {
        "OKF_VAULT_ROOT": str(vault),
        "ASSISTANT_DATA_DIR": str(tmp_path / ".assistant"),
        "OKF_SKILLS_ROOT": str(tmp_path),
        "TELEGRAM_BOT_TOKEN": bot,
        "TELEGRAM_ALLOWED_USER_IDS": "42",
    }
    order: list[str] = []

    class Part:
        def close(self) -> None:
            order.append("part")

    class Runtime:
        def __init__(self) -> None:
            self.memory = Part()
            self.store = Part()

    class Bridge:
        def __init__(self, name: str) -> None:
            self.name = name

        def poll_once(self) -> None:
            order.append(self.name)

        def close(self) -> None:
            order.append(f"close-{self.name}")

    def telegram_opener(settings: object, cli: object) -> tuple[Runtime, Part, Bridge]:
        del cli
        assert getattr(settings, "bot_token", "") == bot
        return Runtime(), Part(), Bridge("telegram")

    previous_int = signal.getsignal(signal.SIGINT)
    previous_term = signal.getsignal(signal.SIGTERM)
    try:
        code = main(
            ["--adapter", "telegram", "--once"],
            cwd=tmp_path,
            environ=base,
            telegram_opener=telegram_opener,  # type: ignore[arg-type]
        )
    finally:
        signal.signal(signal.SIGINT, previous_int)
        signal.signal(signal.SIGTERM, previous_term)
    assert code == 0
    assert order == ["telegram", "close-telegram", "part", "part", "part"]

    both = {
        **base,
        "GITHUB_BRIDGE_TOKEN": TOKEN,
        "GITHUB_BRIDGE_REPO": "acme/notes",
        "GITHUB_BRIDGE_ALLOWED_AUTHORS": "pablo",
    }

    def all_opener(
        github: object,
        telegram: object,
        cli: object,
    ) -> tuple[Runtime, Part, Bridge, Bridge]:
        del cli
        assert getattr(github, "token", "") == TOKEN
        assert getattr(telegram, "bot_token", "") == bot
        return Runtime(), Part(), Bridge("github"), Bridge("telegram")

    previous_int = signal.getsignal(signal.SIGINT)
    previous_term = signal.getsignal(signal.SIGTERM)
    try:
        code = main(
            ["--adapter", "all", "--once"],
            cwd=tmp_path,
            environ=both,
            all_opener=all_opener,  # type: ignore[arg-type]
        )
    finally:
        signal.signal(signal.SIGINT, previous_int)
        signal.signal(signal.SIGTERM, previous_term)
    assert code == 0
    assert [item for item in order if item != "part"] == [
        "telegram",
        "close-telegram",
        "github",
        "telegram",
        "close-github",
        "close-telegram",
    ]

    class Leaky:
        def __init__(self) -> None:
            self.calls = 0

        def poll_once(self) -> None:
            self.calls += 1
            if self.calls == 7:
                return
            raise TelegramBridgeError(
                f"https://api.telegram.org/bot{bot}/getUpdates",
                transient=True,
            )

    stop = threading.Event()
    leaky = Leaky()

    def poll_until_quiet() -> None:
        leaky.poll_once()
        if leaky.calls == 7:
            stop.set()

    class Wrapped:
        def poll_once(self) -> None:
            poll_until_quiet()

    slept: list[float] = []
    with caplog.at_level(logging.WARNING, logger="obsidian_okf_assistant.channels.messaging"):
        run_loop(
            Wrapped(),
            once=False,
            interval=25,
            success_interval=0.0,
            token=bot,
            sleep=slept.append,
            stop=stop,
        )
    assert slept == [2.0, 4.0, 8.0, 16.0, 32.0, 60.0]
    assert bot not in caplog.text
    assert f"/bot{bot}/" not in caplog.text
    assert "/bot[REDACTED]/" in caplog.text

    previous_int = signal.getsignal(signal.SIGINT)
    previous_term = signal.getsignal(signal.SIGTERM)
    try:
        only_telegram = main(
            ["--once"],
            cwd=tmp_path,
            environ=base,
            telegram_opener=telegram_opener,  # type: ignore[arg-type]
        )
    finally:
        signal.signal(signal.SIGINT, previous_int)
        signal.signal(signal.SIGTERM, previous_term)
    assert only_telegram == 0


def test_telegram_once_logs_a_startup_banner_without_the_token(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    bot = "123456789:AAH-test-secret"
    vault = tmp_path / "vault"
    vault.mkdir()
    base = {
        "OKF_VAULT_ROOT": str(vault),
        "ASSISTANT_DATA_DIR": str(tmp_path / ".assistant"),
        "OKF_SKILLS_ROOT": str(tmp_path),
        "TELEGRAM_BOT_TOKEN": bot,
        "TELEGRAM_ALLOWED_USER_IDS": "42,7",
    }

    class Part:
        def close(self) -> None:
            return None

    class Runtime:
        def __init__(self) -> None:
            self.memory = Part()
            self.store = Part()

    class Bridge:
        def poll_once(self) -> None:
            return None

        def close(self) -> None:
            return None

    def telegram_opener(settings: object, cli: object) -> tuple[Runtime, Part, Bridge]:
        del settings, cli
        return Runtime(), Part(), Bridge()

    caplog.set_level(logging.INFO)
    previous_int = signal.getsignal(signal.SIGINT)
    previous_term = signal.getsignal(signal.SIGTERM)
    try:
        code = main(
            ["--adapter", "telegram", "--once"],
            cwd=tmp_path,
            environ=base,
            telegram_opener=telegram_opener,  # type: ignore[arg-type]
        )
    finally:
        signal.signal(signal.SIGINT, previous_int)
        signal.signal(signal.SIGTERM, previous_term)
    assert code == 0
    assert "adapter=telegram" in caplog.text
    assert "poll_timeout=25" in caplog.text
    assert "allowlist=2" in caplog.text
    assert str(vault) in caplog.text
    assert bot not in caplog.text
    assert f"/bot{bot}/" not in caplog.text


def test_coordinated_errors_back_off_without_leaking_tokens(
    caplog: pytest.LogCaptureFixture,
) -> None:
    bot = "123456789:AAH-test-secret"
    stop = threading.Event()

    class Github:
        def __init__(self) -> None:
            self.calls = 0

        def poll_once(self) -> None:
            self.calls += 1
            if self.calls > 1:
                stop.set()
                return
            raise GitHubBridgeError(f"github 401 {TOKEN}", transient=False)

    class Telegram:
        def poll_once(self) -> None:
            raise TelegramBridgeError(
                f"https://api.telegram.org/bot{bot}/getUpdates",
                transient=True,
            )

    slept: list[float] = []
    with caplog.at_level(logging.WARNING, logger="obsidian_okf_assistant.channels.messaging"):
        run_coordinated(
            (
                _Slot(Github(), interval=9, token=TOKEN),
                _Slot(Telegram(), interval=4, token=bot),
            ),
            once=False,
            pause_after=3,
            sleep=slept.append,
            stop=stop,
        )
    assert slept == [9.0, 2.0, 3.0]
    assert TOKEN not in caplog.text
    assert bot not in caplog.text
    assert "/bot[REDACTED]/" in caplog.text


def test_success_interval_can_skip_the_wait() -> None:
    stop = threading.Event()

    class Twice:
        def __init__(self) -> None:
            self.calls = 0

        def poll_once(self) -> None:
            self.calls += 1
            if self.calls == 2:
                stop.set()

    slept: list[float] = []
    run_loop(
        Twice(),
        once=False,
        interval=9,
        success_interval=0.0,
        token=TOKEN,
        sleep=slept.append,
        stop=stop,
    )
    assert slept == [0.0]


def test_default_open_uses_local_whisper_and_one_store(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sessions: list[str] = []

    class Part:
        def close(self) -> None:
            return None

    class Runtime:
        def __init__(self) -> None:
            self.memory = Part()
            self.store = Part()

    def fake_runtime(_cli: object, args: object) -> Runtime:
        sessions.append(str(getattr(args, "session_id", "")))
        return Runtime()

    monkeypatch.setattr(
        "obsidian_okf_assistant.channels.messaging.__main__.build_runtime",
        fake_runtime,
    )
    vault = tmp_path / "vault"
    vault.mkdir()
    base = {
        "OKF_VAULT_ROOT": str(vault),
        "ASSISTANT_DATA_DIR": str(tmp_path / ".assistant"),
        "OKF_SKILLS_ROOT": str(tmp_path),
        "GITHUB_BRIDGE_TOKEN": TOKEN,
        "GITHUB_BRIDGE_REPO": "acme/notes",
        "GITHUB_BRIDGE_ALLOWED_AUTHORS": "pablo",
        "TELEGRAM_BOT_TOKEN": "123456789:AAH-test-secret",
        "TELEGRAM_ALLOWED_USER_IDS": "42",
        "TELEGRAM_VOICE_MODEL": "tiny",
    }
    cli = CLISettings.load(cwd=tmp_path, base=base)
    cli.validate_paths()
    github_settings = GitHubBridgeSettings.load(cwd=tmp_path, base=base)
    telegram_settings = load_telegram_settings_from_env(cwd=tmp_path, base=base)
    runtime, store, github = _open(github_settings, cli)
    try:
        assert sessions == ["github-bridge"]
        assert store.path.name == "messaging.sqlite3"
    finally:
        github.close()
        store.close()
    runtime, store, telegram = _open_telegram(telegram_settings, cli)
    try:
        assert sessions[-1] == "telegram-bridge"
        assert isinstance(telegram._transcriber, FasterWhisperTranscriber)
        assert telegram._transcriber.model_size == "tiny"
    finally:
        telegram.close()
        store.close()
    runtime, store, github, telegram = _open_all(github_settings, telegram_settings, cli)
    try:
        assert sessions[-1] == "messaging-bridge"
        assert github.runtime is runtime
        assert telegram.runtime is runtime
        assert github.store is store
        assert telegram.store is store
        assert isinstance(telegram._transcriber, FasterWhisperTranscriber)
    finally:
        github.close()
        telegram.close()
        store.close()
