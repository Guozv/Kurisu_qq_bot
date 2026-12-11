#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/.."
PYTHON_BIN=${PYTHON_BIN:-.venv/bin/python}
if [[ "${1:-}" == "--check" ]]; then
    shift
    exec "$PYTHON_BIN" deploy/manifest.py rollback-check "$@"
fi
if [[ -f deploy/production/pointers.json ]]; then
    exec "$PYTHON_BIN" deploy/manifest.py rollback "$@"
fi
release_tag=${1:?Provide a saved release tag}
shift
if [[ ! "$release_tag" =~ ^[0-9]{8}T[0-9]{6}Z$ ]]; then
    echo 'Invalid release tag' >&2
    exit 1
fi
test -f "data/releases/$release_tag/source.tar.gz"
targets=("$@")
stop_downloads=()
if [ "${#targets[@]}" -eq 0 ]; then
    targets=(qqbot gmail ddl steam maintenance)
    for service in bilibili pixiv hustrun; do
        if docker image inspect "kurisu-$service:$release_tag" >/dev/null 2>&1; then
            targets+=("$service")
        fi
    done
fi
for service in "${targets[@]}"; do
    case "$service" in
        qqbot|gmail|ddl|steam|maintenance|chatgpt-web|speech|bilibili|pixiv|hustrun) ;;
        *) echo "Unsupported application service: $service" >&2; exit 2 ;;
    esac
done
if [[ " ${targets[*]} " == *" qqbot "* ]]; then
    for service in bilibili pixiv; do
        if ! docker image inspect "kurisu-$service:$release_tag" >/dev/null 2>&1; then
            stop_downloads+=("$service")
        fi
    done
fi
docker image inspect "myllm-qqbot:$release_tag" >/dev/null
for service in "${targets[@]}"; do
    if [ "$service" = chatgpt-web ]; then
        docker image inspect "kurisu-chatgpt-web:$release_tag" >/dev/null
    elif [ "$service" = bilibili ] || [ "$service" = pixiv ] || [ "$service" = hustrun ]; then
        docker image inspect "kurisu-$service:$release_tag" >/dev/null
    fi
done
exec 9>data/deploy.lock
flock -n 9 || { echo 'Another deployment is running.' >&2; exit 1; }
maintenance_owner="rollback-$(date -u +%Y%m%dT%H%M%SZ)-$$"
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
"$PYTHON_BIN" -m scripts.manage backup
if [[ " ${targets[*]} " == *" qqbot "* ]] && ! docker image inspect "kurisu-hustrun:$release_tag" >/dev/null 2>&1; then
    docker compose stop hustrun || true
fi
for service in "${stop_downloads[@]}"; do
    docker compose stop "$service"
    "$PYTHON_BIN" -c 'import sys; from packages.core.config import Settings; from packages.core.db import Database; db=Database(Settings().database_path)
formats={"bilibili":("video","file"),"pixiv":("image","image_forward")}[sys.argv[1]]
with db.transaction() as conn:
    conn.execute("UPDATE outbox SET status=?,last_error=? WHERE message_format IN (?,?) AND status=?", ("cancelled","rollback_before_media",*formats,"pending"))' "$service"
done
previous_tag=$("$PYTHON_BIN" -c 'from dotenv import dotenv_values; print(dotenv_values(".env").get("RELEASE_TAG","local"))')
"$PYTHON_BIN" -c 'import sys; from dotenv import set_key; set_key(".env","RELEASE_TAG",sys.argv[1],quote_mode="never")' "$release_tag"
if ! docker compose up -d --no-build --wait --wait-timeout 180 "${targets[@]}"; then
    "$PYTHON_BIN" -c 'import sys; from dotenv import set_key; set_key(".env","RELEASE_TAG",sys.argv[1],quote_mode="never")' "$previous_tag"
    docker compose up -d --no-build --wait --wait-timeout 180 "${targets[@]}" || true
    for service in "${stop_downloads[@]}"; do
        if docker image inspect "kurisu-$service:$previous_tag" >/dev/null 2>&1; then
            docker compose up -d --no-build --wait --wait-timeout 180 "$service" || true
        fi
    done
    echo "Rollback failed; application release restored to $previous_tag." >&2
    exit 1
fi
echo "Application containers restored to $release_tag; persistent data retained."
