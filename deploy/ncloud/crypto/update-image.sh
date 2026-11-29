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
install -m 0644 "$source_root/deploy/ncloud/crypto/astral-crypto-paper.service" /etc/systemd/system/astral-crypto-paper.service
systemctl daemon-reload
for unit in astral-crypto-paper astral-crypto-paper-tsmom30 astral-crypto-testnet; do
  if systemctl is-active --quiet "$unit"; then systemctl restart "$unit"; fi
done
echo "Image rebuilt from $(git -C "$source_root" rev-parse --short HEAD)."
