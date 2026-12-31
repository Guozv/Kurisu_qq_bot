#!/usr/bin/env bash
# Host installation for the standard ~/myllm rootless Docker layout.
set -euo pipefail
umask 077
cd "$(dirname "$0")/.."
recover=
case "${1:-}" in
    --auto-recover) recover=1 ;;
    ""|--observe-only) ;;
    *) echo 'Usage: bash deploy/install-neronet-guard.sh [--observe-only|--auto-recover]' >&2; exit 2 ;;
esac

script=services/qq_supervisor/neronet_guard.py
name=kurisu-neronet-guard
app="$HOME/.local/share/$name"
units="$HOME/.config/systemd/user"
mkdir -p "$app" "$units" "$HOME/.local/state/$name"
cid=$(/usr/bin/docker inspect --format '{{.Id}}' kurisu-neronet)
[[ "$cid" =~ ^[a-f0-9]{64}$ ]]
check=$(/usr/bin/python3 -IB "$script" --check)
printf '%s\n' "$check"
if [[ -n "$recover" ]]; then
    /usr/bin/python3 -IB -c 'import json,sys; s=json.load(sys.stdin);sys.exit(not (s["backend_matches"] and s["health"]=="healthy"))' <<< "$check"
    systemctl --user is-active --quiet kurisu-qq-supervisor.service
    test "$cid" = "$(/usr/bin/docker inspect --format '{{.Id}}' kurisu-neronet)"
else
    cid=
fi
install -m 600 "$script" "$app/guard.new"
mv -f "$app/guard.new" "$app/neronet_guard.py"
for suffix in service timer; do
    install -m 600 "deploy/$name.$suffix" "$units/$name.$suffix"
done
printf 'KURISU_NERONET_RECOVERY_ID=%s\n' "$cid" >"$HOME/.config/$name.conf.new"
mv -f "$HOME/.config/$name.conf.new" "$HOME/.config/$name.conf"
systemctl --user daemon-reload
systemctl --user enable --now "$name.timer"
systemctl --user is-active "$name.timer"
