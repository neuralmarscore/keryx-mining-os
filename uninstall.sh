#!/usr/bin/env bash
# Removes Keryx Mining OS stage 1 again. The NVIDIA driver and the downloaded AI models are kept unless you add --all.
set -u
[ "$(id -u)" = 0 ] || { echo "Please run with sudo:  sudo bash uninstall.sh"; exit 1; }
systemctl disable --now keryx-miner.service keryx-sentinel.service keryx-control.service keryx-update.timer 2>/dev/null
rm -f /etc/systemd/system/keryx-{miner,sentinel,update,control}.service /etc/systemd/system/keryx-update.timer /etc/logrotate.d/keryx
rm -f /usr/local/bin/keryx-update /usr/local/bin/keryx-setup
systemctl daemon-reload
rm -rf /opt/keryx /etc/keryx
if [ "${1:-}" = "--all" ]; then
  rm -rf /var/lib/keryx
  userdel keryx 2>/dev/null
  echo "Removed everything, including AI models and Sentinel history."
else
  echo "Removed. AI models and Sentinel history are still in /var/lib/keryx (delete with: sudo bash uninstall.sh --all)."
fi
