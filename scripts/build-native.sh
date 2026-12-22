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

# Build the Rust card reader driver (native/) for the Pi and put it where the kiosk
# loads it from. Only needed after changing native/: the built file is committed, so
# the Pi never needs Rust. On a PC this also needs:
#   rustup target add aarch64-unknown-linux-gnu
#   sudo apt install gcc-aarch64-linux-gnu
set -euo pipefail

cd "$(dirname "$0")/../native"
TARGET=aarch64-unknown-linux-gnu
if [ "$(uname -m)" != aarch64 ]; then
    export CARGO_TARGET_AARCH64_UNKNOWN_LINUX_GNU_LINKER=aarch64-linux-gnu-gcc
fi
# Leave this computer's own folder names out of the file.
export RUSTFLAGS="--remap-path-prefix=$PWD=native --remap-path-prefix=$HOME=~"
cargo build --release --locked --target "$TARGET"
install -m 644 "target/$TARGET/release/libpn532_native.so" ../nfc_login/hardware/libpn532_native.aarch64.so
ls -l ../nfc_login/hardware/libpn532_native.aarch64.so
