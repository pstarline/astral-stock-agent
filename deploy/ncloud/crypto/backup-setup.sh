#!/bin/bash
# One-time install of the daily store backup (systemd timer, 10:00 KST).
set -eu
umask 077
[ "$(id -u)" -eq 0 ] || { echo 'Run with sudo.' >&2; exit 2; }
source_root=$(cd -- "$(dirname -- "$0")/../../.." && pwd -P)
dest=/var/lib/astral-crypto-backup
for target in "$dest" /etc/systemd/system/astral-crypto-backup.service /etc/systemd/system/astral-crypto-backup.timer; do
  if [ -e "$target" ]; then echo 'Backup already installed; do not re-initialize.' >&2; exit 2; fi
done
for need in /var/lib/astral-crypto /var/lib/astral-crypto-tsmom30 /var/lib/astral-crypto-tn \
            /var/lib/astral-crypto-testnet /var/lib/astral-crypto-watchdog /var/lib/astral-crypto-market \
            /var/lib/astral /etc/astral-crypto/crypto.env; do
  [ -e "$need" ] || { echo "Missing $need; install it first." >&2; exit 2; }
done
install -d -m 0700 -o 10001 -g 10001 "$dest"
docker run --rm --pull=never --network=none --read-only --cap-drop=ALL \
  --security-opt=no-new-privileges:true --user=10001:10001 \
  --mount=type=bind,src="$dest",dst=/backup \
  astral-crypto:reviewed python -m astral_stock_agent.crypto.backup --dest /backup --init
install -m 0644 "$source_root/deploy/ncloud/crypto/astral-crypto-backup.service" /etc/systemd/system/
install -m 0644 "$source_root/deploy/ncloud/crypto/astral-crypto-backup.timer" /etc/systemd/system/
systemctl daemon-reload
echo 'Prepared. Start with: systemctl enable --now astral-crypto-backup.timer'
