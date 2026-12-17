#!/bin/sh
# Start dbus + avahi (mDNS pro shairport-sync) a pak orchestrátor.
set -e

IFACE=$(python3 -c 'import json; print(json.load(open("/data/options.json")).get("interface", "end0"))')

mkdir -p /run/dbus /var/run/avahi-daemon /var/lib/dbus
rm -f /run/dbus/dbus.pid /run/dbus/pid /var/run/avahi-daemon/pid
dbus-uuidgen --ensure=/etc/machine-id 2>/dev/null || true
cp -f /etc/machine-id /var/lib/dbus/machine-id 2>/dev/null || true
dbus-daemon --system --nopidfile --fork
echo "dbus: spuštěn"

cat > /etc/avahi/avahi-daemon.conf <<EOF
[server]
host-name=party-gateway
use-ipv4=yes
use-ipv6=no
allow-interfaces=${IFACE}
ratelimit-interval-usec=1000000
ratelimit-burst=1000

[wide-area]
enable-wide-area=no

[publish]
publish-hinfo=no
publish-workstation=no
publish-addresses=yes
publish-domain=yes

[reflector]
enable-reflector=no
EOF

# avahi na popředí, aby jeho hlášky byly v logu aplikace
avahi-daemon --no-drop-root --no-chroot --no-rlimits &
i=0
until avahi-daemon --check 2>/dev/null; do
  i=$((i + 1))
  if [ "$i" -ge 30 ]; then echo "avahi: NENABĚHL do 15 s"; break; fi
  sleep 0.5
done

exec python3 -u /app/gateway.py
