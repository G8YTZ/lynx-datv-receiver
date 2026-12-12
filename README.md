# Lynx DATV Receiver

A DATV receiver for the Picotuner (WinterHill firmware), on a Raspberry Pi 5 or a Radxa ROCK 5C, with a transparent on-screen display, a full web control portal, and optional diversity reception (the Picotuner's two receivers combined for better resilience against fades).

**Status: Beta.** Actively developed and in use at several sites. Feedback and bug reports welcome.

## Features

- Full-screen live DATV picture with the Lynx Bar (an infobar that slides up on each new station and on every change of source: callsign, the station's name and square, where it was heard, frequency, mode, codec, MER and margin) and matching corner boxes while it is down, for DVB-S/S2, streams, Remote Rx, DVB-T2 and ATSC alike. Each has its own timeout, and both can be put away for a clean picture. PPM meter and split-eye magic eye for diversity
- A Watch button on every receiver panel, local tuners and Remote Rx alike, to choose what is on screen without retuning
- Hardware decoding, 4K H.265 included: on the Pi 5 through its HEVC decoder, on the ROCK 5C through Rockchip's (rkmpp)
- More than one programme in a carrier (Lynx-Tx's 4K stills carousel beside the live picture): a programme choice on the web page whenever the stream playing carries two or more
- Web Control Portal for tuning, memory presets, live BATC stream browsing, and volume control
- **SRT output**: the finished screen (picture, overlay, chat and sound) sent over SRT, to VLC or a transmitter, with nothing plugged into HDMI. Up to 2160p50 H.265 on a ROCK, 1080p H.264 on a Pi 5. See [`docs/SRT_OUTPUT.md`](./docs/SRT_OUTPUT.md)
- DVB-T/T2/C reception via a SiliconDust HDHomeRun network tuner, found automatically on the local network, including narrowband DVB-T2 at 1 and 2 MHz on 2m and 70cm as well as full-bandwidth broadcast multiplexes
- ATSC 3.0 reception via an ATSC model HDHomeRun (the Flex 4K): the receive end of Lynx-Tx's ATSC 3.0 mode, live 4K H.265 with sound, on any frequency the tuner reaches (70cm directly, 23cm through a down-converter)
- Optional two-tuner diversity combining, with automatic source switching based on signal quality
- Repeater/receiver-activity notifications (QRZ Logbook, Slack, Bitfocus Companion, GPIO Tx control)
- **Pathfinder**: an end-of-contact station map, a full-screen card showing where a station was, the path back to the receiver, and the signal figures from the contact, drawn from their QRZ locator
- Recovers by itself: when a signal goes, the screen shows the receiver's status, and the picture comes back when the signal does. Resumes its previous state after any restart, including a power cut
- Optional M5Dial ("Knobler") front-panel or remote control

## Getting started

See [`lynx_install_guide.docx`](./docs/lynx_install_guide.docx) for the full, step-by-step setup guide, from a blank SD card to a working receiver, or use the one-line installer described in that guide's Section 4.1. The same installer works on every board: it finds out whether it is on a Raspberry Pi or a ROCK 5C, and on the 5C also builds the hardware video stack (about 20 minutes the first time).

Start Lynx, then set your Picotuner's IP address and your site details from the Web Control Portal's Configuration page (⚙️ Config → Picotuner Network Settings). There is no need to hand-edit the config file for this.

## Documentation

- [`lynx_install_guide.docx`](./docs/lynx_install_guide.docx): full setup guide, blank SD card to working receiver
- [`lynx_webui_manual.docx`](./docs/lynx_webui_manual.docx): what every button and field on the Web Control Portal does
- [`lynx_overlay_annotated.pdf`](./docs/lynx_overlay_annotated.pdf): annotated guide to the on-screen display overlay
- [`lynx_diversity_overview.docx`](./docs/lynx_diversity_overview.docx): how diversity reception works, and what's next
- [`slave/README.md`](./slave/README.md): the Remote Rx, a Pi Zero 2 W and a Minitiouner or Knucker at another site sending its picture back over SRT: parts, wiring and installation from a blank SD card
- [`slave/UPDATE-DISCIPLINE.md`](./slave/UPDATE-DISCIPLINE.md): the rules that keep the Update button working on Remote Rx units nobody can reach, and what each one cost to learn
- [`docs/SRT_OUTPUT.md`](./docs/SRT_OUTPUT.md): the SRT output, the Screen output card, and watching it in VLC
- [`docs/MONITORING.md`](./docs/MONITORING.md): SNMP monitoring (the Lynx MIB's `lynxRx` branch), Home Assistant sensors and a dashboard page, and the receiver on Lynx-Tx's teletext MIC page
- [`CHANGELOG.md`](./CHANGELOG.md): what's changed recently, in one place
- [`docs/ROADMAP.md`](./docs/ROADMAP.md): what's being worked on next

## Requirements

> **We recommend the Radxa ROCK 5C with 2 GB of RAM.** For Lynx it is better than a Raspberry Pi 5, and cheaper: hardware 4K decoding and a hardware SRT encoder, and 2 GB is plenty (a working receiver uses under a third of it).
>
> ⚠️ **On a ROCK 5C, read the red box in the install guide's Section 3.1 before installing:** wait for Armbian's first login to finish, set your time zone, and install as your own user, never as root.

- One of:
  - **Raspberry Pi 5** (4 GB or more), running Raspberry Pi OS with Desktop. A Pi 4 also runs Lynx, without 4K.
  - **Radxa ROCK 5C** (the full 5C, not the 5C Lite, which has no GPU; 2 GB is enough), running Armbian Debian 13 (trixie), **Minimal, vendor kernel**. The vendor kernel is the one with Rockchip's video decoder and encoder; Armbian's "current" kernel has neither. The 5C drives 4K with most of the board idle, encodes the SRT output in hardware up to 2160p50, and runs without a desktop. See the install guide's Section 1.3 for choosing between it and a Pi 5.
  - The **ROCK 5T** is Lynx-Tx's board (the transmitter), not a receiver.
- A Picotuner (WinterHill firmware) on the same network
- Optionally, a SiliconDust HDHomeRun for DVB-T/T2/C. The narrow amateur bandwidths are available only on the **HDHR5-2DT** (two tuners) and **HDHR5-4DT** (four tuners), **both now discontinued**, so second-hand only. No other model has them, and SiliconDust know of no other demodulator supporting anything narrower than 1.7 MHz as standard. They have said they would like to make a new model for this. Tuning range 44 to 866 MHz, so 2m and 70cm are usable and 23cm is out of reach
- Optionally, an ATSC model HDHomeRun (the **Flex 4K**) for ATSC 3.0. It tunes any frequency from 44 to 1002 MHz, not just the US channel plan. A DVB-T2 box and an ATSC box can be on the network together; each tune goes to the one that can receive it
- See the install guide for the full system/Python dependency list (`pyshp` is required for the station map)
- Recommended: disable Wi-Fi and Bluetooth and use wired Ethernet

## Contributing

This project is under active development, with new features and fixes being added. Issues and pull requests are welcome, particularly bug reports from receivers in the field.
