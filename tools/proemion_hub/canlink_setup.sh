#!/bin/bash
# Joins this Linux computer's vcan0 to a proemion_hub.py hub, for good:
#  - vcan0 is a virtual CAN bus (classic CAN), created on every boot
#  - proemion_client.py runs as a service, connects vcan0 to the hub and
#    reconnects by itself
# Programs using vcan0 here then share one bus with the hub's other nodes.
#
# Run once:   sudo ./canlink_setup.sh <hub address>[:port]
#   VirtualBox host-only network: sudo ./canlink_setup.sh 192.168.56.1
#   VirtualBox NAT network:       sudo ./canlink_setup.sh 10.0.2.2
# Undo:       sudo ./canlink_setup.sh --remove
#
# can_env_setup.sh does the opposite: it makes a USB-CAN adapter vcan0.
# This script moves its files aside (*.disabled-by-canlink), as both cannot
# own vcan0. Running can_env_setup.sh again after --remove switches back.
set -e

SERVICE=proemion-client
INSTALL_DIR=/usr/local/lib/proemion-canlink
NETDEV=/etc/systemd/network/80-vcan0.netdev
NETWORK=/etc/systemd/network/80-vcan0.network
UNIT=/etc/systemd/system/$SERVICE.service
CAN_ENV_FILES="/etc/modprobe.d/blacklist-vcan.conf /etc/udev/rules.d/70-can-vcan0.rules $NETWORK"
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

if [ "$(id -u)" -ne 0 ]; then
    echo "Run it with sudo: sudo $0 $*" >&2
    exit 1
fi

if [ "$1" = "--remove" ]; then
    systemctl disable --now $SERVICE 2>/dev/null || true
    rm -f "$UNIT" "$NETDEV" "$NETWORK"
    rm -rf "$INSTALL_DIR"
    for f in $CAN_ENV_FILES; do
        if [ -f "$f.disabled-by-canlink" ]; then
            mv "$f.disabled-by-canlink" "$f"
            echo "Restored $f"
        fi
    done
    systemctl daemon-reload
    udevadm control --reload
    networkctl reload 2>/dev/null || true
    ip link del vcan0 2>/dev/null || true
    echo "Removed. vcan0 and the hub client are gone."
    exit 0
fi

if [ -z "$1" ]; then
    echo "Usage: sudo $0 <hub address>[:port]   or   sudo $0 --remove" >&2
    echo "  VirtualBox host-only network: 192.168.56.1, NAT network: 10.0.2.2" >&2
    exit 1
fi
HUB="$1"

if [ ! -f "$SCRIPT_DIR/proemion_client.py" ]; then
    echo "proemion_client.py must be next to this script, in $SCRIPT_DIR" >&2
    exit 1
fi
if ! command -v python3 >/dev/null; then
    echo "python3 is needed: sudo apt install python3" >&2
    exit 1
fi

# 1) Move can_env_setup.sh's files aside: they blacklist vcan and give vcan0 to a USB adapter
for f in $CAN_ENV_FILES; do
    if [ -f "$f" ] && ! grep -q "canlink_setup.sh" "$f"; then
        mv "$f" "$f.disabled-by-canlink"
        echo "Moved aside: $f"
    fi
done
udevadm control --reload

# 2) vcan0, created by systemd-networkd on every boot. MTU 16 allows classic CAN frames only,
#    as the hub carries no CAN FD.
mkdir -p /etc/systemd/network
cat > "$NETDEV" <<'EOF'
# Written by canlink_setup.sh
[NetDev]
Name=vcan0
Kind=vcan
MTUBytes=16
EOF
cat > "$NETWORK" <<'EOF'
# Written by canlink_setup.sh
[Match]
Name=vcan0

[Link]
RequiredForOnline=no
EOF
modprobe vcan
systemctl enable --now systemd-networkd
# A USB adapter that can_env_setup.sh named vcan0 gets its usual name back, so the virtual vcan0 can be made
if ip link show vcan0 >/dev/null 2>&1 && ! ip -details link show vcan0 | grep -q "^ *vcan "; then
    ip link set vcan0 down
    ip link set vcan0 name can0
    echo "Renamed the CAN adapter that was vcan0 to can0"
fi
networkctl reload
for _ in 1 2 3 4 5; do
    ip link show vcan0 >/dev/null 2>&1 && break
    sleep 1
done
if ! ip link show vcan0 >/dev/null 2>&1; then
    # systemd-networkd did not create it, so create it now; it is created again on boot
    ip link add dev vcan0 type vcan
    ip link set vcan0 mtu 16
fi
ip link set vcan0 up

# 3) The hub client, as a service that starts on boot and restarts if it stops
# install sets the mode: files on a VirtualBox shared folder are often 0770, which the service user cannot read
install -d -m 0755 "$INSTALL_DIR"
install -m 0644 "$SCRIPT_DIR/proemion_client.py" "$INSTALL_DIR/proemion_client.py"
cat > "$UNIT" <<EOF
# Written by canlink_setup.sh
[Unit]
Description=Join vcan0 to the Proemion CANlink hub at $HUB
Wants=network-online.target
After=network-online.target systemd-networkd.service sys-subsystem-net-devices-vcan0.device
Requires=sys-subsystem-net-devices-vcan0.device

[Service]
ExecStart=/usr/bin/python3 $INSTALL_DIR/proemion_client.py $HUB --can vcan0 --stats 60
Restart=always
RestartSec=2
# Opening a CAN socket needs no privileges
DynamicUser=yes

[Install]
WantedBy=multi-user.target
EOF
systemctl daemon-reload
systemctl enable $SERVICE >/dev/null
systemctl restart $SERVICE

sleep 3
echo
ip -details link show vcan0 | head -3
echo
if ! systemctl is-active --quiet $SERVICE; then
    echo "The hub client did not start. Its last messages:" >&2
    journalctl -u $SERVICE -n 15 --no-pager -o cat >&2
    exit 1
fi
journalctl -u $SERVICE -n 5 --no-pager -o cat
echo
echo "Done. vcan0 is joined to the hub at $HUB."
echo "  Log:     journalctl -u $SERVICE -f"
echo "  Restart: sudo systemctl restart $SERVICE"
echo "  Undo:    sudo $0 --remove"
