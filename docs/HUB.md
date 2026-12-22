# A Remote Rx through a hub

A hub (the BATC box running Lynx-Edge) lets a Remote Rx feed a repeater, and anyone watching, with no ports opened at the Remote Rx **or** at the repeater. Both ends call the hub:

```
Remote Rx --SRT, its own port and passphrase--> hub <--SRT read:NAME-- Lynx (via the bridge)
Remote Rx --heartbeat, control port----------->  hub  ---heartbeat----> Lynx (subscribed by name)
Remote Rx <--signed settings, Update-----------  hub  <--settings------ Lynx
```

The settings stay signed with the key the Remote Rx and its Lynx share. The hub passes them on but never holds that key, and takes a Remote Rx's heartbeat only from the address its passphrase-checked SRT comes from.

## What the hub's owner gives you

For each Remote Rx: its **name** on the hub (`rx-g4xyz`), its **port** (9901 to 9929 on the BATC box) and its **passphrase**. The hub's viewing port is 9900 and its control port 9930.

## At the Remote Rx

Build it as in `slave/README.md`, but clone this branch: `-b remote-rx-hub` in place of `-b beta` in Step 3. Then in `/etc/lynx-slave.conf`:

```
LYNX_HOST="batc.org.uk"
TRANSPORT="srt"
SRT_PORT="9901"
HUB_NAME="rx-g4xyz"
SRT_PASSPHRASE="the passphrase"
#HUB_CONTROL_PORT="9930"
```

Keep `KEY` as it is: that's what the Lynx at the repeater signs its settings with. Then `sudo systemctl restart lynx-slave`. On the hub's page the receiver shows as connected, with its heartbeat (frequency, callsign, site).

## At the Lynx that manages it

1. **Config, Remote Rx** as usual: enabled, its key, frequency and so on. Leave the status port at 10997 and the SRT port at 10947 (or whatever is set there). Nothing needs forwarding on the router.
2. The bridge, one per Remote Rx, as a user service beside Lynx. It's two files on their own, so the receiver's own branch stays as it is:

```
B=https://raw.githubusercontent.com/G8YTZ/lynx-datv-receiver/remote-rx-hub
curl -fsSL -o ~/lynx/lynx_hub_bridge.py $B/lynx_hub_bridge.py
mkdir -p ~/.config/lynx-hub-bridge ~/.config/systemd/user
curl -fsSL -o ~/.config/systemd/user/lynx-hub-bridge@.service "$B/lynx-hub-bridge@.service"
cat > ~/.config/lynx-hub-bridge/rx-g4xyz.conf <<'CONF'
HUB=batc.org.uk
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
