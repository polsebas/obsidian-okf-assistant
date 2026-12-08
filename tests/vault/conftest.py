"""Rutas del vault de fixtures."""

from __future__ import annotations

from pathlib import Path

import pytest


@pytest.fixture
def fixture_vault(repo_root: Path) -> Path:
    return repo_root / "tests" / "fixtures" / "vault"
