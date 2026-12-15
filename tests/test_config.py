"""Loading the config must never move a good file aside."""

import json

import pytest

from qres_gui import config, paths


@pytest.fixture
def appdata(tmp_path, monkeypatch):
    monkeypatch.setenv("APPDATA", str(tmp_path))
    return paths.config_path()


def test_a_momentary_read_error_keeps_the_file(appdata, monkeypatch):
    appdata.write_text(json.dumps({"games": {"steam:1": {"name": "A", "width": 1, "height": 1}}}), encoding="utf-8")
    real, calls = type(appdata).read_text, []

    def flaky(self, *args, **kwargs):
        calls.append(1)
        if len(calls) < 3:
            raise PermissionError("in use")
        return real(self, *args, **kwargs)

    monkeypatch.setattr(type(appdata), "read_text", flaky)
    monkeypatch.setattr(config.time, "sleep", lambda _s: None)
    assert "steam:1" in config.load()["games"]
    assert appdata.exists()


def test_a_read_error_that_persists_raises_and_keeps_the_file(appdata, monkeypatch):
    appdata.write_text("{}", encoding="utf-8")
    monkeypatch.setattr(type(appdata), "read_text", lambda *a, **k: (_ for _ in ()).throw(PermissionError("x")))
    monkeypatch.setattr(config.time, "sleep", lambda _s: None)
    with pytest.raises(PermissionError):
        config.load()
    assert appdata.exists()


@pytest.mark.parametrize("text", ["{not json", "[]", "3"])
def test_a_damaged_or_wrong_shaped_file_is_moved_aside(appdata, text):
    appdata.write_text(text, encoding="utf-8")
    assert config.load()["games"] == {}
    assert appdata.with_suffix(".corrupt.json").read_text(encoding="utf-8") == text
