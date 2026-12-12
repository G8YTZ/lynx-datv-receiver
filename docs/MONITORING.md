# Monitoring Lynx-Rx over SNMP

Lynx-Rx answers SNMP like the rest of the Lynx family (Lynx-Tx, Lynx Deck and Lynx-Edge). So a repeater's monitoring (Home Assistant, a network monitor, or Lynx-Tx's own teletext MIC page) can see what the receiver is doing: what's on screen, the station and its operator, the signal, and the board's health.

- **Read-only, SNMP v2c, community `lynx`.** Nothing can be changed over SNMP.
- **The objects are the `lynxRx` branch of the Lynx MIB,** `mibs/LYNX-MIB.txt`, at `.1.3.6.1.4.1.8072.9999.1.2`. It's the same file in every Lynx repository, so one copy loaded into a monitoring system names the whole family.
- **It comes from the receiver itself.** snmpd hands every request to `tools/lynx-rx-snmp-agent.py`, which serves the list the receiver publishes at `/api/snmp` (built by `snmp_oids()` in `lynx_app.py`). New objects therefore arrive with an ordinary update.

## Setting it up

The installer sets it up (`install/setup_snmp.sh`), and so does Update Now on a receiver where sudo needs no password (a Raspberry Pi as installed). **On a ROCK 5C (Armbian), sudo asks for your password**, so run it once by hand:

```
bash ~/lynx/install/setup_snmp.sh
```

It installs snmpd, opens it to the network, puts the agent and the MIB in place, and restarts snmpd. Then check:

```
snmpwalk -v2c -c lynx localhost .1.3.6.1.4.1.8072.9999.1.2
```

From another machine, use the receiver's address instead of `localhost`. It must be allowed to reach the receiver on UDP 161.

## What it reports

| No. | Object | What it says |
|---|---|---|
| 1 | `lynxRxState` | 1 Receiving (a station locked, or something on screen), 2 Searching, 3 Idle, 4 Tuner offline (a Picotuner that has stopped answering), 5 Not answering (Lynx itself) |
| 2 | `lynxRxMode` | `rf`, `stream`, `dvbt` or `idle` |
| 3 | `lynxRxSource` | What is on screen: Rx 1, Rx 2, a Remote Rx's or USB Minitiouner's name, or a stream's name |
| 4 to 6 | `lynxRxCallsign`, `lynxRxOperator`, `lynxRxLocator` | The station, with its first name and square from QRZ (empty while searching) |
| 7 | `lynxRxFrequency` | kHz: where it is tuned or scanning while it searches, the station's frequency once locked |
| 8 | `lynxRxSymbolRate` | kS/s: the rate set while it searches, the station's once locked |
| 9, 10 | `lynxRxMer`, `lynxRxMargin` | Hundredths of a dB, while locked |
| 11 | `lynxRxLevel` | Tenths of a dBm, while locked (Picotuner firmware with a level table) |
| 12 | `lynxRxModcod` | Such as `QPSK 3/4` |
| 13, 14 | `lynxRxVideo`, `lynxRxAudio` | Such as `1080p25 HEVC` and `AAC`: what the receiver decodes, or what the tuner reports when the picture is not on its own screen |
| 15 to 17 | `lynxRxTunerOnline`, `lynxRxDiversity`, `lynxRxTriWatch` | TruthValue: 1 yes, 2 no |
| 18 | `lynxRxPlayerRestarts` | Times the player has been restarted since Lynx started |
| 19, 20 | `lynxRxCpuTemp`, `lynxRxFanPercent` | Tenths of a degree C; fan in % (0 where none is under control) |
| 21 to 23 | `lynxRxUptime`, `lynxRxCpuLoad`, `lynxRxDiskFreeMB` | Seconds since Lynx started; load as % of all cores; free space |
| 24 | `lynxRxVersion` | Branch and commit, such as `beta 399deab` |
| 25 | `lynxRxBatcOnline` | TruthValue: BATC's stream list is reachable |
| 26, 27 | `lynxRxRemotes`, `lynxRxRemotesDown` | Remote Rx switched on, and how many are not answering: **the one to alarm on** (0 is healthy) |
| 30 | `lynxRxRemoteTable` | A row per Remote Rx (including a USB Minitiouner): index, name, state (1 receiving, 2 searching, 3 not answering), callsign, frequency (kHz), its own square, symbol rate set (kS/s) |

## Home Assistant

Two files, in the same style as Lynx-Tx's:

- [`home-assistant/lynx_rx_configuration.yaml`](./home-assistant/lynx_rx_configuration.yaml): The SNMP sensors for every object and the first Remote Rx. It also has template sensors that turn the numbers into words (Receiving, Searching and so on, and the station as "G8YTZ Justin, JO01AJ"), and binary sensors to alarm on: the receiver at fault, and a Remote Rx down.
- [`home-assistant/lynx_rx_dashboard.yaml`](./home-assistant/lynx_rx_dashboard.yaml): One whole dashboard view. It shows the receiver's state in green, amber or red; what's on screen and the station; frequency, symbol rate, MODCOD and codecs; gauges for MER, margin and level, with a 24-hour graph; the Remote Rx; and the board's temperature, load and fan.

Search both files for `CHANGE-ME` (the receiver's address). To name the sensors after another receiver, replace `GB3OO` and `gb3oo` in both files.

## On air: the MIC page

A Lynx-Tx with LynxFax teletext shows the whole Lynx MIB on its **MIC page** (Monitoring & Information Centre, page 643 by default), a unit to a subpage. That covers the transmitter itself, Lynx Deck, Lynx-Edge, Lynx-Rx and an APC UPS. Add the receiver's address to the MIC card's "Other units" on Lynx-Tx's page. The community is `lynx`, the MIC's default, so the address on its own will do. The receiver then appears on its own subpages, in the same words and units as above, with the station, the signal and the Remote Rx table, and with "-" for figures that don't apply while it searches.
