# The plug-and-play Remote Rx card

An image to flash onto a microSD card (8 GB or larger) for a Raspberry Pi Zero 2 W with a Minitiouner, a USB PicoTuner or a Knucker: it works out which is plugged in. The person at the site needs a phone and nothing else.

## Making a card

Raspberry Pi Imager: **Device** Raspberry Pi Zero 2 W, **Operating system** *Use custom* and the image, then the card. Unpack the `.img.xz` first and pick the `.img`: Imager should take either, but on a Mac it had to be unpacked (22 Dec 2026). If it offers customisation, choose no: the card needs none.

## At the site

1. Card in, tuner connected, power on. Within about three minutes a Wi-Fi called **Lynx-Rx-AB12** appears (the last four characters are this receiver's own).
2. Join it with a phone. The set-up page opens by itself; if it doesn't, open `http://4.3.2.1`.
3. Paste or type the Enigma code, choose the site's Wi-Fi and type its password. Town and locator are optional.
4. The set-up Wi-Fi goes away. If it stays away, that's all. If it comes back, join it again: the page says what went wrong.

**The Enigma code** is the hub's joining code. The hub only lists receivers that know its members' joining code, which also tells the receiver which hub to call. It is sent to members separately and isn't in the image. If the code has changed by the time the receiver asks, the set-up Wi-Fi comes back and asks for the new one.

The code only controls who may add a receiver to the hub. The transmission itself is never encrypted: it stays in clear on the air, for anyone to receive.

On the hub's Receivers page it appears as `lynx-rx-ab12`, asking to join, and waits until someone presses Approve. It stays the same request, with the same code, if it is switched off and on. The code is also shown at `http://lynx-rx-ab12.local` from the site's own network, or at `http://` and the receiver's IP address.

| The Pi's green light | |
|---|---|
| Blinking evenly | Its set-up Wi-Fi is up |
| Double beat | On the internet, waiting for Approve or calling the hub |
| Steady | Connected to the hub, no signal |
| Fast flash | Locked, and the picture is going to the hub |
| Short flash every 2 seconds | Connected to the hub, but the tuner isn't working |

## A small display (optional)

A 128 x 64 OLED with four pins (I2C), 0.96" (SSD1306 or SSD1315) or 1.3" (SH1106), shows the callsign, MER, level and whether the picture is reaching the hub; during set-up, which Wi-Fi to join and the six-digit code. Fit it with the power off:

| Display | Pi pin |
|---|---|
| VCC | 1 (3.3 V) |
| SDA | 3 |
| SCL | 5 |
| GND | 9 |

Go by the names on the display, not their order: some makers swap VCC and GND. It is found by itself within half a minute, and nothing changes on a receiver without one. If the picture is two dots out or has rubbish down one edge, it guessed the chip wrong: put `OLED="sh1106"` or `OLED="ssd1306"` in `/etc/lynx-slave.conf`. `flip` turns it upside down (`OLED="sh1106 flip"`), and `off` turns it off. `sudo python3 slave/oled.py --test` says what it found (stop `lynx-setup` first).

**STREAMING** means locked, connected, and stream data going out since the last look. It doesn't mean that anyone is watching.

## It never needs a visit

- If no Wi-Fi it knows works for 2 minutes, or nothing has reached the internet for 10, the set-up page comes back by itself. While it is up, the known networks are tried again every 3 minutes, unless someone is using the page, so a slow router after a power cut mends itself.
- If it is on the internet but the hub doesn't answer for 10 minutes, the set-up page comes back and says so, and the Enigma code can be changed there without typing the Wi-Fi password again. If nobody does, it goes on asking between pages. A code that carries a private address is refused on the page.
- A wrong password typed on the page never replaces one that worked.
- The set-up page can only be used from the receiver's own Wi-Fi. From the site's network there is a status page with nothing to press: callsign, frequency, MER and whether it is streaming.
- **The status page closes 4 hours after switching on**, or after joining a new Wi-Fi from the set-up page, and then nothing listens on the site's network. The receiver carries on. Switch it off and on to open the page again. The set-up page on the receiver's own Wi-Fi isn't affected.
- Refused on the hub's page: it asks again every hour.
- The hub's **Update** updates the set-up page too.

The set-up Wi-Fi is open, so that a phone can join it with nothing to look up. A Wi-Fi password sent over it could be picked up by someone listening nearby in that moment.

**Security updates.** Debian's security updates install by themselves, overnight (`slave/os_updates.py`). The Pi is never restarted for one; the receiver software is, for about half a minute, if a library it uses was updated. Raspberry Pi's own packages, such as the kernel and the Wi-Fi firmware, only change with a new card.

A Knucker needs one thing more, which happens by itself: its driver is fetched from the BATC once the receiver is online, about a minute after the first start with a Knucker plugged in.

## Looking inside

There is no password on the card and SSH is off. To get in, put a public key on the card's boot partition as a file called `authorized_keys`, and start the receiver. Then `ssh pi@lynx-rx-ab12.local`, and `journalctl -u lynx-setup -f`.

## Building the image

```
sudo slave/card/build-card.sh lynx-remote-rx.img.xz
```

See the top of the script for what it needs and its settings. What `in-image.sh` writes outside the checkout (the units, dnsmasq's one line, the card's conf) can only change with a new card; everything else follows the branch.
