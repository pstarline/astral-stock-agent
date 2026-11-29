#!/bin/bash
# Binance spot TESTNET operator commands (virtual funds only):
#   sudo deploy/ncloud/crypto/testnet.sh setup        # one-time: dir, env file, ledger
#   sudo deploy/ncloud/crypto/testnet.sh check        # keys, balances, clock skew
#   sudo deploy/ncloud/crypto/testnet.sh smoke        # buy+sell ~20 USDT of BTCUSDT
#   sudo deploy/ncloud/crypto/testnet.sh limit-smoke  # resting limit buy -> cancel
#   sudo deploy/ncloud/crypto/testnet.sh reconcile    # resolve unknown orders
#   sudo deploy/ncloud/crypto/testnet.sh worker-setup # one-time: daily TESTNET worker
set -eu
umask 077
[ "$(id -u)" -eq 0 ] || { echo 'Run with sudo.' >&2; exit 2; }
cmd=${1:-}
source_root=$(cd -- "$(dirname -- "$0")/../../.." && pwd -P)
root=/var/lib/astral-crypto-testnet
env=/etc/astral-crypto/testnet.env
if [ "$cmd" = worker-setup ]; then
  wroot=/var/lib/astral-crypto-tn
  for target in "$wroot" /etc/astral-crypto/testnet-config.json /etc/systemd/system/astral-crypto-testnet.service; do
    if [ -e "$target" ]; then echo 'Testnet worker already set up; do not re-initialize.' >&2; exit 2; fi
  done
  [ -f "$env" ] || { echo 'Run testnet.sh setup and check first.' >&2; exit 2; }
  install -m 0644 "$source_root/examples/crypto-testnet-config.json" /etc/astral-crypto/testnet-config.json
  install -d -m 0700 -o 10001 -g 10001 "$wroot"
  docker run --rm --pull=never --network=none --read-only --cap-drop=ALL \
    --security-opt=no-new-privileges:true --user=10001:10001 --env-file="$env" \
    -e CRYPTO_TESTNET_STORAGE_ROOT="$wroot" -e CRYPTO_TESTNET_CONFIG_FILE=/etc/astral-crypto/testnet-config.json \
    --mount=type=bind,src=/etc/astral-crypto/testnet-config.json,dst=/etc/astral-crypto/testnet-config.json,readonly \
    --mount=type=bind,src="$wroot",dst="$wroot" \
    astral-crypto:reviewed python -m astral_stock_agent.crypto.worker init --testnet
  install -m 0644 "$source_root/deploy/ncloud/crypto/astral-crypto-testnet.service" /etc/systemd/system/
  systemctl daemon-reload
  echo 'Prepared. Start with: systemctl enable --now astral-crypto-testnet'
  exit 0
elif [ "$cmd" = setup ]; then
  if [ -e "$root" ] || [ -e "$env" ]; then echo 'Testnet already set up; do not re-initialize.' >&2; exit 2; fi
  install -m 0600 "$source_root/deploy/ncloud/crypto/testnet.env.example" "$env"
  install -d -m 0700 -o 10001 -g 10001 "$root"
  set -- init
elif [ "$cmd" = smoke ]; then
  set -- smoke --symbol BTCUSDT --quote 20 --confirm-testnet
elif [ "$cmd" = limit-smoke ]; then
  set -- limit-smoke --symbol BTCUSDT --quote 20 --confirm-testnet
elif [ "$cmd" = check ] || [ "$cmd" = reconcile ]; then
  set -- "$cmd"
else
  echo 'usage: testnet.sh setup|check|smoke|limit-smoke|reconcile|worker-setup' >&2; exit 2
fi
docker run --rm --pull=never --read-only --cap-drop=ALL --security-opt=no-new-privileges:true \
  --user=10001:10001 --memory=128m --tmpfs=/tmp:rw,noexec,nosuid,size=8m --env-file="$env" \
  --mount=type=bind,src="$root",dst=/var/lib/astral-crypto-testnet \
  astral-crypto:reviewed python -m astral_stock_agent.crypto.testnet_cli "$@"
