#!/bin/bash
# Builds the plug-and-play Remote Rx card: an image to flash and nothing else.
#
#   sudo slave/card/build-card.sh [output.img.xz]
#
# On any Linux machine with loop devices: a 64-bit ARM one, or another with
# qemu-user-static, whose binfmt entry needs the C flag so that sudo works
# inside the image (sed 's/:[A-Z]*$/:POCF/' on its binfmt.d line). It takes the current Raspberry Pi OS Lite (64-bit),
# checks its checksum, and runs slave/card/in-image.sh inside it, which
# uses the ordinary slave/install.sh. Then it packs the result.
#
# LYNX_BRANCH  the branch the card runs, and updates from (remote-rx-hub)
# LYNX_FOLLOW  the branch it updates from, if not LYNX_BRANCH: for trying a
#              card before its branch is merged
# LYNX_KEEP_OUT  a pattern (grep -E) that must not be anywhere in the card's receiver
#              software or its settings, such as the hub's address
# BASE_IMAGE   an already downloaded Raspberry Pi OS Lite .img.xz
#
# Nothing private may go into it. It holds neither the hub's address nor the
# joining code (which carries the address): the member types the code. Every card made from the image gets its
# name, key and SSH host keys at its own first start.
set -euo pipefail

BRANCH="${LYNX_BRANCH:-remote-rx-hub}"
OUT="$(realpath -m "${1:-lynx-remote-rx.img.xz}")"
LATEST=https://downloads.raspberrypi.com/raspios_lite_arm64_latest
here="$(cd "$(dirname "$0")" && pwd)"

[ "$(id -u)" -eq 0 ] || { echo "Run this with sudo: it mounts the image." >&2; exit 1; }
for c in curl xz losetup parted e2fsck resize2fs zerofree mcopy; do
    command -v "$c" >/dev/null || { echo "Needs $c" >&2; exit 1; }
done

work="$(mktemp -d "${TMPDIR:-/var/tmp}/lynx-card.XXXXXX")"
root="$work/root"; loop=""
cleanup() {
    set +e
    if mountpoint -q "$root"; then umount -R "$root" || umount -Rl "$root"; fi
    [ -n "$loop" ] && losetup -d "$loop"
    # Never through a mount that would not go: that would be /dev and /proc.
    mountpoint -q "$root" || rm -rf --one-file-system "$work"
}
trap cleanup EXIT

img="$work/card.img"
if [ -n "${BASE_IMAGE:-}" ]; then
    echo "== Raspberry Pi OS from $BASE_IMAGE"
    xz -dc "$BASE_IMAGE" > "$img"
else
    url="$(curl -fsSIL -o /dev/null -w '%{url_effective}' "$LATEST")"
    echo "== Fetching ${url##*/}"
    curl -fsSL --retry 3 -o "$work/base.img.xz" "$url"
    want="$(curl -fsSL "$url.sha256" | cut -d' ' -f1)"
    echo "$want  $work/base.img.xz" | sha256sum -c --quiet
    xz -dc "$work/base.img.xz" > "$img"
    rm "$work/base.img.xz"
fi

echo "== Making room"
truncate -s +1G "$img"
parted -s "$img" resizepart 2 100%
# Only the root partition is attached, by its offset: no partition devices
# and no vfat driver needed. The boot one is changed with mtools.
start() { parted -sm "$img" unit B print | awk -F: -v n="$1" '$1==n {sub("B","",$2); print $2}'; }
boot_at="$img@@$(start 1)"
loop="$(losetup -f --show -o "$(start 2)" "$img")"
e2fsck -fp "$loop" >/dev/null || [ $? -le 1 ]
resize2fs "$loop" >/dev/null 2>&1
mkdir "$root"
mount "$loop" "$root"
for d in dev dev/pts proc sys; do mount --bind "/$d" "$root/$d"; done
mount -t tmpfs none "$root/run"
mount -t tmpfs none "$root/tmp"
resolv="$(readlink "$root/etc/resolv.conf" || true)"
rm -f "$root/etc/resolv.conf"
cat /etc/resolv.conf > "$root/etc/resolv.conf"

echo "== Installing in the image ($BRANCH)"
install -m 755 "$here/in-image.sh" "$root/tmp/in-image.sh"
# A proxy and its certificate, if this machine needs one: only while building.
if [ -n "${LYNX_BUILD_CA:-}" ]; then install -m 644 "$LYNX_BUILD_CA" "$root/tmp/ca.pem"; fi
env -i PATH=/usr/sbin:/usr/bin:/sbin:/bin LANG=C.UTF-8 DEBIAN_FRONTEND=noninteractive \
    LYNX_BRANCH="$BRANCH" LYNX_FOLLOW="${LYNX_FOLLOW:-$BRANCH}" LYNX_KEEP_OUT="${LYNX_KEEP_OUT:-}" ${https_proxy:+https_proxy="$https_proxy" http_proxy="${http_proxy:-$https_proxy}"} \
    chroot "$root" /bin/bash /tmp/in-image.sh

rm -f "$root/etc/resolv.conf"
if [ -n "$resolv" ]; then ln -s "$resolv" "$root/etc/resolv.conf"; else : > "$root/etc/resolv.conf"; fi
cp "$root/etc/lynx-card" "$OUT.txt"
umount -R "$root/dev" "$root/proc" "$root/sys" "$root/run" "$root/tmp"
if [ -n "$(ls -A "$root/boot/firmware")" ]; then
    echo "Something was installed on the boot partition, which isn't attached here:" >&2
    ls "$root/boot/firmware" >&2
    exit 1
fi
umount "$root"
e2fsck -fp "$loop" >/dev/null || [ $? -le 1 ]
zerofree "$loop"

# Wi-Fi stays off in Raspberry Pi OS until it is told a country.
mcopy -i "$boot_at" ::cmdline.txt "$work/cmdline.txt"
grep -q cfg80211.ieee80211_regdom "$work/cmdline.txt" \
    || sed -i '1s/$/ cfg80211.ieee80211_regdom=GB/' "$work/cmdline.txt"
mcopy -o -i "$boot_at" "$work/cmdline.txt" ::cmdline.txt

echo "== Packing"
xz -T0 -6 -c "$img" > "$OUT"
(cd "$(dirname "$OUT")" && sha256sum "$(basename "$OUT")" > "$(basename "$OUT").sha256")
ls -lh "$OUT"
cat "$OUT.txt"
