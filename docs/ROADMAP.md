# Lynx road map

Agreed with Justin G8YTZ, 2 November 2026. In order; each step is tried on Justin's own hardware before it goes to the beta testers.

## 1. Lynx Rx on the Radxa ROCK 5C

- The receiver recognises only the ROCK 5T by name today (`IS_ROCK = BOARD == "rock5t"` in `lynx_platform.py`). Widen that to the RK3588 family, so the 5C takes the ROCK video path (`--hwdec=rkmpp`, `gpu-next`, Wayland).
- Test what differs on the 5C: a single HDMI output (no second receiver output), device names, and 4K H.265.
- One install script for every board: it works out Pi 4, Pi 5, ROCK 5T or ROCK 5C by itself.
- GNSS: Justin has a spare GNSS hat for the 5C, for location and time as on the other receivers.
- Folded into `beta-wip`, then `beta`.
- **Where it is (11 Nov 2026):** Done apart from the GNSS hat. The 5C (Armbian 26.11.1 trixie, vendor 6.1.115, 4 GB) installs with the one `install.sh`, plays 4K HEVC in hardware (rkmpp, mpv about 17% of one core), fan control works, and it matches the Pi on everything else. The same nights' work, merged into beta on 11 Nov: two-programme carriers (programme change restarts mpv on its own clock; programmes remembered per tune), no transition cover by default, RF lock to picture about 3 s faster, no self-restart when a signal goes, a dead stream no longer locks out tuning, FFmpeg's UDP overrun survivable. Still open: the GNSS hat (step 5 of the 5C handover); Pi 5 at 4K on the drm-copy path can fall behind (drift drop-buffers); the Picotuner's "header" every 35 to 40 s on Lynx-Tx's two-programme carrier.

## Tried and dropped: fast programme change relay (11 Nov 2026)

A relay (lynx_fcc.py) holding each programme from its last keyframe and bursting it to a newly started mpv. Ch1 came 1.6 s instead of 2.4 to 4, but Ch2 (Lynx-Tx's carousel) stayed at 4 to 5 s with one change in three failing. Justin dropped it (01:02): the real fix is similar keyframe intervals on both programmes at the Tx. Reverted; the code is in the history (861cb64 to adb1b70) if wanted again.

## 2. Beta merged into main

Once the 5C and the current beta (Pi 5 zero-copy H.265, the mpv restart fix, the 90 s start-up wait) have had more testing.

## 3. The Lynx Mixer

Changed 24 December 2026. This replaces "Lynx-Tx takes SRT streams": taking SRT straight into the transmitter ran into problems, and a misbehaving stream must never be able to upset what is on air.

- **A box of its own:** A ROCK 5C (4 GB) in front of Lynx-Tx, feeding it over HDMI. Lynx-Tx keeps no SRT inputs of its own.
- **Inputs over SRT:** Receivers at the repeater site, Remote Rx at other sites, and a Lynx Deck.
- **Diversity combining:** Inputs carrying the same transmission are grouped by their service information, and the one receiving it well goes to air, with the local receiver taking precedence.
- **Until then:** A Remote Rx sends to the main Lynx receiver at the repeater, whose HDMI output feeds the repeater. Companion and the GPIO output follow the Remote Rx's lock while it is selected.
- **The receiver's own SRT output (done 11 Nov 2026)** is for monitoring its screen on another machine, not for feeding a transmitter (see `docs/SRT_OUTPUT.md`). Sending the received signal on untouched is the Remote Rx's job.
- **Lynx-Tx SRT out while transmitting (done):** A copy of the on-air multiplex, for Lynx-Edge to pass on to viewers and the BATC.
- **Receiver, later:** A lip-sync measurement (flash and bleep from the Tx, measured at the SRT output).
- **OSD revamp (done 1 Dec 2026):** The Lynx Bar and corner boxes for every source (DVB-S/S2, streams, Remote Rx, DVB-T2, ATSC), each with its own timeout on the receiver page, scaled for 720p to 4K.

## 4. Lynx Rx inside Lynx-Tx

- First as an off-air quality monitor: is it good on air?
- Later, pre-correction. Suggested route: sample the PA output through a coupler into the SDR's own receive side (PlutoSky and LibreSDR both have one), so Lynx-Tx compares the real transmitted constellation with what it meant to send, on the same box and clock. A DVB receiver's MER says that something is wrong but not what, so it suits the monitor rather than the correction.

## 5. Remote Rx: versions, safe updates, finding the repeater

- **Version in the heartbeat:** The Remote Rx reports its code and Longmynd versions; the panel's Firmware row shows them, and the repeater warns when a Remote Rx is older than it expects. Needed before the Remote Rx could ever move to its own repository.
- **A/B software updates:** Two copies of the Remote Rx code and a pointer to the working one. An update from the repeater's panel (signed with the Remote Rx's key, beta or main versions only) goes into the spare copy; the pointer swaps, and a small watchdog the update never touches swaps it back unless heartbeats and video arrive within about 5 minutes. Also survives a power cut part-way through an update. The key, settings and Wi-Fi are never touched by an update, and Raspberry Pi OS is never updated remotely. Test on a bench Zero, including pushing a deliberately broken version to prove the rollback. Full A/B partitions with Raspberry Pi tryboot only if remote OS updates are ever needed.
- **Repeater directory:** The builder enters a repeater's callsign instead of its address; the Remote Rx looks it up in a small file over HTTPS (on the GB3OO site first, the BATC's later), keeps the last address it found in case the site is down, and could later join with a keeper's Accept instead of a typed key. Further on: a BATC SRT relay, so the repeater needs no ports forwarded either.

## Also open

- Lynx-Tx chat on air: merge `chat-on-air` into main once Justin is happy with it.
- Lynx for Enigma2: pin the chat bubbles to the bottom, as on Lynx-Tx.
- Lynx for Apple TV: under way in its own repository. Android TV later.
