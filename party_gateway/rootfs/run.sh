#!/bin/sh
# Start dbus + avahi (mDNS pro shairport-sync) a pak orchestrátor.
set -e

IFACE=$(python3 -c 'import json; print(json.load(open("/data/options.json")).get("interface", "end0"))')

mkdir -p /run/dbus /var/run/avahi-daemon
rm -f /run/dbus/dbus.pid /run/dbus/pid /var/run/avahi-daemon/pid
dbus-daemon --system --nopidfile --fork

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

avahi-daemon --daemonize --no-drop-root --no-chroot --no-rlimits
sleep 1

exec python3 -u /app/gateway.py
