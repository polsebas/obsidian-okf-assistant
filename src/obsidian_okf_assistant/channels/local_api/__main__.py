"""Arranque de la API. Si el host no es loopback, no llama a uvicorn."""

from __future__ import annotations

import argparse
import os
from collections.abc import Mapping
from pathlib import Path

import uvicorn

from obsidian_okf_assistant.channels.cli.app import build_runtime
from obsidian_okf_assistant.channels.cli.config import CLISettings
from obsidian_okf_assistant.channels.local_api.app import create_app
from obsidian_okf_assistant.channels.local_api.auth import validate_loopback_host


def resolve_bind(environ: Mapping[str, str]) -> tuple[str, int, str | None]:
    """Host loopback, puerto y token. El token vacío queda en ``None``."""
    host = validate_loopback_host(environ.get("LOCAL_API_HOST", "127.0.0.1"))
    raw_port = environ.get("LOCAL_API_PORT", "18421")
    try:
        port = int(raw_port)
    except ValueError as exc:
        raise ValueError("LOCAL_API_PORT inválido") from exc
    if port < 1 or port > 65535:
        raise ValueError("LOCAL_API_PORT inválido")
    token = environ.get("ASSISTANT_API_TOKEN", "")
    return host, port, token if token else None


def launch(settings: CLISettings, environ: Mapping[str, str]) -> None:
    """Valida el bind y recién ahí escucha."""
    host, port, token = resolve_bind(environ)
    settings.validate_paths()
    runtime = build_runtime(settings, argparse.Namespace(session_id="obsidian"))
    uvicorn.run(create_app(runtime, api_token=token), host=host, port=port)


def main() -> None:
    settings = CLISettings.load(cwd=Path.cwd())
    launch(settings, os.environ)


if __name__ == "__main__":
    main()
