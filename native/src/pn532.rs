// rpi-nfc-tablet: touch NFC sign-in kiosk for a Raspberry Pi 4 B
// Created by LunarcatOwO (https://github.com/LunarcatOwO)
// Copyright (C) 2026 LunarcatOwO
// SPDX-License-Identifier: GPL-3.0-or-later
//
// This program is free software: you can redistribute it and/or modify it
// under the terms of the GNU General Public License as published by the Free
// Software Foundation, either version 3 of the License, or (at your option)
// any later version. It comes WITHOUT ANY WARRANTY; see the LICENSE file.

//! How to talk to a PN532 over SPI: select it, send a frame, wait, read the answer.

use std::io;
use std::thread::sleep;
use std::time::{Duration, Instant};

// The first byte of every transfer says what it is.
const DATA_WRITE: u8 = 0x01;
const STATUS_READ: u8 = 0x02;
const DATA_READ: u8 = 0x03;

const TO_PN532: u8 = 0xD4;
const FROM_PN532: u8 = 0xD5;
const ACK: [u8; 6] = [0x00, 0x00, 0xFF, 0x00, 0xFF, 0x00];

// Most answers take a few ms, so ask every 1 ms at first. Past that it's waiting for
// someone to tap a card, where 5 ms can't be noticed and leaves the CPU asleep.
const EAGER: Duration = Duration::from_millis(20);
const EAGER_PAUSE: Duration = Duration::from_millis(1);
const PAUSE: Duration = Duration::from_millis(5);

/// The wires: the chip-select pin, and bytes out and in at the same time.
pub trait Bus {
    fn select(&mut self, on: bool) -> io::Result<()>;
    fn transfer(&mut self, buf: &mut [u8]) -> io::Result<()>;
}

impl Bus for Box<dyn Bus> {
    fn select(&mut self, on: bool) -> io::Result<()> {
        (**self).select(on)
    }
    fn transfer(&mut self, buf: &mut [u8]) -> io::Result<()> {
        (**self).transfer(buf)
    }
}

#[derive(Debug, PartialEq)]
pub enum Error {
    TimedOut,
    BadReply,
    Bus,
}

impl From<io::Error> for Error {
    fn from(_: io::Error) -> Self {
        Error::Bus
    }
}

pub struct Pn532<B: Bus> {
    bus: B,
}

impl<B: Bus> Pn532<B> {
    pub fn new(bus: B) -> Self {
        Self { bus }
    }

    pub fn wake(&mut self) -> Result<(), Error> {
        self.selected(|bus| {
            bus.transfer(&mut [0x00])?;
            sleep(Duration::from_millis(10));
            Ok(())
        })
    }

    /// Send a command; the answer's data, without its framing. The timeout covers the
    /// chip's "got it" and its answer separately.
    pub fn command(&mut self, command: u8, params: &[u8], reply_len: usize,
                   timeout: Duration) -> Result<Vec<u8>, Error> {
        self.write(&frame(command, params)?)?;
        self.wait_ready(timeout)?;
        if self.read(ACK.len())? != ACK {
            return Err(Error::BadReply);
        }
        self.wait_ready(timeout)?;
        // 9 more bytes than the data: framing (7), direction and command.
        let raw = self.read(reply_len + 9)?;
        parse(&raw, command)
    }

    /// Run `work` with the chip selected, and always deselect it after.
    fn selected<T>(&mut self, work: impl FnOnce(&mut B) -> io::Result<T>) -> Result<T, Error> {
        self.bus.select(true)?;
        let result = work(&mut self.bus);
        self.bus.select(false)?;
        Ok(result?)
    }

    fn write(&mut self, frame: &[u8]) -> Result<(), Error> {
        let mut buf = Vec::with_capacity(frame.len() + 1);
        buf.push(DATA_WRITE);
        buf.extend_from_slice(frame);
        flip(&mut buf);
        self.selected(|bus| bus.transfer(&mut buf))
    }

    fn read(&mut self, count: usize) -> Result<Vec<u8>, Error> {
        let mut buf = vec![0; count + 1];
        buf[0] = DATA_READ;
        flip(&mut buf);
        self.selected(|bus| bus.transfer(&mut buf))?;
        flip(&mut buf);
        buf.remove(0);
        Ok(buf)
    }

    fn wait_ready(&mut self, timeout: Duration) -> Result<(), Error> {
        let start = Instant::now();
        let ready = self.selected(|bus| loop {
            let mut buf = [STATUS_READ.reverse_bits(), 0x00];
            bus.transfer(&mut buf)?;
            if buf[1].reverse_bits() == 0x01 {
                return Ok(true);
            }
            let waited = start.elapsed();
            if waited >= timeout {
                return Ok(false);
            }
            let pause = if waited < EAGER { EAGER_PAUSE } else { PAUSE };
            sleep(pause.min(timeout - waited));
        })?;
        if ready { Ok(()) } else { Err(Error::TimedOut) }
    }
}

/// The PN532 sends each byte lowest bit first; the Pi can only do highest first.
fn flip(buf: &mut [u8]) {
    for byte in buf {
        *byte = byte.reverse_bits();
    }
}

fn sum(bytes: &[u8]) -> u8 {
    bytes.iter().fold(0, |total, b| total.wrapping_add(*b))
}

/// 00 00 FF, length, length checksum, D4, command, params, checksum, 00
fn frame(command: u8, params: &[u8]) -> Result<Vec<u8>, Error> {
    let len = u8::try_from(params.len() + 2).map_err(|_| Error::BadReply)?;
    let mut out = vec![0x00, 0x00, 0xFF, len, len.wrapping_neg(), TO_PN532, command];
    out.extend_from_slice(params);
    out.push(sum(&out[5..]).wrapping_neg());
    out.push(0x00);
    Ok(out)
}

/// The data inside an answer to `command`, once both checksums are right.
fn parse(raw: &[u8], command: u8) -> Result<Vec<u8>, Error> {
    // Any number of zeros may come before the FF.
    let start = raw.iter().position(|b| *b != 0).ok_or(Error::BadReply)?;
    let rest = &raw[start..];
    if start == 0 || rest[0] != 0xFF || rest.len() < 3 || rest[1].wrapping_add(rest[2]) != 0 {
        return Err(Error::BadReply);
    }
    let len = rest[1] as usize;
    let body = rest.get(3..3 + len + 1).ok_or(Error::BadReply)?;   // data + its checksum
    if sum(body) != 0 || len < 2 || body[0] != FROM_PN532 || body[1] != command.wrapping_add(1) {
        return Err(Error::BadReply);
    }
    Ok(body[2..len].to_vec())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn frames_match_the_manual() {
        // GetFirmwareVersion, as printed in the PN532 user manual.
        assert_eq!(frame(0x02, &[]).unwrap(),
                   [0x00, 0x00, 0xFF, 0x02, 0xFE, 0xD4, 0x02, 0x2A, 0x00]);
        assert_eq!(frame(0x40, &[0; 254]), Err(Error::BadReply));   // too long for one frame
    }

    #[test]
    fn answers_are_checked() {
        let good = [0x00, 0x00, 0xFF, 0x06, 0xFA, 0xD5, 0x03, 0x32, 0x01, 0x06, 0x07, 0xE8, 0x00];
        assert_eq!(parse(&good, 0x02).unwrap(), [0x32, 0x01, 0x06, 0x07]);
        assert_eq!(parse(&good, 0x4A), Err(Error::BadReply));       // someone else's answer
        // One flipped bit anywhere that matters is caught, and nothing cut short crashes.
        for i in 2..12 {
            let mut bad = good;
            bad[i] ^= 0x10;
            assert_eq!(parse(&bad, 0x02), Err(Error::BadReply), "byte {i}");
        }
        for n in 0..12 {
            assert_eq!(parse(&good[..n], 0x02), Err(Error::BadReply), "{n} bytes");
        }
        assert_eq!(parse(&[0; 20], 0x02), Err(Error::BadReply));
        assert_eq!(parse(&[0xFF; 20], 0x02), Err(Error::BadReply));
        // The chip's own "syntax error" frame.
        assert_eq!(parse(&[0x00, 0x00, 0xFF, 0x01, 0xFF, 0x7F, 0x81, 0x00], 0x02), Err(Error::BadReply));
    }
}
