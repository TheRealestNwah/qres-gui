"""Launches take turns deciding whether the display is already switched."""

import os
import threading
import time

import pytest

from qres_gui import paths, session


@pytest.fixture(autouse=True)
def appdata(tmp_path, monkeypatch):
    monkeypatch.setenv("APPDATA", str(tmp_path))


def lock():
    return paths.session_path().with_suffix(".lock")


def test_the_claim_is_released_afterwards():
    with session.claim():
        assert lock().exists()
    assert not lock().exists()


def test_a_second_launch_waits_for_the_first():
    order = []

    def second():
        with session.claim():
            order.append("second")

    with session.claim():
        thread = threading.Thread(target=second)
        thread.start()
        time.sleep(0.3)
        order.append("first")
    thread.join(5)
    assert order == ["first", "second"]


def test_a_claim_left_by_a_dead_process_is_broken():
    lock().write_text("")
    old = time.time() - session.CLAIM_STALE - 5
    os.utime(lock(), (old, old))
    with session.claim():
        pass
    assert not lock().exists()


def test_a_game_is_never_held_up_for_good(monkeypatch):
    monkeypatch.setattr(session, "CLAIM_WAIT", 0.2)
    lock().write_text("")
    with session.claim():
        pass
    assert lock().exists()   # not ours, so not ours to delete
