"""What counts as a usable profile or preset, and a config that holds unusable ones."""

import json

import pytest

from qres_gui import config, paths, profiles


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    monkeypatch.setenv("APPDATA", str(tmp_path / "AppData"))


def test_a_config_with_a_broken_preset_and_profile_still_loads():
    paths.config_path().write_text(json.dumps({
        "presets": [{"name": "No size"}, "junk", {"name": "Fine", "width": "1920", "height": 1080}],
        "games": {"gog:1": {"name": "Sizeless", "enabled": True, "scaling": ["x"]}, "gog:2": "junk"},
    }), encoding="utf-8")
    cfg = config.load()
    assert cfg["presets"] == [{"name": "Fine", "width": 1920, "height": 1080}]
    assert cfg["games"] == {"gog:1": {"name": "Sizeless", "enabled": False, "width": 2560, "height": 1440}}


@pytest.mark.parametrize("field, bad", [("width", 0), ("height", None), ("refresh", -1), ("hdr", "on"),
                                        ("scaling", "zoom"), ("watch", "game.exe"), ("commands", {"after": 1})])
def test_a_value_that_cant_be_used_is_dropped(field, bad):
    assert profiles.drop_invalid({field: bad, "name": "Game"}) == {"name": "Game"}
