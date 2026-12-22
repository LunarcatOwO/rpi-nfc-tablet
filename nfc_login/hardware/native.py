# rpi-nfc-tablet: touch NFC sign-in kiosk for a Raspberry Pi 4 B
# Created by LunarcatOwO (https://github.com/LunarcatOwO)
# Copyright (C) 2026 LunarcatOwO
# SPDX-License-Identifier: GPL-3.0-or-later
#
# This program is free software: you can redistribute it and/or modify it
# under the terms of the GNU General Public License as published by the Free
# Software Foundation, either version 3 of the License, or (at your option)
# any later version. It comes WITHOUT ANY WARRANTY; see the LICENSE file.

"""The PN532 over SPI through the Rust driver in native/ (built by scripts/build-native.sh)."""

# It does what the Adafruit library does, with the same bytes on the wires, but the
# waiting for a card happens outside Python, so an idle kiosk hardly uses the CPU.
# The methods have the Adafruit names, so PN532Reader can use either one.

from __future__ import annotations

import ctypes
import os
import platform
import threading
from pathlib import Path

ABI = 1                       # must match native/src/lib.rs
LIBRARY = Path(__file__).with_name(f"libpn532_native.{platform.machine()}.so")

# PN532 commands
GET_FIRMWARE_VERSION = 0x02
SAM_CONFIGURATION = 0x14
IN_DATA_EXCHANGE = 0x40
IN_LIST_PASSIVE_TARGET = 0x4A
# Card commands, sent inside IN_DATA_EXCHANGE
CARD_READ = 0x30
CLASSIC_WRITE = 0xA0
NTAG_WRITE = 0xA2

# What pn532_command returns instead of a length
TIMED_OUT, BAD_REPLY, BUS_ERROR = -1, -2, -3

# Only the tests use this: a pretend PN532 in place of the wires.
TEST_BUS = ctypes.CFUNCTYPE(ctypes.c_int, ctypes.c_int, ctypes.POINTER(ctypes.c_uint8),
                            ctypes.POINTER(ctypes.c_uint8), ctypes.c_size_t)


def load(path: str | os.PathLike | None = None):
    """The driver library; OSError if there's none for this computer."""
    lib = ctypes.CDLL(str(path or LIBRARY))
    if lib.pn532_abi() != ABI:
        raise OSError("the Rust reader driver doesn't match this version")
    lib.pn532_open.restype = ctypes.c_void_p
    lib.pn532_open.argtypes = [ctypes.c_char_p, ctypes.c_uint32, ctypes.c_uint32,
                               ctypes.c_char_p, ctypes.c_size_t]
    lib.pn532_open_test.restype = ctypes.c_void_p
    lib.pn532_open_test.argtypes = [TEST_BUS]
    lib.pn532_command.argtypes = [ctypes.c_void_p, ctypes.c_uint8,
                                  ctypes.c_char_p, ctypes.c_size_t,
                                  ctypes.c_char_p, ctypes.c_size_t, ctypes.c_uint32]
    lib.pn532_wake.argtypes = [ctypes.c_void_p]
    lib.pn532_close.argtypes = [ctypes.c_void_p]
    lib.pn532_close.restype = None
    return lib


class NativePN532:
    """A PN532 on SPI. Raises RuntimeError or OSError when it doesn't answer properly."""

    def __init__(self, cs_pin: int = 5, baudrate: int = 1_000_000,
                 device: str = "/dev/spidev0.0", lib=None, test_bus=None):
        self._lib = lib or load()
        self._lock = threading.Lock()   # one command at a time: two mixed up garble both
        self._test_bus = test_bus       # kept, or Python would free it while Rust uses it
        if test_bus is not None:
            self._handle = self._lib.pn532_open_test(test_bus)
        else:
            why = ctypes.create_string_buffer(200)
            self._handle = self._lib.pn532_open(device.encode(), cs_pin, baudrate, why, len(why))
            if not self._handle:
                raise OSError(why.value.decode(errors="replace"))
        try:
            if self._lib.pn532_wake(self._handle) != 0:
                raise OSError("couldn't talk over SPI")
            self.SAM_configuration()
            self.firmware_version   # asks it, so a missing reader is noticed here
        except BaseException:
            self.close()
            raise

    def close(self) -> None:
        """Let go of the SPI port and the pin, so another driver can have them."""
        with self._lock:
            handle, self._handle = self._handle, None
            if handle:
                self._lib.pn532_close(handle)

    def _command(self, command: int, params: bytes = b"", reply_len: int = 0,
                 timeout: float = 1) -> bytes | None:
        """The answer's data, or None if there was no answer in time."""
        reply = ctypes.create_string_buffer(max(reply_len, 1))
        with self._lock:
            if not self._handle:
                raise OSError("the reader is closed")
            n = self._lib.pn532_command(self._handle, command, params, len(params),
                                        reply, reply_len, int(timeout * 1000))
        if n == TIMED_OUT:
            return None
        if n == BUS_ERROR:
            raise OSError("SPI transfer failed")
        if n < 0:
            raise RuntimeError("the PN532's answer was garbled")
        return reply.raw[:n]

    def _card(self, *params: int, data: bytes = b"", reply_len: int = 0) -> bytes | None:
        """One command to the card. The bytes it sent back, or None if it failed."""
        reply = self._command(IN_DATA_EXCHANGE, bytes([1, *params]) + bytes(data), reply_len + 1)
        return reply[1:] if reply and reply[0] == 0 else None

    @property
    def firmware_version(self) -> tuple[int, ...]:
        reply = self._command(GET_FIRMWARE_VERSION, reply_len=4, timeout=0.5)
        if reply is None or len(reply) < 4:
            raise RuntimeError("Failed to detect the PN532")
        return tuple(reply)

    def SAM_configuration(self) -> None:   # noqa: N802 (the Adafruit name)
        # Normal mode, 1 s timeout, IRQ pin on.
        if self._command(SAM_CONFIGURATION, bytes([0x01, 0x14, 0x01])) is None:
            raise RuntimeError("the PN532 didn't confirm its settings")

    def read_passive_target(self, timeout: float = 1) -> bytes | None:
        """Wait for a card; its UID, or None if there isn't one."""
        reply = self._command(IN_LIST_PASSIVE_TARGET, b"\x01\x00", 64, timeout)
        if reply is None or reply[:1] == b"\x00":   # no answer yet, or "no cards"
            return None
        # card count, card number, SENS_RES (2), SEL_RES, UID length, UID
        if len(reply) < 6 or reply[0] != 1 or reply[5] > 7 or len(reply) < 6 + reply[5]:
            raise RuntimeError("the PN532 didn't report one card")
        return reply[6:6 + reply[5]]

    def ntag2xx_read_block(self, page: int) -> bytes | None:
        data = self._card(CARD_READ, page, reply_len=16)
        return data[:4] if data else None

    def ntag2xx_write_block(self, page: int, data: bytes) -> bool:
        return self._card(NTAG_WRITE, page, data=data) is not None

    def mifare_classic_authenticate_block(self, uid: bytes, block: int, key_number: int,
                                          key: bytes) -> bool:
        return self._card(key_number, block, data=bytes(key) + bytes(uid)) is not None

    def mifare_classic_read_block(self, block: int) -> bytes | None:
        return self._card(CARD_READ, block, reply_len=16) or None

    def mifare_classic_write_block(self, block: int, data: bytes) -> bool:
        return self._card(CLASSIC_WRITE, block, data=data) is not None
