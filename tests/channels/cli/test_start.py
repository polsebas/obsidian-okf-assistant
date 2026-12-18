"""Arranque conjunto. Sin Ollama, sin Telegram y sin tokens en la salida."""

from __future__ import annotations

import argparse
import time
from pathlib import Path

import httpx
import pytest
from rich.console import Console

from obsidian_okf_assistant.channels.cli.start import (
    ChannelCall,
    resolve_channel,
    run_start,
)
from obsidian_okf_assistant.channels.local_api.app import create_app

ROOT = Path(__file__).resolve().parents[3]
SKILLS = ROOT / "skills"
TELEGRAM = "123456:ABC-telegram-secret"
GITHUB = "ghp_github_secret_value"
API_TOKEN = "api-secret-value"


def test_check_only_ok_and_actionable_ollama_errors(tmp_path: Path) -> None:
    vault = _vault(tmp_path)
    ok, output = _run(
        tmp_path,
        vault,
        check_only=True,
        client=_Client(_tags(("qwen3:8b",))),
    )
    assert ok == 0
    assert "Ollama responde" in output

    down, down_text = _run(
        tmp_path,
        vault,
        check_only=True,
        client=_Client(error=httpx.ConnectError("rechazado")),
    )
    assert down == 1
    assert "Iniciá Ollama" in down_text
    assert "./start.sh" in down_text

    missing, missing_text = _run(
        tmp_path,
        vault,
        check_only=True,
        client=_Client(_tags(("otro:1b",))),
    )
    assert missing == 1
    assert "ollama pull qwen3:8b" in missing_text

    embed, embed_text = _run(
        tmp_path,
        vault,
        check_only=True,
        primary="nomic-embed-text:latest",
        client=_Client(_tags(("nomic-embed-text:latest",))),
    )
    assert embed == 1
    assert "embeddings" in embed_text
    assert "uv run assistant init" in " ".join(embed_text.split())


def test_missing_voice_warns_without_blocking_telegram(tmp_path: Path) -> None:
    vault = _vault(tmp_path)
    code, output = _run(
        tmp_path,
        vault,
        check_only=True,
        channel="telegram",
        extra={"TELEGRAM_BOT_TOKEN": TELEGRAM, "TELEGRAM_ALLOWED_USER_IDS": "7"},
        client=_Client(_tags(("qwen3:8b",))),
        voice_ready=False,
    )
    assert code == 0
    assert "uv sync --extra voice" in " ".join(output.split())
    assert "El canal activo es telegram." in output


def test_missing_env_runs_the_wizard_and_a_cancel_stops(tmp_path: Path) -> None:
    vault = _vault(tmp_path)
    seen = {"calls": 0}

    def wizard(**kwargs: object) -> int:
        seen["calls"] += 1
        path = kwargs["env_path"]
        assert isinstance(path, Path)
        path.write_text(_env(tmp_path, vault), encoding="utf-8")
        return 0

    code, _output = _run(
        tmp_path,
        vault,
        check_only=True,
        environ={},
        write_env=False,
        init_wizard=wizard,
        client=_Client(_tags(("qwen3:8b",))),
    )
    assert code == 0
    assert seen["calls"] == 1

    def cancel(**kwargs: object) -> int:
        del kwargs
        return 1

    (tmp_path / ".env").unlink()
    stopped, _text = _run(
        tmp_path,
        vault,
        check_only=True,
        environ={},
        write_env=False,
        init_wizard=cancel,
    )
    assert stopped == 1


def test_auto_channel_covers_the_four_setups(tmp_path: Path) -> None:
    assert resolve_channel("auto", cwd=tmp_path, environ={}) == "chat"
    assert resolve_channel("auto", cwd=tmp_path, environ=_telegram_env()) == "telegram"
    assert resolve_channel("auto", cwd=tmp_path, environ=_github_env()) == "github"
    assert (
        resolve_channel("auto", cwd=tmp_path, environ={**_telegram_env(), **_github_env()})
        == "all"
    )
    vault = _vault(tmp_path)
    code, output = _run(
        tmp_path,
        vault,
        check_only=True,
        channel="auto",
        extra=_telegram_env(),
        client=_Client(_tags(("qwen3:8b",))),
        voice_ready=True,
    )
    assert code == 0
    assert "El canal activo es telegram." in output


def test_start_shares_one_runtime_and_no_api_skips_the_server(tmp_path: Path) -> None:
    vault = _vault(tmp_path)
    seen: dict[str, object] = {}

    class _Server:
        def __init__(self) -> None:
            self.should_exit = False
            self.ran = False

        def run(self) -> None:
            self.ran = True
            while not self.should_exit:
                time.sleep(0.01)

    def serve(app: object, host: str, port: int) -> _Server:
        seen["app"] = app
        seen["host"] = host
        seen["port"] = port
        server = _Server()
        seen["server"] = server
        return server

    def run_channel(call: ChannelCall) -> int:
        seen["runtime"] = call.runtime
        seen["lock"] = call.lock
        return 0

    code, output = _run(
        tmp_path,
        vault,
        client=_Client(_tags(("qwen3:8b",))),
        serve=serve,
        run_channel=run_channel,
    )
    assert code == 0
    assert seen["host"] == "127.0.0.1"
    app = seen["app"]
    assert app.state.runtime is seen["runtime"]  # type: ignore[attr-defined]
    assert app.state.lock is seen["lock"]  # type: ignore[attr-defined]
    server = seen["server"]
    assert isinstance(server, _Server)
    assert server.ran
    assert server.should_exit
    assert "Ctrl+C" in output
    assert "http://127.0.0.1:" in output

    def refuse(app: object, host: str, port: int) -> _Server:
        del app, host, port
        raise AssertionError("no debía levantar la API")

    quiet, _text = _run(
        tmp_path,
        vault,
        no_api=True,
        client=_Client(_tags(("qwen3:8b",))),
        serve=refuse,
        run_channel=lambda _call: 0,
    )
    assert quiet == 0
    create_app(seen["runtime"], runtime_lock=seen["lock"])  # type: ignore[arg-type]


def test_chat_channel_exits_without_the_api(tmp_path: Path) -> None:
    vault = _vault(tmp_path)
    code, output = _run(
        tmp_path,
        vault,
        no_api=True,
        channel="chat",
        client=_Client(_tags(("qwen3:8b",))),
        read_line=lambda: "/exit",
    )
    assert code == 0
    assert "Canal: chat" in output
    assert "Obsidian:" not in output


def test_preflight_does_not_print_tokens(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    vault = _vault(tmp_path)
    extra = {
        "TELEGRAM_BOT_TOKEN": TELEGRAM,
        "GITHUB_BRIDGE_TOKEN": GITHUB,
        "ASSISTANT_API_TOKEN": API_TOKEN,
        "GITHUB_BRIDGE_REPO": "octo/repo",
        "GITHUB_BRIDGE_ALLOWED_AUTHORS": "octo",
    }
    code, output = _run(
        tmp_path,
        vault,
        check_only=True,
        channel="all",
        extra=extra,
        client=_Client(error=httpx.ConnectError(TELEGRAM)),
        voice_ready=False,
    )
    assert code == 1
    captured = capsys.readouterr()
    blob = f"{output}\n{captured.out}\n{captured.err}"
    assert TELEGRAM not in blob
    assert GITHUB not in blob
    assert API_TOKEN not in blob


def _run(
    tmp_path: Path,
    vault: Path,
    *,
    check_only: bool = False,
    no_api: bool = False,
    channel: str = "chat",
    primary: str = "qwen3:8b",
    extra: dict[str, str] | None = None,
    environ: dict[str, str] | None = None,
    write_env: bool = True,
    client: _Client | None = None,
    init_wizard: object | None = None,
    serve: object | None = None,
    run_channel: object | None = None,
    read_line: object | None = None,
    voice_ready: bool | None = True,
) -> tuple[int, str]:
    if write_env:
        (tmp_path / ".env").write_text(
            _env(tmp_path, vault, primary=primary, extra=extra),
            encoding="utf-8",
        )
    console = Console(record=True, no_color=True, width=200)
    args = argparse.Namespace(
        env_file=".env",
        channel=channel,
        no_api=no_api,
        check_only=check_only,
    )
    code = run_start(
        args,
        console=console,
        cwd=tmp_path,
        environ={} if environ is None else environ,
        read_line=read_line,  # type: ignore[arg-type]
        http_client=client,
        init_wizard=init_wizard,  # type: ignore[arg-type]
        serve=serve,  # type: ignore[arg-type]
        run_channel=run_channel,  # type: ignore[arg-type]
        voice_ready=voice_ready,
    )
    return code, console.export_text()


def _env(
    tmp_path: Path,
    vault: Path,
    *,
    primary: str = "qwen3:8b",
    extra: dict[str, str] | None = None,
) -> str:
    lines = [
        f"OKF_VAULT_ROOT={vault}",
        f"ASSISTANT_DATA_DIR={tmp_path / '.assistant'}",
        f"OKF_SKILLS_ROOT={SKILLS}",
        "LLM_PROVIDER=ollama",
        "OLLAMA_HOST=http://127.0.0.1:11434",
        f"LLM_MODEL_ROUTER={primary}",
        f"LLM_MODEL_PRIMARY={primary}",
        f"LLM_MODEL_HEAVY={primary}",
        "LOCAL_API_HOST=127.0.0.1",
        "LOCAL_API_PORT=18421",
    ]
    for key, value in (extra or {}).items():
        lines.append(f"{key}={value}")
    return "\n".join(lines) + "\n"


def _vault(tmp_path: Path) -> Path:
    vault = tmp_path / "vault"
    vault.mkdir()
    return vault


def _tags(names: tuple[str, ...]) -> httpx.Response:
    return httpx.Response(200, json={"models": [{"name": name} for name in names]})


def _telegram_env() -> dict[str, str]:
    return {"TELEGRAM_BOT_TOKEN": TELEGRAM, "TELEGRAM_ALLOWED_USER_IDS": "7"}


def _github_env() -> dict[str, str]:
    return {
        "GITHUB_BRIDGE_TOKEN": GITHUB,
        "GITHUB_BRIDGE_REPO": "octo/repo",
        "GITHUB_BRIDGE_ALLOWED_AUTHORS": "octo",
    }


class _Client:
    def __init__(
        self,
        response: httpx.Response | None = None,
        error: Exception | None = None,
    ) -> None:
        self.response = response
        self.error = error

    def get(self, url: str, *, timeout: float) -> httpx.Response:
        del url, timeout
        if self.error is not None:
            raise self.error
        assert self.response is not None
        return self.response
