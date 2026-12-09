"""M4-T1: .env propio y CLISettings."""

from __future__ import annotations

from pathlib import Path

import pytest

from obsidian_okf_assistant.channels.cli.config import (
    CLIConfigError,
    CLISettings,
    apply_dotenv,
    load_optional_assistant_config,
)


def test_dotenv_ignores_comments_and_does_not_override(tmp_path: Path) -> None:
    environ = {"OKF_VAULT_ROOT": "/ya/definido", "VACIO": ""}
    apply_dotenv(
        "\n# comentario\nexport OKF_VAULT_ROOT=/otro\n"
        'OLLAMA_HOST="http://127.0.0.1:11434"\n'
        "LLM_MODEL_ROUTER='qwen3.5:3b'\n"
        "VACIO=nuevo\n",
        environ,
    )
    assert environ["OKF_VAULT_ROOT"] == "/ya/definido"
    assert environ["VACIO"] == ""
    assert environ["OLLAMA_HOST"] == "http://127.0.0.1:11434"
    assert environ["LLM_MODEL_ROUTER"] == "qwen3.5:3b"
    with pytest.raises(CLIConfigError, match="línea inválida"):
        apply_dotenv("esto no es una asignacion", {})


def test_settings_require_a_real_vault_and_create_the_data_dir(tmp_path: Path) -> None:
    with pytest.raises(CLIConfigError, match="falta OKF_VAULT_ROOT"):
        CLISettings.load(cwd=tmp_path, base={})
    missing = tmp_path / "no-esta"
    with pytest.raises(CLIConfigError, match="no es un directorio"):
        settings = CLISettings.load(
            cwd=tmp_path,
            base={
                "OKF_VAULT_ROOT": str(missing),
                "ASSISTANT_DATA_DIR": str(tmp_path / "datos"),
            },
        )
        settings.validate_paths()
    vault = tmp_path / "vault"
    vault.mkdir()
    data = tmp_path / "datos"
    settings = CLISettings.load(
        cwd=tmp_path,
        base={"OKF_VAULT_ROOT": "vault", "ASSISTANT_DATA_DIR": "datos"},
    )
    assert settings.approval_ttl_seconds == 86400
    assert settings.max_autonomous_turns == 3
    assert settings.vault_root == vault
    settings.validate_paths()
    assert data.is_dir()
    with pytest.raises(CLIConfigError, match="APPROVAL_TTL_SECONDS"):
        CLISettings.load(
            cwd=tmp_path,
            base={"OKF_VAULT_ROOT": str(vault), "APPROVAL_TTL_SECONDS": "no"},
        )
    with pytest.raises(CLIConfigError, match="MAX_AUTONOMOUS_TURNS"):
        CLISettings.load(
            cwd=tmp_path,
            base={"OKF_VAULT_ROOT": str(vault), "MAX_AUTONOMOUS_TURNS": "-1"},
        )


def test_optional_assistant_config_fills_only_missing_keys(tmp_path: Path) -> None:
    assistant = tmp_path / ".assistant"
    assistant.mkdir()
    assert load_optional_assistant_config(assistant) == {}
    (assistant / "cli.env").write_text(
        "OKF_VAULT_ROOT=/desde/cli\nOLLAMA_HOST=http://10.0.0.1:11434\n",
        encoding="utf-8",
    )
    found = load_optional_assistant_config(assistant)
    assert found["OKF_VAULT_ROOT"] == "/desde/cli"
    (tmp_path / ".env").write_text("OKF_SKILLS_ROOT=skills-locales\n", encoding="utf-8")
    merged = CLISettings.load(
        cwd=tmp_path,
        base={"OKF_VAULT_ROOT": str(tmp_path), "OLLAMA_HOST": "http://127.0.0.1:11434"},
    )
    assert merged.vault_root == tmp_path
    assert merged.ollama_host == "http://127.0.0.1:11434"
    assert merged.skills_root == tmp_path / "skills-locales"
