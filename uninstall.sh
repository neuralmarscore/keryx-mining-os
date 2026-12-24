#!/usr/bin/env bash
# Removes Keryx Mining OS stage 1 again. The downloaded AI models, the history of Sentinel and the two system users are kept unless
# you add --all. The NVIDIA driver always stays.
set -u
[ "$(id -u)" = 0 ] || { echo "Please run with sudo:  sudo bash uninstall.sh"; exit 1; }
R="${KERYX_ROOT:-}"            # only set by the tests, to run everything inside a temp folder
# everything that install.sh puts there. By name: a keryx-node.service, for example, belongs to the owner of this PC
UNITS="keryx-update.timer keryx-node-update.timer keryx-update.service keryx-node-update.service keryx-control.service keryx-miner.service
       keryx-sentinel.service keryx-web.service keryx-console.service keryx-firstboot.service"
systemctl stop keryx-miner.service 2>/dev/null         # it still writes to the folder that is saved now
STATE="$R/var/lib/keryx/miner-state"; KEEP=
if [ "${1:-}" = "--all" ] && [ -n "$(ls -A "$STATE" 2>/dev/null)" ]; then
  # solo mining: rewards can still be locked to this key, and nobody can make it again. So it is never just deleted.
  KEEP="$R/root/keryx-escrow-$(date +%Y%m%d-%H%M%S)"
  if ! { mkdir -p "$R/root" && mkdir -m 700 "$KEEP" && cp -a "$STATE/." "$KEEP/" && chmod 700 "$KEEP" && diff -r "$STATE" "$KEEP" >/dev/null; }; then
    echo "Stopped, nothing was removed: the escrow key in $STATE could not be saved to $KEEP."
    echo "Save that folder yourself first. The miner is stopped, start it again with: sudo systemctl start keryx-miner"
    exit 1
  fi
fi
for u in $UNITS; do                                    # one by one: not every PC has all of them
  systemctl disable --now "$u" 2>/dev/null
  rm -f "$R/etc/systemd/system/$u"
done
rm -f "$R/etc/logrotate.d/keryx" "$R"/run/keryx-{setup,update}.lock
rm -f "$R"/usr/local/bin/keryx-{update,setup,control}
systemctl daemon-reload
rm -rf "$R/opt/keryx" "$R/etc/keryx"
if [ "${1:-}" = "--all" ]; then
  # AI models on their own disk (keryx-data-disk): empty it, then take it out of the system. The formatted disk itself stays.
  MODELS="$R/var/lib/keryx/models"
  if mountpoint -q "$MODELS"; then
    find "$MODELS" -xdev -mindepth 1 -delete
    umount "$MODELS" || echo "The disk of the AI models is still in use. It is gone from $MODELS after the next restart."
  fi
  if [ -f "$R/etc/fstab" ]; then sed -i '\#[[:space:]]/var/lib/keryx/models[[:space:]]#d' "$R/etc/fstab"; fi
  rm -rf --one-file-system "$R/var/lib/keryx"
  for u in keryx-dash keryx; do                        # in this order: the group keryx stays as long as keryx-dash is in it
    getent passwd "$u" >/dev/null || continue
    userdel "$u" 2>/dev/null || echo "The system user $u could not be removed. Restart this PC, then: sudo userdel $u"
  done
  echo "Removed everything, including AI models and Sentinel history."
  if [ -n "$KEEP" ]; then
    echo "KEPT: the escrow key and state for solo mining, in $KEEP"
    echo "  You need them to claim solo rewards that are still locked. Copy the folder to a safe place, and never share it."
  fi
else
  echo "Removed. AI models, Sentinel history and the escrow key (solo rewards) are still in /var/lib/keryx."
  echo "Delete them with: sudo bash uninstall.sh --all   (the escrow key is then kept in /root)"
fi
