#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/.."
release_tag=${1:?Provide a saved release tag}
if [[ ! "$release_tag" =~ ^[0-9]{8}T[0-9]{6}Z$ ]]; then
    echo 'Invalid release tag' >&2
    exit 1
fi
test -f "data/releases/$release_tag/source.tar.gz"
docker image inspect "myllm-qqbot:$release_tag" >/dev/null
.venv/bin/python -m scripts.manage backup
.venv/bin/python -c 'import sys; from dotenv import set_key; set_key(".env","RELEASE_TAG",sys.argv[1],quote_mode="never")' "$release_tag"
docker compose up -d --no-build --wait --wait-timeout 180
echo "Application containers restored to $release_tag; persistent data retained."
