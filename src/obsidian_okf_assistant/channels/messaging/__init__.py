"""Puentes de mensajería. GitHub Issues y Telegram, por polling."""

from obsidian_okf_assistant.channels.messaging.config import (
    GitHubBridgeSettings,
    TelegramBridgeSettings,
)
from obsidian_okf_assistant.channels.messaging.github_issues import GitHubIssuesBridge
from obsidian_okf_assistant.channels.messaging.telegram import TelegramBridge

__all__ = [
    "GitHubBridgeSettings",
    "GitHubIssuesBridge",
    "TelegramBridge",
    "TelegramBridgeSettings",
]
