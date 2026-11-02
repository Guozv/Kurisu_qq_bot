#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/.."
umask 077
.venv/bin/python -m services.qq_supervisor --prepare-mail
install -D -m 600 deploy/kurisu-qq-supervisor.service \
    "$HOME/.config/systemd/user/kurisu-qq-supervisor.service"
systemctl --user daemon-reload
systemctl --user enable kurisu-qq-supervisor.service
systemctl --user restart kurisu-qq-supervisor.service
systemctl --user is-active kurisu-qq-supervisor.service
