# RPi NFC Tablet

A sign-in / sign-out kiosk for a Raspberry Pi 4 B that works like a tablet. Tap
an NFC card on the reader to sign in, tap again to sign out. No card? Type your
ID on the screen. Hours are kept in MariaDB, and a "who's here" list and a
leaderboard sit beside the start screen. Everything is done by touch: there is
no keypad and no buzzer.

![Start screen](docs/images/tablet-start.png)

![After a scan](docs/images/tablet-signed-in.png)

![Leaderboard](docs/images/tablet-leaderboard.png)

How each part works is explained in comments in the code itself, starting from
`nfc_login/__init__.py`.

## Hardware and wiring

- Raspberry Pi 4 B
- 7 inch 1024x600 IPS HDMI touchscreen (5-point capacitive, USB touch, built-in speakers)
- Elechouse PN532 V3 in SPI mode
- NTAG215 cards (NTAG213/216 and MIFARE Classic 1K work too)

| Part | Connections |
|---|---|
| Screen picture | Pi micro-HDMI port 0 (the one by the USB-C power) to the screen's HDMI IN |
| Screen touch and power | Pi USB port to the screen's "5V IN+TOUCH" micro USB |
| PN532 (DIP switches: 1 OFF, 2 ON) | VCC 17 (3.3 V), GND 6, SCK 23, MISO 21, MOSI 19, SS 29 |

PN532 pin numbers are the Pi's physical pin numbers. Sounds (sign in, sign out,
errors) come out of the screen's speakers over HDMI. If they're silent, pick the
HDMI output from the speaker icon on the Pi's desktop, and turn them off with
`sounds = false` in `config.toml` if you'd rather have quiet. The sounds are short
wooden knocks in `nfc_login/ui/sounds/`, made by `scripts/make_sounds.py`.

If the picture doesn't fill the screen, add `video=HDMI-A-1:1024x600@60` to the
end of the line in `/boot/firmware/cmdline.txt` and reboot.

A card tapped while someone is in admin or on the leaderboard screen still signs
in or out: a small pop-up says so and the screen stays where it was.

### The clock

The Pi has no clock battery, so after being off it starts at the time it was
shut down and gets the real time once it's online. The kiosk keeps working
offline either way. When the clock jumps (getting the real time, daylight
saving, a new time zone), every session recorded since the kiosk started moves
by the same amount, so nobody gains or loses hours. A slow or hot Pi doesn't
change the time either: it comes from a hardware timer, not from counting CPU work.

## Install on the Pi

On Raspberry Pi OS (64-bit, desktop):

```bash
git clone https://github.com/LunarcatOwO/rpi-nfc-tablet.git ~/rpi-nfc-tablet && bash ~/rpi-nfc-tablet/scripts/setup-pi.sh
```

The script asks for your sudo password and an admin PIN, then reboots. After
that the Pi boots straight into the kiosk, without starting the desktop: a system
service (`nfc-kiosk.service`) runs the app inside cage, which shows one app
fullscreen with nothing behind it. If the app ever exits or crashes, the service
starts it again within a few seconds.

- **Get to the desktop:** admin, then **System → Close the kiosk app** (or
  Ctrl+Alt+Q on a keyboard). Card scans don't count while it's closed.
- **Back to the kiosk:** open **NFC Kiosk** from the desktop menu, or restart the Pi.
- **Over SSH:** `sudo nfc-kiosk-mode desktop` or `sudo nfc-kiosk-mode kiosk`;
  `journalctl -u nfc-kiosk -n 100` shows the app's recent output.
- **A text console:** Ctrl+Alt+F2 on a keyboard plugged into the Pi.

To update, open admin, then **System → Install update** when **⬇ Update** shows by
the clock. You can also update by hand: `cd ~/rpi-nfc-tablet && git pull`, then
restart the app.

## Using it

- **Sign in or out:** hold your card on the reader.
- **No card:** tap **No card? Type my ID**, tap your team, then type your number
  (mentors and captains type just the number). Check it's you, then tap **Sign in**.
  The welcome / goodbye screen goes away by itself; tap anywhere to skip it.
- **Back:** the arrow at the top left, or swipe in from the left edge of the screen.
- **Here now / Leaderboard:** tap the tabs, or swipe the list sideways. Tap **Name**, **Sub-team** or **Time in** above "Here now" to sort it (saved on the Pi; Hours > Who is here has the same choice on **S**).
- **Leaderboard screen:** tap **Leaderboard** on the start screen for everyone's
  rank, then **Find someone's rank** to search by name. Results say your rank;
  tap one to see yourself lit up in the whole list. Lists scroll by dragging.
- **Admin:** the gear at the top right, then the admin PIN. You stay signed in to
  do as many things as you like (each one goes back to its menu) until you tap
  **Sign out**, or nobody touches the screen for 2 minutes.

Admin has three parts. **People**: add, enroll cards, remove cards, change team,
rename, deactivate, list deactivated, and find someone by name (their page has
everything you can change about them, including people brought over from the
old system who have no team yet, and **Delete**, which erases someone with
their cards and hours in every season; deactivate keeps the hours), and **Change ID**, which gives them a new ID and keeps their cards and hours; the letter is the team, so a new letter moves them, and if someone already has that ID it offers to swap the two). Every "user ID" screen also has **Search by
name**. **Hours**: add/subtract, sign someone in or out, who's here, sign
everyone out, new season, past seasons, and scheduled sign-out (times each day
when everyone still signed in is signed out, each either counting their hours up
to then or not), and sign-in blocks (times on chosen days when nobody can sign
in, e.g. during class; signing out still works, and admins can still sign
people in), and the sign-in log (every sign-in, sign-out and hour change, newest
first, with how it happened: card, typed ID, admin, timeout, scheduled; a person's
page has **Sign-in log** for just them). **System**: info,
updates, Wi-Fi (open, WPA/WPA2/WPA3 and enterprise networks like eduroam), admin PIN, restart/close/minimize the app, restart/shut down the
Pi. The side list jumps between them. Only admins can enroll cards, and anything
that can't be undone asks "are you sure?" first.

### Admin PIN

The first PIN is set during setup with no questions asked. After that, changing
it (System → Change the admin PIN, or `.venv/bin/python -m nfc_login.admin set-admin-pin`)
asks for the current PIN first. On the command line, 3 wrong tries lock changing
it for 15 minutes. Forgot it? On the Pi run
`sudo .venv/bin/python -m nfc_login.admin set-admin-pin --forgot` and type `RESET`.

Anyone on the network can open the live "who's here" page at
`http://<pi-address>:8080/`, and the admin page is at `/admin`.
For the command-line admin tool, run `.venv/bin/python -m nfc_login.admin --help`.
Old cards from [aesom-e/attendance](https://github.com/aesom-e/attendance) keep
working. Bring over that system's data with `admin import-legacy --help`.

### If it freezes or goes black

The app restarts a kiosk program that stops answering for 30 s, and reloads the
screen if it crashes. Either way it's written down in `logs/` in the repo folder,
which survives a reboot: `app.log` (what the app saw), `kiosk.log` (the kiosk's
log, with temperature, free memory and power flags every 5 minutes) and
`crash.log` (what the kiosk was doing when it froze). Also check
`vcgencmd get_throttled` (anything but `0x0` means the power supply dipped or it
got hot) and `journalctl -b -1 -k | tail -50` for the boot before a reboot.

### The Rust reader driver

Waiting for a card is done by a small Rust library in `native/`, already built
for the Pi (`nfc_login/hardware/libpn532_native.aarch64.so`), so the Pi doesn't need
Rust. If it can't start, the kiosk uses the Python driver by itself; `logs/kiosk.log`
says which one it picked, and `driver = "python"` under `[hardware.nfc]` in
`config.toml` always uses the Python one. After changing `native/`, run
`bash scripts/build-native.sh`.

## Try it without hardware

```bash
pip install -r requirements.txt
cp config.example.toml config.toml   # set the database login
python3 -m nfc_login.admin init-db --create-database
python3 -m nfc_login --simulate      # then open http://127.0.0.1:8081/
```

A box in the corner pretends to tap a card. The desktop app is in `electron/`.
Run it with `npm install && npm run simulate`, or build the Pi package with
`npm run dist:pi`.

## Tests

```bash
pip install -r requirements-dev.txt
pytest                                     # unit tests
NFC_LOGIN_TEST_DB_USER=root pytest         # plus database tests (needs MariaDB)
```

## License

Created by [LunarcatOwO](https://github.com/LunarcatOwO). Released under the
GNU General Public License v3.0 or later. See [LICENSE](LICENSE).
