#!/usr/bin/env bash
# Builds the Keryx Mining OS USB image (stage 2): a small Ubuntu 24.04 system with the Keryx OS tools
# and Node Sentinel preinstalled. Not inside the image: the NVIDIA driver and the miner. Both are downloaded
# on the rig itself at first start (driver from Ubuntu's archive, miner from its official release).
#
#   sudo bash image/build-image.sh <version> [out-dir]      (run from the repository root, on Ubuntu)
#
# Node Sentinel is taken from its latest signed GitHub release (KERYX_SENTINEL_TAG=v0.27.0 picks one, KERYX_SENTINEL_DIR=<checkout> uses a local copy).
#
# Result: keryx-mining-os-<version>.img.xz and .img.xz.sha256 . Flash with balenaEtcher or Rufus.
set -euo pipefail
VER="${1:?usage: build-image.sh <version> [out-dir]}"
OUT="${2:-$PWD/dist}"
REPO="$(cd "$(dirname "$0")/.." && pwd)"
SENTINEL_REPO=neuralmarscore/keryx-node-sentinel
SUITE=noble
MIRROR="${KERYX_MIRROR:-http://archive.ubuntu.com/ubuntu}"
SIZE="${KERYX_IMAGE_SIZE:-6G}"           # fits on any 8 GB stick; the first start grows it to the full stick
WORK=$(mktemp -d /tmp/keryx-img.XXXX)
IMG="$WORK/keryx-mining-os-$VER.img"
MNT="$WORK/root"
LOOP=""; LEFI=""; LROOT=""

cleanup() {
  set +e
  for m in dev/pts dev proc sys run boot/efi; do mountpoint -q "$MNT/$m" && umount -l "$MNT/$m"; done
  mountpoint -q "$MNT" && umount -l "$MNT"
  for l in "$LEFI" "$LROOT" "$LOOP"; do [ -n "$l" ] && losetup -d "$l" 2>/dev/null; done
}
trap cleanup EXIT
[ "$(id -u)" = 0 ] || { echo "run as root"; exit 1; }
mkdir -p "$OUT" "$MNT"

echo "==> disk layout"
truncate -s "$SIZE" "$IMG"
sgdisk -Z "$IMG" >/dev/null
sgdisk -n1:2048:+1M -t1:EF02 -c1:bios \
       -n2:0:+256M  -t2:EF00 -c2:EFI \
       -n3:0:0      -t3:8300 -c3:keryx-root "$IMG" >/dev/null
LOOP=$(losetup -fP --show "$IMG")
udevadm settle 2>/dev/null || true
for i in $(seq 10); do [ -e "${LOOP}p3" ] && break; sleep 0.5; done
if [ -e "${LOOP}p3" ]; then
  EFIDEV="${LOOP}p2"; ROOTDEV="${LOOP}p3"
else                                   # containers without partition scanning: one loop device per partition
  part() { sgdisk -i "$1" "$IMG" | awk -v w="$2" '$0 ~ w {print $3}'; }
  LEFI=$(losetup -f --show -o $(( $(part 2 "First sector") * 512 )) --sizelimit $(( ($(part 2 "Last sector") - $(part 2 "First sector") + 1) * 512 )) "$IMG")
  LROOT=$(losetup -f --show -o $(( $(part 3 "First sector") * 512 )) --sizelimit $(( ($(part 3 "Last sector") - $(part 3 "First sector") + 1) * 512 )) "$IMG")
  EFIDEV="$LEFI"; ROOTDEV="$LROOT"
fi
mkfs.vfat -F32 -n KERYX-EFI "$EFIDEV" >/dev/null
mkfs.ext4 -q -L keryx-root "$ROOTDEV"
mount "$ROOTDEV" "$MNT"

echo "==> base system (Ubuntu $SUITE)"
debootstrap --variant=minbase --components=main,restricted,universe,multiverse \
  --include=systemd-sysv,ca-certificates "$SUITE" "$MNT" "$MIRROR" >/dev/null
mkdir -p "$MNT/boot/efi"   # the EFI partition is filled with mtools at the end (no vfat mount needed)
for m in dev dev/pts proc sys run; do mount --bind "/$m" "$MNT/$m"; done
cat > "$MNT/etc/apt/sources.list" <<EOF
deb $MIRROR $SUITE main restricted universe multiverse
deb $MIRROR $SUITE-updates main restricted universe multiverse
deb http://security.ubuntu.com/ubuntu $SUITE-security main restricted universe multiverse
EOF
rm -f "$MNT/etc/apt/sources.list.d/ubuntu.sources"
cp /etc/resolv.conf "$MNT/etc/resolv.conf" 2>/dev/null || echo "nameserver 1.1.1.1" > "$MNT/etc/resolv.conf"
echo keryx-rig > "$MNT/etc/hostname"
printf '127.0.0.1 localhost\n127.0.1.1 keryx-rig\n' > "$MNT/etc/hosts"
cat > "$MNT/etc/fstab" <<EOF
LABEL=keryx-root /         ext4 defaults,noatime,commit=60 0 1
LABEL=KERYX-EFI  /boot/efi vfat umask=0077,nofail          0 2
EOF

echo "==> packages"
# Firmware: only what a mining rig needs (network cards, Wi-Fi, iGPU/AMD display, CPU microcode). The full
# linux-firmware package would push the image past GitHub's 2 GB limit. This dpkg filter also holds for later updates.
cat > "$MNT/etc/dpkg/dpkg.cfg.d/keryx-firmware" <<'FW'
path-exclude=/lib/firmware/*
path-exclude=/usr/lib/firmware/*
FW
# nvidia/<version>: comes with the NVIDIA driver at the first start (GSP firmware), the open driver needs it. The
# folders with letters (nvidia/ga102 ...) are for nouveau and stay out.
for d in amdgpu i915 xe radeon rtl_nic rtlwifi rtw88 rtw89 iwlwifi intel mediatek bnx2 bnx2x tigon e100 \
         amd-ucode intel-ucode amd regulatory.db 'nvidia/[0-9]'; do
  printf 'path-include=/lib/firmware/%s*\npath-include=/usr/lib/firmware/%s*\n' "$d" "$d" >> "$MNT/etc/dpkg/dpkg.cfg.d/keryx-firmware"
done
# nouveau would take over the screen before the NVIDIA driver is installed (and fail on new cards without firmware)
mkdir -p "$MNT/etc/modprobe.d"
printf 'blacklist nouveau\noptions nouveau modeset=0\n' > "$MNT/etc/modprobe.d/keryx-no-nouveau.conf"
chroot "$MNT" /bin/bash -euo pipefail <<'EOF'
export DEBIAN_FRONTEND=noninteractive LANG=C.UTF-8
apt-get update -qq
echo "grub-pc grub-pc/install_devices_empty boolean true" | debconf-set-selections
apt-get install -y -qq --no-install-recommends \
  linux-image-generic linux-firmware intel-microcode amd64-microcode initramfs-tools \
  grub-pc-bin grub-efi-amd64-bin grub-efi-amd64-signed shim-signed grub2-common \
  systemd-resolved netplan.io udev kmod iproute2 iputils-ping openssh-server sudo less nano \
  python3 python3-venv python3-pip qrencode curl ca-certificates ubuntu-drivers-common pciutils \
  gdisk cloud-guest-utils e2fsprogs parted dosfstools logrotate unattended-upgrades \
  systemd-timesyncd console-setup kbd locales tzdata dbus >/dev/null
locale-gen en_US.UTF-8 >/dev/null
apt-get clean
EOF

echo "==> console font"
# Terminus with block characters, so the setup QR code on the rig screen is drawn as solid squares
sed -i 's/^CODESET=.*/CODESET="CyrKoi"/; s/^FONTFACE=.*/FONTFACE="Terminus"/; s/^FONTSIZE=.*/FONTSIZE="8x16"/' "$MNT/etc/default/console-setup"
chroot "$MNT" setupcon --save-only >/dev/null 2>&1 || echo "   ! console font not cached"

echo "==> network, login, updates"
cat > "$MNT/etc/netplan/01-keryx.yaml" <<'EOF'
network:
  version: 2
  ethernets:
    all-wired:
      match: {name: "e*"}
      dhcp4: true
      optional: true
EOF
chmod 600 "$MNT/etc/netplan/01-keryx.yaml"
# maintenance login on the console (Ctrl+Alt+F2): user "miner", password "keryx", must be changed at first login.
chroot "$MNT" /bin/bash -c 'useradd -m -s /bin/bash -G sudo miner && echo "miner:keryx" | chpasswd && chage -d 0 miner'
# SSH stays off until the owner turns it on (sudo systemctl enable --now ssh); never with the default password.
chroot "$MNT" systemctl disable ssh.service ssh.socket >/dev/null 2>&1 || true
cat > "$MNT/etc/apt/apt.conf.d/52keryx-unattended" <<'EOF'
Unattended-Upgrade::Allowed-Origins { "${distro_id}:${distro_codename}-security"; };
Unattended-Upgrade::Automatic-Reboot "false";
EOF
printf 'APT::Periodic::Update-Package-Lists "1";\nAPT::Periodic::Unattended-Upgrade "1";\n' > "$MNT/etc/apt/apt.conf.d/20auto-upgrades"
# keep the journal small on a USB stick
mkdir -p "$MNT/etc/systemd/journald.conf.d"; printf '[Journal]\nSystemMaxUse=100M\n' > "$MNT/etc/systemd/journald.conf.d/keryx.conf"

echo "==> Keryx OS tools and Node Sentinel"
chroot "$MNT" useradd --system --home-dir /var/lib/keryx --shell /usr/sbin/nologin keryx
chroot "$MNT" /bin/bash -c 'for g in video render; do getent group $g >/dev/null || groupadd -r $g; usermod -aG $g keryx; done'
install -d "$MNT/opt/keryx/bin" "$MNT/opt/keryx/miner" "$MNT/opt/keryx/sentinel" "$MNT/etc/keryx"
install -d -o 0 "$MNT/var/lib/keryx/models" "$MNT/var/lib/keryx/logs" "$MNT/var/lib/keryx/sentinel"
find "$REPO/bin" -maxdepth 1 -type f -exec cp {} "$MNT/opt/keryx/bin/" \;; chmod 755 "$MNT"/opt/keryx/bin/keryx-*; chmod 644 "$MNT"/opt/keryx/bin/*.py "$MNT"/opt/keryx/bin/*.json; chmod 644 "$MNT"/opt/keryx/bin/*.pub 2>/dev/null || true
# the key OS updates must be signed with; it is never replaced by an update
[ -f "$REPO/bin/release-signing.pub" ] || echo "   ! bin/release-signing.pub missing: this image will not install OS updates"
cp "$REPO/systemd/"*.service "$REPO/systemd/"*.timer "$MNT/etc/systemd/system/"
cp "$REPO/systemd/keryx-logrotate" "$MNT/etc/logrotate.d/keryx"
ln -sf /opt/keryx/bin/keryx-update "$MNT/usr/local/bin/keryx-update"
ln -sf /opt/keryx/bin/keryx-setup "$MNT/usr/local/bin/keryx-setup"
ln -sf /opt/keryx/bin/keryx-control "$MNT/usr/local/bin/keryx-control"
# Node Sentinel: its latest release (or KERYX_SENTINEL_TAG / a local KERYX_SENTINEL_DIR), in its own Python environment
mkdir -p "$MNT/opt/keryx/sentinel/app"
if [ -n "${KERYX_SENTINEL_DIR:-}" ]; then
  SDIR="$KERYX_SENTINEL_DIR"
else
  [ -f "$REPO/bin/release-signing.pub" ] || { echo "bin/release-signing.pub is missing, cannot check Node Sentinel"; exit 1; }
  SDIR="$WORK/sentinel"
  python3 "$REPO/image/fetch-sentinel.py" "$SENTINEL_REPO" "${KERYX_SENTINEL_TAG:-latest}" "$REPO/bin/release-signing.pub" "$SDIR"
fi
[ -f "$SDIR/app.py" ] || { echo "Node Sentinel not found in $SDIR"; exit 1; }
tar -C "$SDIR" --exclude=.git --exclude=dist --exclude='*.db' --exclude=sentinel_state.json --exclude=__pycache__ -cf - . \
  | tar -C "$MNT/opt/keryx/sentinel/app" -xf -
# behind a TLS-inspecting proxy the build host's CA bundle has to be visible inside the chroot too
for v in PIP_CERT REQUESTS_CA_BUNDLE SSL_CERT_FILE NODE_EXTRA_CA_CERTS; do
  f="${!v:-}"; [ -n "$f" ] && [ -f "$f" ] && { mkdir -p "$MNT$(dirname "$f")"; cp "$f" "$MNT$f"; echo "$MNT$f" >> "$WORK/extra-certs"; }
done
chroot "$MNT" /bin/bash -euo pipefail <<'EOF'
python3 -m venv /opt/keryx/sentinel/venv
/opt/keryx/sentinel/venv/bin/pip install -q --disable-pip-version-check -r /opt/keryx/sentinel/app/requirements.txt
EOF
SV=$(grep -oP '^APP_VERSION = "\K[^"]+' "$SDIR/sentinel/core.py" || echo "$VER")
printf '{"sentinel_version": "%s", "os_image": "%s", "os_version": "%s"}\n' "$SV" "$VER" "$VER" > "$MNT/var/lib/keryx/os-state.json"
echo "$VER" > "$MNT/etc/keryx/os-version"
touch "$MNT/var/lib/keryx/logs/keryx-miner.log"
# the folder itself and the logs belong to root, else the miner could make root write to other files through links
chroot "$MNT" chown -R keryx:keryx /var/lib/keryx/models
chroot "$MNT" /opt/keryx/bin/keryx-update migrate >/dev/null 2>&1 || echo "   ! migrate step failed"
chroot "$MNT" systemctl mask getty@tty1.service autovt@tty1.service >/dev/null 2>&1
chroot "$MNT" /bin/bash -c 'systemctl enable keryx-firstboot keryx-console keryx-web keryx-control keryx-sentinel keryx-miner keryx-update.timer systemd-networkd systemd-resolved systemd-timesyncd >/dev/null 2>&1'
ln -sf ../run/systemd/resolve/stub-resolv.conf "$MNT/etc/resolv.conf"

echo "==> boot loader"
sed -i 's/^GRUB_CMDLINE_LINUX_DEFAULT=.*/GRUB_CMDLINE_LINUX_DEFAULT="quiet"/; s/^GRUB_TIMEOUT=.*/GRUB_TIMEOUT=2/' "$MNT/etc/default/grub"
printf 'GRUB_DISTRIBUTOR="Keryx Mining OS"\nGRUB_DISABLE_OS_PROBER=true\nGRUB_TIMEOUT_STYLE=menu\n' >> "$MNT/etc/default/grub"
chroot "$MNT" update-initramfs -u >/dev/null 2>&1
# Our own grub.cfg: boots via the /boot/vmlinuz symlinks, so it also works before the first update-grub on the rig.
cat > "$MNT/boot/grub/grub.cfg" <<'EOF'
set timeout=2
set default=0
insmod part_gpt
insmod ext2
search --no-floppy --label keryx-root --set=root
menuentry "Keryx Mining OS" {
  linux /boot/vmlinuz root=LABEL=keryx-root ro quiet
  initrd /boot/initrd.img
}
menuentry "Keryx Mining OS (safe graphics)" {
  linux /boot/vmlinuz root=LABEL=keryx-root ro nomodeset
  initrd /boot/initrd.img
}
EOF
# UEFI (with Secure Boot support): Ubuntu's signed shim + grub as the fallback boot path of the stick
EFI="$WORK/efi"; mkdir -p "$EFI/EFI/BOOT" "$EFI/EFI/ubuntu"
cp "$MNT/usr/lib/shim/shimx64.efi.signed.latest" "$EFI/EFI/BOOT/BOOTX64.EFI" 2>/dev/null || cp "$MNT/usr/lib/shim/shimx64.efi.signed" "$EFI/EFI/BOOT/BOOTX64.EFI"
cp "$MNT/usr/lib/shim/mmx64.efi" "$EFI/EFI/BOOT/" 2>/dev/null || true
cp "$MNT/usr/lib/grub/x86_64-efi-signed/grubx64.efi.signed" "$EFI/EFI/BOOT/grubx64.efi"
printf 'search --no-floppy --label keryx-root --set=root\nset prefix=($root)/boot/grub\nconfigfile $prefix/grub.cfg\n' \
  | tee "$EFI/EFI/BOOT/grub.cfg" > "$EFI/EFI/ubuntu/grub.cfg"
mcopy -s -i "$EFIDEV" "$EFI/EFI" ::/
# legacy BIOS: needs real partition devices (always there on GitHub's builders)
if [ -e "${LOOP}p3" ]; then
  chroot "$MNT" grub-install --target=i386-pc "$LOOP" >/dev/null 2>&1 && echo "   BIOS boot installed" || echo "   ! BIOS boot not installed"
else
  echo "   (no partition devices here: UEFI boot only in this build)"
fi

echo "==> clean up and pack"
[ -f "$WORK/extra-certs" ] && xargs rm -f < "$WORK/extra-certs"
rm -rf "$MNT/var/lib/apt/lists/"* "$MNT/var/cache/apt/"*.bin "$MNT/tmp/"* "$MNT/root/.cache"
: > "$MNT/etc/machine-id"
rm -f "$MNT"/etc/ssh/ssh_host_*
# zero the free blocks (deleted .debs etc.), so they pack to nothing
for m in dev/pts dev proc sys run; do mountpoint -q "$MNT/$m" && umount -l "$MNT/$m"; done
umount "$MNT"
zerofree "$ROOTDEV" 2>/dev/null || echo "   (zerofree not installed: image will be bigger)"
cleanup; LOOP=""; LEFI=""; LROOT=""
trap - EXIT
xz -T0 -9 -c "$IMG" > "$OUT/keryx-mining-os-$VER.img.xz"
( cd "$OUT" && sha256sum "keryx-mining-os-$VER.img.xz" > "keryx-mining-os-$VER.img.xz.sha256" )
rm -rf "$WORK"
ls -la "$OUT"
