// rpi-nfc-tablet: touch NFC sign-in kiosk for a Raspberry Pi 4 B
// Created by LunarcatOwO (https://github.com/LunarcatOwO)
// Copyright (C) 2026 LunarcatOwO
// SPDX-License-Identifier: GPL-3.0-or-later
//
// This program is free software: you can redistribute it and/or modify it
// under the terms of the GNU General Public License as published by the Free
// Software Foundation, either version 3 of the License, or (at your option)
// any later version. It comes WITHOUT ANY WARRANTY; see the LICENSE file.

//! The Pi's SPI port (/dev/spidev0.0) and a GPIO pin, through the Linux kernel.
//
// The numbers and layouts below are the kernel's own, from <linux/spi/spidev.h> and
// <linux/gpio.h>. They're part of its fixed interface, so they don't change.

use std::ffi::{c_int, c_ulong};
use std::fs::{File, OpenOptions};
use std::io;
use std::os::fd::{AsRawFd, FromRawFd};

use crate::pn532::Bus;

extern "C" {
    fn ioctl(fd: c_int, request: c_ulong, ...) -> c_int;
}

const SPI_WR_MODE: c_ulong = 0x4001_6B01;
const SPI_WR_BITS: c_ulong = 0x4001_6B03;
const SPI_WR_SPEED: c_ulong = 0x4004_6B04;
const SPI_MESSAGE_1: c_ulong = 0x4020_6B00;

#[repr(C)]
#[derive(Default)]
struct SpiTransfer {
    tx_buf: u64,
    rx_buf: u64,
    len: u32,
    speed_hz: u32,
    delay_usecs: u16,
    bits_per_word: u8,
    cs_change: u8,
    tx_nbits: u8,
    rx_nbits: u8,
    word_delay_usecs: u8,
    pad: u8,
}

const GPIO_CHIP_INFO: c_ulong = 0x8044_B401;
const GPIO_GET_LINE: c_ulong = 0xC250_B407;
const GPIO_SET_VALUES: c_ulong = 0xC010_B40F;
const GPIO_OUTPUT: u64 = 1 << 3;
const GPIO_ATTR_VALUES: u32 = 2;

#[repr(C)]
struct ChipInfo {
    name: [u8; 32],
    label: [u8; 32],
    lines: u32,
}

#[repr(C)]
#[derive(Clone, Copy, Default)]
struct LineAttribute {
    id: u32,
    padding: u32,
    values: u64,
    mask: u64,
}

#[repr(C)]
struct LineRequest {
    offsets: [u32; 64],
    consumer: [u8; 32],
    flags: u64,
    num_attrs: u32,
    config_padding: [u32; 5],
    attrs: [LineAttribute; 10],
    num_lines: u32,
    event_buffer_size: u32,
    padding: [u32; 5],
    fd: i32,
}

#[repr(C)]
struct LineValues {
    bits: u64,
    mask: u64,
}

fn call<T>(file: &File, request: c_ulong, arg: &mut T) -> io::Result<()> {
    // SAFETY: every request above is paired with the struct the kernel expects for it.
    if unsafe { ioctl(file.as_raw_fd(), request, arg as *mut T) } < 0 {
        return Err(io::Error::last_os_error());
    }
    Ok(())
}

pub struct SpiBus {
    spi: File,
    cs: File,
    baudrate: u32,
}

impl SpiBus {
    pub fn open(device: &str, cs_pin: u32, baudrate: u32) -> Result<Self, String> {
        let open = || -> io::Result<File> {
            let spi = OpenOptions::new().read(true).write(true).open(device)?;
            call(&spi, SPI_WR_MODE, &mut 0u8)?;
            call(&spi, SPI_WR_BITS, &mut 8u8)?;
            call(&spi, SPI_WR_SPEED, &mut { baudrate })?;
            Ok(spi)
        };
        let spi = open().map_err(|e| format!("{device}: {e}"))?;
        let cs = output_pin(cs_pin).map_err(|e| format!("GPIO {cs_pin}: {e}"))?;
        Ok(Self { spi, cs, baudrate })
    }
}

/// The header pins' GPIO chip. The Pi has others too (its LEDs, the power chip).
fn header_chip() -> io::Result<File> {
    for n in 0..16 {
        let Ok(chip) = OpenOptions::new().read(true).write(true).open(format!("/dev/gpiochip{n}")) else {
            continue;
        };
        let mut info = ChipInfo { name: [0; 32], label: [0; 32], lines: 0 };
        if call(&chip, GPIO_CHIP_INFO, &mut info).is_ok() && info.label.starts_with(b"pinctrl-") {
            return Ok(chip);
        }
    }
    Err(io::Error::new(io::ErrorKind::NotFound, "no usable /dev/gpiochip for the header pins"))
}

/// Take a pin as an output, starting high (the PN532 not selected).
fn output_pin(pin: u32) -> io::Result<File> {
    let chip = header_chip()?;
    let mut request = LineRequest {
        offsets: [0; 64], consumer: [0; 32], flags: GPIO_OUTPUT, num_attrs: 1,
        config_padding: [0; 5], attrs: [LineAttribute::default(); 10], num_lines: 1,
        event_buffer_size: 0, padding: [0; 5], fd: -1,
    };
    request.offsets[0] = pin;
    request.consumer[..9].copy_from_slice(b"nfc-kiosk");
    request.attrs[0] = LineAttribute { id: GPIO_ATTR_VALUES, padding: 0, values: 1, mask: 1 };
    call(&chip, GPIO_GET_LINE, &mut request)?;
    // SAFETY: the kernel just gave us this descriptor and nothing else owns it.
    Ok(unsafe { File::from_raw_fd(request.fd) })
}

impl Bus for SpiBus {
    fn select(&mut self, on: bool) -> io::Result<()> {
        // Low selects the chip.
        call(&self.cs, GPIO_SET_VALUES, &mut LineValues { bits: (!on).into(), mask: 1 })
    }

    fn transfer(&mut self, buf: &mut [u8]) -> io::Result<()> {
        // The kernel copies what's sent before it writes the answer, so one buffer does both.
        let address = buf.as_mut_ptr() as u64;
        let mut message = SpiTransfer {
            tx_buf: address, rx_buf: address, len: buf.len() as u32,
            speed_hz: self.baudrate, bits_per_word: 8, ..Default::default()
        };
        call(&self.spi, SPI_MESSAGE_1, &mut message)
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::mem::size_of;

    /// Each request number carries its struct's size; a layout mistake shows up here.
    #[test]
    fn layouts_match_the_kernel() {
        let size = |request: c_ulong| (request >> 16 & 0x3FFF) as usize;
        assert_eq!(size(SPI_MESSAGE_1), size_of::<SpiTransfer>());
        assert_eq!(size(GPIO_CHIP_INFO), size_of::<ChipInfo>());
        assert_eq!(size(GPIO_GET_LINE), size_of::<LineRequest>());
        assert_eq!(size(GPIO_SET_VALUES), size_of::<LineValues>());
    }
}
