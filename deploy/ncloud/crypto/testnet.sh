#!/bin/bash
# Binance spot TESTNET operator commands (virtual funds only):
#   sudo deploy/ncloud/crypto/testnet.sh setup        # one-time: dir, env file, ledger
#   sudo deploy/ncloud/crypto/testnet.sh check        # keys, balances, clock skew
#   sudo deploy/ncloud/crypto/testnet.sh smoke        # buy+sell ~20 USDT of BTCUSDT
#   sudo deploy/ncloud/crypto/testnet.sh reconcile    # resolve unknown orders
set -eu
umask 077
[ "$(id -u)" -eq 0 ] || { echo 'Run with sudo.' >&2; exit 2; }
cmd=${1:-}
source_root=$(cd -- "$(dirname -- "$0")/../../.." && pwd -P)
root=/var/lib/astral-crypto-testnet
env=/etc/astral-crypto/testnet.env
if [ "$cmd" = setup ]; then
  if [ -e "$root" ] || [ -e "$env" ]; then echo 'Testnet already set up; do not re-initialize.' >&2; exit 2; fi
  install -m 0600 "$source_root/deploy/ncloud/crypto/testnet.env.example" "$env"
  install -d -m 0700 -o 10001 -g 10001 "$root"
  set -- init
elif [ "$cmd" = smoke ]; then
  set -- smoke --symbol BTCUSDT --quote 20 --confirm-testnet
elif [ "$cmd" = check ] || [ "$cmd" = reconcile ]; then
  set -- "$cmd"
else
  echo 'usage: testnet.sh setup|check|smoke|reconcile' >&2; exit 2
fi
docker run --rm --pull=never --read-only --cap-drop=ALL --security-opt=no-new-privileges:true \
  --user=10001:10001 --memory=128m --tmpfs=/tmp:rw,noexec,nosuid,size=8m --env-file="$env" \
  --mount=type=bind,src="$root",dst=/var/lib/astral-crypto-testnet \
  astral-crypto:reviewed python -m astral_stock_agent.crypto.testnet_cli "$@"
