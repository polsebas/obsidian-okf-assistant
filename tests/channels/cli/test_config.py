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
    assert merged.provider == "ollama"
    assert merged.llm_base_url == "http://127.0.0.1:11434"
    assert merged.llm_api_key is None


def test_llm_provider_falls_back_to_ollama_host_and_requires_a_base_url(tmp_path: Path) -> None:
    vault = tmp_path / "vault"
    vault.mkdir()
    base = {"OKF_VAULT_ROOT": str(vault)}
    ollama = CLISettings.load(
        cwd=tmp_path,
        base={**base, "OLLAMA_HOST": "http://10.0.0.2:11434"},
    )
    assert ollama.provider == "ollama"
    assert ollama.ollama_host == "http://10.0.0.2:11434"
    assert ollama.llm_base_url == "http://10.0.0.2:11434"
    override = CLISettings.load(
        cwd=tmp_path,
        base={
            **base,
            "OLLAMA_HOST": "http://10.0.0.2:11434",
            "LLM_BASE_URL": "http://127.0.0.1:11434",
        },
    )
    assert override.ollama_host == "http://10.0.0.2:11434"
    assert override.llm_base_url == "http://127.0.0.1:11434"
    with pytest.raises(CLIConfigError, match="LLM_BASE_URL"):
        CLISettings.load(cwd=tmp_path, base={**base, "LLM_PROVIDER": "lemonade"})
    with pytest.raises(CLIConfigError, match="LLM_PROVIDER"):
        CLISettings.load(cwd=tmp_path, base={**base, "LLM_PROVIDER": "anthropic"})
    lemon = CLISettings.load(
        cwd=tmp_path,
        base={
            **base,
            "LLM_PROVIDER": "lemonade",
            "LLM_BASE_URL": " http://127.0.0.1:13305/v1 ",
            "LLM_API_KEY": "   ",
        },
    )
    assert lemon.provider == "lemonade"
    assert lemon.llm_base_url == "http://127.0.0.1:13305/v1"
    assert lemon.llm_api_key == "not-provided"
    assert "not-provided" not in repr(lemon)
    secret = CLISettings.load(
        cwd=tmp_path,
        base={
            **base,
            "LLM_PROVIDER": "openai_like",
            "LLM_BASE_URL": "http://127.0.0.1:8080/v1",
            "LLM_API_KEY": "sk-local-secret",
        },
    )
    assert secret.llm_api_key == "sk-local-secret"
    assert "sk-local-secret" not in repr(secret)
    assistant = tmp_path / ".assistant"
    assistant.mkdir()
    (assistant / "assistant.yaml").write_text(
        "llm_provider: openai_like\n"
        "llm_base_url: http://127.0.0.1:9/v1\n"
        "llm_api_key: from-yaml\n",
        encoding="utf-8",
    )
    from_yaml = CLISettings.load(
        cwd=tmp_path,
        base={"OKF_VAULT_ROOT": str(vault), "ASSISTANT_DATA_DIR": str(assistant)},
    )
    assert from_yaml.provider == "openai_like"
    assert from_yaml.llm_base_url == "http://127.0.0.1:9/v1"
    assert from_yaml.llm_api_key == "from-yaml"
    env_wins = CLISettings.load(
        cwd=tmp_path,
        base={
            "OKF_VAULT_ROOT": str(vault),
            "ASSISTANT_DATA_DIR": str(assistant),
            "LLM_PROVIDER": "ollama",
            "OLLAMA_HOST": "http://10.1.1.1:11434",
            "LLM_BASE_URL": "http://10.1.1.1:11434",
            "LLM_API_KEY": "",
        },
    )
    assert env_wins.provider == "ollama"
    assert env_wins.llm_base_url == "http://10.1.1.1:11434"
    assert env_wins.llm_api_key is None
    assert "from-yaml" not in repr(env_wins)
