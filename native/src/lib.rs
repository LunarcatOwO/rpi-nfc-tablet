// rpi-nfc-tablet: touch NFC sign-in kiosk for a Raspberry Pi 4 B
// Created by LunarcatOwO (https://github.com/LunarcatOwO)
// Copyright (C) 2026 LunarcatOwO
// SPDX-License-Identifier: GPL-3.0-or-later
//
// This program is free software: you can redistribute it and/or modify it
// under the terms of the GNU General Public License as published by the Free
// Software Foundation, either version 3 of the License, or (at your option)
// any later version. It comes WITHOUT ANY WARRANTY; see the LICENSE file.

//! PN532 card reader over SPI: the part of the kiosk that never rests.
//
// While nobody taps a card the reader is asked "anything yet?" many times a second,
// all day. This does that asking, plus the PN532's framing and checksums, outside
// Python. Which card is whose, retries and NDEF all stay in Python (nfc_reader.py).
//
// Python calls the pn532_* functions at the bottom through ctypes, which lets its
// other threads run meanwhile. Nothing here waits longer than the timeout it's given.

mod linux;
mod pn532;

use std::ffi::{c_char, c_int, CStr};
use std::panic::{catch_unwind, AssertUnwindSafe};
use std::time::Duration;

use pn532::{Bus, Error, Pn532};

/// Changes whenever the functions below do; native.py refuses any other number.
const ABI: c_int = 1;

// What pn532_command returns instead of a length.
const TIMED_OUT: c_int = -1;
const BAD_REPLY: c_int = -2;
const BUS_ERROR: c_int = -3;

/// Tests plug in a pretend PN532 here: (operation, bytes to send, room for the reply, length).
type Callback = extern "C" fn(c_int, *const u8, *mut u8, usize) -> c_int;

struct CallbackBus(Callback);

impl Bus for CallbackBus {
    fn select(&mut self, on: bool) -> std::io::Result<()> {
        check((self.0)(if on { 0 } else { 1 }, std::ptr::null(), std::ptr::null_mut(), 0))
    }
    fn transfer(&mut self, buf: &mut [u8]) -> std::io::Result<()> {
        let sent = buf.to_vec();
        check((self.0)(2, sent.as_ptr(), buf.as_mut_ptr(), buf.len()))
    }
}

fn check(result: c_int) -> std::io::Result<()> {
    if result == 0 { Ok(()) } else { Err(std::io::Error::other("test bus failed")) }
}

pub struct Handle(Pn532<Box<dyn Bus>>);

#[no_mangle]
pub extern "C" fn pn532_abi() -> c_int {
    ABI
}

/// Open the SPI device and the chip-select pin. NULL (and why, in `error`) if that fails.
///
/// # Safety
/// `device` must be a C string and `error` must have room for `error_len` bytes.
#[no_mangle]
pub unsafe extern "C" fn pn532_open(device: *const c_char, cs_pin: u32, baudrate: u32,
                                    error: *mut u8, error_len: usize) -> *mut Handle {
    let device = CStr::from_ptr(device).to_string_lossy().into_owned();
    match linux::SpiBus::open(&device, cs_pin, baudrate) {
        Ok(bus) => Box::into_raw(Box::new(Handle(Pn532::new(Box::new(bus))))),
        Err(why) => {
            if error_len > 0 {
                let text = why.as_bytes();
                let n = text.len().min(error_len - 1);
                std::ptr::copy_nonoverlapping(text.as_ptr(), error, n);
                *error.add(n) = 0;
            }
            std::ptr::null_mut()
        }
    }
}

#[no_mangle]
pub extern "C" fn pn532_open_test(callback: Callback) -> *mut Handle {
    Box::into_raw(Box::new(Handle(Pn532::new(Box::new(CallbackBus(callback))))))
}

/// Send one command and wait for its answer. Returns how many bytes were put in
/// `reply`, or TIMED_OUT, BAD_REPLY or BUS_ERROR.
///
/// # Safety
/// `handle` must come from pn532_open; `params` and `reply` must match their lengths.
#[no_mangle]
pub unsafe extern "C" fn pn532_command(handle: *mut Handle, command: u8,
                                       params: *const u8, params_len: usize,
                                       reply: *mut u8, reply_len: usize,
                                       timeout_ms: u32) -> c_int {
    let chip = &mut (*handle).0;
    let params = if params_len == 0 { &[][..] } else { std::slice::from_raw_parts(params, params_len) };
    let timeout = Duration::from_millis(timeout_ms.into());
    // A bug in here must never take the kiosk down with it.
    let result = catch_unwind(AssertUnwindSafe(|| chip.command(command, params, reply_len, timeout)));
    match result {
        Ok(Ok(data)) => {
            let n = data.len().min(reply_len);
            if n > 0 {
                std::ptr::copy_nonoverlapping(data.as_ptr(), reply, n);
            }
            n as c_int
        }
        Ok(Err(Error::TimedOut)) => TIMED_OUT,
        Ok(Err(Error::BadReply)) | Err(_) => BAD_REPLY,
        Ok(Err(Error::Bus)) => BUS_ERROR,
    }
}

/// Wake the PN532 up. 0, or BUS_ERROR.
///
/// # Safety
/// `handle` must come from pn532_open.
#[no_mangle]
pub unsafe extern "C" fn pn532_wake(handle: *mut Handle) -> c_int {
    if (*handle).0.wake().is_ok() { 0 } else { BUS_ERROR }
}

/// Close the device and let go of the pin.
///
/// # Safety
/// `handle` must come from pn532_open and not be used again.
#[no_mangle]
pub unsafe extern "C" fn pn532_close(handle: *mut Handle) {
    if !handle.is_null() {
        drop(Box::from_raw(handle));
    }
}
