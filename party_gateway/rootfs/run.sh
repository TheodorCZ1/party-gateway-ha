#!/bin/sh
# Start dbus + avahi (mDNS pro shairport-sync) a pak orchestrátor.
set -e

opt() { python3 -c "import json,sys; print(json.load(open('/data/options.json')).get(sys.argv[1], '') or '')" "$1"; }
IFACE=$(opt interface)
IFACE=${IFACE:-end0}
IP4=$(ip -4 addr show dev "$IFACE" 2>/dev/null | awk '/inet /{print $2}' | cut -d/ -f1 | head -n1)
echo "síť: rozhraní $IFACE, IPv4 ${IP4:-neznámá}"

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
# Adresy (A/AAAA + zpětné PTR) už v síti ohlašuje HA OS. Kdyby je ohlašoval i avahi,
# zpětné záznamy se pohádají a avahi se donekonečna přejmenovává (party-gateway-2, -3…).
publish-hinfo=no
publish-workstation=no
publish-addresses=no
publish-aaaa-on-ipv4=no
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

# Služba musí odkazovat na jméno, které v síti ohlašuje HA OS (jinak ji telefon nepřeloží na IP).
HOSTNAME_MDNS=$(opt mdns_host_name)
if [ -z "$HOSTNAME_MDNS" ] && [ -n "$IP4" ]; then
  HOSTNAME_MDNS=$(timeout 10 avahi-resolve-address "$IP4" 2>/dev/null | awk '{print $2}' | head -n1 | sed 's/\.local\.\{0,1\}$//')
fi
HOSTNAME_MDNS=${HOSTNAME_MDNS:-homeassistant}
avahi-set-host-name "$HOSTNAME_MDNS" || echo "avahi: jméno $HOSTNAME_MDNS nešlo nastavit"
RESOLVED=$(timeout 10 avahi-resolve-host-name -4 "$HOSTNAME_MDNS.local" 2>/dev/null | awk '{print $2}')
echo "avahi: služby odkazují na $HOSTNAME_MDNS.local → ${RESOLVED:-NEPŘELOŽENO}"

exec python3 -u /app/gateway.py
