"""Bandeja durable y arranque fail-closed. Sin red."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import pytest

from obsidian_okf_assistant.channels.messaging.config import (
    GitHubBridgeSettings,
    MessagingConfigError,
)
from obsidian_okf_assistant.channels.messaging.inbox_store import SQLiteInboxStore

_WHEN = datetime(2026, 12, 9, 18, 0, tzinfo=UTC)


def test_cursor_and_events_survive_a_restart(tmp_path: Path) -> None:
    path = tmp_path / ".assistant" / "messaging.sqlite3"
    store = SQLiteInboxStore(path)
    try:
        assert store.get_cursor("github_issues") is None
        mode = store._conn.execute("PRAGMA journal_mode").fetchone()
        foreign = store._conn.execute("PRAGMA foreign_keys").fetchone()
        assert mode is not None
        assert str(mode[0]).lower() == "wal"
        assert foreign == (1,)
        store.set_cursor("github_issues", "2026-12-09T12:00:00Z", _WHEN)
        store.mark_processed("github_issues", "issue-body-7", _WHEN)
        store.mark_processed("github_issues", "issue-body-7", _WHEN)
        assert store.is_processed("github_issues", "issue-body-7") is True
        assert store.is_processed("github_issues", "comment-1") is False
    finally:
        store.close()

    again = SQLiteInboxStore(path)
    try:
        assert again.get_cursor("github_issues") == "2026-12-09T12:00:00Z"
        assert again.is_processed("github_issues", "issue-body-7") is True
    finally:
        again.close()


def test_settings_fail_closed(tmp_path: Path) -> None:
    with pytest.raises(MessagingConfigError, match="TOKEN"):
        GitHubBridgeSettings.load(cwd=tmp_path, base=_env(token=""))
    with pytest.raises(MessagingConfigError, match="AUTHORS"):
        GitHubBridgeSettings.load(cwd=tmp_path, base=_env(authors=" , "))
    with pytest.raises(MessagingConfigError, match="REPO"):
        GitHubBridgeSettings.load(cwd=tmp_path, base=_env(repo="acme"))
    with pytest.raises(MessagingConfigError, match="REPO"):
        GitHubBridgeSettings.load(cwd=tmp_path, base=_env(repo="acme/notes/extra"))
    with pytest.raises(MessagingConfigError, match="POLL"):
        GitHubBridgeSettings.load(cwd=tmp_path, base=_env(interval="0"))
    with pytest.raises(MessagingConfigError, match="POLL"):
        GitHubBridgeSettings.load(cwd=tmp_path, base=_env(interval="no"))
    with pytest.raises(MessagingConfigError, match="SCOPES"):
        GitHubBridgeSettings.load(cwd=tmp_path, base=_env(scopes=""))


def test_settings_read_dotenv_without_overwriting_the_environment(tmp_path: Path) -> None:
    (tmp_path / ".env").write_text(
        "GITHUB_BRIDGE_TOKEN=from-dotenv\n"
        "GITHUB_BRIDGE_REPO=acme/notes\n"
        "GITHUB_BRIDGE_ALLOWED_AUTHORS=pablo, Ana\n"
        "GITHUB_BRIDGE_SCOPES=work,personal\n"
        "GITHUB_POLL_INTERVAL_SECONDS=30\n"
        "ASSISTANT_DATA_DIR=.assistant\n",
        encoding="utf-8",
    )
    loaded = GitHubBridgeSettings.load(cwd=tmp_path, base={})
    assert loaded.token == "from-dotenv"
    assert loaded.full_name == "acme/notes"
    assert loaded.allowed_authors == ("pablo", "Ana")
    assert loaded.scopes == ("work", "personal")
    assert loaded.poll_interval_seconds == 30
    assert loaded.assistant_data_dir == tmp_path / ".assistant"

    kept = GitHubBridgeSettings.load(
        cwd=tmp_path,
        base={
            "GITHUB_BRIDGE_TOKEN": "from-env",
            "GITHUB_BRIDGE_REPO": "acme/notes",
            "GITHUB_BRIDGE_ALLOWED_AUTHORS": "pablo",
        },
    )
    assert kept.token == "from-env"

    (tmp_path / ".env").write_text("esto no es una asignacion\n", encoding="utf-8")
    with pytest.raises(MessagingConfigError, match="inválid"):
        GitHubBridgeSettings.load(cwd=tmp_path, base={})


def _env(
    *,
    token: str = "ghp_test_token_value",
    repo: str = "acme/notes",
    authors: str = "pablo",
    scopes: str = "work",
    interval: str = "45",
) -> dict[str, str]:
    return {
        "GITHUB_BRIDGE_TOKEN": token,
        "GITHUB_BRIDGE_REPO": repo,
        "GITHUB_BRIDGE_ALLOWED_AUTHORS": authors,
        "GITHUB_BRIDGE_SCOPES": scopes,
        "GITHUB_POLL_INTERVAL_SECONDS": interval,
    }
