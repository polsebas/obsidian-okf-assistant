"""Fixtures compartidas. El vault de prueba se arma en las tareas de cada módulo."""

from __future__ import annotations

from pathlib import Path

import pytest


@pytest.fixture
def repo_root() -> Path:
    """Raíz del repositorio, padre de ``tests/``."""
    return Path(__file__).resolve().parents[1]
