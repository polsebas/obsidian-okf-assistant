"""API local de loopback para el plugin de Obsidian."""

from __future__ import annotations

from obsidian_okf_assistant.channels.local_api.app import create_app as create_app
from obsidian_okf_assistant.channels.local_api.auth import (
    validate_loopback_host as validate_loopback_host,
)

__all__ = ["create_app", "validate_loopback_host"]
