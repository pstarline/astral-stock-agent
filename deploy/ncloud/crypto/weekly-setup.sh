#!/bin/bash
# One-time install of the weekly performance report (Mondays 09:20 KST).
set -eu
umask 077
[ "$(id -u)" -eq 0 ] || { echo 'Run with sudo.' >&2; exit 2; }
source_root=$(cd -- "$(dirname -- "$0")/../../.." && pwd -P)
state=/var/lib/astral-crypto-weekly
for target in "$state" /etc/systemd/system/astral-crypto-weekly.service /etc/systemd/system/astral-crypto-weekly.timer; do
  if [ -e "$target" ]; then echo 'Weekly report already installed; do not re-initialize.' >&2; exit 2; fi
done
for need in /var/lib/astral-crypto /var/lib/astral-crypto-tsmom30 /var/lib/astral-crypto-tn /etc/astral-crypto/crypto.env; do
  [ -e "$need" ] || { echo "Missing $need; install it first." >&2; exit 2; }
done
install -d -m 0700 -o 10001 -g 10001 "$state"
docker run --rm --pull=never --network=none --read-only --cap-drop=ALL \
  --security-opt=no-new-privileges:true --user=10001:10001 \
  --mount=type=bind,src="$state",dst="$state" \
  astral-crypto:reviewed python -m astral_stock_agent.crypto.weekly_report --state "$state" --init
install -m 0644 "$source_root/deploy/ncloud/crypto/astral-crypto-weekly.service" /etc/systemd/system/
install -m 0644 "$source_root/deploy/ncloud/crypto/astral-crypto-weekly.timer" /etc/systemd/system/
systemctl daemon-reload
echo 'Prepared. Start with: systemctl enable --now astral-crypto-weekly.timer'
