# rpi-nfc-tablet: touch NFC sign-in kiosk for a Raspberry Pi 4 B
# Created by LunarcatOwO (https://github.com/LunarcatOwO)
# Copyright (C) 2026 LunarcatOwO
# SPDX-License-Identifier: GPL-3.0-or-later
#
# This program is free software: you can redistribute it and/or modify it
# under the terms of the GNU General Public License as published by the Free
# Software Foundation, either version 3 of the License, or (at your option)
# any later version. It comes WITHOUT ANY WARRANTY; see the LICENSE file.

"""The kiosk admin menu's submenus: People, Hours and System."""

from __future__ import annotations

import dataclasses

from nfc_login.hardware.simulated import SimulatedReader
from nfc_login.kiosk import controller as kc
from nfc_login.services.system import SavedWifi, SystemActionError, WifiNetwork, WifiOffError
from nfc_login.services.updates import InstallResult, UpdateError


class Jobs:
    """Background jobs run only when the test says so."""

    def __init__(self):
        self.pending = []

    def __call__(self, fn):
        self.pending.append(fn)

    def run(self):
        while self.pending:
            self.pending.pop(0)()


class FakeSystem:
    def __init__(self):
        self.networks = [WifiNetwork("School Net", 80, True, False, label="WPA2"),
                         WifiNetwork("Guest", 40, False, False),
                         WifiNetwork("eduroam", 30, True, False, enterprise=True)]
        self.scan_error = None
        self.radio_off = False
        self.connect_error = None
        self.power_error = None
        self.connected = []
        self.powered = []
        self.saved = [SavedWifi("School Net", "u-1", True), SavedWifi("Home", "u-2", False)]
        self.forget_error = None
        self.forgotten = []

    def version(self):
        return "abc1234 (2 Oct 2026)"

    def info_lines(self):
        return ["Host: kiosk", "IP: 10.0.0.5"]

    def wifi_networks(self):
        if self.radio_off:
            raise WifiOffError("Wi-Fi is turned off.")
        if self.scan_error:
            raise SystemActionError(self.scan_error)
        return self.networks

    def wifi_on(self):
        self.radio_off = False

    def wifi_connect(self, ssid, password):
        self.connected.append((ssid, password))
        if self.connect_error:
            raise SystemActionError(self.connect_error)
        return "10.0.0.9"

    def wifi_connect_enterprise(self, ssid, login):
        self.connected.append((ssid, dataclasses.replace(login)))   # a copy, as it was then
        if self.connect_error:
            raise SystemActionError(self.connect_error)
        return "10.0.0.9"

    def saved_wifi(self):
        return list(self.saved)

    def forget_wifi(self, network):
        if self.forget_error:
            raise SystemActionError(self.forget_error)
        self.forgotten.append(network.uuid)
        self.saved = [n for n in self.saved if n.uuid != network.uuid]

    def power(self, action):
        self.powered.append(action)
        if self.power_error:
            raise SystemActionError(self.power_error)


class FakeUpdates:
    def __init__(self, found=3):
        self.found = found
        self.new_commits = 0
        self.checks = 0
        self.installs = 0
        self.install_error = None
        self.installing = False
        self.automatic = True
        self.setup_needed = False

    @property
    def available(self):
        return self.new_commits > 0 and not self.installing

    def check(self, wait=False):
        if self.installing:
            if wait:
                raise UpdateError("An update is being installed.")
            return None
        self.checks += 1
        if self.found is not None:
            self.new_commits = self.found
        return self.found

    def pending_changes(self, limit=5):
        return ["Fix the buzzer", "Add Wi-Fi setup"][:limit]

    def install(self):
        self.installs += 1
        if self.install_error:
            raise UpdateError(self.install_error)
        self.new_commits = 0
        return InstallResult("abc1234", "def5678", [])


def make(services, updates=None):
    attendance, seasons, users = services
    jobs = Jobs()
    reader = SimulatedReader()
    system = FakeSystem()
    controller = kc.KioskController(attendance, users, reader=reader, seasons=seasons,
                                    system=system, updates=updates or FakeUpdates(),
                                    spawn=jobs, sleep=lambda _s: None)
    published = []
    controller.publish = published.append
    users.set_admin_pin("2468")
    return controller, users, jobs, published, system


def press(controller, keys):
    screen = None
    for key in keys:
        screen = controller.handle_key(key) or screen
    return screen


def type_text(controller, text):
    screen = None
    for char in text:
        screen = controller.handle_char(char)
    return screen


def test_menus_and_back(services):
    controller, _users, _jobs, _published, _system = make(services)
    screen = press(controller, "!*2468#")
    assert screen.title == "Admin" and screen.lines[0].startswith("1  People")
    assert screen.view == "admin" and "0 here now." in screen.lines[1]
    assert press(controller, "1").title == "People"
    assert press(controller, "*").title == "Admin"
    assert press(controller, "2").title == "Hours"
    assert press(controller, "*3").title == "System"
    assert "2  Check for updates" in controller._redraw().lines
    press(controller, "**")
    assert controller.state == kc.IDLE


def test_update_found_installs_and_restarts(services):
    controller, _users, jobs, published, _system = make(services)
    screen = press(controller, "!*2468#32")
    assert screen.title == "Checking for updates…" and controller.state == kc.BUSY
    assert screen.busy                                       # the windows show a spinner
    assert press(controller, "1*#") is None                  # keys wait for the job
    controller.idle_timeout = -1
    assert controller.check_timeout() is None                # and so does the timeout
    jobs.run()
    screen = published.pop()
    assert controller.state == kc.UPDATE_CONFIRM and not screen.busy
    assert screen.title == "Update: 3 new changes" and "•  Fix the buzzer" in screen.lines
    controller.idle_timeout = 30
    # The menus now point at the update.
    assert "Update ready: 3 new" in press(controller, "**").lines
    assert "2  Install update (3 new)" in press(controller, "3").lines
    press(controller, "2")
    jobs.run()
    screen = press(controller, "#")
    assert screen.title == "Installing the update…" and controller.state == kc.BUSY
    jobs.run()
    screen = published.pop()
    assert screen.restart_app and "Version abc1234 → def5678" in screen.lines
    assert controller.state == kc.IDLE


def test_update_errors_and_up_to_date(services):
    updates = FakeUpdates(found=None)
    controller, _users, jobs, published, _system = make(services, updates)
    press(controller, "!*2468#32")
    jobs.run()
    assert published.pop().title == "Couldn't check for updates"
    updates.found = 0
    press(controller, "!*2468#32")
    jobs.run()
    screen = published.pop()
    assert screen.title == "Up to date" and "Version abc1234 (2 Oct 2026)" in screen.lines
    updates.found, updates.install_error = 2, "Couldn't apply the update: local changes"
    press(controller, "!*2468#32")
    jobs.run()
    press(controller, "#")
    jobs.run()
    screen = published.pop()
    assert screen.title == "Update not installed" and not screen.restart_app


def test_card_tap_during_a_job(services):
    controller, users, jobs, published, _system = make(services)
    users.enroll_tag("04AA", users.add("Taylor", "A")["id"])
    press(controller, "!*2468#32")
    screen = controller.handle_card("04AA")     # cards always work: a pop-up, the job carries on
    assert screen.toast and screen.title == "Taylor signed in" and controller.state == kc.BUSY
    jobs.run()
    assert published and not published[-1].toast
    press(controller, "XXX")
    controller.updates.found = 2
    press(controller, "!*2468#32")
    jobs.run()
    press(controller, "#")
    controller.handle_card("04AA")
    jobs.run()
    assert published[-1].restart_app        # an installed update still restarts


def test_wifi_password_and_connect(services):
    controller, _users, jobs, published, system = make(services)
    screen = press(controller, "!*2468#33")
    assert screen.title == "Looking for Wi-Fi…"
    jobs.run()
    screen = published.pop()
    assert screen.title == "Wi-Fi networks"
    assert screen.view == "wifi" and screen.rows[0]["key"] == "1"
    assert screen.rows[0]["name"] == "School Net" and screen.rows[0]["signal"] == 80
    assert screen.lines[:3] == ["1  School Net  80%  WPA2", "2  Guest  40%  open",
                                "3  eduroam  30%  enterprise"]
    screen = press(controller, "1")
    assert screen.title == "Password for School Net" and screen.keyboard == "text"
    screen = type_text(controller, "Pa$$ w")
    assert screen.entry == "•••••w_"                          # only the last one shows
    press(controller, "42")                                   # number keys type too
    type_text(controller, "\bx")
    screen = press(controller, "#")
    assert screen.title == "Connecting to School Net…" and controller.buffer == ""
    jobs.run()
    assert system.connected == [("School Net", "Pa$$ w4x")]
    screen = published.pop()
    assert screen.title == "Wi-Fi connected" and "IP: 10.0.0.9" in screen.lines
    assert controller.updates.checks == 1                     # online now: check for updates
    controller.updates.automatic = False                      # [updates] turned off
    press(controller, "!*2468#33")
    jobs.run()
    press(controller, "2")
    jobs.run()
    assert controller.updates.checks == 1 and published.pop().title == "Wi-Fi connected"


def test_wifi_wrong_password_and_open_network(services):
    controller, _users, jobs, published, system = make(services)
    press(controller, "!*2468#33")
    jobs.run()
    system.connect_error = "Wrong Wi-Fi password, or the network refused it."
    press(controller, "1")
    type_text(controller, "nope\n")
    jobs.run()
    screen = published.pop()
    assert screen.title == "Wi-Fi networks" and screen.tone == "error"
    assert screen.lines[0] == system.connect_error and controller.state == kc.WIFI_LIST
    system.connect_error = None
    press(controller, "2")                                    # open: no password asked
    jobs.run()
    assert system.connected[-1] == ("Guest", None)
    assert published.pop().title == "Wi-Fi connected"
    system.scan_error = "Wi-Fi setup needs NetworkManager (nmcli), which this Pi doesn't have."
    press(controller, "!*2468#33")
    jobs.run()
    assert published.pop().lines == [system.scan_error]


def test_power_and_app_restart(services):
    controller, _users, jobs, published, system = make(services)
    screen = press(controller, "!*2468#38")
    assert screen.title == "Shut down the Pi?"
    assert press(controller, "*").title == "System"
    screen = press(controller, "8#")
    assert screen.title == "Shutting down"
    jobs.run()
    assert system.powered == ["poweroff"] and published == []
    system.power_error = "Couldn't restart the Pi: not allowed"
    press(controller, "!*2468#37#")
    jobs.run()
    assert published.pop().lines == [system.power_error]
    screen = press(controller, "!*2468#35#")
    assert screen.restart_app and controller.state == kc.IDLE


def test_system_info(services):
    controller, _users, _jobs, _published, _system = make(services)
    controller.updates.new_commits = 2
    screen = press(controller, "!*2468#31")
    assert screen.view == "info" and screen.nav == "system"
    assert screen.stats[:3] == [["Host", "kiosk", None], ["IP", "10.0.0.5", None],
                                ["NFC reader", "simulated reader", None]]
    assert "Update: 2 new change(s), System > Install update" in screen.lines
    assert press(controller, "*").title == "System"


def test_system_info_refreshes_while_open(services):
    controller, _users, _jobs, _published, system = make(services)
    controller.reader_status = lambda: "Working · last card 5s ago"
    shown = []
    assert not controller.refresh_live(shown.append)          # not open: nothing
    assert press(controller, "!*2468#31").stats[-1] == ["Reader", "Working · last card 5s ago", None]
    system.info_lines = lambda: ["Host: kiosk", "IP: 10.0.0.77"]
    assert controller.refresh_live(shown.append)
    assert shown[-1].title == "System info" and ["IP", "10.0.0.77", None] in shown[-1].stats
    press(controller, "*")                                      # closed: stops
    assert not controller.refresh_live(shown.append) and len(shown) == 1
    # Left open, it waits longer than other admin screens before going back to the start.
    press(controller, "1")
    controller.monotonic = lambda: controller._last_input + controller.idle_timeout + 1
    assert controller.check_timeout() is None
    controller.monotonic = lambda: controller._last_input + kc.INFO_TIMEOUT + 1
    assert controller.check_timeout().view == "idle"


def test_side_list_works_from_system_info(services):
    controller, *_ = make(services)
    press(controller, "!*2468#31")
    assert controller.handle_nav("people").title == "People"


def test_change_the_admin_pin(services):
    controller, users, _jobs, _published, _system = make(services)
    assert press(controller, "!*2468#34").title == "Change admin PIN"
    assert press(controller, "2468#").title == "New admin PIN"  # current PIN first
    assert press(controller, "12#").lines[0] == "A PIN needs 4 to 8 digits."
    assert press(controller, "1357#").title == "Type the PIN again"
    screen = press(controller, "1358#")
    assert screen.lines[0] == "The two PINs didn't match. Try again."
    assert controller.state == kc.ADMINPIN_NEW
    assert press(controller, "1357#1357#").title == "Admin PIN changed"
    assert users.check_admin_pin("1357") and not users.check_admin_pin("2468")


def test_changing_the_admin_pin_needs_the_current_one(services):
    controller, users, _jobs, _published, _system = make(services)
    press(controller, "!*2468#34")
    assert press(controller, "1111#").title == "Wrong PIN"  # and out of the admin menu
    assert controller.state != kc.ADMINPIN_NEW
    assert users.check_admin_pin("2468")


def test_sign_someone_in_and_everyone_out(services, clock):
    controller, users, _jobs, _published, _system = make(services)
    users.add("Taylor", "B")
    assert press(controller, "!*2468#22B001").title == "Welcome, Taylor!"
    screen = press(controller, "!*2468#24")
    assert screen.title == "Sign everyone out?" and "1 signed in right now." in screen.lines[0]
    clock.advance(minutes=30)
    assert press(controller, "#").title == "Everyone signed out"
    assert controller.attendance.currently_signed_in() == []


def test_remove_someones_cards(services):
    controller, users, _jobs, _published, _system = make(services)
    user = users.add("Taylor", "C")
    press(controller, "!*2468#13C001")
    assert controller.state == kc.UNCARD_ID                    # no cards: say so, stay
    assert controller._redraw().title == "Remove cards: user ID"
    users.enroll_tag("04AA", user["id"])
    users.enroll_tag("04BB", user["id"])
    press(controller, "*")
    screen = press(controller, "3C001")
    assert screen.title == "Remove Taylor's cards?" and "   04AA" in screen.lines
    assert press(controller, "#").title == "Cards removed"
    assert controller.handle_card("04AA").title == "Not signed in"


def test_rename_and_no_personal_pins(services, clock):
    controller, users, _jobs, _published, _system = make(services)
    users.add("Taylor", "A")
    users.add("Sam Lee", "A")
    screen = press(controller, "!*2468#15A001")
    assert screen.entry == "Taylor_" and screen.keyboard == "name"
    screen = type_text(controller, " jones\n")
    assert screen.title == "Renamed" and "Taylor is now Taylor Jones (A001)." in screen.lines
    press(controller, "!*2468#15A002")
    type_text(controller, "\b" * 7 + "taylor jones\n")
    assert controller.state == kc.RENAME_NAME                  # name taken: keep typing

    press(controller, "*" * 13)                                # delete it all, back
    press(controller, "**")
    assert controller.state == kc.ADMIN_MENU
    assert not any("PIN" in line for line in press(controller, "1").lines)  # no personal PINs
    assert press(controller, "6").title.startswith("Deactivate")  # 6 is deactivate now


def test_rename_unchanged_and_long_names(services):
    controller, users, _jobs, _published, _system = make(services)
    long_name = "Alexandra Catherine Montgomery-Fitzgerald III"     # 45 letters
    users.add(long_name, "B")
    users.add("Robin", "A")
    screen = press(controller, "!*2468#15A001")
    screen = type_text(controller, "\n")
    assert screen.title == "Name not changed"
    screen = press(controller, "!*2468#15B001")
    assert screen.entry == long_name[:kc.MAX_NAME] + "_"
    assert "shortened" in screen.lines[0]
    assert type_text(controller, "\n").title == "Name not changed"     # not cut short
    assert users.get_by_code("B001")["username"] == long_name


def test_nothing_else_while_an_update_installs(services):
    controller, users, jobs, published, _system = make(services)
    press(controller, "!*2468#32")
    jobs.run()
    press(controller, "#")                     # install: runs in the background
    controller.updates.installing = True
    assert "Installing an update" in controller.idle_screen().lines[0]
    users.enroll_tag("04AA", users.add("Taylor", "A")["id"])
    assert controller.handle_card("04AA").toast   # a card is a pop-up over the install
    controller._reset()                        # (as if the app restarted mid-install)
    for key in "235678":
        screen = press(controller, "!*2468#3" + key)
        assert screen.tone == "error" and "being installed" in screen.lines[0], key
        assert controller.state == kc.SYSTEM_MENU
        press(controller, "**")
    assert press(controller, "!*2468#31").title == "System info"   # info still works
    press(controller, "***")
    controller.updates.installing = False
    jobs.run()
    assert published[-1].restart_app


def test_a_slow_job_doesnt_eat_the_idle_timeout(services):
    now = [0.0]
    controller, _users, jobs, published, _system = make(services)
    controller.monotonic = lambda: now[0]
    press(controller, "!*2468#33")
    now[0] = 100                               # the scan took 100 s of the 120 s admin timeout
    jobs.run()
    assert controller.state == kc.WIFI_LIST
    now[0] = 200
    assert controller.check_timeout() is None  # 100 s since the list showed
    now[0] = 221
    assert controller.check_timeout().title == "Tap your card"
    assert not controller.admin                # timed out: signed out of admin


def test_setup_reminder_after_an_update(services):
    controller, _users, _jobs, _published, _system = make(services)
    controller.updates.setup_needed = True
    assert press(controller, "!*2468#3").lines[0] == kc.SETUP_REMINDER
    assert kc.SETUP_REMINDER in press(controller, "1").lines


def test_deactivate_and_reactivate(services, clock):
    controller, users, _jobs, _published, _system = make(services)
    users.enroll_tag("04AA", users.add("Taylor", "D")["id"])
    controller.handle_card("04AA")
    clock.advance(minutes=20)
    screen = press(controller, "!*2468#16D001")
    assert screen.title == "Deactivate Taylor?"
    assert press(controller, "#").title == "Taylor deactivated"
    assert controller.attendance.currently_signed_in() == []   # signed out first
    press(controller, "!")                                     # leave admin
    assert controller.handle_card("04AA").tone == "error"
    assert press(controller, "D001").lines[0] == "D001 is deactivated."
    press(controller, "*")
    screen = press(controller, "!*2468#16D001")
    assert screen.title == "Reactivate Taylor?"
    assert press(controller, "#").title == "Taylor reactivated"
    clock.advance(minutes=1)
    press(controller, "!")
    assert controller.handle_card("04AA").title == "Welcome, Taylor!"


def test_start_a_new_season(services, clock):
    controller, users, _jobs, _published, _system = make(services)
    users.enroll_tag("04AA", users.add("Taylor", "B")["id"])
    controller.handle_card("04AA")
    clock.advance(hours=2)
    controller.seasons.ensure_active()
    current = controller.attendance.active_season_name()
    new = controller.seasons.next_name()
    screen = press(controller, "!*2468#25")
    assert screen.title == f"Start season {new}?" and screen.tone == "warning"
    assert press(controller, "1111#").title == "Wrong PIN"     # nothing happens
    assert controller.attendance.active_season_name() == current
    screen = press(controller, "!*2468#252468#")
    assert screen.title == "New season started"
    assert controller.attendance.active_season_name() == new
    assert controller.attendance.currently_signed_in() == []
    stats = controller.attendance.user_stats(users.get_by_code("B001")["id"])
    assert stats.total_text.startswith("0h")


def test_wifi_enterprise_sign_in(services):
    controller, _users, jobs, published, system = make(services)
    press(controller, "!*2468#33")
    jobs.run()
    screen = press(controller, "3")                           # eduroam: username first
    assert screen.title == "Username for eduroam" and screen.keyboard == "text"
    screen = type_text(controller, "bob@school.ca\n")
    assert screen.title == "Password for eduroam" and controller.state == kc.WIFI_FIELD
    screen = type_text(controller, "s3cret pw")
    assert screen.entry == "••••••••w_"
    screen = type_text(controller, "\n")
    assert screen.title == "Sign in to eduroam" and controller.state == kc.WIFI_LOGIN
    assert screen.lines[:5] == ["1  Username: bob@school.ca", "2  Password: •••••••••",
                                "3  Sign-in method: PEAP (MSCHAPv2)",
                                "4  Anonymous identity: none",
                                "5  Check the server certificate: no"]
    screen = press(controller, "3")                           # cycles the method
    assert screen.lines[2] == "3  Sign-in method: TTLS (PAP)"
    screen = press(controller, "5")                           # certificate check adds a domain
    assert screen.lines[4:6] == ["5  Check the server certificate: yes", "6  Server domain: any"]
    press(controller, "6")
    type_text(controller, "school.ca\n")
    screen = press(controller, "4")
    assert screen.title == "Anonymous identity for eduroam"
    type_text(controller, "anon@school.ca\n")
    system.connect_error = "Wrong username or password, or the network refused it."
    screen = press(controller, "#")
    assert screen.title == "Connecting to eduroam…"
    jobs.run()
    screen = published.pop()                                  # back to the form, all kept
    assert screen.title == "Sign in to eduroam" and screen.tone == "error"
    assert screen.lines[0] == system.connect_error
    ssid, login = system.connected[-1]
    assert (ssid, login.username, login.password, login.method) == (
        "eduroam", "bob@school.ca", "s3cret pw", "ttls-pap")
    assert (login.anonymous_identity, login.check_cert, login.domain) == (
        "anon@school.ca", True, "school.ca")
    system.connect_error = None
    screen = press(controller, "2")                           # password: empty keeps it
    assert screen.entry == "_" and "keep" in screen.lines[0]
    press(controller, "#")
    press(controller, "1")
    assert controller.buffer == "bob@school.ca"               # the old username, to edit
    type_text(controller, "\b\b\b.co.uk\n")
    press(controller, "#")
    jobs.run()
    assert published.pop().title == "Wi-Fi connected"
    _ssid, login = system.connected[-1]
    assert (login.username, login.password) == ("bob@school.co.uk", "s3cret pw")


def test_wifi_enterprise_needs_username_and_password(services):
    controller, _users, jobs, _published, system = make(services)
    press(controller, "!*2468#33")
    jobs.run()
    press(controller, "3")
    type_text(controller, "\n")                              # no username
    type_text(controller, "\n")                              # no password
    screen = press(controller, "#")
    assert screen.lines[0] == "Type the username first." and screen.tone == "error"
    press(controller, "1")
    type_text(controller, "bob\n")
    screen = press(controller, "#")
    assert screen.lines[0] == "Type the password first." and system.connected == []
    press(controller, "X")                                    # the back arrow
    assert controller.state == kc.WIFI_LIST


def test_wifi_switched_off_is_switched_on(services):
    controller, _users, jobs, published, system = make(services)
    system.radio_off = True
    press(controller, "!*2468#33")
    jobs.run()
    assert published.pop().title == "Wi-Fi networks" and not system.radio_off


def test_wifi_forget_a_saved_network(services):
    controller, _users, jobs, published, system = make(services)
    press(controller, "!*2468#33")
    jobs.run()
    assert "#  Scan again      S  Saved networks" in published.pop().lines
    screen = press(controller, "S")
    assert screen.title == "Reading saved networks…"
    jobs.run()
    screen = published.pop()
    assert screen.title == "Saved networks" and screen.view == "wifi"
    assert screen.lines == ["Tap a network to forget it.", "1  School Net  (connected)", "2  Home"]
    assert screen.rows[0]["in_use"] and screen.rows[1]["forget"]
    screen = press(controller, "2")
    assert screen.title == "Forget Home?" and screen.view == "dialog" and screen.tone == "warning"
    screen = press(controller, "*")                           # cancel: the same list
    assert screen.title == "Saved networks" and system.forgotten == []
    screen = press(controller, "1")                           # the one in use: a stronger warning
    assert screen.title == "Forget School Net?" and screen.tone == "error"
    assert "will disconnect" in screen.lines[0]
    assert press(controller, "#").title == "Forgetting School Net…"
    jobs.run()
    screen = published.pop()
    assert system.forgotten == ["u-1"] and controller.state == kc.WIFI_SAVED
    assert screen.tone == "success" and screen.lines[0].startswith("Forgot School Net. The Pi left it")
    assert screen.lines[1:] == ["Tap a network to forget it.", "1  Home"]
    system.forget_error = "Couldn't forget Home: the kiosk isn't allowed to."
    press(controller, "1#")
    jobs.run()
    screen = published.pop()
    assert screen.tone == "error" and screen.lines[0] == system.forget_error
    assert controller.state == kc.WIFI_SAVED and screen.rows[0]["name"] == "Home"
    system.forget_error, system.saved = None, []
    press(controller, "1#")
    jobs.run()
    screen = published.pop()
    assert screen.lines == ["Forgot Home.", "The Pi doesn't remember any Wi-Fi networks."]
    assert press(controller, "X").title == "Wi-Fi networks"   # back to the scan


def test_wifi_saved_networks_page(services):
    controller, _users, jobs, published, system = make(services)
    system.saved = [SavedWifi(f"Net {n}", f"u{n}", False) for n in range(10)]
    press(controller, "!*2468#33")
    jobs.run()
    press(controller, "S")
    jobs.run()
    screen = published.pop()
    assert len(screen.rows) == 8 and screen.lines[-2:] == ["Page 1 of 2", "#  Next page"]
    screen = press(controller, "#")
    assert [r["name"] for r in screen.rows] == ["Net 8", "Net 9"]
    assert press(controller, "2").title == "Forget Net 9?"


def test_screens_tell_the_page_how_to_lay_out(services):
    """Each screen says its keyboard and view; the page draws "K  label" lines as buttons."""
    controller, users, _jobs, _published, _system = make(services)
    idle = controller.idle_screen()
    assert idle.view == "idle" and "#  No card? Type my ID      ~  Leaderboard" in idle.lines
    screen = press(controller, "#")                           # # on the start screen: type an ID
    assert controller.state == kc.USER_ID and screen.keyboard == "id"
    assert press(controller, "*").title == "Tap your card"
    assert press(controller, "*").keyboard == "numpad"        # admin PIN
    screen = press(controller, "2468#1")
    assert screen.keyboard is None and screen.view == "menu"  # menus are buttons already
    screen = press(controller, "1")
    assert screen.view == "teams" and screen.lines[0] == "1  Robot"
    screen = press(controller, "1")
    assert screen.keyboard == "name"
    assert press(controller, "5").entry == "_"                # digits from the pad don't type names


def test_who_is_here_pages(services, clock):
    controller, users, _jobs, _published, _system = make(services)
    for n in range(19):
        users.enroll_tag(f"04{n:02d}", users.add(f"Person {n}", "A")["id"])
        controller.handle_card(f"04{n:02d}")
    screen = press(controller, "!*2468#23")
    assert screen.title == "Here now: 19" and screen.view == "list" and len(screen.rows) == 8
    assert screen.rows[0]["sub"] == "A001  ·  Robot" and screen.rows[0]["right"].startswith("since ")
    assert screen.lines == ["Page 1 of 3", "#  Next page", "S  Sort: Name"]
    assert press(controller, "##").lines[-3] == "Page 3 of 3"
    assert len(controller._redraw().rows) == 3
    assert press(controller, "#").lines[-3] == "Page 1 of 3"            # round again
    assert press(controller, "*").title == "Hours"


def test_who_is_here_sorts(services, clock):
    controller, users, _jobs, _published, _system = make(services)
    for n, (name, team) in enumerate([("zoe", "A"), ("Ben", "C"), ("amy", "B")]):
        users.enroll_tag(f"04{n:02d}", users.add(name, team)["id"])
        controller.handle_card(f"04{n:02d}")
        clock.advance(minutes=5)
    screen = press(controller, "!*2468#23")
    assert [r["name"] for r in screen.rows] == ["amy", "Ben", "zoe"]   # by name, any case
    screen = press(controller, "S")
    assert screen.lines[-1] == "S  Sort: Sub-team" and screen.refresh_leaderboard
    assert [r["name"] for r in screen.rows] == ["zoe", "amy", "Ben"]
    screen = press(controller, "S")
    assert screen.lines[-1] == "S  Sort: Time in"
    assert [r["name"] for r in screen.rows] == ["zoe", "Ben", "amy"]   # here longest first
    assert press(controller, "S").lines[-1] == "S  Sort: Name"         # round again
    press(controller, "S")
    assert services[0].here_sort() == "team"                            # saved
    assert [r["username"] for r in services[0].currently_signed_in()] == ["zoe", "amy", "Ben"]


def test_list_deactivated_people(services):
    controller, users, _jobs, _published, _system = make(services)
    screen = press(controller, "!*2468#17")
    assert screen.title == "Deactivated: 0" and screen.lines[0] == "Nobody"
    assert press(controller, "*").title == "People"
    for n in range(10):
        users.add(f"Person {n}", "B")
    for code in ("B002", "B005", *[f"B{n:03d}" for n in range(6, 11)], "B004", "B003"):
        users.set_active(code, False)
    screen = press(controller, "7")
    assert screen.title == "Deactivated: 9" and screen.rows[0]["name"] == "Person 1"
    assert screen.rows[0]["sub"].startswith("B002") and screen.lines[-1] == "#  Next page"
    screen = press(controller, "#")
    assert screen.rows[0]["name"] == "Person 9" and screen.lines[-2].startswith("Page 2 of 2")
    assert press(controller, "*").title == "People"


def test_minimize_keeps_the_kiosk_running(services):
    controller, users, _jobs, _published, _system = make(services)
    assert "9  Minimize the kiosk app" in press(controller, "!*2468#3").lines
    screen = press(controller, "9")
    assert screen.minimize_app and not screen.close_app and controller.state == kc.IDLE
    users.enroll_tag("04AA", users.add("Taylor", "D")["id"])
    assert controller.handle_card("04AA").title == "Welcome, Taylor!"   # still counting


def test_no_minimize_as_a_service(services, monkeypatch):
    # Booted into cage with no desktop: nothing to minimize to, so 9 isn't offered.
    monkeypatch.setenv("NFC_KIOSK_SERVICE", "1")
    controller, *_ = make(services)
    assert "9  Minimize the kiosk app" not in press(controller, "!*2468#3").lines
    screen = press(controller, "9")
    assert not screen.minimize_app and controller.state == kc.SYSTEM_MENU
    assert "Close the kiosk app" in " ".join([screen.title, *screen.lines])


def test_past_seasons(services, clock):
    controller, users, _jobs, _published, _system = make(services)
    screen = press(controller, "!*2468#26")
    assert screen.title == "Past seasons: 0" and screen.lines[0].startswith("None yet")
    press(controller, "***")
    taylor = users.add("Taylor", "B")
    users.enroll_tag("04AA", taylor["id"])
    users.add("Robin", "A")                                   # no time: left off the list
    controller.seasons.ensure_active()
    first = controller.attendance.active_season_name()
    controller.handle_card("04AA")
    clock.advance(hours=2)
    controller.handle_card("04AA")
    clock.advance(days=300)
    controller.seasons.start_new("2027")
    users.set_active(taylor["code"], False)                     # left the team since: still listed
    screen = press(controller, "!*2468#26")
    assert screen.title == "Past seasons: 1" and screen.lines[0].startswith(f"1  {first}  Sep 2026")
    screen = press(controller, "1")
    assert screen.title == f"Season {first}: 1 person"
    assert screen.rows == [{"rank": 1, "name": "Taylor", "team": "B", "sub": "B001  ·  Impact",
                            "right": "2h 00m"}]
    assert screen.lines == ["2h 00m in all"]
    assert press(controller, "*").title == "Past seasons: 1"
    assert press(controller, "*").title == "Hours"


def test_sign_in_log(services, clock):
    controller, users, _jobs, _published, _system = make(services)
    attendance = services[0]
    screen = press(controller, "!*2468#29")
    assert screen.title == "Sign-in log" and screen.lines == ["Nothing logged yet"]
    taylor = users.add("Taylor", "A")
    users.enroll_tag("04AA", taylor["id"])
    users.add("Dee", "D")
    controller.handle_card("04AA")
    clock.advance(hours=2, minutes=5)
    controller.handle_card("04AA")
    clock.advance(minutes=1)
    attendance.adjust(users.get_by_code("D001")["id"], 600, "meeting", via="kiosk")
    screen = press(controller, "!*2468#29")
    assert screen.view == "list"
    assert [r["sub"] for r in screen.rows] == [
        "D001  ·  Hours +0h 10m  ·  kiosk  ·  meeting",
        "A001  ·  Signed out  ·  card  ·  2h 05m",
        "A001  ·  Signed in  ·  card"]
    assert screen.rows[1]["right"] == "Sep 01  17:05"
    assert press(controller, "*").title == "Hours"
    # From someone's page: only their rows, and back goes to their page.
    press(controller, "*1")
    controller.handle_key("8")
    type_text(controller, "Dee")
    assert press(controller, "1").title == "Dee"
    screen = press(controller, "0")
    assert screen.title == "Sign-in log: Dee" and len(screen.rows) == 1
    assert press(controller, "*").title == "Dee"
