"""Init determinista, sin red y sin TTY."""

from __future__ import annotations

import argparse
from collections.abc import Callable
from pathlib import Path

import httpx
import pytest
import yaml
from rich.console import Console

from obsidian_okf_assistant.agent.onboarding import (
    OnboardingState,
    OnboardingStatus,
    SchemaArea,
    SchemaDraft,
)
from obsidian_okf_assistant.agent.state_store import SQLiteRuntimeStore
from obsidian_okf_assistant.channels.cli.app import _telegram_check_command
from obsidian_okf_assistant.channels.cli.config import (
    CLIConfigError,
    CLISettings,
    load_optional_assistant_config,
)
from obsidian_okf_assistant.channels.cli.init_wizard import (
    is_embedding_model,
    probe_github,
    probe_ollama,
    probe_telegram,
    run_init_wizard,
)
from obsidian_okf_assistant.channels.messaging.telegram import HandshakeReport, HandshakeRequest

TOKEN = "ghp_super_secret_value"


def test_enter_accepts_a_minimal_start(tmp_path: Path) -> None:
    console = Console(record=True, no_color=True, width=120)
    code = _run(tmp_path, _answers(), console=console)
    assert code == 0
    notes = tmp_path / "home" / "assistant-notes"
    assert (notes / "Inbox").is_dir()
    assert (notes / "_meta").is_dir()
    assert not any((notes / "_meta").glob("*.md"))
    screen = console.export_text()
    assert "Las notas van a quedar en" in screen
    assert "Obsidian" not in screen
    assert "frontmatter" not in screen
    assert "router=" not in screen
    env = (tmp_path / ".env").read_text(encoding="utf-8")
    assert "TELEGRAM_BOT_TOKEN" not in env
    assert "GITHUB_BRIDGE_TOKEN" not in env
    assert (tmp_path / ".assistant" / "memory.sqlite3").is_file()
    assert (tmp_path / ".assistant" / "governance.yaml").is_file()
    loaded = yaml.safe_load((tmp_path / ".assistant" / "governance.yaml").read_text(encoding="utf-8"))
    assert loaded["profile"] == "conservative"
    assert loaded["inbox"] == "free"
    store = SQLiteRuntimeStore(tmp_path / ".assistant" / "runtime.sqlite3")
    try:
        assert store.get_onboarding_state().status is OnboardingStatus.INFRA_READY
    finally:
        store.close()


def test_existing_vault_is_audited_without_changing_bytes(tmp_path: Path) -> None:
    vault = tmp_path / "vault"
    (vault / "projects").mkdir(parents=True)
    (vault / "projects" / "suelta.md").write_text("hola\n", encoding="utf-8")
    (vault / "projects" / "con.md").write_text("---\ntype: note\n---\n\ncon\n", encoding="utf-8")
    before = _bytes(vault)
    console = Console(record=True, no_color=True, width=120)
    code = _run(
        tmp_path,
        _answers("vault", has_notes="s"),
        console=console,
    )
    assert code == 0
    assert _bytes(vault) == before
    text = console.export_text()
    assert "Encontré 2 notas. 1 sin clasificar." in text


def test_env_is_private_and_the_token_never_reaches_the_console(tmp_path: Path) -> None:
    console = Console(record=True, no_color=True, width=120)
    seen: list[str] = []

    def probe(token: str, repo: str) -> bool:
        seen.append(token)
        assert repo == "acme/notes"
        return False

    code = _run(
        tmp_path,
        _answers(
            "notes",
            github="s",
            repo="acme/notes",
            authors="pablo",
            probe="s",
        ),
        console=console,
        secret_fn=lambda _prompt: TOKEN,
        github_probe_fn=probe,
    )
    assert code == 0
    assert seen == [TOKEN]
    env = tmp_path / ".env"
    assert TOKEN in env.read_text(encoding="utf-8")
    assert TOKEN not in console.export_text()
    assert oct(env.stat().st_mode & 0o777) == "0o600"
    assert list(tmp_path.glob(".env-*.tmp")) == []


def test_rerun_keeps_unrelated_env_and_interview_until_reset(tmp_path: Path) -> None:
    assert _run(tmp_path, _answers("notes")) == 0
    env = tmp_path / ".env"
    env.write_text(env.read_text(encoding="utf-8") + "CUSTOM=keep\n", encoding="utf-8")
    store = SQLiteRuntimeStore(tmp_path / ".assistant" / "runtime.sqlite3")
    try:
        store.save_onboarding_state(
            OnboardingState(
                status=OnboardingStatus.INTERVIEW_IN_PROGRESS,
                draft=SchemaDraft(areas=(SchemaArea(id="trabajo", label="Trabajo"),)),
            )
        )
    finally:
        store.close()
    governance = (tmp_path / ".assistant" / "governance.yaml").read_bytes()
    assert _run(tmp_path, _answers("notes")) == 0
    text = env.read_text(encoding="utf-8")
    assert "CUSTOM=keep" in text
    assert "LLM_MODEL_ROUTER=" in text
    assert (tmp_path / ".assistant" / "governance.yaml").read_bytes() == governance
    store = SQLiteRuntimeStore(tmp_path / ".assistant" / "runtime.sqlite3")
    try:
        state = store.get_onboarding_state()
        assert state.status is OnboardingStatus.INTERVIEW_IN_PROGRESS
        assert state.draft.areas[0].id == "trabajo"
    finally:
        store.close()

    assert _run(tmp_path, _answers("notes"), reset_interview=True) == 0
    store = SQLiteRuntimeStore(tmp_path / ".assistant" / "runtime.sqlite3")
    try:
        state = store.get_onboarding_state()
        assert state.status is OnboardingStatus.INFRA_READY
        assert state.draft.areas == ()
    finally:
        store.close()
    assert "CUSTOM=keep" in env.read_text(encoding="utf-8")


def test_yaml_files_fill_only_missing_settings(tmp_path: Path) -> None:
    vault = tmp_path / "vault"
    vault.mkdir()
    assistant = tmp_path / ".assistant"
    assistant.mkdir()
    (assistant / "cli.env").write_text("LLM_MODEL_ROUTER=from-cli\n", encoding="utf-8")
    (assistant / "assistant.yaml").write_text(
        "ollama_host: http://10.0.0.8:11434\n"
        "models:\n"
        "  router: from-yaml\n"
        "  primary: primary-from-yaml\n"
        "  heavy: heavy-from-yaml\n",
        encoding="utf-8",
    )
    (assistant / "vault_config.yaml").write_text(
        f"vault_root: {vault}\nskills_root: {tmp_path / 'skills'}\n",
        encoding="utf-8",
    )
    (assistant / "governance.yaml").write_text(
        "profile: strict\napproval: human\n",
        encoding="utf-8",
    )
    found = load_optional_assistant_config(assistant)
    assert found["LLM_MODEL_ROUTER"] == "from-cli"
    assert found["LLM_MODEL_PRIMARY"] == "primary-from-yaml"
    assert found["GOVERNANCE_PROFILE"] == "strict"
    assert found["OKF_VAULT_ROOT"] == str(vault)
    settings = CLISettings.load(cwd=tmp_path, base={"OKF_VAULT_ROOT": str(tmp_path / "otro")})
    (tmp_path / "otro").mkdir()
    assert settings.vault_root == tmp_path / "otro"
    assert settings.router_model == "from-cli"
    assert settings.primary_model == "primary-from-yaml"
    assert settings.ollama_host == "http://10.0.0.8:11434"
    (assistant / "assistant.yaml").write_text("[\n", encoding="utf-8")
    with pytest.raises(CLIConfigError, match="assistant.yaml"):
        load_optional_assistant_config(assistant)


def test_catalog_empty_token_and_home_default(tmp_path: Path) -> None:
    console = Console(record=True, no_color=True, width=120)
    seen_host: list[str] = []

    def catalog(host: str) -> tuple[bool, tuple[str, ...]]:
        seen_host.append(host)
        return True, ("custom:1", "custom:9")

    code = _run(
        tmp_path,
        _answers(
            "",
            github="s",
            repo="acme/notes",
            authors="pablo, ana",
            probe="s",
            models_now="s",
        ),
        console=console,
        secret_fn=lambda _prompt: "   ",
        ollama_probe_fn=catalog,
        github_probe_fn=lambda _token, _repo: False,
        environ={"OLLAMA_HOST": "http://10.9.9.9:11434"},
    )
    assert code == 1
    text = console.export_text()
    assert seen_host == ["http://10.9.9.9:11434"]
    assert "Voy a usar: custom:1, custom:1 y custom:9." in text
    assert "Falta el token" in text
    assert "   " not in text
    assert not (tmp_path / ".env").exists()

    quiet = Console(record=True, no_color=True, width=120)
    assert (
        _run(
            tmp_path,
            _answers(""),
            console=quiet,
            ollama_probe_fn=lambda _host: (True, ()),
        )
        == 0
    )
    assert "sin modelos" in quiet.export_text()
    assert (tmp_path / "home" / "assistant-notes" / "Inbox").is_dir()
    env = (tmp_path / ".env").read_text(encoding="utf-8")
    assert "custom:" not in env


def test_proposal_skips_embedding_models(tmp_path: Path) -> None:
    console = Console(record=True, no_color=True, width=120)
    code = _run(
        tmp_path,
        _answers("notes"),
        console=console,
        ollama_probe_fn=lambda _host: (
            True,
            (
                "nomic-embed-text:latest",
                "bge-m3:latest",
                "mxbai-embed-large",
                "snowflake-arctic-embed:latest",
                "qwen3:8b",
            ),
        ),
    )
    assert code == 0
    text = console.export_text()
    assert "nomic-embed-text:latest" not in text
    assert "router=" not in text
    env = (tmp_path / ".env").read_text(encoding="utf-8")
    assert "LLM_MODEL_ROUTER=qwen3:8b" in env
    assert "nomic-embed" not in env
    assert "bge-m3" not in env
    assert "mxbai-embed" not in env
    assert "snowflake-arctic-embed" not in env


def test_only_embedding_models_fall_back_to_qwen(tmp_path: Path) -> None:
    console = Console(record=True, no_color=True, width=120)
    code = _run(
        tmp_path,
        _answers(),
        console=console,
        ollama_probe_fn=lambda _host: (
            True,
            ("nomic-embed-text:latest", "bge-m3:latest", "intfloat/multilingual-e5-large"),
        ),
    )
    assert code == 0
    assert "ollama pull qwen3:8b" in console.export_text()
    env = (tmp_path / ".env").read_text(encoding="utf-8")
    assert "LLM_MODEL_PRIMARY=qwen3:8b" in env
    assert "nomic-embed" not in env
    assert is_embedding_model("nomic-embed-text:latest")
    assert is_embedding_model("bge-m3")
    assert is_embedding_model("snowflake-arctic-embed")
    assert is_embedding_model("multilingual-e5-large")
    assert not is_embedding_model("qwen3:8b")


def test_preserves_comments_quotes_and_rejects_a_broken_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    vault = tmp_path / "ya"
    vault.mkdir()
    (tmp_path / ".env").write_text(
        '# nota\nOLLAMA_HOST="http://quoted:11434"\nesto no es\nGITHUB_POLL_INTERVAL_SECONDS=10\n',
        encoding="utf-8",
    )
    code = _run(
        tmp_path,
        _answers(
            str(vault),
            has_notes="s",
            github="s",
            repo="acme/notes",
            authors="pablo",
            profile="strict",
            replace="s",
        ),
        secret_fn=lambda _prompt: "tok en claro",
        github_probe_fn=lambda _token, _repo: True,
    )
    assert code == 0
    text = (tmp_path / ".env").read_text(encoding="utf-8")
    assert "# nota" in text
    assert "esto no es" in text
    assert "GITHUB_POLL_INTERVAL_SECONDS=10" in text
    assert 'GITHUB_BRIDGE_TOKEN="tok en claro"' in text
    loaded = yaml.safe_load((tmp_path / ".assistant" / "governance.yaml").read_text(encoding="utf-8"))
    assert loaded["profile"] == "strict"
    assert loaded["inbox"] == "approval_gated"
    (vault / "roto.md").write_bytes(b"---\n[\n---\n")
    before = (vault / "roto.md").read_bytes()
    kept = (tmp_path / ".assistant" / "governance.yaml").read_bytes()
    assert _run(tmp_path, _answers(str(vault), has_notes="s", profile="agile", replace="n")) == 0
    assert (vault / "roto.md").read_bytes() == before
    assert (tmp_path / ".assistant" / "governance.yaml").read_bytes() == kept

    def boom(*_args: object, **_kwargs: object) -> None:
        raise OSError("disco")

    monkeypatch.setattr("os.replace", boom)
    with pytest.raises(CLIConfigError, match="governance.yaml"):
        _run(tmp_path / "otro", _answers("notes", profile="agile"))


def test_telegram_step_writes_a_private_env_without_leaking_the_token(tmp_path: Path) -> None:
    console = Console(record=True, no_color=True, width=120)
    token = "123456789:AAH-telegram-secret"
    seen: list[str] = []
    env = tmp_path / ".env"
    env.write_text("CUSTOM=keep\nGITHUB_BRIDGE_TOKEN=ghp_previous\n", encoding="utf-8")

    def probe(value: str) -> bool:
        seen.append(value)
        return False

    code = _run(
        tmp_path,
        _answers(
            "notes",
            telegram="s",
            telegram_ids="42, 7",
            telegram_probe="s",
        ),
        console=console,
        secret_fn=lambda _prompt: token,
        telegram_probe_fn=probe,
    )
    assert code == 0
    assert seen == [token]
    text = env.read_text(encoding="utf-8")
    screen = console.export_text()
    assert "CUSTOM=keep" in text
    assert "GITHUB_BRIDGE_TOKEN=ghp_previous" in text
    assert "TELEGRAM_BOT_TOKEN=" in text
    assert token in text
    assert "TELEGRAM_ALLOWED_USER_IDS=42,7" in text
    assert text.count("TELEGRAM_BOT_TOKEN=") == 1
    assert token not in screen
    assert "TELEGRAM_BOT_TOKEN" not in screen
    assert "uv sync --extra voice" in screen
    assert "No se pudo verificar el bot." in screen
    assert oct(env.stat().st_mode & 0o777) == "0o600"
    assert list(tmp_path.glob(".env-*.tmp")) == []

    again = _run(
        tmp_path,
        _answers("notes", telegram="s", telegram_ids="42", telegram_probe="n"),
        console=Console(record=True, no_color=True, width=120),
        secret_fn=lambda _prompt: token,
        telegram_probe_fn=lambda _value: True,
    )
    assert again == 0
    rewritten = env.read_text(encoding="utf-8")
    assert rewritten.count("TELEGRAM_BOT_TOKEN=") == 1
    assert "CUSTOM=keep" in rewritten
    assert "GITHUB_BRIDGE_TOKEN=ghp_previous" in rewritten
    assert oct(env.stat().st_mode & 0o777) == "0o600"

    refused = Console(record=True, no_color=True, width=120)
    assert (
        _run(
            tmp_path,
            _answers("notes", telegram="s", telegram_ids="0,2"),
            console=refused,
            secret_fn=lambda _prompt: token,
        )
        == 1
    )
    assert token not in refused.export_text()
    assert "TELEGRAM_BOT_TOKEN" not in refused.export_text()
    kept = env.read_text(encoding="utf-8")
    assert "TELEGRAM_ALLOWED_USER_IDS=42\n" in kept
    assert "0,2" not in kept


def test_telegram_retries_a_name_and_strips_paste_noise(tmp_path: Path) -> None:
    calls = {"ids": 0}
    base = _answers("notes", telegram="s", telegram_probe="s")

    def answers(prompt: str) -> str:
        if "IDs de Telegram" in prompt:
            calls["ids"] += 1
            return "@Polsebas_bot" if calls["ids"] == 1 else "8782699915"
        return base(prompt)

    noisy = "123456789:AAH-telegram-secret\x1b[200~"
    seen: list[str] = []
    console = Console(record=True, no_color=True, width=120)
    code = _run(
        tmp_path,
        answers,
        console=console,
        secret_fn=lambda _prompt: noisy,
        telegram_probe_fn=lambda value: seen.append(value) or True,
    )
    assert code == 0
    assert seen == ["123456789:AAH-telegram-secret"]
    text = (tmp_path / ".env").read_text(encoding="utf-8")
    screen = console.export_text()
    assert "TELEGRAM_BOT_TOKEN=123456789:AAH-telegram-secret\n" in text
    assert "TELEGRAM_ALLOWED_USER_IDS=8782699915\n" in text
    assert "\x1b" not in text
    assert noisy not in screen
    assert "123456789:AAH-telegram-secret" not in screen
    assert "El bot respondió." in screen
    assert "Eso es un nombre" in screen


def test_init_detects_the_user_id_and_telegram_check_can_rerun(tmp_path: Path) -> None:
    def handshake(request: HandshakeRequest) -> HandshakeReport:
        assert request.roundtrip is True
        assert request.token == "123456789:AAH-telegram-secret"
        return HandshakeReport(
            ok=True,
            bot_username="okf_bot",
            bot_id=7,
            detected_user_id=8782699915,
        )

    console = Console(record=True, no_color=True, width=120)
    code = _run(
        tmp_path,
        _answers("notes", telegram="s", telegram_ids="", telegram_probe="s"),
        console=console,
        secret_fn=lambda _prompt: "123456789:AAH-telegram-secret",
        telegram_handshake_fn=handshake,
    )
    assert code == 0
    env = tmp_path / ".env"
    text = env.read_text(encoding="utf-8")
    assert "TELEGRAM_ALLOWED_USER_IDS=8782699915\n" in text
    assert "Anoté tu número 8782699915." in console.export_text()
    assert "123456789:AAH-telegram-secret" not in console.export_text()
    assert oct(env.stat().st_mode & 0o777) == "0o600"

    again = Console(record=True, no_color=True, width=120)
    checked = _telegram_check_command(
        argparse.Namespace(env_file=str(env), timeout=5, clear_webhook=False),
        again,
        tmp_path,
        {},
        handshake_fn=handshake,
    )
    assert checked == 0
    assert "okf_bot" in again.export_text()
    assert "123456789:AAH-telegram-secret" not in again.export_text()


def test_probes_and_rejected_answers(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def offline(url: str, **_kwargs: object) -> httpx.Response:
        del url
        raise httpx.ConnectError("no")

    monkeypatch.setattr(httpx, "get", offline)
    assert probe_ollama("http://127.0.0.1:11434") == (False, ())
    assert probe_github(TOKEN, "acme/notes") is False
    assert probe_telegram("123:ABC") is False
    assert probe_telegram("123:ABC\x1b[200~") is False
    assert probe_telegram("\x1b") is False

    def online(url: str, **kwargs: object) -> httpx.Response:
        if "api.telegram.org/bot" in url and url.endswith("/getMe"):
            return httpx.Response(200, json={"ok": True, "result": {}})
        if "api.github.com" in url:
            headers = kwargs.get("headers")
            assert isinstance(headers, dict)
            assert headers["Authorization"] == f"Bearer {TOKEN}"
            return httpx.Response(200, json={})
        if "/down/" in url:
            return httpx.Response(503, text="no")
        if "/bad-json/" in url:
            return httpx.Response(200, text="not-json")
        if "/nolist/" in url:
            return httpx.Response(200, json={"models": {}})
        return httpx.Response(200, json={"models": [{"name": "custom:1"}, "nope"]})

    monkeypatch.setattr(httpx, "get", online)
    assert probe_ollama("http://example.test") == (True, ("custom:1",))
    assert probe_ollama("http://example.test/down") == (False, ())
    assert probe_ollama("http://example.test/bad-json") == (False, ())
    assert probe_ollama("http://example.test/nolist") == (True, ())
    assert probe_github(TOKEN, "acme/notes") is True
    assert probe_telegram("123:ABC") is True
    assert probe_telegram("123:ABC\x1b[200~") is True
    assert _run(tmp_path, _answers("notes", models_now="s", models="solo-uno")) == 1
    assert not (tmp_path / ".env").exists()
    assert _run(tmp_path, _answers("ausente", has_notes="s")) == 1
    assert _run(tmp_path, _answers("notes", profile="raro")) == 1
    console = Console(record=True, no_color=True, width=120)
    assert (
        _run(
            tmp_path,
            _answers("notes", github="s", repo="acme", authors="pablo"),
            console=console,
            secret_fn=lambda _prompt: TOKEN,
        )
        == 1
    )
    assert TOKEN not in console.export_text()
    assert not (tmp_path / ".env").exists()


def _run(
    tmp_path: Path,
    answers: Callable[[str], str],
    *,
    console: Console | None = None,
    secret_fn: Callable[[str], str] | None = None,
    github_probe_fn: Callable[[str, str], bool] | None = None,
    telegram_probe_fn: Callable[[str], bool] | None = None,
    telegram_handshake_fn: Callable[[HandshakeRequest], HandshakeReport] | None = None,
    ollama_probe_fn: Callable[[str], tuple[bool, tuple[str, ...]]] | None = None,
    reset_interview: bool = False,
    environ: dict[str, str] | None = None,
) -> int:
    return run_init_wizard(
        console=console or Console(record=True, no_color=True, width=120),
        input_fn=answers,
        secret_fn=secret_fn or (lambda _prompt: ""),
        ollama_probe_fn=ollama_probe_fn or (lambda _host: (False, ())),
        github_probe_fn=github_probe_fn or (lambda _token, _repo: False),
        telegram_probe_fn=telegram_probe_fn or (lambda _token: False),
        telegram_handshake_fn=telegram_handshake_fn,
        env_path=tmp_path / ".env",
        reset_interview=reset_interview,
        cwd=tmp_path,
        environ={} if environ is None else environ,
        home=tmp_path / "home",
    )


def _answers(
    folder: str = "",
    *,
    has_notes: str = "n",
    github: str = "n",
    repo: str = "",
    authors: str = "",
    probe: str = "n",
    telegram: str = "n",
    telegram_ids: str = "",
    telegram_probe: str = "n",
    telegram_next: str = "",
    models_now: str = "n",
    models: str = "",
    profile: str = "",
    replace: str = "n",
) -> Callable[[str], str]:
    table = {
        "carpeta de notas": has_notes,
        "Dónde está": folder,
        "pido permiso": profile,
        "elegir los modelos": models_now,
        "Tres nombres": models,
        "GitHub ahora": github,
        "repositorio": repo,
        "pueden escribir": authors,
        "con GitHub": probe,
        "Telegram ahora": telegram,
        "IDs de Telegram": telegram_ids,
        "con Telegram": telegram_probe,
        "guardar igual": telegram_next,
        "Reemplazar": replace,
    }

    def answer(prompt: str) -> str:
        for key, value in table.items():
            if key in prompt:
                return value
        raise AssertionError(prompt)

    return answer


def _bytes(root: Path) -> dict[str, bytes]:
    return {path.relative_to(root).as_posix(): path.read_bytes() for path in root.rglob("*") if path.is_file()}


