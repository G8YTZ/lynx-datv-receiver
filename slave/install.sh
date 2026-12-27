#!/bin/bash
# Installs the Lynx Remote Rx from this checkout, Longmynd included.
#
#   cd ~/lynx-datv-receiver/slave && ./install.sh
#
# Or, on a Lynx receiver with a Minitiouner plugged straight into it:
#
#   ~/lynx/slave/install.sh --local
#
# which runs the same Remote Rx on the receiver itself, sending to Lynx
# over loopback (127.0.0.1, plain UDP). Lynx then shows the Minitiouner
# as a Remote Rx like any other. See slave/README.md.
#
# Puts the wrapper and the systemd unit in place, keeps an existing
# /etc/lynx-slave.conf (only adding the transport settings it lacks), and
# restarts the service. Run again after a git pull that changes the
# wrapper or the unit; changes to the Python need only a restart.
set -euo pipefail
here="$(cd "$(dirname "$0")" && pwd)"

# Runs as whoever installs it, from their home directory. It used to
# insist on the user pi, because every path was /home/pi; a Remote Rx on
# a Lynx receiver (--local) is radxa or whatever that board was built
# with, so the paths now follow the user instead. On a pi card nothing
# changes: $HOME is /home/pi, exactly as before.
#
# Never root: the service would then run as root, and Longmynd and the
# settings it is sent would be root's.
if [ "$(id -u)" -eq 0 ]; then
    echo "Please do not run this as root." >&2
    echo "Log in as the normal user (the one Lynx runs as) and run it again." >&2
    echo "Nothing has been changed." >&2
    exit 1
fi
svc_user="$(id -un)"
svc_home="$HOME"

local_mode=false
for a in "$@"; do [ "$a" = "--local" ] && local_mode=true; done
if [ "$local_mode" = true ] && [ ! -f "$here/../lynx_app.py" ]; then
    echo "--local is for a Lynx receiver: run it from the receiver's own" >&2
    echo "checkout, as  ~/lynx/slave/install.sh --local" >&2
    exit 1
fi

if ! command -v srt-live-transmit >/dev/null; then
    echo "Installing srt-tools for the SRT transport"
    sudo apt-get install -y srt-tools
fi

# Longmynd, the BATC's open-source Minitiouner driver, built in ~/longmynd.
# Skipped if it is already there, so running this again is harmless.
lm_dir="$svc_home/longmynd"
if [ ! -x "$lm_dir/longmynd" ]; then
    echo "Building Longmynd in $lm_dir"
    sudo apt-get install -y git make gcc libusb-1.0-0-dev libasound2-dev
    if [ ! -d "$lm_dir" ]; then
        git clone --depth 1 https://github.com/BritishAmateurTelevisionClub/longmynd.git "$lm_dir"
    fi
    make -C "$lm_dir"
fi
# Lets Longmynd open the Minitiouner without root. Takes effect the next
# time the Minitiouner is plugged in (or after a reboot).
if [ ! -f /etc/udev/rules.d/minitiouner.rules ]; then
    sudo cp "$lm_dir/minitiouner.rules" /etc/udev/rules.d/
    sudo udevadm control --reload-rules
    # And APPLY it to what is already plugged in. A udev rule only
    # acts on a device when the device appears, so reloading alone
    # leaves a tuner that was connected before this ran with its old
    # permissions - and longmynd then fails with errno=13 on the
    # device node, which reads as "tuner not found" and sends people
    # looking for a cable fault. Saves the unplug-and-replug.
    sudo udevadm trigger --subsystem-match=usb --action=add || true
    # trigger is ASYNCHRONOUS: it queues the events and returns, so
    # anything checking the device node straight afterwards can still
    # see the old permissions and conclude the rule did not work.
    sudo udevadm settle --timeout=10 || true
    echo "Installed the Minitiouner udev rule: unplug and replug it, or reboot"
fi

# ── Knucker (BATC CombiTuner), only if one is here ──────────────────
#
# Done only for a card that needs it. The Knucker's driver,
# CombiTunerExpress, is a closed 32-bit armhf binary, and running it on
# 64-bit Raspberry Pi OS needs the armhf architecture and its runtime
# libraries. That is 30-50 MB and an odd-looking package list forever,
# which a Minitiouner card should not carry for a tuner it will never
# have. DVB-S2 is the common case; this is the exception.
#
# Triggered by a Knucker actually being plugged in, or by --knucker for
# building a card before the tuner arrives.
#
# The processor runs 32-bit ARM natively - AArch32 is a hardware
# execution state on these cores, not emulation - so there is no
# performance cost here, only the multiarch packaging.
knucker_wanted=false
for a in "$@"; do [ "$a" = "--knucker" ] && knucker_wanted=true; done
if [ "$knucker_wanted" = false ] \
   && [ "$(python3 "$here/detect_tuner.py" 2>/dev/null || true)" = "knucker" ]; then
    knucker_wanted=true
    echo "A Knucker is plugged in: installing its driver as well"
fi

cte="$svc_home/knucker/CombiTunerExpress"
if [ "$knucker_wanted" = true ]; then
    if ! dpkg --print-foreign-architectures | grep -qx armhf; then
        echo "Adding the armhf architecture for the Knucker's 32-bit driver"
        sudo dpkg --add-architecture armhf
        sudo apt-get update
    fi
    # The loader plus the libraries this binary has been seen to want.
    # Not a guess left to stand: the check below reads what it ACTUALLY
    # needs and says so, rather than leaving a card that looks
    # installed and fails at the first tune.
    sudo apt-get install -y libc6:armhf libusb-1.0-0:armhf libstdc++6:armhf \
        || echo "Some armhf packages would not install - the check below will say if it matters"

    if [ ! -x "$cte" ]; then
        echo "Fetching CombiTunerExpress"
        mkdir -p "$(dirname "$cte")"
        curl -sSL -o "$cte" \
          https://raw.githubusercontent.com/BritishAmateurTelevisionClub/ryde-build/master/configs/dvbt/CombiTunerExpress
        chmod +x "$cte"
    fi

    # Verify rather than hope. ldd cannot read a 32-bit ARM object from
    # a 64-bit userland ("not a dynamic executable", which is ldd
    # failing and not the binary being static), but readelf reads any
    # architecture. Every NEEDED library is checked against what is
    # actually installed for armhf.
    missing=""
    for lib in $(readelf -d "$cte" 2>/dev/null \
                 | sed -n 's/.*NEEDED.*\[\(.*\)\].*/\1/p'); do
        if ! ls /lib/arm-linux-gnueabihf/"$lib"* \
               /usr/lib/arm-linux-gnueabihf/"$lib"* >/dev/null 2>&1; then
            missing="$missing $lib"
        fi
    done
    if [ -n "$missing" ]; then
        echo "WARNING: CombiTunerExpress still needs:$missing"
        echo "Find the package with:  apt-file search <library>  (then install it :armhf)"
        echo "The Knucker will not tune until those are present."
    else
        echo "Knucker driver installed, and every library it needs is present"
    fi
fi

# ── PicoTuner (USB), only if one is here ────────────────────────────
#
# The USB PicoTuner (2e8a:ba2c) is an RP2040, not an FTDI FT2232H, and
# the BATC's own longmynd has no support for it at all - confirmed by
# reading the source, and by Colin G4EML on the BATC forum, who doubted
# it was ever backported. The support lives in the longmynd vendored
# inside Ryde (ryde-build/longmynd), which is the same repository this
# script already takes CombiTunerExpress from.
#
# Built as a SECOND longmynd in ~/longmynd-pico rather than replacing
# the one in ~/longmynd, deliberately. Ryde's copy is an OLDER fork of
# the same code, and differs from upstream in ways that have nothing to
# do with the PicoTuner:
#
#   - no DVB character-set conversion for service names (upstream has
#     iconv and 223 lines of code tables; this has none of it)
#   - halfscan_ratio 1.5 -> 0.6, plus a search_algorithm default and a
#     -A option, so it hunts for a signal differently
#   - a symbol-rate offset correction copied from WinterHill
#   - serial TS out of the STV0910, selected by which USB device was
#     found - which is how one binary drives either tuner
#
# Several of those are probably improvements. None is proven under
# Lynx, and putting them beneath every working Minitiouner to benefit a
# PicoTuner card would be the wrong trade. What matters is that the
# STATUS OUTPUT FORMAT is identical between the two, which is why
# longmynd_source.py drives either one with no change beyond being
# told where the binary is.
#
# Triggered by a PicoTuner actually being plugged in, or by --picotuner
# for building a card before the tuner arrives.
pico_wanted=false
two_tuners=false
for a in "$@"; do
    [ "$a" = "--picotuner" ] && pico_wanted=true
    # The usual build as well: tuner 1 goes back to it if the two-tuner
    # one lets it down.
    [ "$a" = "--two-tuners" ] && pico_wanted=true && two_tuners=true
done
if [ "$two_tuners" = true ] && [ "$local_mode" = false ]; then
    echo "--two-tuners is for a PicoTuner on a Lynx receiver's own USB, so it" >&2
    echo "goes with --local:  ~/lynx/slave/install.sh --local --two-tuners" >&2
    exit 1
fi
if [ "$pico_wanted" = false ] \
   && [ "$(python3 "$here/detect_tuner.py" 2>/dev/null || true)" = "picotuner" ]; then
    pico_wanted=true
    echo "A PicoTuner is plugged in: building its longmynd as well"
fi

pico_dir="$svc_home/longmynd-pico"
if [ "$pico_wanted" = true ] && [ ! -x "$pico_dir/longmynd" ]; then
    echo "Building Ryde's longmynd (PicoTuner support) in $pico_dir"
    echo "This is a second longmynd build: expect it to be slow on a Zero."
    sudo apt-get install -y git make gcc libusb-1.0-0-dev libasound2-dev
    tmp="$(mktemp -d)"
    # Sparse and blobless: longmynd is 660 kB of that repository and
    # the rest of it is of no use here.
    git clone --depth 1 --filter=blob:none --sparse \
        https://github.com/BritishAmateurTelevisionClub/ryde-build.git "$tmp/ryde"
    git -C "$tmp/ryde" sparse-checkout set longmynd
    if [ ! -f "$tmp/ryde/longmynd/ftdi.c" ]; then
        echo "ERROR: ryde-build has no longmynd/ directory any more." >&2
        echo "The PicoTuner build cannot proceed; the card will run" >&2
        echo "report-only instead. Nothing else is affected." >&2
        rm -rf "$tmp"
    else
        # Prove it is the Pico-capable one before building it, rather
        # than discovering at the first tune that it is not.
        if ! grep -q "0x2E8A" "$tmp/ryde/longmynd/ftdi.c"; then
            echo "WARNING: that longmynd has no PicoTuner USB ID in ftdi.c." >&2
            echo "Building it anyway, but it may not drive a PicoTuner." >&2
        fi
        cp -r "$tmp/ryde/longmynd" "$pico_dir"
        rm -rf "$tmp"
        make -C "$pico_dir"
    fi
fi
# Ryde's own udev rule names all three product strings - the
# Minitiouner, the MiniTiouner-Express variant and the PicoTuner - so it
# REPLACES the Minitiouner-only rule rather than sitting beside it.
# Checked by content, not by existence, because the file is already
# there from the Minitiouner install above.
if [ "$pico_wanted" = true ] && [ -f "$pico_dir/minitiouner.rules" ] \
   && ! grep -q "BATC PicoTuner" /etc/udev/rules.d/minitiouner.rules 2>/dev/null; then
    sudo cp "$pico_dir/minitiouner.rules" /etc/udev/rules.d/minitiouner.rules
    sudo udevadm control --reload-rules
    # And APPLY it to what is already plugged in. A udev rule only
    # acts on a device when the device appears, so reloading alone
    # leaves a tuner that was connected before this ran with its old
    # permissions - and longmynd then fails with errno=13 on the
    # device node, which reads as "tuner not found" and sends people
    # looking for a cable fault. Saves the unplug-and-replug.
    sudo udevadm trigger --subsystem-match=usb --action=add || true
    # trigger is ASYNCHRONOUS: it queues the events and returns, so
    # anything checking the device node straight afterwards can still
    # see the old permissions and conclude the rule did not work.
    sudo udevadm settle --timeout=10 || true
    echo "Installed the udev rule covering the PicoTuner: unplug and replug it, or reboot"
fi

# ── Both tuners of a USB PicoTuner, only if asked for ───────────────
#
# longmynd-rs is a port of the BATC's longmynd to Rust that can run a
# PicoTuner's two tuners at once. One commit of it, the one tested, with
# our change so that a quiet tuner is re-tuned by itself and never breaks
# the other's picture (slave/longmynd-rs/README.md). Nothing uses it until
# the second tuner is switched on in Lynx.
rs_dir="$svc_home/longmynd-rs"
rs_commit=24135cf
rs_want="$rs_commit $(cksum < "$here/longmynd-rs/two-tuners.patch")"
if [ "$two_tuners" = true ] && [ "$(cat "$rs_dir/built-from" 2>/dev/null || true)" != "$rs_want" ]; then
    echo "Building longmynd-rs, for both tuners, in $rs_dir: a few minutes"
    sudo apt-get install -y git gcc patch pkg-config cargo rustc libusb-1.0-0-dev
    tmp="$(mktemp -d)"
    git clone https://github.com/OpenHamShack/ohs-longmynd-rs.git "$tmp/rs"
    git -C "$tmp/rs" checkout --quiet "$rs_commit"
    patch -d "$tmp/rs" -p1 < "$here/longmynd-rs/two-tuners.patch"
    (cd "$tmp/rs" && cargo build --release --locked -p longmynd)
    mkdir -p "$rs_dir"
    # Beside, then renamed: the one there may be running.
    install -m 755 "$tmp/rs/target/release/longmynd" "$rs_dir/longmynd.new"
    mv "$rs_dir/longmynd.new" "$rs_dir/longmynd"
    echo "$rs_want" > "$rs_dir/built-from"
    rm -rf "$tmp"
    echo "Both tuners: ready. Now switch the second one on in Lynx: Config, USB Minitiouner or PicoTuner"
fi

# /usr/local/bin/lynx-slave is a thin launcher, NOT the wrapper. It
# hands straight over to slave/lynx-slave in the git checkout, so that
# a remote update - which can only ever change the checkout - can change
# how the service starts.
#
# It used to be a copy of the wrapper, and the result was a Remote Rx
# that updated its Python perfectly and went on running the old
# start-up logic for ever, because nothing in the update path could
# reach /usr/local/bin. Tuner auto-detection was the first change to
# fall down that hole.
#
# Generated here rather than kept as a file in the repo because it must
# be able to launch a checkout newer than itself: it has to stay
# trivial and never need updating again.
sudo tee /usr/local/bin/lynx-slave >/dev/null <<'SHIM'
#!/bin/bash
# Thin launcher for the Lynx Remote Rx. Generated by slave/install.sh -
# do not add logic here: this file is outside the remote update path.
# The real wrapper is slave/lynx-slave in the checkout.
set -euo pipefail
CONF=/etc/lynx-slave.conf
if [ -r "$CONF" ]; then
    # shellcheck disable=SC1090
    . "$CONF"
fi
SLAVE_DIR="${LYNX_SLAVE_DIR:-${HOME:-/home/pi}/lynx-datv-receiver/slave}"
WRAPPER="$SLAVE_DIR/lynx-slave"
[ -r "$WRAPPER" ] || { echo "Cannot read $WRAPPER" >&2; exit 1; }
# Through bash rather than exec'ing it directly, so a checkout whose
# execute bit did not survive still starts.
exec /bin/bash "$WRAPPER" "$@"
SHIM
sudo chmod 755 /usr/local/bin/lynx-slave
# The unit in the repo says pi; put in whoever is installing it.
sed -e "s|^User=pi\$|User=$svc_user|" \
    -e "s|^WorkingDirectory=/home/pi\$|WorkingDirectory=$svc_home|" \
    "$here/lynx-slave.service" \
  | sudo tee /etc/systemd/system/lynx-slave.service >/dev/null
sudo chmod 644 /etc/systemd/system/lynx-slave.service

# The small display and the green light, a service of their own that only
# reads the status file the receiver writes, so nothing there can reach the
# picture. It runs as root (I2C, and the kernel's LED files), from this
# checkout. With no display fitted it still drives the green light.
# Not with --local: that is a Lynx receiver with a tuner on its own USB. It has
# a screen already, its lights are its own, and its I2C bus may be the board's.
if [ "$local_mode" = false ]; then
sed -e "s|/home/pi/lynx-datv-receiver/slave|$here|" \
    "$here/lynx-slave-display.service" \
  | sudo tee /etc/systemd/system/lynx-slave-display.service >/dev/null
sudo chmod 644 /etc/systemd/system/lynx-slave-display.service
elif [ -f /etc/systemd/system/lynx-slave-display.service ]; then
    sudo systemctl disable --now lynx-slave-display >/dev/null 2>&1 || true
    sudo rm -f /etc/systemd/system/lynx-slave-display.service
fi

conf=/etc/lynx-slave.conf
if [ ! -f "$conf" ]; then
    sudo install -m 644 "$here/lynx-slave.conf.example" "$conf"
    echo "Created $conf from the example: edit LYNX_HOST, NAME and LOCATOR"
else
    sudo cp "$conf" "$conf.bak-$(date +%Y%m%d%H%M%S)"
    for key in TRANSPORT SRT_LATENCY; do
        if ! grep -q "^${key}=" "$conf"; then
            line="$(grep "^${key}=" "$here/lynx-slave.conf.example")"
            echo "$line" | sudo tee -a "$conf" >/dev/null
            echo "Added to $conf: $line"
        fi
    done
fi

# A local Remote Rx: the receiver is on this box, so loopback and plain
# UDP. SRT would only add latency to a hop that cannot lose a packet.
# Set every time --local is given, so it also converts an existing conf.
# The locator is cleared because the receiver already knows where it is.
set_conf() {
    if grep -q "^$1=" "$conf"; then
        sudo sed -i "s|^$1=.*|$1=\"$2\"|" "$conf"
    else
        echo "$1=\"$2\"" | sudo tee -a "$conf" >/dev/null
    fi
}
if [ "$local_mode" = true ]; then
    set_conf LYNX_HOST 127.0.0.1
    set_conf TRANSPORT udp
    set_conf LOCAL yes
    # Its own status port, so a real Remote Rx can keep 10997. Lynx
    # reads this (and the key) from this file: nothing to type in.
    set_conf STATUS_PORT 10897
    if grep -q '^NAME="Remote Rx"$' "$conf"; then
        set_conf NAME "USB Minitiouner"
        set_conf LOCATOR ""
    fi
    echo "Set up as a local Remote Rx: sending to Lynx on 127.0.0.1 over UDP"
fi

# Remote configuration: a key shared with the repeater, and somewhere
# the service (running as pi) can keep the settings it is sent.
sudo install -d -o "$svc_user" -g "$(id -gn)" -m 755 /var/lib/lynx-slave
if ! grep -q '^KEY=' "$conf"; then
    key="$(head -c 16 /dev/urandom | od -An -tx1 | tr -d ' \n')"
    echo "KEY=\"$key\"" | sudo tee -a "$conf" >/dev/null
    echo
    echo "This Remote Rx's key (enter it in Lynx: Config, Remote Rx, Key):"
    echo "    $key"
    echo
fi

# The wrapper runs the Python from this checkout. Say so in the conf if
# the checkout is somewhere other than the default.
default_dir="$svc_home/lynx-datv-receiver/slave"
if [ "$here" != "$default_dir" ] && ! grep -q '^LYNX_SLAVE_DIR=' "$conf"; then
    echo "LYNX_SLAVE_DIR=\"$here\"" | sudo tee -a "$conf" >/dev/null
    echo "Added to $conf: LYNX_SLAVE_DIR=\"$here\""
fi

sudo systemctl daemon-reload
sudo systemctl enable lynx-slave >/dev/null
sudo systemctl restart lynx-slave
if [ "$local_mode" = false ]; then
    sudo systemctl enable lynx-slave-display >/dev/null
    sudo systemctl restart lynx-slave-display
fi
echo "lynx-slave restarted. Follow it with:  journalctl -u lynx-slave -f"
if [ "$local_mode" = true ]; then
    key="$(sed -n 's/^KEY="\(.*\)"$/\1/p' "$conf" | tail -1)"
    status_port="$(sed -n 's/^STATUS_PORT="\(.*\)"$/\1/p' "$conf" | tail -1)"
    echo
    echo "Now in Lynx: Config, USB Minitiouner or PicoTuner. Switch it on and enter the"
    echo "frequency and symbol rate. No port or key to type in: Lynx reads"
    echo "them from $conf (status port ${status_port:-10897})."
    echo "Unplug and replug the Minitiouner once if it is not found."
fi
