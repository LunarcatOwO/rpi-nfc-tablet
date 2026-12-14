# rpi-nfc-tablet: touch NFC sign-in kiosk for a Raspberry Pi 4 B
# Created by LunarcatOwO (https://github.com/LunarcatOwO)
# Copyright (C) 2026 LunarcatOwO
# SPDX-License-Identifier: GPL-3.0-or-later
#
# This program is free software: you can redistribute it and/or modify it
# under the terms of the GNU General Public License as published by the Free
# Software Foundation, either version 3 of the License, or (at your option)
# any later version. It comes WITHOUT ANY WARRANTY; see the LICENSE file.

"""The kiosk screen as a local web page (kiosk.html), shown by the Electron app."""

# It listens on 127.0.0.1 only, because it accepts taps: nothing on the network
# can press buttons.
#   GET  /            the kiosk page
#   GET  /events      Server-Sent Events: new screens and "refresh" hints
#   GET  /api/kiosk   who's here + leaderboard for the side panel, teams, settings
#   POST /key         key=7: a button (see the key list in kiosk/controller.py)
#   POST /nav         menu=hours: the side list in the admin menus
#   POST /type        char=a (or back / done): the on-screen keyboard
#   POST /tap         uid=04AB...: simulated mode only, pretend a card was tapped
#   POST /here-sort   by=name|team|time: how the side panel's "Here now" is sorted

from __future__ import annotations

import json
import logging
import os
import queue
import threading
import time
from datetime import datetime
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from nfc_login.kiosk.controller import KioskController, Screen
from nfc_login.services import timefmt
from nfc_login.services.attendance import HERE_SORTS

log = logging.getLogger(__name__)

PAGE = Path(__file__).with_name("kiosk.html")
SOUNDS = Path(__file__).with_name("sounds")   # sign-in, error... wav files the page plays
FONTS = Path(__file__).with_name("fonts")     # Roboto + Roboto Mono, bundled so the kiosk works offline
KEYS = set("0123456789*#?~!ABCDEFGHIJKLMNOPQRSTUVWXYZ")  # every key a button can send (X = back, ! = admin sign out)
RESTART_DELAY_SECONDS = 2.5      # time to read "Restarting..." first
LIVE_SECONDS = 2                 # System info refreshes this often while it's open


def control_pipe():
    """The Electron app's control pipe (see _control), or None."""
    # The app passes the pipe's file descriptor number in this variable.
    fd = os.environ.get("NFC_KIOSK_CONTROL_FD", "")
    if not fd.isdigit():
        return None
    try:
        return os.fdopen(int(fd), "w", encoding="utf-8")
    except OSError as exc:
        log.warning("kiosk: no control pipe on fd %s (%s)", fd, exc)
        return None


class WebKiosk:
    """Holds the current screen and pushes changes to every open page."""

    def __init__(self, controller: KioskController, ui_config: dict,
                 simulated_reader=None, updates=None):
        self.controller = controller
        self.updates = updates
        self.cfg = ui_config
        self.simulated_reader = simulated_reader
        self._lock = threading.Lock()
        self._listeners: list[queue.Queue] = []
        self._screen = controller.idle_screen()
        self._revert_at: float | None = None
        self._keys: queue.Queue = queue.Queue()
        self.control = control_pipe()
        self.on_restart = None          # set by __main__: stops the server so it can restart
        self.restart_requested = False
        # Background jobs (Wi-Fi, updates) show their result through this.
        controller.publish = self.publish
        # Keys are handled one at a time on their own thread, so slow work
        # (PIN hashing, database calls) never blocks the web server.
        threading.Thread(target=self._key_loop, daemon=True, name="keys").start()
        threading.Thread(target=self._tick, daemon=True, name="kiosk-tick").start()
        threading.Thread(target=self._live, daemon=True, name="kiosk-live").start()

    # ------------------------------------------------------------ screens

    def publish(self, screen: Screen, sound: bool = True) -> None:
        """Show a screen on every page. Safe to call from any thread."""
        # sound=False: the page shows it quietly (going back to the start screen).
        if screen.toast:   # a pop-up: the screen underneath stays as it is
            self._send({"type": "toast", "toast": screen_json(screen, sound)})
            if screen.refresh_leaderboard:
                self._send({"type": "refresh"})
            return
        with self._lock:
            self._screen = screen
            # Results go back to the idle screen after hold_seconds (see _tick).
            self._revert_at = (time.monotonic() + screen.hold_seconds
                               if screen.hold_seconds else None)
        self._send({"type": "screen", "screen": screen_json(screen, sound)})
        if screen.close_app:
            self._control("close")
        if getattr(screen, "restart_app", False):
            self._control("restart")
        if getattr(screen, "minimize_app", False):
            self._control("minimize")
        if screen.refresh_leaderboard:
            self._send({"type": "refresh"})

    def set_here_sort(self, sort: str) -> None:
        """Sort the "Here now" list by name, sub-team or time in; every page redraws."""
        self.controller.attendance.set_here_sort(sort)
        self._send({"type": "refresh"})

    def _control(self, command: str) -> None:
        """Ask the Electron app to close, restart or minimize (System menu, or an update)."""
        # The app only listens on its private pipe, never the log, so nothing
        # written to the log (like a web page request) can close the kiosk.
        if self.control is not None:
            try:
                self.control.write(command + "\n")
                self.control.flush()
                return
            except OSError as exc:
                log.warning("kiosk: couldn't reach the app (%s)", exc)
        # No pipe (a plain --web-ui run): a restart restarts just this program.
        if command == "close":
            # Older copies of the app quit on this line.
            log.info("kiosk: close requested from the admin menu")
        elif command == "minimize":
            log.info("kiosk: minimize needs the desktop app; nothing to do here")
        elif self.on_restart is not None:
            log.info("kiosk: restarting the kiosk program")
            self.restart_requested = True
            # A moment to read the screen first.
            threading.Timer(RESTART_DELAY_SECONDS, self.on_restart).start()

    def current(self) -> dict:
        """The screen showing now, for a page that has just connected."""
        with self._lock:
            return screen_json(self._screen, sound=False)   # no replayed chime

    def press(self, key: str) -> None:
        """Queue one button's key. Safe to call from any thread."""
        self._keys.put(key)

    def type_char(self, char: str) -> None:
        """Queue one on-screen keyboard key (a character, "\b" or "\n")."""
        self._keys.put(("char", char))

    def nav(self, menu: str) -> None:
        """Queue a tap on the admin menus' side list."""
        self._keys.put(("nav", menu))

    def skip(self) -> None:
        """A tap on a result screen: don't wait for it, go back now."""
        self._keys.put(("skip",))

    def _key_loop(self) -> None:
        while True:
            key = self._keys.get()  # waits for the next key
            try:
                if key == ("skip",):
                    # Only while a result is still up (a card scan may have replaced it).
                    with self._lock:
                        waiting = self._revert_at is not None and self._screen.view == "result"
                        self._revert_at = None if waiting else self._revert_at
                    screen = self.controller.resume_screen(touched=True) if waiting else None
                    if screen:
                        self.publish(screen, sound=False)
                    continue
                if isinstance(key, tuple) and key[0] == "nav":
                    screen = self.controller.handle_nav(key[1])
                elif isinstance(key, tuple):  # ("char", c) from the on-screen keyboard
                    screen = self.controller.handle_char(key[1])
                else:
                    screen = self.controller.handle_key(key)
            except Exception as exc:
                log.exception("key %s failed", key)
                screen = Screen("Something went wrong", [str(exc)], "error", hold_seconds=6)
            if screen:
                self.publish(screen)

    def _tick(self) -> None:
        # Once a second: drop half-typed input, and go back to the idle screen
        # once a result has been shown long enough.
        ticks = 0
        while True:
            time.sleep(1)
            ticks += 1
            try:
                # Every 5 s: clock jumps and scheduled sign-out (shown as a pop-up).
                job = self.controller.background_checks() if ticks % 5 == 0 else None
                if job:
                    self.publish(job)
                screen = self.controller.check_timeout()
                if screen:
                    self.publish(screen)
                    continue
                with self._lock:
                    due = self._revert_at is not None and time.monotonic() >= self._revert_at
                    if due:
                        self._revert_at = None
                if due:   # back to the start screen, or the admin menu in an admin session
                    screen = self.controller.resume_screen()
                    if screen:
                        self.publish(screen, sound=False)
            except Exception:
                log.exception("kiosk tick failed")

    def _live(self) -> None:
        # System info shows fresh numbers every LIVE_SECONDS while it's open. Its own
        # thread, so a slow nmcli or git never holds up the timeouts in _tick.
        while True:
            time.sleep(LIVE_SECONDS)
            try:
                self.controller.refresh_live(lambda screen: self.publish(screen, sound=False))
            except Exception:
                log.exception("live refresh failed")

    # ------------------------------------------------------------ listeners

    def listen(self) -> queue.Queue:
        """A queue that gets every event from now on (one per open page)."""
        q: queue.Queue = queue.Queue(maxsize=100)
        with self._lock:
            self._listeners.append(q)
        return q

    def unlisten(self, q: queue.Queue) -> None:
        with self._lock:
            if q in self._listeners:
                self._listeners.remove(q)

    def _send(self, event: dict) -> None:
        with self._lock:
            listeners = list(self._listeners)
        for q in listeners:
            try:
                q.put_nowait(event)
            except queue.Full:
                pass  # a stuck page; it reloads its state when it reconnects

    # ------------------------------------------------------------ side panel data

    def side_data(self) -> dict:
        """Data for the side panel (who's here, the leaderboard), the teams and settings."""
        att = self.controller.attendance
        users = self.controller.users
        now = datetime.now()
        here = [{
            "code": r["code"], "name": r["username"], "letter": r["section"],
            "team": users.team_name(r["section"], short=True),
            "time": timefmt.format_duration(int((now - r["sign_in_at"]).total_seconds())),
        } for r in att.currently_signed_in()]
        board = [{
            "rank": e.rank, "code": e.code, "name": e.username, "letter": e.section,
            "team": users.team_name(e.section, short=True),
            "time": timefmt.format_duration(e.total_seconds),
        } for e in att.leaderboard(self.cfg["leaderboard_size"])]
        # Every team, for the team buttons and colours: key "" = the mentors.
        teams = [{"key": s["key"], "letter": s["letter"], "name": s["name"],
                  "short": s["short"]} for s in users.sections]
        keys = [t for t in teams if t["key"]]
        return {"season": att.active_season_name(), "here": here, "board": board,
                "here_sort": att.here_sort(), "sorts": [[k, v] for k, v in HERE_SORTS.items()],
                "keys": keys, "teams": teams, "mentors": self.controller.mentors,
                "simulated": self.simulated_reader is not None,
                "sounds": self.cfg.get("sounds", True),
                "tap_sounds": self.cfg.get("tap_sounds", True),
                "reader_side": reader_side(self.cfg.get("reader_side")),
                "update": bool(self.updates and self.updates.available)}


def reader_side(value) -> str:
    """Which screen edge the card reader is beside: left, right or off (no cue)."""
    value = str(value or "left").strip().lower()
    return value if value in ("left", "right", "off") else "left"


def screen_json(screen: Screen, sound: bool = True) -> dict:
    """A Screen as a dict for the page's JavaScript."""
    return {"title": screen.title, "lines": screen.lines, "tone": screen.tone,
            "entry": screen.entry, "keyboard": keyboard_mode(screen),
            "busy": screen.busy, "hold": screen.hold_seconds,
            "view": screen.view, "nav": screen.nav, "person": screen.person,
            "stats": [list(s) for s in screen.stats], "rows": screen.rows,
            "admin": screen.admin, "sound": screen.chime if sound else None}


def keyboard_mode(screen: Screen) -> str | None:
    """The on-screen keys a screen wants: None, "name" or "text" (letter keyboards),
    "id" (team buttons + number pad) or "numpad" (number pad: PINs, amounts)."""
    kb = screen.keyboard
    if isinstance(kb, str):
        return kb or None
    return "name" if kb else None   # older controllers said keyboard=True for names


def _typed(char: str) -> str | None:
    """POST /type's char -> what handle_char takes, or None if it isn't one key."""
    if char in ("back", "done"):
        return "\b" if char == "back" else "\n"
    return char if len(char) == 1 and char.isprintable() else None


def make_handler(kiosk: WebKiosk):
    """The HTTP request handler class, bound to this kiosk."""

    class Handler(BaseHTTPRequestHandler):
        server_version = "nfc-kiosk"

        def log_message(self, fmt, *args):
            log.debug("%s %s", self.address_string(), fmt % args)

        def _send(self, body: bytes, content_type: str, status=HTTPStatus.OK):
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def _json(self, data, status=HTTPStatus.OK):
            self._send(json.dumps(data).encode(), "application/json", status)

        def do_GET(self):
            path = urlparse(self.path).path
            if path == "/":
                self._send(PAGE.read_bytes(), "text/html; charset=utf-8")
            elif path == "/api/kiosk":
                self._json(kiosk.side_data())
            elif path == "/events":
                self._events()
            elif path.startswith("/sounds/") and path[8:] in {f.name for f in SOUNDS.glob("*.wav")}:
                self._send((SOUNDS / path[8:]).read_bytes(), "audio/wav")
            elif path.startswith("/fonts/") and path[7:] in {f.name for f in FONTS.glob("*.woff2")}:
                self._send((FONTS / path[7:]).read_bytes(), "font/woff2")
            else:
                self._json({"error": "not found"}, HTTPStatus.NOT_FOUND)

        def do_POST(self):
            # Only the page itself may post: other web pages (Origin) and
            # DNS-rebinding tricks (Host) are turned away.
            port = self.server.server_address[1]
            if (self.headers.get("Host") not in (f"127.0.0.1:{port}", f"localhost:{port}")
                    or self.headers.get("Origin") not in (None, self._origin())):
                self._json({"error": "forbidden"}, HTTPStatus.FORBIDDEN)
                return
            length = min(int(self.headers.get("Content-Length") or 0), 1000)  # small forms only
            form = {k: v[0] for k, v in parse_qs(self.rfile.read(length).decode()).items()}
            path = urlparse(self.path).path
            if path == "/key" and form.get("key", "").upper() in KEYS:
                kiosk.press(form["key"].upper())
                self._json({"ok": True})
            elif path == "/nav" and form.get("menu") in ("people", "hours", "system"):
                kiosk.nav(form["menu"])
                self._json({"ok": True})
            elif path == "/here-sort" and form.get("by") in HERE_SORTS:
                kiosk.set_here_sort(form["by"])
                self._json({"ok": True})
            elif path == "/skip":
                kiosk.skip()
                self._json({"ok": True})
            elif path == "/type" and _typed(form.get("char", "")):
                kiosk.type_char(_typed(form["char"]))
                self._json({"ok": True})
            elif path == "/tap" and kiosk.simulated_reader is not None and form.get("uid"):
                kiosk.simulated_reader.tap(form["uid"])
                self._json({"ok": True})
            else:
                self._json({"error": "bad request"}, HTTPStatus.BAD_REQUEST)

        def _origin(self) -> str:
            host, port = self.server.server_address[:2]
            return f"http://{host}:{port}"

        def _events(self):
            # Server-Sent Events: the response never ends; each event is a
            # "data: {...}" line, pushed as soon as something changes.
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            q = kiosk.listen()
            try:
                self._event({"type": "screen", "screen": kiosk.current()})
                while True:
                    try:
                        self._event(q.get(timeout=15))
                    except queue.Empty:  # quiet for 15 s: a comment keeps the line open
                        self.wfile.write(b": keep-alive\n\n")
                        self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError):
                pass  # the page closed or reloaded
            finally:
                kiosk.unlisten(q)

        def _event(self, data: dict):
            self.wfile.write(b"data: " + json.dumps(data).encode() + b"\n\n")
            self.wfile.flush()

    return Handler


def serve(kiosk: WebKiosk, port: int) -> ThreadingHTTPServer:
    """Create (but don't start) the server; one thread per request."""
    server = ThreadingHTTPServer(("127.0.0.1", port), make_handler(kiosk))
    server.daemon_threads = True
    log.info("kiosk screen at http://127.0.0.1:%d/", port)
    return server
