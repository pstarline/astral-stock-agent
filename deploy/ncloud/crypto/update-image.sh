#!/bin/bash
# Rebuild astral-crypto:reviewed from the current clean checkout and restart the
# running crypto workers. Storage, config and env files are never touched.
set -eu
umask 077
[ "$(id -u)" -eq 0 ] || { echo 'Run with sudo.' >&2; exit 2; }
exec 9>/run/astral-crypto-prepare.lock
flock -n 9
source_root=$(cd -- "$(dirname -- "$0")/../../.." && pwd -P)
if [ -n "$(git -C "$source_root" status --porcelain --untracked-files=normal)" ]; then
  echo 'Checkout must match the reviewed commit.' >&2; exit 2
fi
[ -d /var/lib/astral-crypto ] || { echo 'PAPER install missing; run prepare-crypto.sh first.' >&2; exit 2; }
docker build --pull -f "$source_root/deploy/ncloud/Dockerfile" -t astral-crypto:reviewed "$source_root"
# Each rebuild leaves BuildKit cache behind (it filled the 10 GB disk to 93% once).
docker builder prune -af >/dev/null 2>&1 || true
docker image prune -f >/dev/null 2>&1 || true
install -m 0644 "$source_root/deploy/ncloud/crypto/astral-crypto-paper.service" /etc/systemd/system/astral-crypto-paper.service
systemctl daemon-reload
# Restart every running worker; one failure must not leave the others on the
# old image. Planned restarts clear the crash-loop counter first, and a failed
# start (e.g. container name still being removed) is retried once.
failed=0
for unit in astral-crypto-paper astral-crypto-paper-tsmom30 astral-crypto-paper-dynamic astral-crypto-paper-smallcap astral-crypto-testnet; do
  systemctl is-enabled --quiet "$unit" 2>/dev/null || continue
  systemctl reset-failed "$unit" 2>/dev/null || true
  if ! systemctl restart "$unit"; then
    sleep 10
    systemctl reset-failed "$unit" 2>/dev/null || true
    systemctl start "$unit" || { echo "RESTART FAILED: $unit" >&2; failed=1; }
  fi
done
[ "$failed" -eq 0 ] || exit 1
echo "Image rebuilt from $(git -C "$source_root" rev-parse --short HEAD)."
