#!/usr/bin/env bash
# Keryx Mining OS - stage 1 installer for a plain Ubuntu 22.04 / 24.04 (server or desktop).
# Sets up: NVIDIA driver check, the Keryx miner (from its official GitHub release, checksum-verified),
# Node Sentinel as a dashboard for your phone/PC, and automatic updates with rollback.
#
#   sudo bash install.sh
#
# Nothing here touches your wallet keys. Everything is removed again with: sudo bash uninstall.sh
set -euo pipefail

SRC="$(cd "$(dirname "$0")" && pwd)"
G=$'\033[92m'; B=$'\033[1m'; R=$'\033[0m'
say() { echo "${G}==>${R} ${B}$*${R}"; }

[ "$(id -u)" = 0 ] || { echo "Please run with sudo:  sudo bash install.sh"; exit 1; }
[ "$(uname -m)" = x86_64 ] || { echo "Only x86_64 is supported."; exit 1; }

# sudo bash install.sh --node: for a PC that only runs the Keryx node. Installs nothing but the automatic node update.
if [ "${1:-}" = "--node" ]; then
  python3 -c 'import sys; sys.exit(sys.version_info < (3, 10))' 2>/dev/null || { echo "Python 3.10 or newer is needed."; exit 1; }
  install -d -m 755 -o root -g root /opt/keryx /opt/keryx/bin /var/lib/keryx
  install -m 644 "$SRC/bin/keryxos.py" "$SRC/bin/miner-profile.json" /opt/keryx/bin/
  install -m 755 "$SRC/bin/keryx-update" /opt/keryx/bin/
  ln -sf /opt/keryx/bin/keryx-update /usr/local/bin/keryx-update
  install -m 644 "$SRC"/systemd/keryx-node-update.* /etc/systemd/system/
  systemctl daemon-reload
  say "Looking for the node and a newer version"
  ok=1; /opt/keryx/bin/keryx-update node || ok=0
  systemctl enable --now keryx-node-update.timer >/dev/null
  if [ "$ok" = 1 ]; then
    echo "Done. A new node version is now installed within about 6 hours after it is published, if the node runs then."
  else
    echo "The node could NOT be updated, see above. It is tried again every 6 hours, but look after the reason first."
  fi
  echo "  Now:     sudo keryx-update node"
  echo "  Remove:  sudo bash uninstall.sh"
  exit 0
fi
. /etc/os-release 2>/dev/null || true
if [ "${ID:-}" != "ubuntu" ]; then
  echo "This installer is made for Ubuntu 22.04 or 24.04 (found: ${PRETTY_NAME:-unknown})."
  read -r -p "Continue anyway? [y/N] " a; [[ "$a" =~ ^[Yy] ]] || exit 1
fi

echo
echo "${G}${B}KERYX MINING OS${R}  stage 1 installer · powered by Node Sentinel"
echo

say "Installing system packages"
export DEBIAN_FRONTEND=noninteractive
apt-get update -qq
apt-get install -y -qq python3 python3-venv python3-pip curl ca-certificates qrencode logrotate ubuntu-drivers-common >/dev/null

say "Checking the NVIDIA driver"
if ! command -v nvidia-smi >/dev/null 2>&1 || ! nvidia-smi >/dev/null 2>&1; then
  echo "No working NVIDIA driver found."
  ubuntu-drivers devices 2>/dev/null | grep -E "driver|model" || true
  read -r -p "Install the recommended NVIDIA driver now? A reboot is needed afterwards. [Y/n] " a
  if [[ ! "$a" =~ ^[Nn] ]]; then
    ubuntu-drivers install || true
    echo
    # it reports success even if nothing could be downloaded, so look at what is really there
    if dpkg-query -W -f '${Package} ${db:Status-Status}\n' 'nvidia-driver-*' 2>/dev/null | grep -q ' installed$'; then
      echo "Driver installed. Please reboot and run this installer again:  sudo reboot"
      exit 0
    fi
    echo "The driver could NOT be installed, see above. Check the network and run this installer again."
    exit 1
  fi
  echo "Continuing without a driver. The miner will not start until one is installed."
else
  nvidia-smi --query-gpu=index,name,driver_version,memory.total --format=csv,noheader | sed 's/^/  GPU /'
fi

say "Creating the keryx user and folders"
id keryx >/dev/null 2>&1 || useradd --system --home-dir /var/lib/keryx --shell /usr/sbin/nologin keryx
for g in video render; do getent group "$g" >/dev/null && usermod -aG "$g" keryx; done
install -d -m 755 /opt/keryx /opt/keryx/bin /opt/keryx/miner /opt/keryx/sentinel /etc/keryx
# the folder itself and the logs belong to root, else the miner could make root write to other files through links
install -d -m 755 -o root -g root /var/lib/keryx /var/lib/keryx/logs
install -d -m 755 -o keryx -g keryx /var/lib/keryx/models /var/lib/keryx/sentinel
install -m 644 "$SRC/bin/keryxos.py" "$SRC/bin/keryx-web-assets.json" "$SRC/bin/miner-profile.json" /opt/keryx/bin/
[ -f "$SRC/bin/release-signing.pub" ] && install -m 644 "$SRC/bin/release-signing.pub" /opt/keryx/bin/
for f in keryx-update keryx-setup keryx-miner-run keryx-control keryx-sentinel-run; do install -m 755 "$SRC/bin/$f" /opt/keryx/bin/; done
for f in keryx-update keryx-setup keryx-control; do ln -sf "/opt/keryx/bin/$f" "/usr/local/bin/$f"; done
install -m 644 "$SRC"/systemd/*.service "$SRC"/systemd/*.timer /etc/systemd/system/
install -m 644 "$SRC/systemd/keryx-logrotate" /etc/logrotate.d/keryx
systemctl daemon-reload
/opt/keryx/bin/keryx-update migrate >/dev/null
touch /var/lib/keryx/logs/keryx-miner.log

say "Setup wizard"
/opt/keryx/bin/keryx-setup
chgrp keryx /etc/keryx/rig.json && chmod 640 /etc/keryx/rig.json

say "Installing the miner (official release, checksum verified)"
/opt/keryx/bin/keryx-update install || echo "  Miner install did not finish, see above. Retry later with: sudo keryx-update install"

say "Installing Node Sentinel"
/opt/keryx/bin/keryx-update sentinel || echo "  Sentinel install did not finish. Retry later with: sudo keryx-update sentinel"
chown -R keryx:keryx /var/lib/keryx/models; /opt/keryx/bin/keryx-update migrate >/dev/null

say "Starting services"
systemctl enable --now keryx-sentinel.service keryx-update.timer >/dev/null
systemctl enable keryx-miner.service >/dev/null
systemctl is-active --quiet keryx-miner || systemctl start keryx-miner || true

IP=$(python3 -c 'import socket;s=socket.socket(socket.AF_INET,socket.SOCK_DGRAM);s.connect(("10.255.255.255",1));print(s.getsockname()[0])' 2>/dev/null || hostname -I | awk '{print $1}')
URL="http://${IP}:8501"; [ -f /opt/keryx/sentinel/app/sentinel/lan_https.py ] && URL="https://${IP}:8443"
echo
echo "${G}${B}Done!${R} Open Node Sentinel on your phone or any PC in your home network:"
echo
qrencode -t ansiutf8 "$URL" 2>/dev/null || true
echo "  ${G}${B}${URL}${R}"
echo
echo "  First start downloads the AI model (several GB), shares follow after that."
echo "  Miner log:        tail -f /var/lib/keryx/logs/keryx-miner.log"
echo "  Status/updates:   keryx-update status   ·   sudo keryx-update install   ·   sudo keryx-update rollback"
echo "  Change settings:  sudo keryx-setup && sudo systemctl restart keryx-miner"
echo "  If you use a firewall (ufw), allow the dashboard:  sudo ufw allow from 192.168.0.0/16 to any port 8443"
echo "  Farm control from Sentinel on your PC (port 4443): pairing code with  sudo keryx-control code"
