#!/usr/bin/env bash
# Usage: bash services/site_reader/install.sh "$HOME/myllm" "$VERIFIED_QQBOT_IMAGE"
set -euo pipefail
umask 077
base="${1:?runtime directory required}"
image="${2:?verified qqbot image required}"
root="$HOME/.config/kurisu-site-reader"
reader="$base/secrets/kurisu-search/.site-reader"
client="$base/secrets/kurisu-search/.site-reader-client"
docker info --format '{{json .SecurityOptions}}' | grep -q 'name=rootless' || { echo 'Rootless Docker required.' >&2; exit 1; }
docker image inspect "$image" >/dev/null
install -d -m 700 "$root" "$root/vault" "$root/control" "$reader"
python3 - "$root" "$client" <<'PY'
import base64,os,pathlib,sys
root=pathlib.Path(sys.argv[1])
for p in (root/'reader.key',pathlib.Path(sys.argv[2])):
    if not p.exists():
        if p.name=='reader.key' and any((root/'vault').iterdir()):
            raise SystemExit('Restore original key before starting reader')
        with p.open('xb') as out:
            out.write(base64.urlsafe_b64encode(os.urandom(32)))
    if p.is_symlink() or len(p.read_bytes())!=44:
        raise SystemExit('Invalid key file')
    p.chmod(0o600)
PY
name=kurisu-site-reader
if docker container inspect "$name" >/dev/null 2>&1; then
  [ "$(docker inspect -f '{{index .Config.Labels "kurisu.component"}}' "$name")" = site-reader ]
  docker rm -f "$name" >/dev/null
fi
docker run -d --name "$name" --label kurisu.component=site-reader \
  --init --restart unless-stopped --user 0:0 --cap-drop=ALL --security-opt no-new-privileges \
  --read-only --tmpfs /tmp:rw,nosuid,nodev,size=384m --shm-size=256m \
  --memory=1600m --pids-limit=320 --cpus=1.5 --log-driver=none \
  -e HOME=/tmp -e TZ=Asia/Shanghai \
  -v "$root/vault:/vault" -v "$root/control:/control" -v "$reader:/read" \
  -v "$root/reader.key:/keys/reader:ro" -v "$client:/keys/client:ro" \
  --health-cmd='python -c "import socket; s=socket.socket(socket.AF_UNIX);s.settimeout(1);s.connect(\"/read/read.sock\");s.sendall(b\"{}\\n\");assert s.recv(128)"' \
  --health-interval=30s --health-timeout=6s --health-retries=3 \
  "$image" python -B -m services.site_reader
for try in {1..25}; do
  if docker exec "$name" python -c 'import socket; s=socket.socket(socket.AF_UNIX);s.settimeout(2);s.connect("/control/admin.sock");s.sendall(b"{}\n");assert s.recv(128)' 2>/dev/null; then echo 'Site reader ready'; exit 0; fi
  sleep 1
done
echo 'Site reader failed startup' >&2
exit 1
