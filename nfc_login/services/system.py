# rpi-nfc-tablet: touch NFC sign-in kiosk for a Raspberry Pi 4 B
# Created by LunarcatOwO (https://github.com/LunarcatOwO)
# Copyright (C) 2026 LunarcatOwO
# SPDX-License-Identifier: GPL-3.0-or-later
#
# This program is free software: you can redistribute it and/or modify it
# under the terms of the GNU General Public License as published by the Free
# Software Foundation, either version 3 of the License, or (at your option)
# any later version. It comes WITHOUT ANY WARRANTY; see the LICENSE file.

"""The admin System menu's actions on the Pi itself: system info, Wi-Fi, restart."""

# Runs the Raspberry Pi OS tools (NetworkManager's nmcli, systemctl), with
# "sudo -n" where needed. On a PC without them, actions raise SystemActionError
# and System info leaves out what it can't find.
# Wi-Fi and power calls block (connecting can take 45 s): call them off the UI thread.

from __future__ import annotations

import logging
import os
import shutil
import socket
import subprocess
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import NamedTuple

log = logging.getLogger(__name__)

REPO_DIR = Path(__file__).resolve().parents[2]     # same as updates.REPO_DIR

NMCLI_MISSING = "Wi-Fi setup needs NetworkManager (nmcli), which this Pi doesn't have."
WIFI_OFF = "Wi-Fi is turned off on this Pi."
WRONG_PASSWORD = "Wrong Wi-Fi password, or the network refused it."
WRONG_LOGIN = "Wrong username or password, or the network refused it."
NETWORK_GONE = "Couldn't find that network any more."
NOT_ALLOWED = "The kiosk isn't allowed to change Wi-Fi on this Pi."

THERMAL_FILE = "/sys/class/thermal/thermal_zone0/temp"  # CPU temperature in 1/1000 °C
UPTIME_FILE = "/proc/uptime"                             # seconds since boot
STAT_FILE = "/proc/stat"                                 # CPU time counters, for CPU use
MEMINFO_FILE = "/proc/meminfo"                           # memory totals in kB
HOT_CELSIUS = 85         # the Pi 4 slows itself down here: the temperature bar is full
INFO_WIDTH = 40          # the System info screen fits about this many characters a line
MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun",
          "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")

# Exit codes for "couldn't run it" and "took too long", like a shell uses.
NOT_FOUND = 127
TIMED_OUT = 124

# C.UTF-8 rather than plain C: English messages, but Wi-Fi names with accents or
# emoji still come through intact.
_ENV = {"LC_ALL": "C.UTF-8", "GIT_TERMINAL_PROMPT": "0"}
# -t: terse output, fields split by ":", easy to parse.
_SCAN = ["nmcli", "-t", "-f", "IN-USE,SSID,SIGNAL,SECURITY", "device", "wifi", "list",
         "--rescan"]
_POWER = {"reboot": "restart", "poweroff": "shut down"}  # systemctl verb -> words on screen

_PERMISSION_HINTS = ("not authorized", "insufficient privileges")
# Bits of nmcli's error messages that tell us what went wrong.
# "802-11-wireless-security.psk: property is invalid" etc.: a password nmcli won't take.
_WRONG_PASSWORD_HINTS = ("secrets were required", "no suitable secrets",
                         "802-11-wireless-security.")
_GONE_HINTS = ("no network with ssid", "network could not be found")
# A failed enterprise sign-in: the server turned the login down (or wanted more).
_WRONG_LOGIN_HINTS = ("secrets were required", "no suitable secrets", "802.1x", "supplicant")

# Enterprise (802.1X) sign-in methods: key -> (words on screen, eap, phase2-auth).
# PEAP with MSCHAPv2 is what eduroam and most schools use, so it comes first.
EAP_METHODS = {
    "peap": ("PEAP (MSCHAPv2)", "peap", "mschapv2"),
    "ttls-pap": ("TTLS (PAP)", "ttls", "pap"),
    "ttls-mschapv2": ("TTLS (MSCHAPv2)", "ttls", "mschapv2"),
}
_POLKIT_HINTS = ("authentication required", "access denied", "not authorized")


class SystemActionError(Exception):
    """A friendly, one-line reason shown on the kiosk screen."""


class WifiOffError(SystemActionError):
    """The Wi-Fi radio is switched off; SystemActions.wifi_on() can fix that."""


@dataclass
class WifiNetwork:
    """One network name from a scan (several access points with that name count once)."""
    ssid: str
    signal: int        # 0-100
    secured: bool
    in_use: bool
    enterprise: bool = False   # WPA2/WPA3 Enterprise (802.1X): needs a username too
    label: str = ""            # "open", "WPA2", "WPA3", "enterprise"... for the list

    @property
    def kind(self) -> str:
        """Short security name for the list."""
        return self.label or ("enterprise" if self.enterprise
                              else "locked" if self.secured else "open")


@dataclass
class SavedWifi:
    """A Wi-Fi network the Pi remembers (a NetworkManager profile)."""
    name: str
    uuid: str          # names can repeat; the UUID picks exactly one profile
    active: bool       # the Pi is on it right now


@dataclass
class EnterpriseLogin:
    """What an enterprise network (eduroam, a school's Wi-Fi) asks for."""
    username: str = ""
    password: str = ""
    method: str = "peap"            # a key of EAP_METHODS
    anonymous_identity: str = ""    # outer name some networks want, e.g. "anonymous@school.ca"
    check_cert: bool = False        # check the server against the Pi's trusted certificates
    domain: str = ""                # with check_cert: the server's name must end with this


class _Result(NamedTuple):
    code: int          # 0 = worked; NOT_FOUND / TIMED_OUT when it didn't run or finish
    out: str
    err: str


def local_ip() -> str:
    """This machine's LAN address, "" if it has none. Sends no packets."""
    try:
        # "Connecting" a UDP socket sends nothing, but makes the OS pick the
        # network interface it would use; its address is the one we want.
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("10.255.255.255", 1))
            address = s.getsockname()[0]
    except OSError:
        return ""
    return "" if address == "0.0.0.0" else address


def _read_text(path: str | Path) -> str:
    return Path(path).read_text()


class SystemActions:
    """Runs the Pi's own commands (nmcli, systemctl, ...) for the System menu.

    ``run``, ``read_text``, ``ip`` and ``disk_usage`` can be swapped out so the
    tests work without a real Pi.
    """

    def __init__(self, repo_dir: Path = REPO_DIR, run=subprocess.run, read_text=_read_text,
                 ip=local_ip, disk_usage=shutil.disk_usage):
        self.repo_dir = Path(repo_dir)
        self._run = run
        self._read_text = read_text
        self._ip = ip
        self._disk_usage = disk_usage

    # -- System info ---------------------------------------------------------------

    def version(self) -> str:
        """The running code's commit and date, e.g. "c86efbe (2 Oct 2026)"."""
        result = self._exec(["git", "-C", str(self.repo_dir), "log", "-1", "--format=%h %cs"],
                            10)
        words = result.out.split() if result.code == 0 else []  # ["c86efbe", "2026-10-02"]
        if not words:
            return "unknown"
        try:
            day = date.fromisoformat(words[1])
        except (IndexError, ValueError):
            return words[0]
        return f"{words[0]} ({day.day} {MONTHS[day.month - 1]} {day.year})"

    def info(self) -> list[tuple[str, str, float | None]]:
        """System info as (label, value, meter) for the System info screen, which
        asks again every couple of seconds while it's open. meter is 0-100 for a bar
        (CPU, memory, temperature, disk), else None. Never raises; unknown bits are left out."""
        items = [
            ("Host", _quiet(socket.gethostname), None),
            ("IP", _quiet(self._ip) or "not connected", None),
            ("Wi-Fi", _quiet(self.current_wifi) or "not connected", None),
            ("Version", _quiet(self.version) or "unknown", None),
            _quiet(self._cpu_use),
            _quiet(self._memory),
            _quiet(self._cpu_temp),
            _quiet(self._free_space),
            _quiet(self._uptime),
            _quiet(self._power),
        ]
        return [(label, value, None if meter is None else round(meter, 1))
                for label, value, meter in (item for item in items if item and item[1])]

    def info_lines(self) -> list[str]:
        """info() as short "Label: value" lines."""
        return [_trim(f"{label}: {value}", INFO_WIDTH) for label, value, _ in self.info()]

    def _cpu_use(self):
        # /proc/stat's first line adds up time spent busy and idle since boot; the
        # change since the last look is how busy the CPU is now.
        fields = [int(n) for n in self._read_text(STAT_FILE).splitlines()[0].split()[1:]]
        idle, total = fields[3] + (fields[4] if len(fields) > 4 else 0), sum(fields)
        last_idle, last_total = getattr(self, "_cpu_last", (0, 0))
        self._cpu_last = (idle, total)
        if total <= last_total:
            return None
        busy = 100 * (1 - (idle - last_idle) / (total - last_total))
        busy = min(max(busy, 0), 100)
        return ("CPU", f"{busy:.0f}%", busy)

    def _memory(self):
        kb = {}
        for line in self._read_text(MEMINFO_FILE).splitlines():   # "MemTotal:  3884332 kB"
            name, _, rest = line.partition(":")
            kb[name] = int(rest.split()[0])
        total, free = kb["MemTotal"], kb["MemAvailable"]
        used = total - free
        return ("Memory", f"{used / 1e6:.1f} of {total / 1e6:.1f} GB", 100 * used / total)

    def _cpu_temp(self):
        celsius = int(self._read_text(THERMAL_FILE).strip()) / 1000
        return ("CPU temp", f"{celsius:.1f} °C", min(max(100 * celsius / HOT_CELSIUS, 0), 100))

    def _free_space(self):
        disk = self._disk_usage(self.repo_dir)
        total = getattr(disk, "total", 0)
        used = 100 * (total - disk.free) / total if total else None
        return ("Free space", f"{disk.free / 1e9:.1f} GB", used)

    def _uptime(self):
        minutes = int(float(self._read_text(UPTIME_FILE).split()[0])) // 60
        days, minutes = divmod(minutes, 24 * 60)
        hours, minutes = divmod(minutes, 60)
        if days:
            return ("Up", f"{days}d {hours}h", None)
        return ("Up", f"{hours}h {minutes}m" if hours else f"{minutes}m", None)

    def _power(self):
        warning = self._power_line()
        return ("Power supply", warning.split(": ", 1)[1], None) if warning else None

    def _power_line(self) -> str | None:
        """Only shown when the Pi's power supply has been too weak (a common cause of
        flaky card reads); None when all is well or this isn't a Pi."""
        result = self._exec(["vcgencmd", "get_throttled"], 5)
        if result.code != 0 or "=" not in result.out:
            return None
        flags = int(result.out.split("=", 1)[1].strip(), 16)  # "throttled=0x50000"
        # Bit 0: under-voltage right now. Bit 16: under-voltage at some point since boot.
        if flags & 0x1:
            return "Power supply: too weak now!"
        if flags & 0x10000:
            return "Power supply: dipped since boot"
        return None

    # -- Wi-Fi ---------------------------------------------------------------------

    def current_wifi(self) -> str | None:
        """Name of the Wi-Fi network the Pi is on, None if none (or no nmcli)."""
        # --rescan no: answer from what NetworkManager already knows, instantly.
        result = self._exec(["nmcli", "-t", "-f", "ACTIVE,SSID", "device", "wifi", "list",
                             "--rescan", "no"], 5)
        if result.code != 0:
            return None
        for line in result.out.splitlines():
            fields = _terse_fields(line)
            if len(fields) == 2 and fields[0] == "yes" and fields[1]:  # "yes:MyNetwork"
                return fields[1]
        return None

    def wifi_networks(self) -> list[WifiNetwork]:
        """Scan for networks: the one in use first, then strongest first."""
        result = self._nmcli([*_SCAN, "yes"], 20)  # --rescan yes: a fresh scan
        if result.code not in (0, NOT_FOUND, TIMED_OUT):
            # NetworkManager sometimes refuses a fresh scan (one just ran, or it's busy
            # connecting); what it saw last time is still worth showing.
            cached = self._nmcli([*_SCAN, "no"], 10)
            if cached.code == 0 and cached.out.strip():
                result = cached
        if result.code == NOT_FOUND:
            raise SystemActionError(NMCLI_MISSING)
        networks = _parse_scan(result.out) if result.code == 0 else []
        if not networks and self._wifi_off():
            raise WifiOffError(WIFI_OFF)  # the menu then offers to switch it on
        if result.code != 0:
            raise SystemActionError(_scan_error(result))
        log.info("Wi-Fi scan: %d network(s)", len(networks))
        return networks

    def wifi_on(self) -> None:
        """Switch the Wi-Fi radio on. It takes a few seconds before a scan finds anything."""
        result = self._nmcli(["nmcli", "radio", "wifi", "on"], 15)
        if result.code == NOT_FOUND:
            raise SystemActionError(NMCLI_MISSING)
        if result.code != 0:
            reason = _short(result.err or result.out, 50) or "unknown error"
            raise SystemActionError(f"Couldn't turn Wi-Fi on: {reason}")
        log.info("Wi-Fi radio switched on")

    def wifi_connect(self, ssid: str, password: str | None) -> str:
        """Join a network (the Pi remembers it). Returns the Pi's IP address, "" if unknown."""
        if not ssid:
            raise SystemActionError("Pick a Wi-Fi network first.")
        argv = ["nmcli", "--wait", "30", "device", "wifi", "connect", ssid]
        if password:
            # --ask makes nmcli read the password from stdin. A command-line argument
            # could be seen by any program on the Pi (and sudo logs it).
            argv.insert(1, "--ask")
        saved = self._saved_connections()  # to tell a new profile from an old one
        log.info("Wi-Fi: connecting to %r", ssid)
        result = self._nmcli(argv, 45, password + "\n" if password else None)
        if result.code == 0:
            ip = _quiet(self._ip) or ""
            log.info("Wi-Fi: connected to %r, IP %s", ssid, ip or "unknown")
            return ip
        if saved is not None and ssid not in saved:
            # Don't keep the profile nmcli just made (say, with a mistyped password):
            # the Pi would keep trying it at every boot.
            self._nmcli(["nmcli", "connection", "delete", "id", ssid], 15)
        message = _connect_error(result, password)
        log.info("Wi-Fi: couldn't connect to %r: %s", ssid, message)
        raise SystemActionError(message)

    def wifi_connect_enterprise(self, ssid: str, login: EnterpriseLogin) -> str:
        """Join a WPA2/WPA3 Enterprise network with a username and password.

        Returns the Pi's IP address, "" if unknown. `nmcli device wifi connect` can't
        do 802.1X, so this makes the profile itself, then brings it up.
        """
        if not ssid:
            raise SystemActionError("Pick a Wi-Fi network first.")
        if not login.username.strip():
            raise SystemActionError("Type the username first.")
        if not login.password:
            raise SystemActionError("Type the password first.")
        if any(ch in login.password for ch in "\r\n"):
            raise SystemActionError("The password can't have line breaks.")
        _label, eap, phase2 = EAP_METHODS.get(login.method, EAP_METHODS["peap"])
        saved = self._saved_connections()
        if saved is not None and ssid in saved:
            # An old profile (another password, or a home-style one) would get in the way.
            self._nmcli(["nmcli", "connection", "delete", "id", ssid], 15)
        log.info("Wi-Fi: connecting to %r (enterprise, %s)", ssid, login.method)
        # Everything but the password goes on the command line.
        add = ["nmcli", "connection", "add", "type", "wifi", "con-name", ssid, "ssid", ssid,
               "autoconnect", "yes", "wifi-sec.key-mgmt", "wpa-eap",
               "802-1x.eap", eap, "802-1x.phase2-auth", phase2,
               "802-1x.identity", login.username.strip(),
               "802-1x.anonymous-identity", login.anonymous_identity.strip(),
               "802-1x.password-flags", "0",          # 0: NetworkManager keeps the password
               "802-1x.system-ca-certs", "yes" if login.check_cert else "no",
               "802-1x.domain-suffix-match",
               login.domain.strip() if login.check_cert else ""]
        result = self._nmcli(add, 15)
        if result.code == 0:
            # The password goes in through nmcli's editor on stdin, so no other
            # program on the Pi can see it (a command-line argument shows in ps).
            # (The editor drops spaces at the very start and end of a password.)
            script = f"set 802-1x.password {login.password}\nsave persistent\nquit\n"
            edit = ["nmcli", "connection", "edit", "id", ssid]
            result = self._nmcli(edit, 15, script)
            if (result.code == 0 and "successfully updated" not in result.out.lower()
                    and _mentions(result, _PERMISSION_HINTS)):
                result = self._exec(["sudo", "-n", *edit], 15, script)  # it exits 0 anyway
            if result.code != 0 or "successfully updated" not in result.out.lower():
                # Its output repeats what it was given, so it's never shown or logged.
                result = _Result(1, "", "Couldn't save the Wi-Fi password.")
        if result.code == 0:
            result = self._nmcli(["nmcli", "--wait", "30", "connection", "up", "id", ssid], 45)
        if result.code == 0:
            ip = _quiet(self._ip) or ""
            log.info("Wi-Fi: connected to %r, IP %s", ssid, ip or "unknown")
            return ip
        # Don't keep a profile that doesn't work: the Pi would retry it at every boot.
        self._nmcli(["nmcli", "connection", "delete", "id", ssid], 15)
        message = _connect_error(result, login.password, enterprise=True)
        log.info("Wi-Fi: couldn't connect to %r: %s", ssid, message)
        raise SystemActionError(message)

    def saved_wifi(self) -> list[SavedWifi]:
        """The Wi-Fi networks the Pi remembers: the one in use first, then by name."""
        result = self._exec(["nmcli", "-t", "-f", "NAME,UUID,TYPE,ACTIVE",
                             "connection", "show"], 10)
        if result.code == NOT_FOUND:
            raise SystemActionError(NMCLI_MISSING)
        if result.code != 0:
            reason = _short(result.err or result.out, 50) or "unknown error"
            raise SystemActionError(f"Couldn't read the saved networks: {reason}")
        saved = []
        for line in result.out.splitlines():
            fields = _terse_fields(line)
            # TYPE is "802-11-wireless" or "wifi" (it depends on the nmcli version); skip wired, VPN...
            if len(fields) == 4 and fields[2] in ("802-11-wireless", "wifi") and fields[1]:
                saved.append(SavedWifi(fields[0], fields[1], fields[3] == "yes"))
        saved.sort(key=lambda n: (not n.active, n.name.lower()))
        return saved

    def forget_wifi(self, network: SavedWifi) -> None:
        """Delete a saved network, so the Pi never joins it by itself again. If the
        Pi is on it now, it disconnects (and joins another saved one if it can)."""
        result = self._nmcli(["nmcli", "connection", "delete", "uuid", network.uuid], 20)
        if result.code == NOT_FOUND:
            raise SystemActionError(NMCLI_MISSING)
        if result.code != 0 and "unknown connection" not in (result.err + result.out).lower():
            # (Already gone counts as forgotten.)
            if _mentions(result, _PERMISSION_HINTS):
                reason = "the kiosk isn't allowed to."
            else:
                reason = _short(result.err or result.out, 50) or "unknown error"
            log.info("Wi-Fi: couldn't forget %r: %s", network.name, reason)
            raise SystemActionError(f"Couldn't forget {network.name}: {reason}")
        log.info("Wi-Fi: forgot %r", network.name)

    def _saved_connections(self) -> set[str] | None:
        """Names of the network profiles NetworkManager has saved, None if unknown."""
        result = self._exec(["nmcli", "-t", "-f", "NAME", "connection", "show"], 10)
        if result.code != 0:
            return None
        return {_terse_fields(line)[0] for line in result.out.splitlines() if line}

    def _wifi_off(self) -> bool:
        """True if the Wi-Fi radio is switched off (in software or by a switch)."""
        result = self._exec(["nmcli", "-t", "-f", "WIFI-HW,WIFI", "radio"], 5)
        return result.code == 0 and "disabled" in _terse_fields(result.out.strip())

    # -- Power ---------------------------------------------------------------------

    def power(self, action: str) -> None:
        """Restart ("reboot") or shut down ("poweroff") the Pi."""
        if action not in _POWER:
            raise ValueError(f"unknown power action: {action!r}")
        log.info("power: %s requested", action)
        # sudo first (the Pi's desktop user has it without a password); then plain
        # systemctl, which polkit allows for the user logged in at the screen.
        for argv in (["sudo", "-n", "systemctl", action],
                     ["systemctl", "--no-ask-password", action]):
            result = self._exec(argv, 30)
            if result.code == 0:
                return  # the Pi is going down
        # Both failed: explain using the last attempt's error.
        if result.code != NOT_FOUND and _mentions(result, _POLKIT_HINTS):
            reason = "the kiosk isn't allowed to."
        else:
            reason = _short(result.err or result.out, 50) or "unknown error"
        log.warning("power: %s failed: %s", action, reason)
        raise SystemActionError(f"Couldn't {_POWER[action]} the Pi: {reason}")

    # -- Running commands ----------------------------------------------------------

    def _exec(self, argv: list[str], timeout: float, stdin: str | None = None) -> _Result:
        """Run a command. Never raises: a missing tool or a hang comes back as a result."""
        env = {**os.environ, **_ENV}
        env.pop("LANGUAGE", None)       # it would override LC_ALL for messages
        try:
            # Nothing may ever wait for typing: without input, stdin is empty.
            feed = ({"input": stdin} if stdin is not None
                    else {"stdin": subprocess.DEVNULL})
            done = self._run(argv, capture_output=True, text=True, encoding="utf-8",
                             errors="replace", timeout=timeout, env=env, **feed)
        except FileNotFoundError:
            return _Result(NOT_FOUND, "", f"{argv[0]} isn't installed")
        except subprocess.TimeoutExpired:
            return _Result(TIMED_OUT, "", "it took too long")
        except OSError as exc:
            return _Result(126, "", exc.strerror or "couldn't run it")
        return _Result(done.returncode, done.stdout or "", done.stderr or "")

    def _nmcli(self, argv: list[str], timeout: float, stdin: str | None = None) -> _Result:
        """Run nmcli; if NetworkManager says we're not allowed, try once more with sudo."""
        result = self._exec(argv, timeout, stdin)
        if result.code in (0, NOT_FOUND, TIMED_OUT) or not _mentions(result, _PERMISSION_HINTS):
            return result
        retry = self._exec(["sudo", "-n", *argv], timeout, stdin)  # -n: never ask for a password
        if retry.code == NOT_FOUND or retry.err.lstrip().startswith("sudo:"):
            return result       # no sudo, or it wanted a password: report the first error
        return retry


def _terse_fields(line: str) -> list[str]:
    """Split one line of `nmcli -t` output. Values escape ':' and '\\' with a backslash."""
    fields, field = [], []
    chars = iter(line)
    for ch in chars:
        if ch == "\\":
            field.append(next(chars, ""))  # keep the escaped character as it is
        elif ch == ":":
            fields.append("".join(field))
            field = []
        else:
            field.append(ch)
    fields.append("".join(field))
    return fields


def _parse_scan(output: str) -> list[WifiNetwork]:
    """IN-USE,SSID,SIGNAL,SECURITY lines -> one entry per network name, best first."""
    found: dict[str, WifiNetwork] = {}
    for line in output.splitlines():
        fields = _terse_fields(line)
        if len(fields) != 4 or fields[1].strip() in ("", "--"):
            continue        # a hidden network (no name), or a line we don't understand
        in_use, ssid, signal, security = fields
        kind = _security_label(security)
        network = WifiNetwork(ssid, _signal(signal), kind != "open", in_use.strip() == "*",
                              kind == "enterprise", kind)
        seen = found.get(ssid)
        if seen is None:
            found[ssid] = network
            continue
        # The same name on several access points (mesh, or 2.4 and 5 GHz).
        seen.signal = max(seen.signal, network.signal)
        seen.in_use = seen.in_use or network.in_use
        seen.secured = seen.secured or network.secured
        if network.enterprise and not seen.enterprise:
            seen.enterprise, seen.label = True, network.label
    # Sort: the network in use first (False sorts before True), then strongest, then A-Z.
    return sorted(found.values(), key=lambda n: (not n.in_use, -n.signal, n.ssid.lower()))


def _security_label(security: str) -> str:
    """nmcli's SECURITY ("WPA1 WPA2", "WPA2 802.1X", "WPA3", "OWE", "") -> a short name."""
    parts = security.upper().split()
    if "802.1X" in parts:
        return "enterprise"     # WPA2/WPA3 Enterprise: username and password
    for name in ("WPA3", "WPA2", "WEP"):
        if name in parts:
            return name
    if "WPA1" in parts:
        return "WPA"
    # "OWE" (Enhanced Open) is encrypted but has no password; "--" or "" is open.
    return "open" if not parts or parts in (["--"], ["OWE"]) else "locked"


def _signal(text: str) -> int:
    """Signal strength text -> 0-100 (0 if it isn't a number)."""
    try:
        return min(100, max(0, int(text.strip())))
    except ValueError:
        return 0


def _mentions(result: _Result, hints: tuple[str, ...]) -> bool:
    """True if the command's output contains any of the hints (ignoring case)."""
    text = f"{result.err}\n{result.out}".lower()
    return any(hint in text for hint in hints)


def _scan_error(result: _Result) -> str:
    """A short on-screen reason for a failed Wi-Fi scan."""
    if result.code == TIMED_OUT:
        return "The Wi-Fi scan took too long. Try again."
    if _mentions(result, _PERMISSION_HINTS):
        return "The kiosk isn't allowed to scan for Wi-Fi on this Pi."
    return f"Wi-Fi scan failed: {_short(result.err or result.out, 60) or 'unknown error'}"


def _connect_error(result: _Result, password: str | None, enterprise: bool = False) -> str:
    """A short on-screen reason for a failed connect (never containing the password)."""
    if result.code == NOT_FOUND:
        return NMCLI_MISSING
    if result.code == TIMED_OUT or _mentions(result, ("timeout expired",)):
        return "The network didn't answer in time. Try again."
    if enterprise and _mentions(result, _WRONG_LOGIN_HINTS):
        return WRONG_LOGIN
    if not enterprise and _mentions(result, ("802-1x",)):
        return "That network needs a username too (enterprise Wi-Fi)."
    if _mentions(result, _WRONG_PASSWORD_HINTS):
        return WRONG_PASSWORD if password else "That network needs a password."
    if _mentions(result, _GONE_HINTS):
        return NETWORK_GONE
    if _mentions(result, _PERMISSION_HINTS):
        return NOT_ALLOWED
    message = _short(result.err or result.out)
    if not message or (password and password in message):
        return "Couldn't connect to that network."
    return message


def _short(text: str, limit: int = 80) -> str:
    """The last line of a command's error output, without "Error: ", cut to fit."""
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    last = lines[-1].removeprefix("Error: ") if lines else ""
    return _trim(last, limit)


def _trim(text: str, limit: int) -> str:
    """Cut text to ``limit`` characters, ending with … if it was cut."""
    return text if len(text) <= limit else text[:limit - 1].rstrip() + "…"


def _quiet(func):
    """func(), or None if it raised: for the info screen, which must always show."""
    try:
        return func()
    except Exception:
        log.debug("system info: %s failed", getattr(func, "__name__", func), exc_info=True)
        return None
