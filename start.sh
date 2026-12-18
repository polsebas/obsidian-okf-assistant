#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$SCRIPT_DIR"

if ! command -v uv >/dev/null 2>&1; then
  echo "Error: falta 'uv'. Instalalo desde https://docs.astral.sh/uv/getting-started/installation/" >&2
  exit 1
fi

if [ ! -d ".venv" ]; then
  echo "Preparando entorno local por primera vez..."
  uv sync --extra voice
fi

exec uv run assistant start "$@"
