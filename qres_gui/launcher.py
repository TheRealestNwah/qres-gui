"""The program that Steam launch options and shortcuts point at.

    QResLauncher run <game-id> [game command...]
    QResLauncher restore
    QResLauncher playnite-start <base64 json>  (Playnite's before-start script)
    QResLauncher playnite-stop <base64 json>   (Playnite's after-exit script)
    QResLauncher check-update                  (logs whether a newer release exists)
    QResLauncher remove-hooks [report.json]    (used by the uninstaller)
    QResLauncher guard <pid> [token]           (internal)

`run` switches to the game's configured resolution (and HDR, if its profile
asks for that), starts the game (the command Steam substitutes for %command%,
or the launch target saved for the game), waits for the game's processes to
exit and switches back.

`playnite-start` / `playnite-stop` only switch: Playnite starts the game,
tracks it, and runs the stop script when it exits.
"""

from __future__ import annotations

import base64
import ctypes
import json
import logging
import os
import subprocess
import sys
import threading
import time
from ctypes import wintypes
from logging.handlers import RotatingFileHandler

import psutil

from . import audio, commands, config, display, hdr, history, notify, paths, playnite, putback, scaling, session, watcher

log = logging.getLogger("qres.launcher")

DETACHED_PROCESS = 0x00000008
CREATE_NEW_PROCESS_GROUP = 0x00000200
CREATE_BREAKAWAY_FROM_JOB = 0x01000000
CREATE_NO_WINDOW = 0x08000000
ERROR_ELEVATION_REQUIRED = 740
SEE_MASK_NOCLOSEPROCESS = 0x00000040

APPEAR_TIMEOUT = 180.0  # how long to wait for a watched process to show up
EXIT_GRACE = 3.0        # a game gone for this long is closed (covers self-restarts)
EXIT_STEAM_RUNNING = 3     # remove-hooks: Steam must be closed first
EXIT_PLAYNITE_RUNNING = 4  # remove-hooks: Playnite must be closed first
EXIT_COULDNT_REMOVE = 5    # remove-hooks: a Steam or Playnite file couldn't be read or written
GUARD_POLL = 2.0           # seconds between guard checks
ADOPT_POLL = 1.0           # seconds between checks on a game that started without QRes


class LaunchError(RuntimeError):
    pass


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv[:1] == ["guard"] and len(argv) == 4 and argv[3]:
        # Started through WMI, the guard gets a fresh environment; use the launcher's settings folder.
        os.environ["APPDATA"] = argv[3]
    _setup_logging()
    log.info("started with %r", argv)
    try:
        if len(argv) >= 2 and argv[0] == "run":
            return run(argv[1], argv[2:])
        if argv == ["restore"]:
            return restore()
        if len(argv) == 2 and argv[0] == "playnite-start":
            return playnite_start(argv[1])
        if len(argv) == 2 and argv[0] == "playnite-stop":
            return playnite_stop(argv[1])
        if argv == ["check-update"]:
            return check_update()
        if argv[:1] == ["remove-hooks"] and len(argv) <= 2:
            return remove_hooks(argv[1] if len(argv) == 2 else None)
        if len(argv) == 3 and argv[0] == "adopt":
            return adopt(argv[1], int(argv[2]))
        if argv[:1] == ["guard"] and 2 <= len(argv) <= 4:
            return guard(int(argv[1]), argv[2] if len(argv) >= 3 else None)
    except Exception as exc:
        log.exception("launcher failed")
        if argv[:1] == ["run"]:
            notify.notify(f"Couldn't start {_game_name(argv[1])}", str(exc), game_id=argv[1])
        else:
            notify.notify("QRes Launcher failed", str(exc))
        return 1
    # Someone ran the exe by hand, so a plain message box is the right answer.
    notify._message_box("QRes Launcher",
                        "Usage:\n  QResLauncher run <game-id> [command...]\n  QResLauncher restore", "info")
    return 2


def _game_name(game_id: str) -> str:
    try:
        return config.load().get("games", {}).get(game_id, {}).get("name") or game_id
    except Exception:
        return game_id


# --- run -------------------------------------------------------------------

def run(game_id: str, command: list[str]) -> int:
    cfg = config.load()
    entry = cfg.get("games", {}).get(game_id) or {}
    if command:
        # Steam's command for the game (its %command%), plus what the profile
        # adds - engine options and the user's own extra arguments. Adding them
        # here rather than in the launch options means they apply however Steam
        # was asked to start the game, Playnite included, and changing them
        # never needs Steam closed.
        extra = config.extra_args(entry)
        start = lambda: _start_command(command, extra)
    elif entry.get("launch"):
        start = lambda: _start_target(entry["launch"], config.full_args(entry))
    else:
        raise LaunchError(f"There's no launch target saved for {game_id}. Set the game up in QRes GUI first.")

    # Steam puts its command after ours; without one, a shortcut or QRes GUI's Play button started us.
    by_gui = os.environ.pop(history.SOURCE_ENV, "") == history.GUI   # not passed on to the game
    source = history.STEAM if command else history.GUI if by_gui else history.SHORTCUT
    if command and history.just_started(game_id, history.PLAYNITE):
        launch = ""   # Playnite started it through Steam; its scripts note this launch
    else:
        launch = history.start(game_id, source, entry.get("name") or game_id)
    watch = {w.strip().lower() for w in entry.get("watch", []) if w.strip()}
    quick = bool(entry.get("quick_restore"))
    started_from = command[0] if command else (entry.get("launch") or {}).get("path", "")
    install_dir = entry.get("install_dir") or (os.path.dirname(started_from) if started_from else "")
    switch = (_Switch(cfg, entry, game_id, install_dir=install_dir, launch=launch)
              if entry.get("enabled") else None)
    if switch is None:
        log.info("resolution switching is off for %s; launching as-is", game_id)
    else:
        try:
            switch.apply()  # before joining the job below, so the guard it starts stays out of it
        except Exception as exc:  # a problem switching must never stop the game from starting
            log.exception("couldn't switch for %s", game_id)
            notify.notify(f"Couldn't switch the resolution for {switch.name}",
                          f"The game is starting at your current resolution. ({exc})", game_id=game_id)
    with _CloseGameWithUs():
        ended = None
        try:
            started = start()
            code = _wait(started, watch, grace=0.0 if quick else None)
            ended = time.time()
            return code
        finally:
            outcome, problems = switch.restore() if switch is not None else (history.UNCHANGED, [])
            history.finish(launch, outcome, problems, end=ended)


def _switch_hdr(on: bool | None, game_id: str, *, device: str | None = None) -> None:
    """Turn HDR on or off for a starting game, if asked to (None means leave it alone).

    Never raises. HDR is an extra, not the job: it must not stop a game from starting.
    """
    if on is None:
        return
    try:
        hdr.set_enabled(bool(on), device)
    except Exception as exc:
        log.warning("couldn't turn HDR %s: %s", "on" if on else "off", exc)
        notify.notify(f"Couldn't turn HDR {'on' if on else 'off'}",
                      f"{_game_name(game_id)} is starting with HDR as it is. ({exc})", game_id=game_id)


def _switch_scaling(value: int | None, game_id: str, *, device: str | None = None) -> None:
    """Set the display's scaling mode for a starting game, if asked to. Never raises."""
    if value is None:
        return
    try:
        scaling.set_mode(int(value), device)
    except Exception as exc:
        log.warning("couldn't set scaling to %s: %s", scaling.describe(value), exc)
        notify.notify("Couldn't change the scaling mode",
                      f"{_game_name(game_id)} is starting with the display's own scaling. ({exc})",
                      game_id=game_id)


def _switch_audio(device_id: str | None, game_id: str) -> None:
    """Set the default playback device for a starting game, if asked to. Never raises."""
    if not device_id:
        return
    try:
        audio.set_default(device_id)
    except Exception as exc:
        log.warning("couldn't set playback device to %s: %s", device_id, exc)
        notify.notify("Couldn't change the playback device",
                      f"{_game_name(game_id)} is starting with Windows' current audio device. ({exc})",
                      game_id=game_id)


def _put_back(record: dict, cfg: dict) -> putback.Result:
    """`putback.put_back`, telling the user about what only they can fix now."""
    result = putback.put_back(record, qres=display.find_qres(cfg.get("qres_path")),
                              temporary=bool(cfg.get("temporary", True)))
    game_id = record.get("game_id") or ""
    if putback.HDR in result.failed:
        notify.notify(f"Couldn't turn HDR {'on' if record.get('original_hdr') else 'off'}",
                      f"Put it back in Settings › System › Display. ({result.failed[putback.HDR]})",
                      game_id=game_id)
    return result


def _couldnt_switch_back(record: dict, result: putback.Result) -> None:
    mode = display.Mode.from_dict(record["original"])
    notify.notify(f"Couldn't switch back to {mode}",
                  f"Open QRes GUI and click Restore desktop resolution. ({result.failed[putback.RESOLUTION]})",
                  game_id=record.get("game_id"))


class _Switch:
    """One resolution switch, and the HDR and scaling changes that go with it.

    The owner (this launcher, or Playnite) keeps it alive."""

    def __init__(self, cfg: dict, entry: dict, game_id: str, owner: int | None = None,
                 install_dir: str = "", **extra):
        self.cfg = cfg
        self.entry = entry
        self.game_id = game_id
        self.owner = owner or os.getpid()
        # Stored in the session record. The folder and watch names let the guard
        # recognise the game if the owner goes away while it's still running.
        self.extra = {"install_dir": install_dir, "watch": list(entry.get("watch") or []), **extra}
        self.name = entry.get("name") or game_id
        self.qres = display.find_qres(cfg.get("qres_path"))
        self.temporary = bool(cfg.get("temporary", True))
        # None means the primary display, which is what every profile meant
        # before a display could be picked.
        self.device = entry.get("display") or None
        self.original: display.Mode | None = None   # set only if we changed the resolution
        self.hdr_original: bool | None = None       # set only if HDR is away from its desktop state
        self.scaling_original: int | None = None    # set only if a scaling mode was asked for
        self.audio_original: str | None = None      # set only if audio is away from its desktop state
        self.token: str | None = None
        self.after: list[str] = []                  # commands to run once the switch is undone

    def apply(self) -> None:
        active = session.read()
        if active and session.owner_alive(active):
            # Playnite runs its stop script per game; if one never came, the next
            # game from the same Playnite takes the switch over.
            takeover = (active.get("source") == "playnite" and self.extra.get("source") == "playnite"
                        and active.get("pid") == self.owner)
            if not takeover:
                log.info("another launch (pid %s) already switched the display; leaving it alone", active["pid"])
                return
            log.info("taking over Playnite's earlier switch for %s", active.get("game_id"))
        # A profile can name a display that has since been unplugged. Switching
        # some other screen instead would be worse than not switching at all.
        if self.device and display.find_display(self.device) is None:
            log.warning("the display %s saved for %s isn't connected; not switching",
                        self.device, self.game_id)
            notify.notify(f"Couldn't switch the display for {self.name}",
                          "The display this game is set up for isn't connected. It's starting as-is.",
                          game_id=self.game_id)
            return
        # A stale record means an earlier launch never switched back, so its
        # "original" is the real desktop mode rather than whatever is set right
        # now - but only for the screen it was recorded on. Another display's
        # mode is not this one's, and the session file holds a single record.
        # Commands a replaced or undone record was still due to run afterwards.
        stale_after = list((active or {}).get("after") or [])
        stale_device = (active.get("device") or None) if active else None
        inherit = active is not None and stale_device == self.device
        if active is not None and not inherit:
            log.warning("the leftover record is for %s, not %s; using this display's current mode",
                        stale_device or "the primary display", self.device or "the primary display")
        original = (display.Mode.from_dict(active["original"]) if inherit
                    else display.current_mode(self.device))
        target = display.resolve(
            int(self.entry.get("width") or 0), int(self.entry.get("height") or 0),
            int(self.entry.get("refresh") or 0), original, self.device,
        )
        # Same idea for HDR: a stale record's state is the desktop one, and a
        # profile that doesn't ask for HDR leaves whatever is set alone.
        carried = active.get("original_hdr") if inherit else None
        state = hdr.status(self.device)
        desktop_hdr = state.enabled if carried is None else bool(carried)
        want = self.entry.get("hdr")
        want = None if want is None else bool(want)
        if want is not None and not state.supported:
            log.info("not switching HDR for %s: %s", self.game_id, state.reason)
            want = None
        change_hdr = want is not None and state.enabled != want
        # Audio follows the same session as the display, so a game can start
        # with headphones/speakers selected and reliably return Windows to its
        # earlier default endpoint. A missing headset is an optional failure.
        # Audio isn't a property of a screen, so any leftover record's counts.
        carried_audio = (active or {}).get("original_audio")
        want_audio = self.entry.get("audio_device") or None
        try:
            desktop_audio = audio.default_id() if carried_audio is None else str(carried_audio)
            change_audio = bool(want_audio and audio.default_id() != want_audio)
        except audio.AudioError as exc:
            log.info("not switching audio for %s: %s", self.game_id, exc)
            desktop_audio, want_audio, change_audio = None, None, False

        if target == original and not change_hdr and not change_audio:
            log.info("target %s is the desktop mode; nothing to do", target)
            if inherit:
                record = dict(active)
                if display.current_mode(self.device) == original:  # only a taken-over switch needs undoing
                    record["original"] = None
                result = _put_back(record, self.cfg)
                if putback.RESOLUTION in result.failed:
                    _couldnt_switch_back(record, result)
                putback.close(active, result, outcome=history.RECOVERED,
                              name=_game_name(active.get("game_id") or ""))
            # A record for another screen is left alone: we cannot restore it
            # from here, and the GUI offers to on its next start.
            return

        # Record the desktop HDR state while it's away from it, so the guard can
        # put it back even if this launcher never gets to.
        extra = dict(self.extra)
        if self.device:
            extra["device"] = self.device  # so the guard puts back the screen we changed
        if change_hdr or carried is not None:
            extra["original_hdr"] = self.hdr_original = desktop_hdr
        if change_audio or carried_audio is not None:
            extra["original_audio"] = self.audio_original = desktop_audio
        # Scaling only means something at a size other than the display's own.
        want_scaling = scaling.CHOICES.get(self.entry.get("scaling") or "") if target != original else None
        carried_scaling = active.get("original_scaling") if inherit else None
        if want_scaling is not None or carried_scaling is not None:
            desktop_scaling = scaling.current(self.device) if carried_scaling is None else int(carried_scaling)
            if desktop_scaling is not None:
                extra["original_scaling"] = self.scaling_original = desktop_scaling
            else:
                log.info("not changing scaling for %s: Windows didn't report the current mode", self.game_id)
                want_scaling = None
        if active is not None and not inherit:
            self._put_back_other_display(active)  # the new record is about to replace this one
        # Saved with the record so whatever ends this switch - us, the guard,
        # Playnite's stop script, the Restore button - runs them, once.
        self.after = commands.planned(self.cfg, self.entry, commands.AFTER) + stale_after
        if self.after:
            extra["after"] = self.after
        commands.run_all(commands.planned(self.cfg, self.entry, commands.BEFORE),
                         commands.BEFORE, self.game_id, self.name)
        self.token = session.write(original.to_dict(), self.game_id, owner=self.owner, **extra)
        self.original = original if target != original else None
        guard_starting = _spawn_guard(self.owner, self.token)  # in the background, while we switch
        try:
            # HDR first: switching it makes the display re-sync, which would
            # otherwise land on top of the resolution change.
            if change_hdr:
                _switch_hdr(want, self.game_id, device=self.device)
            if self.original is not None:
                how = display.set_mode(target, self.qres, self.temporary, self.device)
                log.info("switched %s -> %s on %s (%s)", original, target,
                         self.device or "the primary display", how)
                # After the resolution: changing the mode can bring back the display's own scaling.
                _switch_scaling(want_scaling, self.game_id, device=self.device)
        except display.DisplayError as exc:
            notify.notify(f"Couldn't switch to {target}",
                          f"{self.name} is starting at your current resolution. ({exc})", game_id=self.game_id)
            self._forget_unmade_switch(original, carried_scaling)
        try:
            if change_audio:   # not part of the display: a refused mode doesn't stop it
                _switch_audio(want_audio, self.game_id)
            time.sleep(float(self.cfg.get("switch_delay", 1.0)))
        finally:
            guard_starting.join(30)

    def _put_back_other_display(self, active: dict) -> None:
        """Restore what a leftover record changed on another display. Audio is carried over instead,
        and so are its "after" commands."""
        record = {**active, "original_audio": None}
        result = _put_back(record, self.cfg)
        if putback.RESOLUTION in result.failed:
            _couldnt_switch_back(record, result)
        problems = list(result.failed)
        history.finish(active.get("launch"), history.PARTIAL if problems else history.RECOVERED, problems)

    def _forget_unmade_switch(self, original: display.Mode, carried_scaling) -> None:
        """After a refused mode: if the display never moved, there's no resolution to restore."""
        try:
            if display.current_mode(self.device) != original:
                return
        except display.DisplayError:
            return  # can't tell, so leave it to be restored
        self.original = None
        if carried_scaling is None:
            self.scaling_original = None

    def restore(self) -> tuple[str, list[str]]:
        """Undo the switch; returns how that went, for the launch history (see history.finish)."""
        if self.token is None:
            return history.UNCHANGED, []
        changed = any(value is not None for value in
                      (self.original, self.hdr_original, self.scaling_original, self.audio_original))
        if changed and not self.entry.get("quick_restore"):
            time.sleep(float(self.cfg.get("restore_delay", 1.0)))
        record = {"original": self.original.to_dict() if self.original is not None else None,
                  "device": self.device, "original_scaling": self.scaling_original,
                  "original_hdr": self.hdr_original, "original_audio": self.audio_original,
                  "game_id": self.game_id, "token": self.token, "after": self.after}
        result = _put_back(record, self.cfg)
        if putback.RESOLUTION in result.failed:
            _couldnt_switch_back(record, result)
        # With nothing changed the record still has to go, and "after" commands still run.
        return putback.close(record, result, outcome=history.CLEAN if changed else history.UNCHANGED,
                             name=self.name)


# --- tying the game to the launcher ----------------------------------------

JOB_OBJECT_LIMIT_BREAKAWAY_OK = 0x00000800
JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x00002000
JOB_OBJECT_EXTENDED_LIMIT_INFORMATION = 9


class _JOBOBJECT_BASIC_LIMIT_INFORMATION(ctypes.Structure):
    _fields_ = [
        ("PerProcessUserTimeLimit", ctypes.c_int64), ("PerJobUserTimeLimit", ctypes.c_int64),
        ("LimitFlags", wintypes.DWORD), ("MinimumWorkingSetSize", ctypes.c_size_t),
        ("MaximumWorkingSetSize", ctypes.c_size_t), ("ActiveProcessLimit", wintypes.DWORD),
        ("Affinity", ctypes.c_size_t), ("PriorityClass", wintypes.DWORD), ("SchedulingClass", wintypes.DWORD),
    ]


class _JOBOBJECT_EXTENDED_LIMIT_INFORMATION(ctypes.Structure):
    _fields_ = [
        ("BasicLimitInformation", _JOBOBJECT_BASIC_LIMIT_INFORMATION),
        ("IoInfo", ctypes.c_uint64 * 6),
        ("ProcessMemoryLimit", ctypes.c_size_t), ("JobMemoryLimit", ctypes.c_size_t),
        ("PeakProcessMemoryUsed", ctypes.c_size_t), ("PeakJobMemoryUsed", ctypes.c_size_t),
    ]


class _CloseGameWithUs:
    """Put the launcher, and so everything it starts, in a job Windows closes if the launcher is killed.

    Steam's Stop button ends the process Steam started - this launcher, not
    the game - so without this the game would keep running on its own. On
    any normal way out of the block, including errors, the kill flag is
    cleared first: only an outside kill closes the game.
    """

    def __enter__(self):
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.CreateJobObjectW.restype = wintypes.HANDLE
        k32.CreateJobObjectW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR]
        k32.SetInformationJobObject.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD]
        k32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
        k32.GetCurrentProcess.restype = wintypes.HANDLE
        self.k32 = k32
        self.handle = k32.CreateJobObjectW(None, None)
        if not self.handle:
            log.warning("couldn't create a job object; Steam's Stop won't close the game")
            return self
        if not (self._set(JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE | JOB_OBJECT_LIMIT_BREAKAWAY_OK)
                and k32.AssignProcessToJobObject(self.handle, k32.GetCurrentProcess())):
            log.warning("couldn't join a job object (%s); Steam's Stop won't close the game",
                        ctypes.WinError(ctypes.get_last_error()))
            k32.CloseHandle(self.handle)
            self.handle = None
        return self

    def _set(self, flags: int) -> bool:
        info = _JOBOBJECT_EXTENDED_LIMIT_INFORMATION()
        info.BasicLimitInformation.LimitFlags = flags
        return bool(self.k32.SetInformationJobObject(
            self.handle, JOB_OBJECT_EXTENDED_LIMIT_INFORMATION, ctypes.byref(info), ctypes.sizeof(info)))

    def __exit__(self, *exc) -> None:
        if self.handle:
            self._set(JOB_OBJECT_LIMIT_BREAKAWAY_OK)  # leave anything still running alone
            self.k32.CloseHandle(self.handle)
            self.handle = None


# --- starting the game -----------------------------------------------------

def _start_command(command: list[str], extra: str = "") -> subprocess.Popen | int:
    """Start `command`, with `extra` - a command-line fragment, typed as the user would - on the end.

    `extra` is added verbatim rather than split into arguments: it's already
    Windows command-line text, quotes and all, and re-quoting it would change it.
    """
    if extra:
        log.info("adding the profile's extra arguments: %s", extra)
    try:
        return subprocess.Popen(f"{subprocess.list2cmdline(command)} {extra}" if extra else command)
    except FileNotFoundError:
        raise LaunchError(f"{command[0]} doesn't exist. Check the game's launch options.") from None
    except OSError as exc:
        if getattr(exc, "winerror", None) != ERROR_ELEVATION_REQUIRED:
            raise
    log.info("%s needs administrator rights; starting it through ShellExecute", command[0])
    args = " ".join(part for part in (subprocess.list2cmdline(command[1:]), extra) if part)
    return _shell_execute(command[0], args, os.getcwd())


def _start_target(launch: dict, args: str | None = None) -> subprocess.Popen | int | None:
    """Start a saved launch target. `args` overrides the stored ones (see config.full_args)."""
    kind = launch.get("type")
    if kind == "uri":
        if args:
            log.info("ignoring the arguments %r: %s starts through a store URL", args, launch["uri"])
        log.info("opening %s", launch["uri"])
        os.startfile(launch["uri"])
        return None
    if kind == "exe":
        path = launch["path"]
        args = (launch.get("args") or "") if args is None else args
        if not os.path.isfile(path):
            raise LaunchError(f"{path} doesn't exist. The game may have moved or been uninstalled; "
                              "rescan or fix it in QRes GUI.")
        cwd = launch.get("cwd") or os.path.dirname(path)
        cmdline = subprocess.list2cmdline([path]) + (f" {args}" if args else "")
        log.info("starting %s in %s", cmdline, cwd)
        try:
            return subprocess.Popen(cmdline, cwd=cwd)
        except OSError as exc:
            if getattr(exc, "winerror", None) != ERROR_ELEVATION_REQUIRED:
                raise
        return _shell_execute(path, args, cwd)
    raise LaunchError(f"Unknown launch type {kind!r}")


class _SHELLEXECUTEINFOW(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.DWORD), ("fMask", ctypes.c_ulong), ("hwnd", wintypes.HWND),
        ("lpVerb", wintypes.LPCWSTR), ("lpFile", wintypes.LPCWSTR), ("lpParameters", wintypes.LPCWSTR),
        ("lpDirectory", wintypes.LPCWSTR), ("nShow", ctypes.c_int), ("hInstApp", wintypes.HINSTANCE),
        ("lpIDList", ctypes.c_void_p), ("lpClass", wintypes.LPCWSTR), ("hkeyClass", wintypes.HKEY),
        ("dwHotKey", wintypes.DWORD), ("hIconOrMonitor", wintypes.HANDLE), ("hProcess", wintypes.HANDLE),
    ]


def _shell_execute(file: str, params: str, cwd: str) -> int:
    """Start a program that needs elevation (Windows shows the UAC prompt); returns its pid."""
    info = _SHELLEXECUTEINFOW()
    info.cbSize = ctypes.sizeof(info)
    info.fMask = SEE_MASK_NOCLOSEPROCESS
    info.lpFile, info.lpParameters, info.lpDirectory, info.nShow = file, params, cwd, 1
    shell32 = ctypes.WinDLL("shell32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    if not shell32.ShellExecuteExW(ctypes.byref(info)):
        raise ctypes.WinError(ctypes.get_last_error())
    kernel32.GetProcessId.argtypes = [wintypes.HANDLE]
    pid = kernel32.GetProcessId(info.hProcess)
    kernel32.CloseHandle(info.hProcess)
    return pid


# --- waiting for the game to exit ------------------------------------------

TH32CS_SNAPPROCESS = 0x00000002


class _PROCESSENTRY32W(ctypes.Structure):
    _fields_ = [
        ("dwSize", wintypes.DWORD), ("cntUsage", wintypes.DWORD), ("th32ProcessID", wintypes.DWORD),
        ("th32DefaultHeapID", ctypes.c_size_t), ("th32ModuleID", wintypes.DWORD),
        ("cntThreads", wintypes.DWORD), ("th32ParentProcessID", wintypes.DWORD),
        ("pcPriClassBase", ctypes.c_long), ("dwFlags", wintypes.DWORD), ("szExeFile", wintypes.WCHAR * 260),
    ]


_k32 = ctypes.WinDLL("kernel32", use_last_error=True)
_k32.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
_k32.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
_k32.Process32FirstW.argtypes = [wintypes.HANDLE, ctypes.POINTER(_PROCESSENTRY32W)]
_k32.Process32NextW.argtypes = [wintypes.HANDLE, ctypes.POINTER(_PROCESSENTRY32W)]
_k32.CloseHandle.argtypes = [wintypes.HANDLE]
_INVALID_HANDLE = ctypes.c_void_p(-1).value


def _snapshot() -> list[tuple[int, int, str]]:
    """(pid, parent pid, lower-case exe name) for every process, in one cheap call."""
    snap = _k32.CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0)
    if not snap or snap == _INVALID_HANDLE:
        return []
    try:
        entry = _PROCESSENTRY32W()
        entry.dwSize = ctypes.sizeof(entry)
        out = []
        ok = _k32.Process32FirstW(snap, ctypes.byref(entry))
        while ok:
            out.append((entry.th32ProcessID, entry.th32ParentProcessID, entry.szExeFile.lower()))
            ok = _k32.Process32NextW(snap, ctypes.byref(entry))
        return out
    finally:
        _k32.CloseHandle(snap)


def _create_time(pid: int) -> float | None:
    try:
        return psutil.Process(pid).create_time()
    except psutil.Error:
        return None


def _wait(started: subprocess.Popen | int | None, watch: set[str], grace: float | None = None) -> int:
    """Block until the game is gone (for `grace` seconds; default EXIT_GRACE).

    Without `watch`, that's when the started process and everything it spawned
    have exited. With `watch` (process names), it's when the watched processes
    have appeared and exited again - needed for store-URL launches, and for
    launchers that stay open after the game closes.

    Windows keeps a process's parent pid after the parent exits, so a game
    started by a launcher that quit straight away is still recognised as ours.
    """
    grace = EXIT_GRACE if grace is None else grace
    tracked: dict[int, psutil.Process] = {}  # live game processes
    names: dict[int, str] = {}
    born: dict[int, float] = {}               # every pid ever tracked -> creation time

    def track(pid: int, name: str) -> None:
        created = _create_time(pid)
        if created is None:
            return
        tracked[pid], names[pid], born[pid] = psutil.Process(pid), name, created
        log.info("tracking %s (%d)", name, pid)

    root = started.pid if isinstance(started, subprocess.Popen) else started
    if root:
        try:
            track(root, psutil.Process(root).name().lower())
        except psutil.Error:
            pass
        born.setdefault(root, 0.0)  # even if it already quit, adopt whatever it started
    t0 = time.monotonic()
    seen_watched = False
    gone_since: float | None = None
    while True:
        now = time.monotonic()
        table = _snapshot()
        present = {pid for pid, _, _ in table}
        # Repeat so a child and grandchild that both appeared since the last poll are caught together.
        added = True
        while added:
            added = False
            for pid, ppid, name in table:
                if pid in tracked:
                    continue
                # A child of one of ours - live, or already exited. If the parent id
                # belongs to a live process we don't track, Windows has reused it for
                # something else, and its children aren't the game's.
                parent_born = born.get(ppid) if ppid in tracked or ppid not in present else None
                ours = parent_born is not None and (_create_time(pid) or 0) >= parent_born - 1
                if ours or name in watch:
                    track(pid, name)
                    added = added or pid in tracked
        for pid in [p for p, proc in tracked.items() if p not in present or not proc.is_running()]:
            del tracked[pid]

        watched_alive = any(names[p] in watch for p in tracked)
        seen_watched = seen_watched or watched_alive
        if watch and seen_watched:
            running = watched_alive
        else:
            running = bool(tracked) or (bool(watch) and now - t0 < APPEAR_TIMEOUT)

        if running:
            gone_since = None
        elif gone_since is None:
            gone_since = now
        elif now - gone_since >= grace:
            break
        # Poll fast while launchers are likely to be handing off, then back off.
        elapsed = now - t0
        time.sleep(0.05 if elapsed < 15 else 0.25 if elapsed < 60 else 0.5)

    log.info("game exited after %.0f s", time.monotonic() - t0)
    if isinstance(started, subprocess.Popen):
        return started.poll() or 0
    return 0


# --- safety net ------------------------------------------------------------

def _spawn_guard(owner: int, token: str) -> threading.Thread:
    """Start the guard, which restores the resolution if the owner goes away first.

    It has to outlive whatever ends the owner, and Steam's Stop button ends
    the whole process tree it launched - following parent links, so any child
    of ours goes with it, job or no job. The guard is therefore created
    through WMI (Win32_Process.Create): its parent is the WMI host, outside
    our tree and any job, in the same session with the same desktop. Only if
    that fails is it started as our own (detached, breakaway) child.
    Runs on a thread because the WMI route takes a second or so.
    """
    cmd = paths.launcher_command() + ["guard", str(owner), token, os.environ.get("APPDATA", "")]
    quiet = {"close_fds": True, "stdin": subprocess.DEVNULL, "stdout": subprocess.DEVNULL,
             "stderr": subprocess.DEVNULL}
    base = DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP

    def start() -> None:
        if _start_outside_jobs(cmd):
            log.info("guard started through WMI")
            return
        for flags in (base | CREATE_BREAKAWAY_FROM_JOB, base):
            try:
                subprocess.Popen(cmd, creationflags=flags, **quiet)
                log.warning("guard started as our own child; ending our process tree would end it too")
                return
            except OSError as exc:
                error = exc
        log.warning("couldn't start the guard process: %s", error)

    thread = threading.Thread(target=start, name="guard-start", daemon=True)
    thread.start()
    return thread


def _start_outside_jobs(cmd: list[str]) -> bool:
    """Create a process through WMI (Win32_Process.Create): outside our process tree and jobs."""
    line = subprocess.list2cmdline(cmd).replace("'", "''")
    script = ("$r = Invoke-CimMethod -ClassName Win32_Process -MethodName Create "
              f"-Arguments @{{ CommandLine = '{line}' }}; exit [int]($r.ReturnValue -ne 0)")
    try:
        result = subprocess.run(["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", script],
                                capture_output=True, text=True, timeout=30, creationflags=CREATE_NO_WINDOW)
    except (OSError, subprocess.SubprocessError) as exc:
        log.warning("WMI process creation failed: %s", exc)
        return False
    if result.returncode != 0:
        log.warning("WMI process creation failed: %s", (result.stderr or result.stdout).strip()[:300])
        return False
    return True


def _still_ours(pid: int, token: str | None) -> dict | None:
    data = session.read()
    if not data or data.get("pid") != pid or (token and data.get("token") != token):
        return None
    return data


class _GameWatch:
    """Recognises a game's processes by its install folder and watched exe names,
    by the same rules as QRes GUI's watcher: helpers aren't the game."""

    def __init__(self, data: dict):
        folder = str(data.get("install_dir") or "")
        # A game in a shallow folder (D:\\MyGame) still counts; a whole library never does.
        usable = os.path.isdir(folder) and not watcher.broad_folder(folder)
        self.folder = os.path.normcase(os.path.normpath(folder)) if usable else ""
        self.watch = {str(w).lower() for w in data.get("watch") or [] if w}
        self.folder_exes = watcher.game_exes(folder) if self.folder else set()

    def running(self) -> bool:
        for pid, _, name in _snapshot():
            if name in self.watch:
                return True
            if name in self.folder_exes:
                try:
                    exe = psutil.Process(pid).exe()
                except psutil.Error:
                    continue
                if watcher.is_game_exe(self.folder, name, exe):
                    return True
        return False


def guard(pid: int, token: str | None = None) -> int:
    """Wait while the owner lives and the switch is still its; then clean up.

    Polls rather than waiting on the process, because a Playnite owner outlives
    many switches and the guard must leave once its own switch is undone. If
    the owner dies while the game is still running (Playnite restarting, the
    launcher killed), the guard takes the switch over and waits for the game.
    """
    while (data := _still_ours(pid, token)) and session.owner_alive(data):
        time.sleep(GUARD_POLL)
    if not data:
        return 0  # switched back normally, or a newer switch took over
    game_id = data.get("game_id") or ""
    name = _game_name(game_id)
    cause = (f"Playnite closed while {name} was running" if data.get("source") == "playnite"
             else f"The launcher for {name} was closed (for example with Steam's Stop button)")

    game = _GameWatch(data)
    waited = game.running()
    if waited:
        log.info("owner %d is gone but %s is still running; switching back when it exits", pid, game_id)
        data = session.adopt(data)
        while (current := _still_ours(os.getpid(), data["token"])) and game.running():
            time.sleep(GUARD_POLL)
        if not current:
            return 0  # something newer took over
        data = current
    history.finish(data.get("launch"), end=time.time())

    mode = display.Mode.from_dict(data["original"])
    device = data.get("device") or None
    try:
        already_back = display.current_mode(device) == mode
    except display.DisplayError as exc:
        # The display the record names may have been unplugged while the game
        # ran. The guard is the safety net, so it can't die here.
        log.warning("couldn't read %s (%s); trying the restore anyway", device or "the primary display", exc)
        already_back = False
    if already_back:
        log.info("owner %d is gone; the display is already back at %s", pid, mode)
        result = _put_back({**data, "original": None}, config.load())
        putback.close(data, result, outcome=history.RECOVERED, name=name)
        return 0
    log.warning("owner %d ended without switching back; restoring", pid)
    try:
        code = restore()
    except display.DisplayError as exc:
        notify.notify(f"Couldn't switch back to {mode}",
                      f"{cause}. Open QRes GUI and click Restore desktop resolution. ({exc})", game_id=game_id)
        history.finish(data.get("launch"), history.FAILED, ["resolution"])
        return 1
    if code == 0:
        after = f", so QRes switched back to {mode} once the game exited" if waited else \
            f", so QRes switched back to {mode}"
        notify.notify("Resolution restored", f"{cause}{after}.", level="info", game_id=game_id)
    return code


def restore() -> int:
    cfg = config.load()
    data = session.read()
    source = (data or {}).get("original") or cfg.get("desktop_mode")
    if not source:
        notify.notify("No desktop resolution saved", "Open QRes GUI once so it can record your desktop resolution.")
        return 1
    record = {**(data or {}), "original": source}
    result = _put_back(record, cfg)
    if putback.RESOLUTION in result.failed:
        raise result.failed[putback.RESOLUTION]   # the record stays, to try again
    if data is None:
        return 0
    game_id = data.get("game_id") or ""
    # Run by hand while the owner is still there, this leaves the launch for it
    # to finish - except that Playnite's stop script does nothing without a record.
    if data.get("pid") != os.getpid() and session.owner_alive(data):
        session.clear()
        if data.get("source") == "playnite":
            commands.run_all(data.get("after"), commands.AFTER, game_id, _game_name(game_id))
    else:
        putback.close(record, result, outcome=history.RECOVERED, name=_game_name(game_id))
    return 0


def _decode(payload: str) -> dict:
    data = json.loads(base64.b64decode(payload).decode("utf-8"))
    if not isinstance(data, dict):
        raise LaunchError("Playnite passed an unexpected payload.")
    return data


def playnite_start(payload: str) -> int:
    """Before-start script: switch for the Playnite game's QRes profile, if it has one."""
    info = _decode(payload)
    cfg = config.load()
    game_id, entry = playnite.match(cfg, info)
    if not game_id:
        log.info("no QRes profile for Playnite game %r (%s); listing it in QRes GUI",
                 info.get("name"), info.get("installDir"))
        playnite.remember(info)
        return 0
    owner = playnite.owner_pid(int(info.get("owner") or 0))
    launch = history.start(game_id, history.PLAYNITE, entry.get("name") or str(info.get("name") or ""), owner=owner)
    if not entry.get("enabled"):
        log.info("switching is off for %s", game_id)
        return 0
    if owner is None:
        log.warning("no running Playnite to tie the switch to; not switching")
        return 0
    log.info("Playnite is starting %s (%s)", info.get("name"), game_id)
    _Switch(cfg, entry, game_id, owner=owner, install_dir=entry.get("install_dir") or str(info.get("installDir") or ""),
            source="playnite", playnite_id=str(info.get("id")), launch=launch).apply()
    return 0


def playnite_stop(payload: str) -> int:
    """After-exit script: switch back if Playnite's switch for this game is still in place."""
    info = _decode(payload)
    ended = time.time()
    data = session.read()
    if not data or data.get("source") != "playnite" or data.get("playnite_id") != str(info.get("id")):
        log.info("nothing of Playnite's to switch back for %s", info.get("id"))
        game_id, _ = playnite.match(config.load(), info)
        if game_id:
            history.finish(history.latest_open(game_id, history.PLAYNITE), history.UNCHANGED, end=ended)
        return 0
    cfg = config.load()
    entry = cfg.get("games", {}).get(data.get("game_id"), {})
    if not entry.get("quick_restore"):
        time.sleep(float(cfg.get("restore_delay", 1.0)))
    result = _put_back(data, cfg)
    failed = putback.RESOLUTION in result.failed
    if failed:
        _couldnt_switch_back(data, result)
    else:
        log.info("switched back after Playnite stopped %s", data.get("game_id"))
    putback.close(data, result, end=ended, name=_game_name(data.get("game_id") or ""))
    return 1 if failed else 0


def adopt(game_id: str, pid: int) -> int:
    """Switch for a game that started without QRes (QRes GUI saw it), and back once it has gone.

    `pid` is the process QRes GUI noticed; the game is followed by its install
    folder and watched names, like the guard does, so a launcher handing over
    to the real exe still counts.
    """
    cfg = config.load()
    entry = (cfg.get("games") or {}).get(game_id)
    if not entry or not entry.get("enabled"):
        log.info("switching is off for %s; not adopting it", game_id)
        return 0
    active = session.read()
    if active and session.owner_alive(active):
        log.info("the display is already switched (for %s); leaving %s to it", active.get("game_id"), game_id)
        return 0
    install_dir = entry.get("install_dir") or os.path.dirname((entry.get("launch") or {}).get("path") or "")
    game = _GameWatch({"install_dir": install_dir, "watch": entry.get("watch")})
    if not game.running():
        log.info("%s (pid %d) has already exited; nothing to switch", game_id, pid)
        return 0
    launch = history.start(game_id, history.WATCHER, entry.get("name") or game_id)
    log.info("%s started outside QRes (pid %d); switching while it runs", game_id, pid)
    switch = _Switch(cfg, entry, game_id, install_dir=install_dir, source="watcher", launch=launch)
    try:
        switch.apply()
    except Exception as exc:  # like run(): a failed switch is reported, never fatal
        log.exception("couldn't switch for %s", game_id)
        notify.notify(f"Couldn't switch the resolution for {switch.name}",
                      f"It's running at your current resolution. ({exc})", game_id=game_id)
        return 1
    ended = None
    try:
        grace = 0.0 if entry.get("quick_restore") else EXIT_GRACE
        gone_since: float | None = None
        while True:
            if game.running():
                gone_since = None
            elif gone_since is None:
                gone_since = time.monotonic()
            elif time.monotonic() - gone_since >= grace:
                break
            time.sleep(ADOPT_POLL)
        log.info("%s exited", game_id)
        ended = time.time()
    finally:
        outcome, problems = switch.restore()
        history.finish(launch, outcome, problems, end=ended)
    return 0


def check_update() -> int:
    """Log whether a newer release exists (for troubleshooting): 0 up to date, 1 newer found."""
    from . import __version__, updates
    release = updates.check()
    if release:
        log.info("QRes GUI %s is available (this is %s): %s", release["version"], __version__, release["url"])
        return 1
    log.info("QRes GUI %s is up to date", __version__)
    return 0


def remove_hooks(report: str | None) -> int:
    """Strip our Steam launch options and Playnite scripts, and delete game shortcuts
    (for the uninstaller). Touches nothing, and exits with EXIT_STEAM_RUNNING or
    EXIT_PLAYNITE_RUNNING, if Steam or Playnite needs changing but is open, and with
    EXIT_COULDNT_REMOVE if one of their files is damaged.
    """
    from . import hooks
    from .stores.steam import SteamClient, SteamRunningError

    client = SteamClient()
    summary = {"steam": [], "shortcuts": [], "playnite": False, "status": "ok"}
    code = 0
    try:
        found = hooks.find(client)
        summary.update(steam=sorted(found.steam), shortcuts=[str(p) for p in found.shortcut_files],
                       playnite=found.playnite)
        hooks.remove(client, found)
        log.info("removed hooks: %s", summary)
    except SteamRunningError:
        summary["status"], code = "steam-running", EXIT_STEAM_RUNNING
        log.info("can't remove Steam hooks while Steam is running")
    except playnite.PlayniteRunningError:
        summary["status"], code = "playnite-running", EXIT_PLAYNITE_RUNNING
        log.info("can't remove Playnite scripts while Playnite is running")
    except Exception as exc:  # a damaged Steam or Playnite file mustn't leave the uninstaller guessing
        log.exception("couldn't remove the hooks")
        summary["status"], summary["error"], code = "error", str(exc), EXIT_COULDNT_REMOVE
    if report:
        with open(report, "w", encoding="utf-8") as fh:
            json.dump(summary, fh)
    return code


# --- plumbing --------------------------------------------------------------

def _setup_logging() -> None:
    handler = RotatingFileHandler(paths.log_path(), maxBytes=512_000, backupCount=1, encoding="utf-8")
    handler.setFormatter(logging.Formatter("%(asctime)s [%(process)d] %(levelname)s %(name)s: %(message)s"))
    root = logging.getLogger()
    root.addHandler(handler)
    root.setLevel(logging.INFO)
