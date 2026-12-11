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

# Switch the screen between the kiosk and the Pi's desktop. Installed by
# scripts/setup-pi.sh as /usr/local/sbin/nfc-kiosk-mode; run it as root:
#
#   sudo nfc-kiosk-mode desktop   close the kiosk, show the desktop (or a text login)
#   sudo nfc-kiosk-mode kiosk     back to the kiosk
#
# The kiosk app runs it through systemd-run (System > Close the kiosk app), so it
# keeps going after the kiosk service it stops; the desktop menu's NFC Kiosk
# entry does the same to come back.
set -u
DMS="lightdm gdm3 sddm"
has_unit() { systemctl cat "$1.service" >/dev/null 2>&1; }

case "${1:-}" in
    desktop)
        systemctl stop nfc-kiosk.service
        for dm in $DMS; do
            if has_unit "$dm"; then systemctl start "$dm.service"; exit 0; fi
        done
        # No desktop installed: a text login on the screen instead.
        systemctl start getty@tty1.service
        chvt 1 2>/dev/null || true
        ;;
    kiosk)
        for dm in $DMS; do has_unit "$dm" && systemctl stop "$dm.service"; done
        systemctl stop getty@tty1.service 2>/dev/null || true
        systemctl start nfc-kiosk.service
        ;;
    *)
        echo "usage: $0 desktop|kiosk" >&2
        exit 2
        ;;
esac
