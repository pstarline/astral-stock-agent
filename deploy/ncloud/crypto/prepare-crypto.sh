#!/bin/bash
# One-time install of the separate Binance spot PAPER worker on the existing host.
# Does not touch /var/lib/astral, /etc/astral-paper or the astral-paper service.
set -eu
umask 077
if [ "$(id -u)" -ne 0 ]; then
  echo 'Run with sudo.' >&2
  exit 2
fi
for program in docker git flock install systemctl; do
  command -v "$program" >/dev/null
done
exec 9>/run/astral-crypto-prepare.lock
flock -n 9
source_root=$(cd -- "$(dirname -- "$0")/../../.." && pwd -P)
if [ -n "$(git -C "$source_root" status --porcelain --untracked-files=normal)" ]; then
  echo 'Checkout must match the reviewed commit before installation.' >&2
  exit 2
fi
for target in /var/lib/astral-crypto /etc/astral-crypto /etc/systemd/system/astral-crypto-paper.service; do
  if [ -e "$target" ] || [ -L "$target" ]; then
    echo 'Existing crypto installation detected; reconcile instead of re-initializing.' >&2
    exit 2
  fi
done
docker info >/dev/null
docker build --pull -f "$source_root/deploy/ncloud/Dockerfile" -t astral-crypto:reviewed "$source_root"
install -d -m 0700 /etc/astral-crypto
install -m 0644 "$source_root/examples/crypto-paper-config.json" /etc/astral-crypto/config.json
install -m 0600 "$source_root/deploy/ncloud/crypto/crypto.env.example" /etc/astral-crypto/crypto.env
install -d -m 0700 -o 10001 -g 10001 /var/lib/astral-crypto
docker run --rm --pull=never --network=none --read-only --cap-drop=ALL \
  --security-opt=no-new-privileges:true --user=10001:10001 \
  -e CRYPTO_STORAGE_ROOT=/var/lib/astral-crypto -e CRYPTO_CONFIG_FILE=/etc/astral-crypto/config.json \
  --mount=type=bind,src=/etc/astral-crypto/config.json,dst=/etc/astral-crypto/config.json,readonly \
  --mount=type=bind,src=/var/lib/astral-crypto,dst=/var/lib/astral-crypto \
  astral-crypto:reviewed python -m astral_stock_agent.crypto.worker init
install -m 0644 "$source_root/deploy/ncloud/crypto/astral-crypto-paper.service" /etc/systemd/system/astral-crypto-paper.service
systemctl daemon-reload
echo 'Prepared only. Edit /etc/astral-crypto/crypto.env, then enable the service explicitly.'
