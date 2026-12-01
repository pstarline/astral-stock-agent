#!/bin/bash
# One-time install of the weekly pair discovery (role 4b). Public data only, no orders.
set -eu
umask 077
[ "$(id -u)" -eq 0 ] || { echo 'Run with sudo.' >&2; exit 2; }
source_root=$(cd -- "$(dirname -- "$0")/../../.." && pwd -P)
state=/var/lib/astral-crypto-discovery
for target in "$state" /etc/systemd/system/astral-crypto-discovery.service /etc/systemd/system/astral-crypto-discovery.timer; do
  if [ -e "$target" ]; then echo 'Discovery already installed; do not re-initialize.' >&2; exit 2; fi
done
[ -f /etc/astral-crypto/crypto.env ] || { echo 'Install the PAPER worker first.' >&2; exit 2; }
install -d -m 0700 -o 10001 -g 10001 "$state"
docker run --rm --pull=never --network=none --read-only --cap-drop=ALL \
  --security-opt=no-new-privileges:true --user=10001:10001 \
  --mount=type=bind,src="$state",dst="$state" \
  astral-crypto:reviewed python -m astral_stock_agent.crypto.discovery --state "$state" --init
install -m 0644 "$source_root/deploy/ncloud/crypto/astral-crypto-discovery.service" /etc/systemd/system/
install -m 0644 "$source_root/deploy/ncloud/crypto/astral-crypto-discovery.timer" /etc/systemd/system/
systemctl daemon-reload
echo 'Prepared. Start with: systemctl enable --now astral-crypto-discovery.timer'
