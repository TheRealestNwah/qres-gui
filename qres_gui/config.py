"""Settings and per-game profiles, shared by the GUI and the launcher.

Stored as JSON in %APPDATA%\\QResGUI\\config.json. Each game profile is keyed
by a store-qualified id such as "steam:620" or "gog:1453375253":

    {"name": ..., "store": ..., "enabled": true,
     "width": 2560, "height": 1440, "refresh": 0,      # 0 = match desktop
     "display": "\\\\.\\DISPLAY2" | "",                    # "" = whichever is primary
     "hdr": true | false | null,                       # null = leave HDR alone
     "scaling": "aspect" | "centered" | "stretch" | null,  # null = leave the display's scaling alone
     "audio_device": "{endpoint-id}" | null,          # null = leave Windows audio alone
     "watch": ["Game.exe"],                            # optional process names
     "extra_args": "-windowed",                        # added to the store's own arguments
     "launch": {"type": "exe", "path": ..., "args": ..., "cwd": ...}
               | {"type": "uri", "uri": ...} | null}

"launch" is a copy of what the store reports and is refreshed on every rescan,
so anything the user types goes in "extra_args" instead - except for manual
games, which have no store to copy from and own "launch" outright.

What each field may hold, and which travel, is profiles.py's business.
"""

from __future__ import annotations

import json
import os
import time
from copy import deepcopy

from . import engines, paths, profiles

DEFAULTS: dict = {
    "qres_path": "",
    "temporary": True,        # pass /D so the change is never written to the registry
    "switch_delay": 1.0,      # seconds to let the new mode settle before starting the game
    "restore_delay": 1.0,     # seconds to wait after the game exits before switching back
    "default_target": {"width": 2560, "height": 1440, "refresh": 0},
    "desktop_mode": None,     # fallback for "Restore desktop resolution"
    "check_updates": True,    # ask GitHub for a newer release at most once a day
    "update_last_check": 0,
    "update_available": None, # {"version", "url"} from the last check, until installed or dismissed
    "update_dismissed": "",   # version the user said "Later" to
    "first_run_done": False,  # the Getting started guide has been shown
    # quick-switch resolutions: [{"name", "width", "height", "refresh", "hotkey",
    #                            "display"}] - display "" = whichever is primary
    "presets": [],
    "tray_icon": True,        # show a system-tray icon
    "background": False,      # keep running in the tray when the window is closed
    "restore_hotkey": "",     # global hotkey for "Restore desktop resolution"
    # games hidden from the list (ids). Only a list filter: a hidden game keeps
    # its profile and still switches when launched.
    "hidden_games": [],
    # command lines run just before every game's switch and after it's undone
    # (see commands.py); games can add their own in their profile's "commands"
    "commands": {"before": "", "after": ""},
    # switch for games with switching on however they're started, while QRes GUI
    # runs (watcher.py) - for stores QRes can't put its launcher in front of
    "watch_games": False,
    # how the game list is sorted: column index, and whether it's reversed
    "list_sort": {"column": 0, "descending": False},
    # profile templates: display, audio and command settings saved to put onto
    # other games (templates.py)
    "templates": [],
    "games": {},
}


def load() -> dict:
    cfg = deepcopy(DEFAULTS)
    path = paths.config_path()
    data = None
    for attempt in range(3):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            break
        except FileNotFoundError:
            return cfg
        except ValueError:
            break
        except OSError:
            # Antivirus or the GUI's own save can hold the file for a moment. That
            # isn't a damaged file, so never move it aside for this.
            if attempt == 2:
                raise
            time.sleep(0.1)
    if not isinstance(data, dict):
        # Keep the unreadable file around rather than silently overwriting it.
        os.replace(path, path.with_suffix(".corrupt.json"))
        return cfg
    cfg.update(data)
    return profiles.repair(cfg)


def extra_args(entry: dict) -> str:
    """What QRes adds to a game's command line: the engine options picked, then the user's own text.

    The user's text comes last so it can override an engine option if they want.
    """
    choices = entry.get("engine_args")
    # Choices only count while the game's folder still shows that engine: detection
    # can change (1.8.0 stopped calling the MGS Master Collection Unity because of
    # its launcher), and the panel hides options for a game that isn't one.
    if isinstance(choices, dict) and entry.get("install_dir") and \
            engines.detect(entry["install_dir"]) != choices.get("engine"):
        choices = None
    parts = (engines.command_line(choices, entry), entry.get("extra_args") or "")
    return " ".join(part.strip() for part in parts if part.strip())


def full_args(entry: dict) -> str:
    """A game's command line: the store's own arguments, then what QRes adds (extra_args)."""
    parts = ((entry.get("launch") or {}).get("args") or "", extra_args(entry))
    return " ".join(part.strip() for part in parts if part.strip())


def save(cfg: dict) -> None:
    path = paths.config_path()
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(cfg, indent=2), encoding="utf-8")
    os.replace(tmp, path)
