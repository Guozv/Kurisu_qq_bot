#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/.."
PYTHON_BIN=${PYTHON_BIN:-.venv/bin/python}
if ! docker info >/dev/null 2>&1; then
  echo 'Docker is unavailable to this account. Ask the server administrator to enable Docker access.' >&2
  exit 1
fi
exec bash deploy/release.sh
