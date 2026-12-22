# rpi-nfc-tablet: touch NFC sign-in kiosk for a Raspberry Pi 4 B
# Created by LunarcatOwO (https://github.com/LunarcatOwO)
# Copyright (C) 2026 LunarcatOwO
# SPDX-License-Identifier: GPL-3.0-or-later
#
# This program is free software: you can redistribute it and/or modify it
# under the terms of the GNU General Public License as published by the Free
# Software Foundation, either version 3 of the License, or (at your option)
# any later version. It comes WITHOUT ANY WARRANTY; see the LICENSE file.

"""Database connections are kept for reuse, and a dropped one never reaches a scan."""

from __future__ import annotations

import pytest

from nfc_login.db import repository as repo


def connection_id(db) -> int:
    with db.transaction() as cur:
        cur.execute("SELECT CONNECTION_ID() AS id")
        return cur.fetchone()["id"]


def test_connection_is_reused(db):
    assert connection_id(db) == connection_id(db)


def test_two_at_once_get_their_own(db):
    with db.transaction() as cur:
        cur.execute("SELECT CONNECTION_ID() AS id")
        assert cur.fetchone()["id"] != connection_id(db)


def test_dropped_connection_is_replaced(db):
    old = connection_id(db)
    admin = db.connect()          # what a MariaDB restart or timeout does to it
    with admin.cursor() as cur:
        cur.execute(f"KILL {old}")
    admin.close()
    assert connection_id(db) != old


def test_an_error_undoes_the_work_and_drops_the_connection(db):
    old = connection_id(db)
    with pytest.raises(ValueError):
        with db.transaction() as cur:
            repo.set_setting(cur, "half", "done")
            raise ValueError
    with db.transaction() as cur:
        assert repo.get_setting(cur, "half") is None
    assert connection_id(db) != old


def test_reads_see_what_others_saved(db):
    with db.transaction() as cur:
        assert repo.get_setting(cur, "x") is None
    other = db.connect()
    with other.cursor() as cur:
        repo.set_setting(cur, "x", "new")
    other.commit()
    other.close()
    with db.transaction() as cur:
        assert repo.get_setting(cur, "x") == "new"
