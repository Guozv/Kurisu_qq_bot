#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/.."
PYTHON_BIN=${PYTHON_BIN:-.venv/bin/python}
case "${1:-}" in
    --stage|--adopt|--activate|--check)
        operation=${1#--}
        shift
        exec "$PYTHON_BIN" deploy/manifest.py "$operation" "$@" ;;
esac
if [[ -f deploy/production/pointers.json ]]; then
    exec "$PYTHON_BIN" deploy/manifest.py start "$@"
fi
targets=("$@")
if [ "${#targets[@]}" -eq 0 ]; then
    targets=(qqbot gmail ddl steam maintenance hustrun hltv-mcp flaresolverr)
    if [ "$("$PYTHON_BIN" -c 'from packages.core.config import Settings; print("true" if Settings().bili_enabled else "false")')" = true ]; then
        targets+=(bilibili)
    fi
    if [ "$("$PYTHON_BIN" -c 'from packages.core.config import Settings; print("true" if Settings().pixiv_enabled else "false")')" = true ]; then
        targets+=(pixiv)
    fi
fi
for service in "${targets[@]}"; do
    case "$service" in
        qqbot|gmail|ddl|steam|maintenance|chatgpt-web|speech|bilibili|pixiv|hustrun|hltv-mcp|flaresolverr) ;;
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
build_targets=(qqbot)
for service in "${targets[@]}"; do
    if [ "$service" = chatgpt-web ] || [ "$service" = bilibili ] || [ "$service" = pixiv ] || [ "$service" = hustrun ]; then
        build_targets+=("$service")
    fi
done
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
preserve_download_images() {
    local service container image
    for service in bilibili pixiv; do
        if [[ " ${targets[*]} " == *" $service "* ]]; then continue; fi
        container=$(docker compose ps -q "$service")
        if [ -n "$container" ]; then
            image=$(docker inspect --format '{{.Image}}' "$container")
            docker image tag "$image" "kurisu-$service:$release_tag"
        fi
    done
}
start_targets() {
    local remaining=() service
    if [[ " ${targets[*]} " == *" qqbot "* && ( " ${targets[*]} " == *" bilibili "* || " ${targets[*]} " == *" pixiv "* ) ]]; then
        docker compose up -d --no-build --wait --wait-timeout 240 qqbot || return
        for service in "${targets[@]}"; do
            if [ "$service" != qqbot ]; then remaining+=("$service"); fi
        done
    else
        remaining=("${targets[@]}")
    fi
    docker compose up -d --no-build --wait --wait-timeout 240 "${remaining[@]}"
}
if docker compose build "${build_targets[@]}" && preserve_download_images && start_targets; then
    echo "Release ready: $release_tag"
else
    "$PYTHON_BIN" -c 'import sys; from dotenv import set_key; set_key(".env","RELEASE_TAG",sys.argv[1],quote_mode="never")' "$previous_tag"
    restore_targets=()
    for service in "${targets[@]}"; do
        if [[ "$service" =~ ^(bilibili|pixiv)$ ]] && ! docker image inspect "kurisu-$service:$previous_tag" >/dev/null 2>&1; then
            docker compose stop "$service" || true
            "$PYTHON_BIN" -c 'import sys; from packages.core.config import Settings; from packages.core.db import Database; db=Database(Settings().database_path)
formats={"bilibili":("video","file"),"pixiv":("image","image_forward")}[sys.argv[1]]
with db.transaction() as conn:
    conn.execute("UPDATE outbox SET status=?,last_error=? WHERE message_format IN (?,?) AND status=?", ("cancelled","rollback_before_media",*formats,"pending"))' "$service"
        else
            restore_targets+=("$service")
        fi
    done
    if [ "${#restore_targets[@]}" -gt 0 ]; then
        docker compose up -d --no-build --wait --wait-timeout 240 "${restore_targets[@]}" || true
    fi
    echo "Release failed; configuration restored to $previous_tag. Inspect logs before retrying." >&2
    exit 1
fi
