"""Puente de mensajería. Esta versión habla solo con GitHub Issues."""

from obsidian_okf_assistant.channels.messaging.config import GitHubBridgeSettings
from obsidian_okf_assistant.channels.messaging.github_issues import GitHubIssuesBridge

__all__ = ["GitHubBridgeSettings", "GitHubIssuesBridge"]
