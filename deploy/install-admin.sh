#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/.."
umask 077
if [ "$#" -ne 1 ]; then
    echo "Usage: bash deploy/install-admin.sh https://your-admin-domain" >&2
    exit 2
fi
.venv/bin/python -m scripts.admin_web --public-url "$1"
install -D -m 600 deploy/kurisu-qq-admin.service \
    "$HOME/.config/systemd/user/kurisu-qq-admin.service"
systemctl --user daemon-reload
systemctl --user enable kurisu-qq-admin.service
systemctl --user restart kurisu-qq-admin.service
systemctl --user is-active kurisu-qq-admin.service
