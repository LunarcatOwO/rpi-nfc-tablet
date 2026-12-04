# rpi-nfc-tablet: touch NFC sign-in kiosk for a Raspberry Pi 4 B
# Created by LunarcatOwO (https://github.com/LunarcatOwO)
# Copyright (C) 2026 LunarcatOwO
# SPDX-License-Identifier: GPL-3.0-or-later
#
# This program is free software: you can redistribute it and/or modify it
# under the terms of the GNU General Public License as published by the Free
# Software Foundation, either version 3 of the License, or (at your option)
# any later version. It comes WITHOUT ANY WARRANTY; see the LICENSE file.

"""A log that survives a reboot, so a freeze or crash leaves something to read."""

# Everything the kiosk logs also goes to logs/kiosk.log in the repo folder
# (kept small: 3 files of 1 MB). Every few minutes it notes the Pi's
# temperature, free memory and power flags, and a hang can be asked to write
# down what every thread was doing (kill -USR1 <pid>; the app does this before
# it restarts a kiosk program that stopped answering).

from __future__ import annotations

import faulthandler
import logging
import logging.handlers
import os
import signal
import subprocess
import threading
import time
from pathlib import Path

LOG_DIR = Path(__file__).resolve().parents[1] / "logs"   # nfc_login/ -> repo folder
HEALTH_MINUTES = 5

log = logging.getLogger("health")


def start(log_dir: Path = LOG_DIR) -> None:
    """Log to logs/kiosk.log too, catch hard crashes, and note the Pi's health."""
    try:
        log_dir.mkdir(exist_ok=True)
        handler = logging.handlers.RotatingFileHandler(
            log_dir / "kiosk.log", maxBytes=1_000_000, backupCount=2, encoding="utf-8")
    except OSError as exc:   # read-only folder: the kiosk still runs, just without the file
        logging.warning("no log file in %s (%s)", log_dir, exc)
        return
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
    logging.getLogger().addHandler(handler)
    # A crash inside C code (or a USR1 from the app) writes every thread's stack here.
    # Kept open for the life of the program, as faulthandler needs.
    crash = open(log_dir / "crash.log", "a", encoding="utf-8")   # noqa: SIM115
    faulthandler.enable(crash)
    faulthandler.register(signal.SIGUSR1, file=crash, all_threads=True, chain=False)
    crash.write(f"--- kiosk started {time.strftime('%Y-%m-%d %H:%M:%S')} pid {os.getpid()}\n")
    crash.flush()
    threading.Thread(target=_health_loop, daemon=True, name="health").start()


def _health_loop() -> None:
    while True:
        try:
            log.info(health_line())
        except Exception:   # never let this take the kiosk down
            log.exception("health check failed")
        time.sleep(HEALTH_MINUTES * 60)


def health_line() -> str:
    """Health note: "temp 61.3 C, memory free 512 of 1849 MB, power 0x0, threads 7, kiosk 45 MB"."""
    parts = []
    try:
        celsius = int(Path("/sys/class/thermal/thermal_zone0/temp").read_text()) / 1000
        parts.append(f"temp {celsius:.1f} C")
    except (OSError, ValueError):
        pass
    try:
        kb = {line.split(":")[0]: int(line.split()[1])
              for line in Path("/proc/meminfo").read_text().splitlines()}
        parts.append(f"memory free {kb['MemAvailable'] // 1024} of {kb['MemTotal'] // 1024} MB")
        parts.append(f"swap used {(kb['SwapTotal'] - kb['SwapFree']) // 1024} MB")
    except (OSError, ValueError, KeyError, IndexError):
        pass
    try:
        # throttled=0x50005: bit 0 under-voltage now, 2 throttled now, 16/18 since boot.
        out = subprocess.run(["vcgencmd", "get_throttled"], capture_output=True,
                             text=True, timeout=5).stdout.strip()
        if "=" in out:
            parts.append(f"power {out.split('=', 1)[1]}")
    except (OSError, subprocess.TimeoutExpired):
        pass
    parts.append(f"threads {threading.active_count()}")
    try:
        rss = next(line for line in Path("/proc/self/status").read_text().splitlines()
                   if line.startswith("VmRSS"))
        parts.append(f"kiosk {int(rss.split()[1]) // 1024} MB")
    except (OSError, StopIteration, ValueError):
        pass
    return ", ".join(parts)
