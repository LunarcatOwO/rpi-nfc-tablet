# rpi-nfc-tablet: touch NFC sign-in kiosk for a Raspberry Pi 4 B
# Created by LunarcatOwO (https://github.com/LunarcatOwO)
# Copyright (C) 2026 LunarcatOwO
# SPDX-License-Identifier: GPL-3.0-or-later
#
# This program is free software: you can redistribute it and/or modify it
# under the terms of the GNU General Public License as published by the Free
# Software Foundation, either version 3 of the License, or (at your option)
# any later version. It comes WITHOUT ANY WARRANTY; see the LICENSE file.

"""The Rust reader driver against a pretend PN532 on a pretend SPI bus.

The same card jobs also run through the Adafruit library, and both must put the
same bytes on the wires: the Adafruit one is known to work on the real reader.
"""

from __future__ import annotations

import ctypes
import sys
import types
from pathlib import Path

import pytest

from nfc_login.hardware import native, nfc_reader
from nfc_login.hardware.nfc_reader import PN532Reader
from nfc_login.tags import ndef

BUILT_HERE = Path(__file__).resolve().parents[1] / "native/target/release/libpn532_native.so"
FIRMWARE = (0x32, 1, 6, 7)


def flip(data) -> bytes:
    """Reverse the bits of each byte: the PN532 sends the lowest one first."""
    return bytes(int(f"{b:08b}"[::-1], 2) for b in data)


class Chip:
    """A PN532 as seen from the wires, with a card on it (or uid=None)."""

    def __init__(self, uid: bytes | None = None):
        self.uid = uid
        self.memory: dict[int, bytes] = {3: bytes([0xE1, 0x10, 0x3E, 0x00])}   # an NTAG215
        self.log: list = []          # what was written, and how many bytes were read
        self.polls = 0               # "ready yet?" questions
        self.busy = 2                # how many of those an answer takes
        self.dead = False            # doesn't answer at all
        self.no_sam = False          # never answers the settings command
        self.says_none = False       # answers "no cards" instead of waiting for one
        self.garble = False          # flips a bit in every answer
        self._selected = False
        self._mode = None
        self._replies: list[bytes] = []
        self._wait = 0

    def select(self, on: bool) -> None:
        assert on != self._selected, "chip select changed twice the same way"
        self._selected, self._mode = on, None

    def transfer(self, sent: bytes) -> bytes:
        assert self._selected
        data = flip(sent)
        if self._mode is None:       # the first byte after selecting says what this is
            self._mode = data[0]
        if self._mode == 2:          # status: streamed for as long as it's selected
            self.polls += 1
            ready = False
            if self._replies and not self.dead:
                self._wait -= 1
                ready = self._wait < 0
            return flip([0xAA] + [1 if ready else 0] * (len(data) - 1))
        if self._mode == 1:
            self.log.append(("write", data[1:]))
            self._run(data[1:])
        elif self._mode == 3:
            self.log.append(("read", len(data) - 1))
            reply = self._replies.pop(0) if self._replies else b""
            self._wait = self.busy
            return flip(b"\x00" + reply.ljust(len(data), b"\x00")[:len(data) - 1])
        else:
            self.log.append(("wake", data))
        return bytes(len(data))

    def _run(self, frame: bytes) -> None:
        assert frame[:3] == b"\x00\x00\xff" and (frame[3] + frame[4]) % 256 == 0
        body = frame[5:5 + frame[3]]
        assert (sum(body) + frame[5 + frame[3]]) % 256 == 0 and body[0] == 0xD4
        self._replies = [b"\x00\x00\xff\x00\xff\x00"]   # ACK
        self._wait = self.busy
        answer = self._answer(body[1], body[2:])
        if answer is None:
            return                   # still looking for a card
        data = bytes([0xD5, body[1] + 1]) + answer
        out = bytearray(b"\x00\x00\xff" + bytes([len(data), -len(data) % 256]) + data
                        + bytes([-sum(data) % 256, 0]))
        if self.garble:
            out[-3] ^= 1
        self._replies.append(bytes(out))

    def _answer(self, command: int, params: bytes) -> bytes | None:
        if command == 0x02:
            return bytes(FIRMWARE)
        if command == 0x14:
            return None if self.no_sam else b""
        if command == 0x4A and self.says_none:
            return b"\x00"
        if command == 0x4A:
            if self.uid is None:
                return None
            return b"\x01\x01\x00\x44\x00" + bytes([len(self.uid)]) + self.uid
        assert command == 0x40 and params[0] == 1
        op, block, data = params[1], params[2], params[3:]
        if op == 0x60:               # unlock with the factory key
            return b"\x00" if data == b"\xff" * 6 + self.uid else b"\x14"
        if op == 0x30:
            return b"\x00" + self.memory.get(block, b"").ljust(16, b"\x00")
        assert op == (0xA0 if len(self.uid) == 4 else 0xA2)
        self.memory[block] = data
        return b"\x00"


# ------------------------------------------------------------ both drivers on a Chip


@pytest.fixture(scope="module")
def lib():
    for path in (native.LIBRARY, BUILT_HERE):
        if path.exists():
            return native.load(path)
    pytest.skip("no Rust driver for this computer (cargo build --release in native/)")


def rust(lib, chip: Chip) -> native.NativePN532:
    @native.TEST_BUS
    def bus(op, tx, rx, length):
        if op == 2:
            ctypes.memmove(rx, chip.transfer(bytes(tx[:length])), length)
        else:
            chip.select(op == 0)
        return 0
    return native.NativePN532(lib=lib, test_bus=bus)


def adafruit(chip: Chip, monkeypatch):
    """open_pn532()'s own Adafruit driver, with stand-ins for the Pi's pin modules."""
    pytest.importorskip("adafruit_pn532")

    class SPI:
        def __init__(self, *_pins): pass
        def try_lock(self): return True
        def unlock(self): pass
        def configure(self, **_kw): pass
        def write(self, buf): chip.transfer(bytes(buf))
        def write_readinto(self, out, into): into[:] = chip.transfer(bytes(out))

    class Pin:
        def __init__(self, _pin): self.high = True
        def switch_to_output(self, value): self.high = value
        value = property(lambda self: self.high,
                         lambda self, v: (setattr(self, "high", v), chip.select(not v)))

    fakes = {"board": {"SCK": 0, "MOSI": 0, "MISO": 0, "D5": 5}, "busio": {"SPI": SPI},
             "digitalio": {"DigitalInOut": Pin, "Direction": None}}
    for name, contents in fakes.items():
        module = types.ModuleType(name)
        vars(module).update(contents)
        monkeypatch.setitem(sys.modules, name, module)
    return nfc_reader.open_pn532({"driver": "python"})


def session(pn532, message: bytes) -> tuple:
    """Everything a card scan does: find it, write its info, read it back."""
    reader = PN532Reader(pn532=pn532, poll_timeout=0.05)
    uid = reader.read_uid()
    reader.write_ndef(message)
    return reader.firmware_version(), uid, reader.ndef_capacity(), reader.read_ndef()


@pytest.mark.parametrize("uid", ["04A1B2C3D4E5F6", "22DD51C1"])   # an NTAG, a MIFARE Classic
def test_same_bytes_on_the_wires_as_the_adafruit_driver(lib, monkeypatch, uid):
    message = ndef.encode_message([ndef.text_record("A07 Taylor " + "x" * 90)])
    ours, theirs = Chip(bytes.fromhex(uid)), Chip(bytes.fromhex(uid))
    one, two = rust(lib, ours), adafruit(theirs, monkeypatch)
    ours.log.clear()
    theirs.log.clear()
    assert session(one, message) == session(two, message)
    assert ours.log == theirs.log and len(ours.log) > 50
    assert ours.memory == theirs.memory


def test_scan(lib):
    chip = Chip(bytes.fromhex("04A1B2C3D4E5F6"))
    message = ndef.encode_message([ndef.text_record("A07 Taylor")])
    assert session(rust(lib, chip), message) == ("PN532 firmware 1.6", "04A1B2C3D4E5F6", 496, message)


def test_no_card_times_out_and_the_next_poll_still_works(lib):
    chip = Chip(None)
    pn532 = rust(lib, chip)
    chip.polls = 0
    assert pn532.read_passive_target(timeout=0.3) is None
    assert 20 < chip.polls < 100      # quick at first, then every 5 ms (not every 1 ms)
    chip.uid = b"\x22\xdd\x51\xc1"
    assert pn532.read_passive_target(timeout=0.3) == chip.uid


def test_an_answer_of_no_cards_is_just_no_card(lib):
    chip = Chip(None)
    pn532 = rust(lib, chip)
    chip.says_none = True
    assert pn532.read_passive_target(timeout=0.1) is None


def test_a_reader_that_refuses_its_settings_doesnt_start(lib):
    chip = Chip(None)
    chip.no_sam = True
    with pytest.raises(RuntimeError, match="settings"):
        rust(lib, chip)


def test_a_silent_or_garbled_reader_is_an_error_not_a_hang(lib):
    chip = Chip(bytes(7))
    pn532 = rust(lib, chip)
    chip.garble = True
    with pytest.raises(RuntimeError):
        pn532.read_passive_target(timeout=0.1)
    chip.garble, chip.dead = False, True
    with pytest.raises(RuntimeError, match="Failed to detect"):
        pn532.firmware_version  # noqa: B018
    assert PN532Reader(pn532=pn532, poll_timeout=0.05).read_uid() is None
    pn532.close()
    with pytest.raises(OSError):
        pn532.read_passive_target(timeout=0.1)


def test_missing_spi_device_says_so(lib):
    with pytest.raises(OSError, match="/dev/no-such-spi"):
        native.NativePN532(device="/dev/no-such-spi", lib=lib)


def test_falls_back_to_the_python_driver(monkeypatch):
    # No library for this computer, one that won't load, no SPI port: all end up here.
    monkeypatch.setattr(native, "load", lambda path=None: (_ for _ in ()).throw(OSError("no")))
    pn532 = None
    with monkeypatch.context() as patch:
        pytest.importorskip("adafruit_pn532")
        chip = Chip(bytes.fromhex("04A1B2C3D4E5F6"))
        real = nfc_reader.open_pn532
        patch.setattr(nfc_reader, "open_pn532", lambda _nfc: real({}))   # driver = "auto"
        pn532 = adafruit(chip, patch)
        assert type(pn532).__name__ == "FastPN532SPI"
        assert PN532Reader(pn532=pn532).read_uid() == "04A1B2C3D4E5F6"
