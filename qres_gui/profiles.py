"""What a game profile and a preset are: their fields, what's valid and what travels.

A profile (cfg["games"][id]) says how one game is shown and heard; a preset
(cfg["presets"][n]) is a quick-switch resolution. The config and imported files
are both things people can edit, so what comes from either passes through here
before anything relies on it. config.py, transfer.py, templates.py and the
window ask this module rather than keeping their own field lists.
"""

from __future__ import annotations

from . import scaling

# A game profile's portable half. "launch" rides along for manual games only,
# which own it - a store game's copy is rewritten by the next rescan.
PORTABLE_GAME = ("name", "store", "enabled", "width", "height", "refresh", "hdr", "scaling", "audio_device",
                 "watch", "extra_args", "quick_restore", "engine_args", "commands")
PORTABLE_PRESET = ("name", "width", "height", "refresh", "scaling", "hotkey")

# What a profile means when it doesn't mention these: an older profile has no
# key where a restored one has the empty value, and that's the same choice.
UNSET = {"display": "", "refresh": 0, "hdr": None, "scaling": None, "audio_device": None, "extra_args": "",
         "quick_restore": False, "watch": [], "engine_args": {}, "commands": {}}

# What a template carries from one game to another (see templates.py).
TEMPLATE_FIELDS = ("display", "width", "height", "refresh", "hdr", "scaling", "audio_device",
                   "quick_restore", "commands")

_FALLBACK_SIZE = {"width": 2560, "height": 1440, "refresh": 0}


def _whole(value, least: int) -> int | None:
    """`value` as a whole number of at least `least`, or None."""
    if isinstance(value, bool):
        return None
    try:
        number = int(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return number if number >= least else None


def _is_text_map(value) -> bool:
    return isinstance(value, dict) and all(isinstance(v, str) for v in value.values())


# Whether a field's value can be relied on. Fields not listed are taken as they are.
_VALID = {
    "name": lambda v: isinstance(v, str),
    "display": lambda v: isinstance(v, str),
    "hotkey": lambda v: isinstance(v, str),
    "extra_args": lambda v: isinstance(v, str),
    "hdr": lambda v: v is None or isinstance(v, bool),
    "scaling": lambda v: v is None or v == "" or isinstance(v, str) and v in scaling.CHOICES,
    "audio_device": lambda v: v is None or isinstance(v, str),
    "watch": lambda v: isinstance(v, list) and all(isinstance(w, str) for w in v),
    "engine_args": lambda v: isinstance(v, dict),
    "commands": _is_text_map,
}
_NUMBERS = {"width": 1, "height": 1, "refresh": 0}


def drop_invalid(entry: dict) -> dict:
    """`entry` without the fields whose values can't be used, and with sizes as numbers."""
    cleaned = {}
    for key, value in entry.items():
        if key in _NUMBERS:
            value = _whole(value, _NUMBERS[key])
            if value is None:
                continue
        elif key in _VALID and not _VALID[key](value):
            continue
        cleaned[key] = value
    return cleaned


def has_size(entry: dict) -> bool:
    return _whole(entry.get("width"), 1) is not None and _whole(entry.get("height"), 1) is not None


def complete_game(entry: dict, default_target) -> dict:
    """A usable profile from `entry`: one without a size gets the default one, switched off."""
    entry = drop_invalid(entry)
    if has_size(entry):
        return entry
    target = default_target if isinstance(default_target, dict) and has_size(default_target) else _FALLBACK_SIZE
    return {**entry, "enabled": False, "width": int(target["width"]), "height": int(target["height"])}


def clean_preset(preset) -> dict | None:
    """A preset that can be shown and applied, or None if it has no usable size."""
    if not isinstance(preset, dict):
        return None
    cleaned = drop_invalid(preset)
    return cleaned if has_size(cleaned) else None


def new_game(default_target: dict, name: str, store: str, *, enabled: bool, watch: list,
             launch: dict | None, install_dir: str) -> dict:
    return {"name": name, "store": store, "enabled": enabled,
            "width": default_target["width"], "height": default_target["height"],
            "refresh": default_target.get("refresh", 0), "watch": watch, "launch": launch,
            "install_dir": install_dir}


def preset_key(preset: dict) -> tuple:
    """What makes a preset "the same one" after an edit: its name, or without one, its mode."""
    name = preset.get("name")
    if name:
        return ("name", name)
    return ("mode", preset.get("width"), preset.get("height"), preset.get("refresh") or 0)


def repair(cfg: dict) -> dict:
    """Make the profiles and presets in a loaded config safe to use, in place."""
    games, presets = cfg.get("games"), cfg.get("presets")
    target = cfg.get("default_target")
    cfg["games"] = {game_id: complete_game(entry, target)
                    for game_id, entry in (games if isinstance(games, dict) else {}).items()
                    if isinstance(entry, dict)}
    cfg["presets"] = [p for p in map(clean_preset, presets if isinstance(presets, list) else []) if p]
    return cfg
