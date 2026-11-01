#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/.."
PYTHON_BIN=${PYTHON_BIN:-.venv/bin/python}
docker info >/dev/null
"$PYTHON_BIN" -m scripts.manage prepare
"$PYTHON_BIN" -m scripts.manage backup
"$PYTHON_BIN" -m scripts.manage pin-images
release_tag=$(date -u +%Y%m%dT%H%M%SZ)
mkdir -p "data/releases/$release_tag"
tar --exclude=./data --exclude=./secrets --exclude=./.env --exclude=./.venv --exclude=./.tools \
    --exclude=./.git --exclude=__pycache__ --exclude=./.pytest_cache --exclude=./.ruff_cache \
    -czf "data/releases/$release_tag/source.tar.gz" .
previous_tag=$("$PYTHON_BIN" -c 'from dotenv import dotenv_values; print(dotenv_values(".env").get("RELEASE_TAG","local"))')
"$PYTHON_BIN" -c 'import sys; from dotenv import set_key; set_key(".env","RELEASE_TAG",sys.argv[1],quote_mode="never")' "$release_tag"
if docker compose build qqbot chatgpt-web && docker compose up -d --no-build --wait --wait-timeout 240; then
    echo "Release ready: $release_tag"
else
    "$PYTHON_BIN" -c 'import sys; from dotenv import set_key; set_key(".env","RELEASE_TAG",sys.argv[1],quote_mode="never")' "$previous_tag"
    echo "Release failed; configuration restored to $previous_tag. Inspect logs before retrying." >&2
    exit 1
fi
