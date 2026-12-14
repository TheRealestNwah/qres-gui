"""Undoing a switch: put back what a switch record says was changed, then close it.

Everything that ends a switch comes through here - the launcher and its guard,
Playnite's after-exit script, QRes GUI's Restore button and leftover check, and
the quick-switch and test dialogs - so they all put back the same things in the
same order. They differ only in when they call it and how they tell the user.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass, field

from . import audio, commands, display, hdr, history, scaling, session

log = logging.getLogger(__name__)

# What can fail to come back, as the launch history names it.
RESOLUTION, SCALING, HDR, AUDIO = "resolution", "scaling", "HDR", "playback device"


@dataclass
class Result:
    how: str = ""              # which method switched the resolution back
    hdr_changed: bool = False
    audio_changed: bool = False
    failed: dict[str, Exception] = field(default_factory=dict)   # what didn't come back, and why


def put_back(record: dict, *, qres: str | None = None, temporary: bool = True) -> Result:
    """Put back everything `record` holds: "original" (a mode), "original_scaling",
    "original_hdr" and "original_audio", on the display named by "device".

    A missing or None value was never changed, so it's left alone. Never raises,
    and one thing failing doesn't stop the others.
    """
    result = Result()
    device = record.get("device") or None

    def attempt(what: str, action: Callable) -> object:
        try:
            return action()
        except Exception as exc:  # an unexpected failure must not strand the rest
            log.warning("couldn't put back the %s: %s", what, exc)
            result.failed[what] = exc
            return None

    mode = record.get("original")
    if mode is not None:
        how = attempt(RESOLUTION, lambda: display.set_mode(display.Mode.from_dict(mode), qres, temporary, device))
        if how:
            result.how = how
            log.info("restored %s on %s (%s)", display.Mode.from_dict(mode), device or "the primary display", how)
    # After the resolution: changing the mode can bring back the display's own scaling.
    value = record.get("original_scaling")
    if value is not None:
        attempt(SCALING, lambda: scaling.set_mode(int(value), device))
    on = record.get("original_hdr")
    if on is not None:
        result.hdr_changed = bool(attempt(HDR, lambda: hdr.set_enabled(bool(on), device)))
    endpoint = record.get("original_audio")
    if endpoint:
        attempt(AUDIO, lambda: audio.set_default(endpoint))
        result.audio_changed = AUDIO not in result.failed
    return result


def close(record: dict, result: Result, *, outcome: str = history.CLEAN, end: float | None = None,
          name: str = "", run_after: Callable[[dict], None] | None = None) -> tuple[str, list[str]]:
    """Finish off a switch after `put_back`; returns what the launch history should say.

    If the resolution didn't come back the record is kept, so it can be tried
    again. Otherwise it's deleted, the launch noted as `outcome` (or partial) and
    the record's "after" commands run - by `run_after`, if the caller has its own
    way of doing that.
    """
    if RESOLUTION in result.failed:
        history.finish(record.get("launch"), history.FAILED, [RESOLUTION], end=end)
        return history.FAILED, [RESOLUTION]
    session.clear(token=record.get("token"))
    problems = list(result.failed)
    how = history.PARTIAL if problems else outcome
    history.finish(record.get("launch"), how, problems, end=end)
    if run_after is not None:
        run_after(record)
    else:
        game_id = record.get("game_id") or ""
        commands.run_all(record.get("after"), commands.AFTER, game_id, name or game_id)
    return how, problems
