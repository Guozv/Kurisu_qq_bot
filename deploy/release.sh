#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/.."
PYTHON_BIN=${PYTHON_BIN:-.venv/bin/python}
targets=("$@")
if [ "${#targets[@]}" -eq 0 ]; then
    targets=(qqbot gmail ddl steam maintenance chatgpt-web)
    speech_default=$("$PYTHON_BIN" -c 'from packages.core.config import Settings; print("true" if Settings().speech_enabled else "false")')
    if [ "$speech_default" = true ]; then
        targets+=(speech)
    fi
fi
for service in "${targets[@]}"; do
    case "$service" in
        qqbot|gmail|ddl|steam|maintenance|chatgpt-web|speech) ;;
        *) echo "Unsupported application service: $service" >&2; exit 2 ;;
    esac
done
docker info >/dev/null
mkdir -p data
exec 9>data/deploy.lock
flock -n 9 || { echo 'Another deployment is running.' >&2; exit 1; }
maintenance_owner="release-$(date -u +%Y%m%dT%H%M%SZ)-$$"
maintenance_pid=
cleanup() {
    set +e
    if [ -n "$maintenance_pid" ]; then
        kill "$maintenance_pid" 2>/dev/null
        wait "$maintenance_pid" 2>/dev/null
    fi
    "$PYTHON_BIN" -m scripts.manage qq-maintenance --clear --owner "$maintenance_owner" >/dev/null
}
"$PYTHON_BIN" -m scripts.manage qq-maintenance --seconds 300 --owner "$maintenance_owner" >/dev/null
trap cleanup EXIT
(
    while sleep 60; do
        "$PYTHON_BIN" -m scripts.manage qq-maintenance --seconds 300 --owner "$maintenance_owner" --renew >/dev/null || break
    done
) >/dev/null 2>&1 &
maintenance_pid=$!
"$PYTHON_BIN" -m scripts.manage prepare
"$PYTHON_BIN" -m scripts.manage backup
build_targets=(qqbot chatgpt-web)
for service in "${targets[@]}"; do
    if [ "$service" = speech ]; then
        build_targets+=(speech)
        "$PYTHON_BIN" -m scripts.prepare_speech_model
        break
    fi
done
release_tag=$(date -u +%Y%m%dT%H%M%SZ)
mkdir -p "data/releases/$release_tag"
tar --exclude=./data --exclude=./secrets --exclude=./.env --exclude=./.venv --exclude=./.tools \
    --exclude=./.git --exclude=__pycache__ --exclude=./.pytest_cache --exclude=./.ruff_cache \
    -czf "data/releases/$release_tag/source.tar.gz" .
previous_tag=$("$PYTHON_BIN" -c 'from dotenv import dotenv_values; print(dotenv_values(".env").get("RELEASE_TAG","local"))')
"$PYTHON_BIN" -c 'import sys; from dotenv import set_key; set_key(".env","RELEASE_TAG",sys.argv[1],quote_mode="never")' "$release_tag"
if docker compose build "${build_targets[@]}" && docker compose up -d --no-build --wait --wait-timeout 240 "${targets[@]}"; then
    echo "Release ready: $release_tag"
else
    "$PYTHON_BIN" -c 'import sys; from dotenv import set_key; set_key(".env","RELEASE_TAG",sys.argv[1],quote_mode="never")' "$previous_tag"
    docker compose up -d --no-build --wait --wait-timeout 240 "${targets[@]}" || true
    echo "Release failed; configuration restored to $previous_tag. Inspect logs before retrying." >&2
    exit 1
fi
