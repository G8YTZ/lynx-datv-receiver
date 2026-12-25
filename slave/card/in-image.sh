#!/bin/bash
# The part of build-card.sh that runs inside the image, as root in a chroot.
# Everything that can come from the checkout does (slave/UPDATE-DISCIPLINE.md,
# rule 1); what is written here can only change with a new card.
set -euo pipefail
: "${LYNX_BRANCH:?}"
export SYSTEMD_OFFLINE=1               # enable units, start nothing
[ -f /tmp/ca.pem ] && export CURL_CA_BUNDLE=/tmp/ca.pem GIT_SSL_CAINFO=/tmp/ca.pem
if [ -f /tmp/ca.pem ]; then
    echo 'Acquire::https::CAInfo "/tmp/ca.pem";' > /etc/apt/apt.conf.d/99build
    sed -i.build 's|http://|https://|' /etc/apt/sources.list.d/*.sources    # put back at the end
fi

echo "== Leaving out what a Zero 2 W has no use for"
# Pi 5 and Pi 4 parts, kernel headers, firmware for other makes of Wi-Fi:
# about a third of the download. The boot partition isn't attached, so what
# the kernel's own scripts write there goes nowhere and is cleared.
apt-get -qq -y purge firmware-atheros firmware-mediatek firmware-libertas \
    rpi-eeprom rpi-connect-lite mkvtoolnix gdb \
    'linux-image.*2712.*' 'linux-headers-.*' </dev/null
rm -rf /boot/firmware/*

apt-get -qq update
apt-get -qq -y install --no-install-recommends \
    srt-tools git make gcc libc6-dev libusb-1.0-0-dev libasound2-dev \
    network-manager dnsmasq-base nftables iw rfkill avahi-daemon sudo </dev/null

# The user everything runs as. No password, so nobody can log in with one.
id pi >/dev/null 2>&1 || useradd -m pi
usermod -s /bin/bash pi
usermod -aG video,plugdev,netdev,audio pi
passwd -l pi >/dev/null
sed -i '/127\.0\.1\.1/d' /etc/hosts
echo "127.0.1.1 lynx-rx $(uname -n)" >> /etc/hosts        # both: sudo looks this machine up while building

echo "== The receiver software"
sudo -u pi env ${GIT_SSL_CAINFO:+GIT_SSL_CAINFO="$GIT_SSL_CAINFO"} ${https_proxy:+https_proxy="$https_proxy"} \
    git clone -q --depth 1 -b "$LYNX_BRANCH" https://github.com/G8YTZ/lynx-datv-receiver.git /home/pi/lynx-datv-receiver
slave=/home/pi/lynx-datv-receiver/slave
# A card built from work not merged yet still belongs to the branch it will
# be updated from.
if [ "${LYNX_FOLLOW:=$LYNX_BRANCH}" != "$LYNX_BRANCH" ]; then
    sudo -u pi git -C /home/pi/lynx-datv-receiver checkout -q -b "$LYNX_FOLLOW"
fi
[ -f "$slave/lynx_setup.py" ] || { echo "$LYNX_BRANCH has no lynx_setup.py: a card from it would have no set-up page" >&2; exit 1; }

# The ordinary installer, which wants the normal user and sudo.
printf 'pi ALL=(ALL) NOPASSWD:SETENV: ALL\nDefaults env_keep += "https_proxy http_proxy SYSTEMD_OFFLINE"\n' > /etc/sudoers.d/lynx-build
sudo -u pi sudo -n true || { echo "sudo doesn't work in the image: see build-card.sh about binfmt" >&2; exit 1; }
# No udev runs in here, and the card's own reads the rules when it starts.
ln -s /bin/true /usr/local/sbin/udevadm
# Longmynd's Makefile builds for the processor it finds, which in here is the
# build machine's: the first card's stopped with an illegal instruction.
sudo -u pi env HOME=/home/pi SYSTEMD_OFFLINE=1 LYNX_COPT="-O3 -mcpu=cortex-a53 -funsafe-math-optimizations" ${GIT_SSL_CAINFO:+GIT_SSL_CAINFO="$GIT_SSL_CAINFO"} ${https_proxy:+https_proxy="$https_proxy"} \
    bash "$slave/install.sh" --picotuner --knucker
# The built files, not just the flags: nothing a Cortex-A53 hasn't got
# (scalable vectors, the newer atomics, pointer authentication).
for f in /home/pi/longmynd/longmynd /home/pi/longmynd-pico/longmynd; do
    [ -x "$f" ] || { echo "$f wasn't built" >&2; exit 1; }
    objdump -d "$f" > /tmp/dis
    [ "$(wc -l < /tmp/dis)" -gt 5000 ] || { echo "couldn't read $f" >&2; exit 1; }
    if grep -E '\s(z[0-9]+\.[bhsdq]|p[0-9]+[./]|\{z[0-9]+|(cas|swp|ld(add|clr|set|eor|[su]max|[su]min)|st(add|clr|set|eor))[abhlp]*\s|reta[ab]|blraa|braa|ldraa|irg\s|ldapr)' /tmp/dis | head -5 | grep .; then
        echo "$f has instructions a Zero 2 W's processor doesn't" >&2; exit 1
    fi
done
rm -f /tmp/dis
grep -q 'USB <-> NIM tuner' /etc/udev/rules.d/minitiouner.rules && grep -q 'BATC PicoTuner' /etc/udev/rules.d/minitiouner.rules
# One card for a Minitiouner, a USB PicoTuner or a Knucker. The Knucker's
# closed driver isn't ours to pass on: lynx_setup.py fetches it from the BATC
# when a Knucker is plugged in. Only the libraries it needs stay here.
rm -rf /home/pi/knucker
rm -f /usr/local/sbin/udevadm /etc/sudoers.d/lynx-build /etc/sudoers.d/010_pi-nopasswd

# This card's own conf. No KEY (each receiver makes its own at first start)
# The frequency is what the hub's page offers at Approve (Justin, 22 Dec 2026).
cat > /etc/lynx-slave.conf <<CONF
# Lynx Remote Rx, plug-and-play card. Filled in when the hub approves it.
LYNX_HOST=""
FREQ="437000"
SR="333"
NAME=""
LOCATOR=""
TRANSPORT="srt"
SRT_LATENCY="1000"
INTERVAL="2.0"
CONF
rm -f /etc/lynx-slave.conf.bak-*
rm -rf /var/lib/lynx-slave/* /var/lib/lynx-setup

echo "== Debian's security updates: today's, and later ones by themselves"
apt-get -qq -y -t "$(. /etc/os-release; echo "$VERSION_CODENAME")-security" --only-upgrade install \
    $(dpkg-query -W -f '${db:Status-Abbrev}${binary:Package}\n' | sed -n 's/^ii *//p' | grep -v '^linux-\|^raspi-\|^firmware-') </dev/null
python3 -B "$slave/os_updates.py" --install

echo "== The set-up page"
cat > /etc/systemd/system/lynx-setup.service <<UNIT
[Unit]
Description=Lynx Remote Rx set-up page, and asking the hub to join
After=NetworkManager.service avahi-daemon.service
Wants=NetworkManager.service
StartLimitIntervalSec=0
[Service]
ExecStart=/usr/bin/python3 -u $slave/lynx_setup.py
Restart=always
RestartSec=5
[Install]
WantedBy=multi-user.target
UNIT
# Not on the air until the hub has approved it: before that there is nowhere
# to send a picture. A condition that fails isn't a failure, so no restarts.
mkdir -p /etc/systemd/system/lynx-slave.service.d
cat > /etc/systemd/system/lynx-slave.service.d/plug-and-play.conf <<'UNIT'
[Service]
ExecCondition=/bin/grep -q ^HUB_NAME= /etc/lynx-slave.conf
UNIT
systemctl enable lynx-setup.service lynx-slave.service lynx-wifi.timer avahi-daemon.service

# Every name a phone asks for on the set-up Wi-Fi is this receiver.
mkdir -p /etc/NetworkManager/dnsmasq-shared.d /etc/NetworkManager/conf.d
echo 'address=/#/4.3.2.1' > /etc/NetworkManager/dnsmasq-shared.d/lynx-setup.conf
printf '[connection]\nwifi.powersave=2\n' > /etc/NetworkManager/conf.d/lynx.conf

echo "== Raspberry Pi OS: no questions at first start"
echo lynx-rx > /etc/hostname
sed -i '/^127\.0\.1\.1/d' /etc/hosts
echo '127.0.1.1 lynx-rx' >> /etc/hosts
systemctl disable userconfig.service 2>/dev/null || true
systemctl mask userconfig.service
# At its first start systemd enables every service the image left disabled,
# SSH among them, unless it is told not to: what is enabled here is all.
mkdir -p /etc/systemd/system-preset
echo 'disable *' > /etc/systemd/system-preset/00-lynx.preset
if [ -d /etc/cloud ]; then touch /etc/cloud/cloud-init.disabled; fi

cat > /etc/lynx-card <<INFO
Lynx plug-and-play Remote Rx card
built     $(date -u +%Y-%m-%d)
base      $(cat /etc/rpi-issue 2>/dev/null | head -1)
receiver  $(git -c safe.directory='*' -C "$slave" log -1 --format='%h %s') (follows $LYNX_FOLLOW)
INFO

echo "== Nothing of this machine left behind"
apt-get clean
rm -f /etc/apt/apt.conf.d/99build
for f in /etc/apt/sources.list.d/*.build; do [ ! -e "$f" ] || mv "$f" "${f%.build}"; done
rm -rf /var/lib/apt/lists/* /var/cache/apt/*.bin /var/cache/man/* /root/.bash_history /home/pi/.bash_history /home/pi/.gitconfig
rm -f /etc/ssh/ssh_host_*
echo uninitialized > /etc/machine-id
rm -f /var/lib/dbus/machine-id /var/lib/systemd/random-seed
find /var/log -type f -exec truncate -s 0 {} +
if grep -rlE '^KEY="?[0-9a-f]{16}' /etc/lynx-slave.conf*; then echo "a key is in the image" >&2; exit 1; fi
if [ -n "${LYNX_KEEP_OUT:-}" ] \
        && grep -rIlE "$LYNX_KEEP_OUT" "$slave" "$slave/../docs" /etc/lynx* /etc/systemd/system; then
    echo "The files above name what LYNX_KEEP_OUT says must stay out" >&2
    exit 1
fi
