#!/bin/bash
# One-time install of the second PAPER account (tsmom30 comparison), then
# refresh the watchdog unit so it also watches this account (read-only).
set -eu
umask 077
[ "$(id -u)" -eq 0 ] || { echo 'Run with sudo.' >&2; exit 2; }
source_root=$(cd -- "$(dirname -- "$0")/../../.." && pwd -P)
root=/var/lib/astral-crypto-tsmom30
cfg=/etc/astral-crypto/paper-tsmom30-config.json
unit=/etc/systemd/system/astral-crypto-paper-tsmom30.service
for target in "$root" "$cfg" "$unit"; do
  if [ -e "$target" ]; then echo 'tsmom30 account already set up; do not re-initialize.' >&2; exit 2; fi
done
[ -f /etc/astral-crypto/crypto.env ] || { echo 'Install the main PAPER worker first.' >&2; exit 2; }
install -m 0644 "$source_root/examples/crypto-paper-tsmom30-config.json" "$cfg"
install -d -m 0700 -o 10001 -g 10001 "$root"
docker run --rm --pull=never --network=none --read-only --cap-drop=ALL \
  --security-opt=no-new-privileges:true --user=10001:10001 \
  --mount=type=bind,src="$cfg",dst="$cfg",readonly --mount=type=bind,src="$root",dst="$root" \
  astral-crypto:reviewed python -m astral_stock_agent.crypto.worker init --storage-root "$root" --config-file "$cfg"
install -m 0644 "$source_root/deploy/ncloud/crypto/astral-crypto-paper-tsmom30.service" "$unit"
if [ -e /etc/systemd/system/astral-crypto-watchdog.service ]; then
  install -m 0644 "$source_root/deploy/ncloud/crypto/astral-crypto-watchdog.service" /etc/systemd/system/
fi
systemctl daemon-reload
echo 'Prepared. Start with: systemctl enable --now astral-crypto-paper-tsmom30'
