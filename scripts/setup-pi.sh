#!/usr/bin/env bash
# rpi-nfc-tablet: touch NFC sign-in kiosk for a Raspberry Pi 4 B
# Created by LunarcatOwO (https://github.com/LunarcatOwO)
# Copyright (C) 2026 LunarcatOwO
# SPDX-License-Identifier: GPL-3.0-or-later
#
# This program is free software: you can redistribute it and/or modify it
# under the terms of the GNU General Public License as published by the Free
# Software Foundation, either version 3 of the License, or (at your option)
# any later version. It comes WITHOUT ANY WARRANTY; see the LICENSE file.

# Set up a fresh Raspberry Pi as the sign-in kiosk in one go. Run it from the
# repo folder, as your normal user:
#
#   bash scripts/setup-pi.sh
#
# It runs scripts/install.sh (packages, SPI, database, Python), asks for the
# admin PIN if none is set, installs the kiosk app (electron/), makes the Pi boot
# straight into it with no desktop (systemd/nfc-kiosk.service), turns off screen
# blanking, and offers to reboot.
# Safe to run again: each step skips or repeats harmlessly.
#
# Pass a downloaded nfc-kiosk-*-arm64.deb to install that instead of fetching
# Electron:  bash scripts/setup-pi.sh path/to/nfc-kiosk-0.2.0-arm64.deb
# --skip-admin-pin and --no-reboot leave those two steps out.
set -euo pipefail   # stop at the first error or unset variable

if [ "$(id -u)" -eq 0 ]; then
    echo "Run this as your normal user; it calls sudo itself where needed." >&2
    exit 1
fi

REPO_DIR="$(cd "$(dirname "$0")/.." && pwd)"
ELECTRON_VERSION="45.4.1"          # keep in step with electron/package-lock.json
APP_DIR="$HOME/.local/share/nfc-kiosk"
DEB=""                             # optional .deb to install
ASK_PIN=1
ASK_REBOOT=1
for arg in "$@"; do
    case "$arg" in
        --skip-admin-pin) ASK_PIN=0 ;;
        --no-reboot) ASK_REBOOT=0 ;;
        *) DEB="$arg" ;;
    esac
done
cd "$REPO_DIR"

echo "==> 1/5 Packages, SPI, database and Python (scripts/install.sh)"
bash "$REPO_DIR/scripts/install.sh"

echo "==> 2/5 Admin PIN"
if [ "$ASK_PIN" -eq 0 ]; then
    echo "Skipped (set it later with: .venv/bin/python -m nfc_login.admin set-admin-pin)"
# A tiny Python script: exit code 0 if an admin PIN is already set.
elif .venv/bin/python - <<'PY'
import sys
from nfc_login.app import build_services
from nfc_login.config import load_config
sys.exit(0 if build_services(load_config("config.toml")).users.admin_pin_set() else 1)
PY
then
    echo "Already set (change it with: .venv/bin/python -m nfc_login.admin set-admin-pin)"
else
    .venv/bin/python -m nfc_login.admin set-admin-pin
fi

echo "==> 3/5 Kiosk app (Electron)"
if [ -n "$DEB" ]; then
    bash "$REPO_DIR/electron/install-pi.sh" "$DEB"
else
    # Electron's own prebuilt release, checked against its published checksums.
    sudo apt-get install -y unzip curl libnss3
    ZIP="electron-v$ELECTRON_VERSION-linux-arm64.zip"
    URL="https://github.com/electron/electron/releases/download/v$ELECTRON_VERSION"
    if [ ! -x "$APP_DIR/electron-v$ELECTRON_VERSION/electron" ]; then
        TMP="$(mktemp -d)"
        curl -fL --retry 3 -o "$TMP/$ZIP" "$URL/$ZIP"
        curl -fsSL --retry 3 -o "$TMP/SHASUMS256.txt" "$URL/SHASUMS256.txt"
        # Refuse a download whose checksum doesn't match.
        (cd "$TMP" && grep " \*$ZIP\$" SHASUMS256.txt | sha256sum -c -)
        mkdir -p "$APP_DIR"
        unzip -q -o "$TMP/$ZIP" -d "$APP_DIR/electron-v$ELECTRON_VERSION"
        rm -rf "$TMP"
    fi
    # Chromium's sandbox helper must be owned by root (the .deb does the same).
    sudo chown root:root "$APP_DIR/electron-v$ELECTRON_VERSION/chrome-sandbox"
    sudo chmod 4755 "$APP_DIR/electron-v$ELECTRON_VERSION/chrome-sandbox"
    ln -sfn "$APP_DIR/electron-v$ELECTRON_VERSION" "$APP_DIR/electron"
fi
# What the kiosk service runs (below).
if [ -n "$DEB" ]; then
    KIOSK_EXEC="$(command -v nfc-kiosk)"
else
    KIOSK_EXEC="$APP_DIR/electron/electron $REPO_DIR/electron"
fi

echo "==> 4/5 Boot straight into the kiosk (no desktop), screen always on"
# cage shows one app fullscreen with nothing behind it; systemd restarts it if it
# ever exits, so the screen comes back by itself.
sudo apt-get install -y cage
# The app opened from the desktop's login autostart before; the service does it now.
rm -f "$HOME/.config/autostart/nfc-kiosk.desktop"
sudo install -m 755 "$REPO_DIR/scripts/kiosk-mode.sh" /usr/local/sbin/nfc-kiosk-mode
sed -e "s#__USER__#$(id -un)#" -e "s#__REPO__#$REPO_DIR#g" -e "s#__EXEC__#$KIOSK_EXEC#" \
    "$REPO_DIR/systemd/nfc-kiosk.service" | sudo tee /etc/systemd/system/nfc-kiosk.service >/dev/null
# The app (Close the kiosk app) and the desktop menu (NFC Kiosk) switch between the
# kiosk and the desktop with these two commands, without a password.
MODE="/usr/bin/systemd-run --no-block --collect --unit=nfc-kiosk-mode /usr/local/sbin/nfc-kiosk-mode"
SUDOERS="$(mktemp)"
echo "$(id -un) ALL=(root) NOPASSWD: $MODE desktop, $MODE kiosk" > "$SUDOERS"
sudo visudo -cqf "$SUDOERS"
sudo install -m 440 "$SUDOERS" /etc/sudoers.d/nfc-kiosk
rm -f "$SUDOERS"
# Back to the kiosk from the desktop (after System > Close the kiosk app).
mkdir -p "$HOME/.local/share/applications"
cat > "$HOME/.local/share/applications/nfc-kiosk.desktop" <<EOF
[Desktop Entry]
Type=Application
Name=NFC Kiosk
Comment=Close the desktop and open the NFC sign-in kiosk
Exec=sudo -n $MODE kiosk
Terminal=false
Categories=Utility;
EOF
# The desktop still logs in by itself when it's opened from the kiosk.
if systemctl cat lightdm.service >/dev/null 2>&1; then
    sudo raspi-config nonint do_boot_behaviour B4
fi
sudo raspi-config nonint do_blanking 1           # 1 = screen blanking off
# Boot to text mode: no desktop, no login prompt on the screen, the kiosk instead.
sudo systemctl set-default multi-user.target
sudo systemctl disable getty@tty1.service >/dev/null 2>&1 || true
CMDLINE=/boot/firmware/cmdline.txt; [ -f "$CMDLINE" ] || CMDLINE=/boot/cmdline.txt
if [ -f "$CMDLINE" ]; then
    # No console blanking, and no boot messages flashing up before the kiosk.
    grep -q "consoleblank=0" "$CMDLINE" || sudo sed -i '1 s/$/ consoleblank=0/' "$CMDLINE"
    grep -q "logo.nologo" "$CMDLINE" || sudo sed -i '1 s/$/ logo.nologo quiet loglevel=3/' "$CMDLINE"
fi
sudo systemctl daemon-reload
sudo systemctl enable nfc-kiosk.service

# The kiosk shows a reminder until this has run after an update that changed setup.
rm -f "$REPO_DIR/.setup-needed"
echo "==> 5/5 Done"
echo "After a reboot the kiosk fills the screen by itself, with no desktop behind it. To get to"
echo "the desktop: the gear, the admin PIN, System > Close the kiosk app (or Ctrl+Alt+Q)."
echo "Come back from the desktop menu: NFC Kiosk. Over SSH: sudo nfc-kiosk-mode desktop|kiosk."
echo "Add people on the kiosk: the gear (top right), the admin PIN, People > Add a person."
[ "$ASK_REBOOT" -eq 1 ] || exit 0
read -r -p "Reboot now? [Y/n] " answer
case "$answer" in
    [nN]*) echo "Reboot when you're ready: sudo reboot" ;;
    *) sudo reboot ;;
esac
