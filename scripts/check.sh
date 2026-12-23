#!/usr/bin/env bash
# Lint, type-check and run the fast test suite. Must be green before every handover.
set -euo pipefail
cd "$(dirname "$0")/.."
uv run --extra dev ruff check src tests
uv run --extra dev mypy src
uv run --extra dev pytest -q -m "not live and not docker" "$@"
