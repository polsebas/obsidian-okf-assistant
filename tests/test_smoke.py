"""Smoke test del paquete instalable."""

from __future__ import annotations

from pathlib import Path

import obsidian_okf_assistant


def test_package_imports(repo_root: Path) -> None:
    assert obsidian_okf_assistant.__version__ == "0.1.0"
    assert (repo_root / "pyproject.toml").is_file()
