#!/usr/bin/env bash
# Run over an SSH loopback tunnel. Keep the connection separate from browser chat.
set -euo pipefail
cd "$(dirname "$0")/.."
umask 077
root="$PWD"
python="$root/.venv/bin/python"
if [[ -e secrets/kurisu-search/.dedicated-egress ]]; then
    exec "$python" -I -B deploy/connect-bridge.py "$@"
fi
if [[ -f scripts/connect_search.py && -f packages/core/chatgpt_login.py ]] &&
   "$python" -c 'import cryptography,httpx,jwt' 2>/dev/null; then
    exec "$python" -B -m scripts.connect_search --directory "$root/secrets/kurisu-search" "$@"
fi

# A pinned installation can have an older, intentionally independent host venv.
# Use the active release's helper and its pure Python PyJWT package in that case.
tmp="$(mktemp -d)"
trap 'rm -rf -- "$tmp"' EXIT
runtime=myllm-qqbot-qqbot-1
mkdir -p "$tmp/scripts" "$tmp/packages/core"
docker cp "$runtime:/app/scripts/connect_search.py" "$tmp/scripts/"
for module in chatgpt_login ai_egress gpt_recovery llm_errors; do
    docker cp "$runtime:/app/packages/core/$module.py" "$tmp/packages/core/"
done
jwt_dir="$(docker exec "$runtime" python -B -c 'from pathlib import Path; import jwt; print(Path(jwt.__file__).parent)')"
docker cp "$runtime:$jwt_dir" "$tmp/jwt"
cd "$tmp"
"$python" -B -m scripts.connect_search --directory "$root/secrets/kurisu-search" "$@"
