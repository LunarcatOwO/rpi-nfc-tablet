# rpi-nfc-tablet: touch NFC sign-in kiosk for a Raspberry Pi 4 B
# Created by LunarcatOwO (https://github.com/LunarcatOwO)
# Copyright (C) 2026 LunarcatOwO
# SPDX-License-Identifier: GPL-3.0-or-later
#
# This program is free software: you can redistribute it and/or modify it
# under the terms of the GNU General Public License as published by the Free
# Software Foundation, either version 3 of the License, or (at your option)
# any later version. It comes WITHOUT ANY WARRANTY; see the LICENSE file.

"""The kiosk's system actions (nfc_login/services/system.py), with fake commands."""

from __future__ import annotations

import logging
import subprocess
from types import SimpleNamespace

import pytest

from nfc_login.services.system import (
    NETWORK_GONE,
    NMCLI_MISSING,
    WIFI_OFF,
    WRONG_LOGIN,
    WRONG_PASSWORD,
    EnterpriseLogin,
    SavedWifi,
    SystemActionError,
    SystemActions,
    WifiNetwork,
    WifiOffError,
)

PASSWORD = "hunter2-secret"
SCAN = ["nmcli", "-t", "-f", "IN-USE,SSID,SIGNAL,SECURITY", "device", "wifi", "list",
        "--rescan"]
CONNECT = ["nmcli", "--wait", "30", "device", "wifi", "connect"]
ASK = ["nmcli", "--ask", "--wait", "30", "device", "wifi", "connect"]     # with a password
SAVED = ["nmcli", "-t", "-f", "NAME", "connection", "show"]
RADIO = ["nmcli", "-t", "-f", "WIFI-HW,WIFI", "radio"]


def ok(out=""):
    return SimpleNamespace(returncode=0, stdout=out, stderr="")


def fail(err, code=1):
    return SimpleNamespace(returncode=code, stdout="", stderr=err)


class FakeRun:
    """Stands in for subprocess.run. Rules are (argv prefix, answer); the first matching
    prefix answers with a result or raises an exception. Unmatched commands are "not
    installed"."""

    def __init__(self, *rules):
        self.rules = list(rules)
        self.calls = []
        self.kwargs = []

    def __call__(self, argv, **kwargs):
        self.calls.append(list(argv))
        self.kwargs.append(kwargs)
        for prefix, answer in self.rules:
            if list(argv[:len(prefix)]) == list(prefix):
                if isinstance(answer, BaseException):
                    raise answer
                return answer
        raise FileNotFoundError(2, "No such file or directory", argv[0])


def files(contents):
    def read_text(path):
        if str(path) not in contents:
            raise FileNotFoundError(2, "No such file or directory", str(path))
        return contents[str(path)]
    return read_text


def actions(run, read_text=None, ip="192.168.1.50", tmp_path=None):
    return SystemActions(repo_dir=tmp_path or ".", run=run, read_text=read_text or files({}),
                         ip=lambda: ip, disk_usage=lambda _path: SimpleNamespace(free=12.3e9))


# -- Scanning -------------------------------------------------------------------


def test_scan_parses_escaped_colons_and_backslashes():
    run = FakeRun((SCAN, ok("*:Home\\:Net:72:WPA2\n"
                            ":Cafe\\\\Guest:40:--\n"
                            ":Open Spot:55:\n"
                            ":Office:30:WPA1 WPA2\n")))
    assert actions(run).wifi_networks() == [
        WifiNetwork("Home:Net", 72, secured=True, in_use=True, label="WPA2"),
        WifiNetwork("Open Spot", 55, secured=False, in_use=False, label="open"),
        WifiNetwork("Cafe\\Guest", 40, secured=False, in_use=False, label="open"),
        WifiNetwork("Office", 30, secured=True, in_use=False, label="WPA2"),
    ]
    assert run.calls == [[*SCAN, "yes"]]
    assert run.kwargs[0]["timeout"] == 20 and run.kwargs[0]["capture_output"]
    assert run.kwargs[0]["text"] and run.kwargs[0]["env"]["LC_ALL"].startswith("C")


def test_scan_merges_access_points_skips_hidden_and_sorts():
    run = FakeRun((SCAN, ok(":Office:30:WPA2\n"
                            "::90:WPA2\n"               # hidden network: no name
                            ":Gym:65:WPA3\n"
                            "*:Office:20:WPA2\n"        # in use, but a weaker access point
                            ":Office:80:WPA2\n"
                            ":Lab:65:WPA2\n"
                            "garbage line\n")))
    assert actions(run).wifi_networks() == [
        WifiNetwork("Office", 80, secured=True, in_use=True, label="WPA2"),
        WifiNetwork("Gym", 65, secured=True, in_use=False, label="WPA3"),
        WifiNetwork("Lab", 65, secured=True, in_use=False, label="WPA2"),
    ]


def test_scan_tells_the_security_types_apart():
    run = FakeRun((SCAN, ok(":School:90:WPA2 802.1X\n"
                            ":eduroam:80:WPA1 WPA2 802.1X\n"
                            ":Home:70:WPA2 WPA3\n"
                            ":Old Router:60:WEP\n"
                            ":Older:50:WPA1\n"
                            ":Library:40:OWE\n"
                            ":Mixed:30:WPA2\n"
                            ":Mixed:20:WPA3 802.1X\n")))
    found = {n.ssid: (n.kind, n.secured, n.enterprise) for n in actions(run).wifi_networks()}
    assert found == {
        "School": ("enterprise", True, True),
        "eduroam": ("enterprise", True, True),
        "Home": ("WPA3", True, False),
        "Old Router": ("WEP", True, False),
        "Older": ("WPA", True, False),
        "Library": ("open", False, False),        # Enhanced Open: no password
        "Mixed": ("enterprise", True, True),      # one access point wants a username
    }


def test_scan_with_nothing_around_is_an_empty_list():
    run = FakeRun((SCAN, ok("")), (RADIO, ok("enabled:enabled\n")))
    assert actions(run).wifi_networks() == []


def test_scan_without_nmcli_says_so():
    run = FakeRun()
    with pytest.raises(SystemActionError) as caught:
        actions(run).wifi_networks()
    assert str(caught.value) == NMCLI_MISSING


def test_scan_with_wifi_switched_off():
    run = FakeRun((SCAN, fail("Error: Scanning not allowed while unavailable.")),
                  (RADIO, ok("enabled:disabled\n")),
                  (["nmcli", "radio", "wifi", "on"], ok()))
    with pytest.raises(WifiOffError) as caught:
        actions(run).wifi_networks()
    assert str(caught.value) == WIFI_OFF
    actions(run).wifi_on()
    assert run.calls[-1] == ["nmcli", "radio", "wifi", "on"]


def test_refused_scan_falls_back_to_the_networks_seen_last():
    run = FakeRun(([*SCAN, "yes"], fail("Error: Scanning not allowed immediately following "
                                         "previous scan.")),
                  ([*SCAN, "no"], ok(":Office:50:WPA2\n")))
    assert actions(run).wifi_networks() == [WifiNetwork("Office", 50, True, False, label="WPA2")]


def test_failed_scan_gives_a_short_reason():
    run = FakeRun((SCAN, fail("Error: NetworkManager is not running.")),
                  (RADIO, fail("Error: NetworkManager is not running.")))
    with pytest.raises(SystemActionError) as caught:
        actions(run).wifi_networks()
    assert str(caught.value) == "Wi-Fi scan failed: NetworkManager is not running."


def test_scan_hanging_is_cut_off():
    run = FakeRun((SCAN, subprocess.TimeoutExpired("nmcli", 20)), (RADIO, ok("enabled:enabled")))
    with pytest.raises(SystemActionError, match="took too long"):
        actions(run).wifi_networks()


def test_saved_wifi_lists_only_wifi_profiles():
    out = ("Wired connection 1:aaa:802-3-ethernet:yes\n"
           "zoo:bbb:802-11-wireless:no\n"
           "Home\\:Net:ccc:802-11-wireless:yes\n"
           "Alpha:ddd:wifi:no\n"
           "lo:eee:loopback:yes\n")
    run = FakeRun((["nmcli", "-t", "-f", "NAME,UUID,TYPE,ACTIVE"], ok(out)))
    assert actions(run).saved_wifi() == [SavedWifi("Home:Net", "ccc", True),
                                         SavedWifi("Alpha", "ddd", False),
                                         SavedWifi("zoo", "bbb", False)]
    with pytest.raises(SystemActionError) as caught:
        actions(FakeRun()).saved_wifi()
    assert str(caught.value) == NMCLI_MISSING


def test_forget_wifi_deletes_by_uuid():
    net = SavedWifi("Cafe Net", "ccc", False)
    run = FakeRun((["nmcli", "connection", "delete"], ok("Connection deleted")))
    actions(run).forget_wifi(net)
    assert run.calls == [["nmcli", "connection", "delete", "uuid", "ccc"]]
    # NetworkManager says no: sudo is tried, and its error is the one shown.
    run = FakeRun((["nmcli", "connection", "delete"], fail("Error: Not authorized")),
                  (["sudo", "-n", "nmcli"], fail("Error: insufficient privileges")))
    with pytest.raises(SystemActionError) as caught:
        actions(run).forget_wifi(net)
    assert str(caught.value) == "Couldn't forget Cafe Net: the kiosk isn't allowed to."
    # Already gone counts as forgotten.
    run = FakeRun((["nmcli", "connection", "delete"],
                   fail("Error: unknown connection 'ccc'.", 10)))
    actions(run).forget_wifi(net)


def test_current_wifi():
    run = FakeRun((["nmcli", "-t", "-f", "ACTIVE,SSID"], ok("no:Other\nyes:Home\\:Net\n")))
    assert actions(run).current_wifi() == "Home:Net"
    assert run.calls[0][-2:] == ["--rescan", "no"]
    run = FakeRun((["nmcli", "-t", "-f", "ACTIVE,SSID"], ok("no:Other\n")))
    assert actions(run).current_wifi() is None
    assert actions(FakeRun()).current_wifi() is None                  # no nmcli


# -- Connecting -----------------------------------------------------------------


def test_connect_success_returns_the_ip():
    run = FakeRun((SAVED, ok("Wired connection 1\n")), (ASK, ok("Device 'wlan0' ok.\n")))
    assert actions(run, ip="10.0.0.7").wifi_connect("Cafe Net", PASSWORD) == "10.0.0.7"
    # The password goes on stdin, where nmcli --ask reads it, never on the command line.
    assert run.calls[-1] == [*ASK, "Cafe Net"]
    assert run.kwargs[-1]["input"] == PASSWORD + "\n"
    assert run.kwargs[-1]["timeout"] == 45


def test_connect_to_an_open_network_sends_no_password():
    run = FakeRun((SAVED, ok("")), (CONNECT, ok()))
    assert actions(run, ip="").wifi_connect("Open Spot", None) == ""
    assert run.calls[-1] == [*CONNECT, "Open Spot"]
    assert run.kwargs[-1]["stdin"] == subprocess.DEVNULL and "input" not in run.kwargs[-1]


@pytest.mark.parametrize("err", [
    "Error: Connection activation failed: (7) Secrets were required, but not provided.",
    "Error: 802-11-wireless-security.psk: property is invalid.",
    "Error: Connection activation failed: No suitable secrets found.",
])
def test_wrong_password(err, caplog):
    caplog.set_level(logging.DEBUG)
    run = FakeRun((SAVED, ok("Wired connection 1\n")), (ASK, fail(err, 4)),
                  (["nmcli", "connection", "delete"], ok()))
    with pytest.raises(SystemActionError) as caught:
        actions(run).wifi_connect("Cafe Net", PASSWORD)
    assert str(caught.value) == WRONG_PASSWORD
    # The half-made profile with the wrong password isn't kept.
    assert run.calls[-1] == ["nmcli", "connection", "delete", "id", "Cafe Net"]
    assert PASSWORD not in caplog.text


def test_failed_connect_keeps_a_profile_that_was_already_saved():
    run = FakeRun((SAVED, ok("Cafe Net\n")),
                  (ASK, fail("Error: Connection activation failed: (7) Secrets were "
                                 "required, but not provided.")))
    with pytest.raises(SystemActionError):
        actions(run).wifi_connect("Cafe Net", PASSWORD)
    assert not any(call[:3] == ["nmcli", "connection", "delete"] for call in run.calls)


def test_secured_network_without_a_password():
    run = FakeRun((SAVED, ok("Cafe Net\n")),
                  (CONNECT, fail("Error: Connection activation failed: (7) Secrets were "
                                 "required, but not provided.")))
    with pytest.raises(SystemActionError, match="needs a password"):
        actions(run).wifi_connect("Cafe Net", None)


def test_network_gone():
    run = FakeRun((SAVED, ok("Cafe Net\n")),
                  (ASK, fail("Error: No network with SSID 'Cafe Net' found.", 10)))
    with pytest.raises(SystemActionError) as caught:
        actions(run).wifi_connect("Cafe Net", PASSWORD)
    assert str(caught.value) == NETWORK_GONE


def test_permission_error_retries_once_with_sudo():
    denied = fail("Error: Failed to add/activate new connection: Not authorized to control "
                  "networking.")
    run = FakeRun((SAVED, ok("")), (ASK, denied), (["sudo", "-n", "nmcli"], ok()))
    assert actions(run).wifi_connect("Cafe Net", PASSWORD) == "192.168.1.50"
    assert run.calls[-2:] == [[*ASK, "Cafe Net"], ["sudo", "-n", *ASK, "Cafe Net"]]
    assert run.kwargs[-1]["input"] == PASSWORD + "\n"


def test_permission_error_when_sudo_wants_a_password():
    run = FakeRun((SAVED, ok("Cafe Net\n")),
                  (ASK, fail("Error: Insufficient privileges.")),
                  (["sudo", "-n"], fail("sudo: a password is required")))
    with pytest.raises(SystemActionError, match="isn't allowed to change Wi-Fi"):
        actions(run).wifi_connect("Cafe Net", PASSWORD)
    assert sum(call[0] == "sudo" for call in run.calls) == 1        # retried only once


def test_other_errors_show_nmclis_last_line_trimmed():
    long_reason = "Connection activation failed: " + "the access point went away " * 5
    run = FakeRun((SAVED, ok("Cafe Net\n")),
                  (ASK, fail(f"Warning: something minor\nError: {long_reason}\n")))
    with pytest.raises(SystemActionError) as caught:
        actions(run).wifi_connect("Cafe Net", PASSWORD)
    message = str(caught.value)
    assert message.startswith("Connection activation failed: the access point")
    assert len(message) <= 80 and "\n" not in message


def test_password_never_leaks_into_errors_or_logs(caplog):
    caplog.set_level(logging.DEBUG)
    # An error that echoes the password back must not reach the screen.
    run = FakeRun((SAVED, ok("Cafe Net\n")),
                  (ASK, fail(f"Error: invalid argument '{PASSWORD}'.")))
    with pytest.raises(SystemActionError) as caught:
        actions(run).wifi_connect("Cafe Net", PASSWORD)
    assert PASSWORD not in str(caught.value)
    # A hang: TimeoutExpired carries the whole command line, password included.
    run = FakeRun((SAVED, ok("Cafe Net\n")),
                  (ASK, subprocess.TimeoutExpired([*ASK, "Cafe Net"], 45)))
    with pytest.raises(SystemActionError) as caught:
        actions(run).wifi_connect("Cafe Net", PASSWORD)
    assert "didn't answer in time" in str(caught.value)
    assert caught.value.__context__ is None and caught.value.__cause__ is None
    assert PASSWORD not in caplog.text


# -- Enterprise (802.1X) ------------------------------------------------------------

ADD = ["nmcli", "connection", "add"]
EDIT = ["nmcli", "connection", "edit", "id"]
UP = ["nmcli", "--wait", "30", "connection", "up", "id"]
SAVED_OK = "Connection 'School' (abc) successfully updated.\n"


def test_enterprise_connect_makes_a_profile_with_the_password_on_stdin(caplog):
    caplog.set_level(logging.DEBUG)
    run = FakeRun((SAVED, ok("Wired connection 1\n")), (ADD, ok()), (EDIT, ok(SAVED_OK)),
                  (UP, ok()))
    login = EnterpriseLogin("bob@school.ca ", PASSWORD)
    assert actions(run, ip="10.1.2.3").wifi_connect_enterprise("School", login) == "10.1.2.3"
    add = run.calls[1]
    settings = dict(zip(add[3::2], add[4::2]))
    assert settings["con-name"] == settings["ssid"] == "School"
    assert settings["wifi-sec.key-mgmt"] == "wpa-eap"
    assert (settings["802-1x.eap"], settings["802-1x.phase2-auth"]) == ("peap", "mschapv2")
    assert settings["802-1x.identity"] == "bob@school.ca"
    assert settings["802-1x.system-ca-certs"] == "no"
    assert run.calls[2] == [*EDIT, "School"]
    assert run.kwargs[2]["input"] == f"set 802-1x.password {PASSWORD}\nsave persistent\nquit\n"
    assert run.calls[3] == [*UP, "School"] and run.kwargs[3]["timeout"] == 45
    assert not any(PASSWORD in arg for call in run.calls for arg in call)
    assert PASSWORD not in caplog.text


def test_enterprise_options_and_an_old_profile():
    run = FakeRun((SAVED, ok("School\n")), (["nmcli", "connection", "delete"], ok()),
                  (ADD, ok()), (EDIT, ok(SAVED_OK)), (UP, ok()))
    login = EnterpriseLogin("bob", "pw", method="ttls-pap", anonymous_identity="anon@s.ca",
                            check_cert=True, domain="radius.s.ca")
    actions(run).wifi_connect_enterprise("School", login)
    assert run.calls[1] == ["nmcli", "connection", "delete", "id", "School"]  # replaced
    add = run.calls[2]
    settings = dict(zip(add[3::2], add[4::2]))
    assert (settings["802-1x.eap"], settings["802-1x.phase2-auth"]) == ("ttls", "pap")
    assert settings["802-1x.anonymous-identity"] == "anon@s.ca"
    assert settings["802-1x.system-ca-certs"] == "yes"
    assert settings["802-1x.domain-suffix-match"] == "radius.s.ca"


@pytest.mark.parametrize("err", [
    "Error: Connection activation failed: (7) Secrets were required, but not provided.",
    "Error: Connection activation failed: 802.1X supplicant failed.",
])
def test_enterprise_wrong_login_removes_the_profile(err):
    run = FakeRun((SAVED, ok("")), (ADD, ok()), (EDIT, ok(SAVED_OK)), (UP, fail(err, 4)),
                  (["nmcli", "connection", "delete"], ok()))
    with pytest.raises(SystemActionError) as caught:
        actions(run).wifi_connect_enterprise("School", EnterpriseLogin("bob", PASSWORD))
    assert str(caught.value) == WRONG_LOGIN
    assert run.calls[-1] == ["nmcli", "connection", "delete", "id", "School"]


def test_enterprise_password_that_wont_save_is_never_shown():
    echo = f"nmcli> set 802-1x.password {PASSWORD}\nError: failed to save\n"
    run = FakeRun((SAVED, ok("")), (ADD, ok()), (EDIT, ok(echo)),
                  (["nmcli", "connection", "delete"], ok()))
    with pytest.raises(SystemActionError) as caught:
        actions(run).wifi_connect_enterprise("School", EnterpriseLogin("bob", PASSWORD))
    assert str(caught.value) == "Couldn't save the Wi-Fi password."
    assert not any(c[:3] == UP[:3] and "up" in c for c in run.calls)   # never brought up


def test_enterprise_save_needing_sudo_retries_with_it():
    denied = ok("Error: Failed to save 'School': Insufficient privileges.\n")
    run = FakeRun((SAVED, ok("")), (ADD, ok()), (EDIT, denied),
                  (["sudo", "-n", *EDIT], ok(SAVED_OK)), (UP, ok()))
    actions(run).wifi_connect_enterprise("School", EnterpriseLogin("bob", PASSWORD))
    assert run.calls[3] == ["sudo", "-n", *EDIT, "School"]
    assert run.kwargs[3]["input"].startswith("set 802-1x.password ")


@pytest.mark.parametrize("login, message", [
    (EnterpriseLogin("", "pw"), "Type the username first."),
    (EnterpriseLogin("bob", ""), "Type the password first."),
    (EnterpriseLogin("bob", "a\nsave"), "The password can't have line breaks."),
])
def test_enterprise_needs_a_username_and_password(login, message):
    run = FakeRun()
    with pytest.raises(SystemActionError) as caught:
        actions(run).wifi_connect_enterprise("School", login)
    assert str(caught.value) == message and run.calls == []


def test_password_only_connect_to_an_enterprise_network_says_so():
    run = FakeRun((SAVED, ok("")), (ASK, fail("Error: 802-1x.identity: property is missing.")),
                  (["nmcli", "connection", "delete"], ok()))
    with pytest.raises(SystemActionError) as caught:
        actions(run).wifi_connect("School", PASSWORD)
    assert "username" in str(caught.value)


def test_connect_without_nmcli():
    with pytest.raises(SystemActionError) as caught:
        actions(FakeRun()).wifi_connect("Cafe Net", PASSWORD)
    assert str(caught.value) == NMCLI_MISSING


# -- Power ----------------------------------------------------------------------


def test_power_uses_sudo_first():
    run = FakeRun((["sudo", "-n", "systemctl"], ok()))
    actions(run).power("reboot")
    assert run.calls == [["sudo", "-n", "systemctl", "reboot"]]


def test_power_falls_back_to_plain_systemctl():
    run = FakeRun((["sudo"], fail("sudo: a password is required")),
                  (["systemctl", "--no-ask-password"], ok()))
    actions(run).power("poweroff")
    assert run.calls == [["sudo", "-n", "systemctl", "poweroff"],
                         ["systemctl", "--no-ask-password", "poweroff"]]


def test_power_failure_says_why():
    run = FakeRun((["sudo"], fail("sudo: a password is required")),
                  (["systemctl"], fail("Failed to reboot system via logind: Interactive "
                                       "authentication required.")))
    with pytest.raises(SystemActionError) as caught:
        actions(run).power("reboot")
    assert str(caught.value) == "Couldn't restart the Pi: the kiosk isn't allowed to."
    with pytest.raises(SystemActionError) as caught:
        actions(FakeRun()).power("poweroff")                       # no sudo, no systemd
    assert str(caught.value) == "Couldn't shut down the Pi: systemctl isn't installed"


def test_power_rejects_other_actions():
    run = FakeRun()
    with pytest.raises(ValueError):
        actions(run).power("halt")
    assert run.calls == []


# -- System info ----------------------------------------------------------------


def test_version_from_git(tmp_path):
    run = FakeRun((["git"], ok("c86efbe 2026-10-02\n")))
    assert actions(run, tmp_path=tmp_path).version() == "c86efbe (2 Oct 2026)"
    assert run.calls == [["git", "-C", str(tmp_path), "log", "-1", "--format=%h %cs"]]
    assert run.kwargs[0]["env"]["GIT_TERMINAL_PROMPT"] == "0"


def test_version_unknown_when_git_fails():
    not_a_clone = FakeRun((["git"], fail("fatal: not a git repository", 128)))
    assert actions(not_a_clone).version() == "unknown"
    assert actions(FakeRun()).version() == "unknown"                 # git not installed
    hang = FakeRun((["git"], subprocess.TimeoutExpired("git", 10)))
    assert actions(hang).version() == "unknown"


def test_info_lines_on_a_pi():
    run = FakeRun((["nmcli", "-t", "-f", "ACTIVE,SSID"], ok("yes:Workshop\n")),
                  (["git"], ok("c86efbe 2026-10-02\n")),
                  (["vcgencmd"], ok("throttled=0x0\n")))
    read_text = files({"/sys/class/thermal/thermal_zone0/temp": "48234\n",
                       "/proc/uptime": "11545.20 40000.00\n"})
    lines = actions(run, read_text, ip="192.168.1.50").info_lines()
    assert lines[0].startswith("Host: ")
    assert lines[1:] == ["IP: 192.168.1.50", "Wi-Fi: Workshop", "Version: c86efbe (2 Oct 2026)",
                         "CPU temp: 48.2 °C", "Free space: 12.3 GB", "Up: 3h 12m"]


def test_info_lines_with_nothing_available():
    lines = actions(FakeRun(), files({}), ip="").info_lines()
    assert lines[0].startswith("Host: ")
    assert lines[1:] == ["IP: not connected", "Wi-Fi: not connected", "Version: unknown",
                         "Free space: 12.3 GB"]


def test_info_lines_never_raise_and_stay_short():
    def broken_disk(_path):
        raise OSError("gone")

    def garbage(_path):
        return "not a number"

    long_name = "A Very Long Network Name Indeed 32"
    run = FakeRun((["nmcli", "-t", "-f", "ACTIVE,SSID"], ok(f"yes:{long_name}\n")),
                  (["vcgencmd"], ok("throttled=0x50005\n")))
    system = SystemActions(run=run, read_text=garbage, ip=lambda: "10.0.0.7",
                           disk_usage=broken_disk)
    lines = system.info_lines()
    assert all(len(line) <= 40 for line in lines)
    assert lines[2].startswith("Wi-Fi: A Very Long") and lines[2].endswith("…")
    assert "Power supply: too weak now!" in lines
    assert not any(line.startswith(("CPU", "Up", "Free")) for line in lines)


def test_uptime_formats():
    for seconds, text in [(59, "Up: 0m"), (600, "Up: 10m"), (3 * 86400 + 7200, "Up: 3d 2h")]:
        read_text = files({"/proc/uptime": f"{seconds}.5 1.0\n"})
        assert text in actions(FakeRun(), read_text).info_lines()


def test_info_has_cpu_memory_and_bars():
    stat = iter(["cpu  100 0 100 700 100 0 0 0\n", "cpu  160 0 120 800 120 0 0 0\n"])
    contents = {"/sys/class/thermal/thermal_zone0/temp": "51000\n",
                "/proc/meminfo": "MemTotal:  4000000 kB\nMemFree: 100 kB\nMemAvailable:  3000000 kB\n"}

    def read_text(path):
        return next(stat) if path == "/proc/stat" else files(contents)(path)

    system = SystemActions(run=FakeRun(), read_text=read_text, ip=lambda: "10.0.0.7",
                           disk_usage=lambda _p: SimpleNamespace(free=25e9, total=100e9))
    first = {label: (value, meter) for label, value, meter in system.info()}
    assert first["CPU"] == ("20%", 20)                  # since boot: 200 busy of 1000
    assert first["Memory"] == ("1.0 of 4.0 GB", 25)
    assert first["CPU temp"] == ("51.0 °C", 60)         # 51 of 85 °C
    assert first["Free space"] == ("25.0 GB", 75)       # 75% of the disk used
    second = {label: value for label, value, _ in system.info()}
    assert second["CPU"] == "40%"                       # since last look: 80 busy of 200
