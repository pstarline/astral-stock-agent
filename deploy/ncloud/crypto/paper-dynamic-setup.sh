#!/bin/bash
# One-time install of the third PAPER account (dynamic universe from weekly discovery),
# then refresh the watchdog, weekly report and backup units to include it (read-only).
set -eu
umask 077
[ "$(id -u)" -eq 0 ] || { echo 'Run with sudo.' >&2; exit 2; }
source_root=$(cd -- "$(dirname -- "$0")/../../.." && pwd -P)
root=/var/lib/astral-crypto-dynamic
cfg=/etc/astral-crypto/paper-dynamic-config.json
unit=/etc/systemd/system/astral-crypto-paper-dynamic.service
for target in "$root" "$cfg" "$unit"; do
  if [ -e "$target" ]; then echo 'Dynamic account already set up; do not re-initialize.' >&2; exit 2; fi
done
for need in /etc/astral-crypto/crypto.env /var/lib/astral-crypto-discovery; do
  [ -e "$need" ] || { echo "Missing $need; install the PAPER worker and discovery first." >&2; exit 2; }
done
install -m 0644 "$source_root/examples/crypto-paper-dynamic-config.json" "$cfg"
install -d -m 0700 -o 10001 -g 10001 "$root"
docker run --rm --pull=never --network=none --read-only --cap-drop=ALL \
  --security-opt=no-new-privileges:true --user=10001:10001 \
  --mount=type=bind,src="$cfg",dst="$cfg",readonly --mount=type=bind,src="$root",dst="$root" \
  astral-crypto:reviewed python -m astral_stock_agent.crypto.worker init --storage-root "$root" --config-file "$cfg"
install -m 0644 "$source_root/deploy/ncloud/crypto/astral-crypto-paper-dynamic.service" "$unit"
for extra in astral-crypto-watchdog.service astral-crypto-weekly.service astral-crypto-backup.service; do
  if [ -e "/etc/systemd/system/$extra" ]; then
    install -m 0644 "$source_root/deploy/ncloud/crypto/$extra" /etc/systemd/system/
  fi
done
systemctl daemon-reload
echo 'Prepared. Start with: systemctl enable --now astral-crypto-paper-dynamic'
