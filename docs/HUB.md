# A Remote Rx through a hub

A hub (the BATC box running Lynx-Edge) lets a Remote Rx feed a repeater, and anyone watching, with no ports opened at the Remote Rx **or** at the repeater. Both ends call the hub:

```
Remote Rx --SRT publish:NAME, its passphrase--> hub <--SRT read:NAME-- Lynx (via the bridge)
Remote Rx --heartbeat, control port----------->  hub  ---heartbeat----> Lynx (subscribed by name)
Remote Rx <--signed settings, Update-----------  hub  <--settings------ Lynx
```

The settings stay signed with the key the Remote Rx and its Lynx share. The hub passes them on but never holds that key, and takes a Remote Rx's heartbeat only from the address its passphrase-checked SRT comes from.

## The easy way: a plug-and-play card

A card made from the ready-made image needs no commands: it offers its own Wi-Fi with a set-up page, then asks the hub to join by itself. See [slave/card/README.md](../slave/card/README.md).

## Joining a Remote Rx to the hub: one command

On the Raspberry Pi (a fresh card with Raspberry Pi OS, or a Remote Rx that is already set up), logged in as its normal user:

```
curl -fsSL https://raw.githubusercontent.com/G8YTZ/lynx-datv-receiver/remote-rx-hub/slave/join-hub | bash -s ABCDE FGHIJ ...
```

It fetches or updates the software, installs it (an existing conf and key are kept), then asks the hub to join and shows a six-digit code. On the hub's page the receiver appears at the top, **Receivers asking to join**, with a code. If the two codes match, give it a stream name (and a frequency and symbol rate if it has none) and press **Approve**. Its stream name, passphrase, hub key and settings go to the Pi encrypted, are written into `/etc/lynx-slave.conf`, and lynx-slave restarts. From then on the hub's page manages it.

Why the code: anyone can reach the control port. Each side makes a fresh key pair and the code comes from both public keys, so a stranger in the middle would make the codes differ. Nothing joins until someone approves it on the page. Approving a name that already exists gives that receiver new secrets, which is how an existing receiver is moved over.

The same command repairs a damaged conf: any line that isn't a comment or a setting is taken out (a copy is kept as `/etc/lynx-slave.conf.bak-…`). The conf is only ever read as settings now, never run, so a command pasted into it by mistake can no longer restart the service in a loop.

## Managed from the hub, or from a repeater's Lynx

- **From the hub's page** (the simplest, and what joining sets up): frequency, symbol rate, name, locator, SRT latency and Update are set there. No Lynx is needed at all, though any Lynx can still watch it (`read:NAME`) and subscribe to its heartbeat.
- **From a repeater's Lynx:** the bridge below, with the settings signed by `KEY` as they always were.

The Remote Rx trusts both keys, so either can be withdrawn on its own. Settings carry a version, and the hub's are the time they were saved, so the newest change wins: manage each receiver from one place.

## Its Wi-Fi, from the hub's page

Under a managed receiver, **+ Wi-Fi network** adds a network name and password; Save sends the list with its settings, the passwords encrypted with its hub key. The receiver (Raspberry Pi OS Bookworm or later, which uses NetworkManager) keeps them as `lynx-wifi-1`, `-2`, … with the first preferred, and never touches the network it was set up on. It joins whichever known network is in range, so the way to move a receiver is to add the new site's network, then take it there.

If it can't reach the hub for 3 minutes on Wi-Fi, `lynx-wifi` (a root timer the installer adds) tries the next known network in range, the one that last reached the hub first. A wrong password or a network with no internet therefore can't strand it.

## No one-way streets

Nothing done on the hub's page should need a visit to the receiver. A receiver that has had no SRT connection to the hub for about 2½ minutes, or gets settings it can't check, asks to join again by itself (`lynx-wifi`, every 10 minutes at most; see `journalctl -u lynx-rejoin`), signed with its hub key:

| On the hub's page | What the receiver does |
|---|---|
| New passphrase, rename, new receivers' port | Refused, asks again with its hub key, is let back in by itself with the new details (about 3 min) |
| New hub key | The old key stays accepted for this; it asks again and is given the new one |
| Untick and re-tick *Manage it from here* | Re-ticking gives back the key it had |
| Delete | Asks again, shows on the dashboard as the deleted receiver (its key is kept a year); Approve brings it back |
| Wi-Fi: a wrong network, password or one with no internet | Back to the last network that reached the hub in about 3 min |
| A wrong frequency or symbol rate | Still connected: set it back on the page |
| Update | A version that won't start, or starts but hasn't reached the hub within 10 minutes, is rolled back |
| A new control port | The hub keeps the old one open and tells each receiver the new one; the old closes once every receiver is heard on the new |
| Moving the hub | Add its new address under *Other addresses* first; receivers learn it, and try it once the old one hasn't answered for 4 minutes |

A receiver without a hub key (not managed from the page) asks again too, but waits for Approve.

A receiver not managed from the page can't be told a new control port or address: the old control port stays open for it, and moving the hub would need its join command run again. To move a hub, copy its `lynx_edge_config.json` to the new one, so it knows every receiver's keys.

## By hand, instead of joining

The hub's page shows each managed receiver's settings under *Its settings by hand*: `LYNX_HOST`, `TRANSPORT="srt"`, `SRT_PORT`, `HUB_NAME`, `SRT_PASSPHRASE`, `HUB_CONTROL_PORT` and `HUB_KEY`. Put only `NAME="value"` lines in the conf; keep `KEY` as it is. Then restart lynx-slave as its own command, not in the file.

## At the Lynx that manages it

1. **Config, Remote Rx** as usual: enabled, its key, frequency and so on. Leave the status port at 10997 and the SRT port at 10947 (or whatever is set there). Nothing needs forwarding on the router.
2. The bridge, one per Remote Rx, as a user service beside Lynx. It's two files on their own, so the receiver's own branch stays as it is:

```
B=https://raw.githubusercontent.com/G8YTZ/lynx-datv-receiver/remote-rx-hub
curl -fsSL -o ~/lynx/lynx_hub_bridge.py $B/lynx_hub_bridge.py
mkdir -p ~/.config/lynx-hub-bridge ~/.config/systemd/user
curl -fsSL -o ~/.config/systemd/user/lynx-hub-bridge@.service "$B/lynx-hub-bridge@.service"
cat > ~/.config/lynx-hub-bridge/rx-g4xyz.conf <<'CONF'
HUB=hub.example.org
CONTROL_PORT=9930
VIEW_PORT=9900
STATUS_PORT=10997
SRT_PORT=10947
LOOPBACK=127.0.0.2
CONF
systemctl --user daemon-reload
systemctl --user enable --now lynx-hub-bridge@rx-g4xyz
journalctl --user -u lynx-hub-bridge@rx-g4xyz -f
```

The journal says `subscribed to rx-g4xyz`, then `heartbeat from rx-g4xyz arriving`, and the Remote Rx panel fills in as if it had called directly. A second Remote Rx gets its own conf, with its own status port (and SRT port) from its own Remote Rx slot, and `LOOPBACK=127.0.0.3`.

## Known limits, for now

- The SRT figures on the panel (round trip, loss) are for the last hop inside the receiver, not the internet path. The hub's page shows the real ones for both legs.
- Anyone can subscribe to a receiver's heartbeat on the hub (lock, frequency, callsign, site: what the panel shows publicly anyway). They can't change anything: the Remote Rx refuses settings not signed with its key.
