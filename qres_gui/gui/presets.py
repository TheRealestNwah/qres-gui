"""Quick resolution switching: apply a mode with a keep/revert safety prompt,
and manage saved presets. Presets are
{"name", "width", "height", "refresh", "display", "scaling", "hotkey"} - refresh
0 means "same as desktop", display "" means whichever screen is primary, and
scaling "" (or missing) leaves the display's scaling mode alone.

The preset carries the display rather than the strip or the dialog choosing
one, because a global hotkey fires with no UI context: the only place its
screen can come from is the preset itself."""

from __future__ import annotations

from PySide6.QtCore import Qt, QTimer
from PySide6.QtGui import QKeySequence
from PySide6.QtWidgets import (
    QApplication, QComboBox, QDialog, QDialogButtonBox, QFormLayout, QHBoxLayout, QKeySequenceEdit, QLabel,
    QLineEdit, QListWidget, QListWidgetItem, QMessageBox, QPushButton, QSpinBox, QVBoxLayout,
)

from .. import display, putback
from .. import scaling as scaling_mod
from . import theme

REVERT_SECONDS = 15


def preset_label(preset: dict) -> str:
    refresh = int(preset.get("refresh") or 0)
    rate = "" if refresh == 0 else f" @ {refresh} Hz"
    screen = preset_device(preset)
    where = f"  ·  Display {display.device_number(screen)}" if screen else ""
    return f"{preset['width']} × {preset['height']}{rate}{where}"


def preset_device(preset: dict) -> str | None:
    """The display a preset switches; None means whichever one is primary."""
    return (preset.get("display") or "") or None


def preset_scaling(preset: dict) -> int | None:
    """The scaling mode a preset asks for, or None to leave it alone."""
    return scaling_mod.CHOICES.get(str(preset.get("scaling") or ""))


def preset_name(preset: dict) -> str:
    return str(preset.get("name") or "").strip() or preset_label(preset)


def warn_not_put_back(parent, result: putback.Result, device: str | None) -> None:
    """Say what a dialog couldn't undo: it keeps no record for Restore to work from."""
    if not result.failed:
        return
    where = f" on Display {display.device_number(device)}" if device else ""
    what = "\n".join(f"• {name}: {exc}" for name, exc in result.failed.items())
    QMessageBox.warning(parent, "Couldn't switch back",
                        f"Not everything{where} could be put back:\n\n{what}\n\n"
                        "Change it in Windows Settings › System › Display.")


class ApplyResolutionDialog(QDialog):
    """Switch a display to `target`, then ask whether to keep it.

    If the user doesn't confirm within REVERT_SECONDS, or the mode can't be
    set, the display goes back to what it was - so a black or unusable screen
    fixes itself.
    """

    def __init__(self, parent, target: display.Mode, qres: str | None, temporary: bool,
                 seconds: int = REVERT_SECONDS, device: str | None = None, scaling: int | None = None):
        super().__init__(parent)
        self.setWindowTitle("Switch resolution")
        self.setMinimumWidth(440)
        self.target, self.qres, self.temporary = target, qres, temporary
        self.device = device
        self.original = display.current_mode(device)
        # Read before switching: a new mode can bring back the display's own scaling.
        self.scaling = scaling
        self.original_scaling = scaling_mod.current(device) if scaling is not None else None
        self.scaled = False
        self.remaining = seconds
        self.switched = False
        self.kept = False

        self.message = QLabel(f"Switching to {target}…", wordWrap=True)
        self.message.setStyleSheet("font-size: 15px; font-weight: 600;")
        self.countdown = QLabel(objectName="muted", wordWrap=True)
        self.keep_btn = QPushButton("Keep", objectName="primary", clicked=self._keep)
        self.revert_btn = QPushButton("Revert now", clicked=self.reject)
        self.close_btn = QPushButton("Close", clicked=self.reject)
        row = QHBoxLayout()
        row.addStretch()
        row.addWidget(self.revert_btn)
        row.addWidget(self.keep_btn)
        row.addWidget(self.close_btn)
        layout = QVBoxLayout(self)
        layout.setSpacing(12)
        layout.addWidget(self.message)
        layout.addWidget(self.countdown)
        layout.addLayout(row)
        self._show_buttons(applying=True)

        self.timer = QTimer(self, interval=1000, timeout=self._tick)
        QTimer.singleShot(150, self._switch)

    def _show_buttons(self, applying: bool, failed: bool = False) -> None:
        self.keep_btn.setVisible(not applying and not failed)
        self.revert_btn.setVisible(not applying and not failed)
        self.close_btn.setVisible(failed)

    def _switch(self) -> None:
        wants_scaling = self.scaling is not None and self.scaling != self.original_scaling
        if self.target == self.original and not wants_scaling:
            self.message.setText(f"The display is already at {self.target}.")
            self.countdown.setText("")
            self._show_buttons(applying=False, failed=True)
            return
        how, problem = "", ""
        QApplication.setOverrideCursor(Qt.CursorShape.WaitCursor)
        try:
            if self.target != self.original:
                how = display.set_mode(self.target, self.qres, self.temporary, self.device)
                self.switched = True
            if self.scaling is not None:
                problem = self._apply_scaling()
        except display.DisplayError as exc:
            self._failed(exc)
            return
        finally:
            QApplication.restoreOverrideCursor()
        if not self.switched and not self.scaled:      # only the scaling was to change, and it didn't
            self.message.setText(f"The display is already at {self.target}.")
            theme.set_state(self.countdown, "warn", problem)
            self._show_buttons(applying=False, failed=True)
            return
        via = f"  (via {how})" if how else ""
        note = f"  {problem}" if problem else ""
        self.message.setText(f"Now at {self.target}{via}.{note}  Keep it?")
        self._show_buttons(applying=False)
        self._update_countdown()
        self.timer.start()

    def _apply_scaling(self) -> str:
        """Set the preset's scaling mode; returns why it couldn't, or ""."""
        if self.original_scaling is None:
            return "Scaling not changed: Windows didn't report the current mode."
        try:
            self.scaled = scaling_mod.set_mode(self.scaling, self.device)
        except scaling_mod.ScalingError as exc:
            return f"Scaling not changed: {exc}"
        return ""

    def _failed(self, exc: Exception) -> None:
        text = str(exc)
        if not display.is_size_available(self.target.width, self.target.height, device=self.device):
            text += ("\n\n" + f"Windows isn't offering {self.target.width} × {self.target.height}. "
                     "Create it as a custom resolution in your graphics control panel "
                     "(NVIDIA, AMD or Intel) first, then try again.")
        self.message.setText("Couldn't switch.")
        theme.set_state(self.countdown, "warn", text)
        self._show_buttons(applying=False, failed=True)

    def _keep(self) -> None:
        self.kept = True
        self.accept()

    def _tick(self) -> None:
        self.remaining -= 1
        if self.remaining <= 0:
            self.reject()
        else:
            self._update_countdown()

    def _update_countdown(self) -> None:
        self.countdown.setText(f"Reverts to {self.original} in {self.remaining} s if you don't keep it.")

    def done(self, result: int) -> None:
        self.timer.stop()
        if (self.switched or self.scaled) and not self.kept:
            record = {"original": self.original.to_dict() if self.switched else None,
                      "device": self.device, "original_scaling": self.original_scaling}
            QApplication.setOverrideCursor(Qt.CursorShape.WaitCursor)
            try:
                undone = putback.put_back(record, qres=self.qres, temporary=self.temporary)
            finally:
                QApplication.restoreOverrideCursor()
            self.switched = self.scaled = False
            warn_not_put_back(self.parentWidget(), undone, self.device)
        super().done(result)


class PresetEditor(QDialog):
    """Add or edit a single preset."""

    def __init__(self, parent, modes: list[display.Mode], preset: dict | None = None,
                 displays: list[display.Display] | None = None):
        super().__init__(parent)
        self.setWindowTitle("Edit preset" if preset else "Add preset")
        self.setMinimumWidth(440)
        self.modes = modes
        self.displays = displays if displays is not None else display.list_displays()
        saved_device = preset_device(preset or {})
        current = self._mode_of(saved_device)

        self.screen = QComboBox()
        self.screen.setToolTip("Which screen this preset switches, including when its hotkey fires.\n"
                               "\"Primary display\" follows whichever one Windows currently calls primary.")
        self.screen.addItem("Primary display", "")
        for entry in self.displays:
            self.screen.addItem(entry.label, entry.device)
        if saved_device and self.screen.findData(saved_device) < 0:
            self.screen.addItem(f"{saved_device}  (not connected)", saved_device)
        self.screen.setCurrentIndex(max(self.screen.findData(saved_device or ""), 0))

        self.name = QLineEdit(placeholderText="Optional (defaults to the resolution)")
        self.width = QSpinBox(minimum=320, maximum=15360, singleStep=10)
        self.height = QSpinBox(minimum=240, maximum=8640, singleStep=10)
        self.width.setValue(int((preset or {}).get("width") or current.width))
        self.height.setValue(int((preset or {}).get("height") or current.height))
        self.refresh = QComboBox()
        self.name.setText(str((preset or {}).get("name") or ""))
        self.scaling = QComboBox()
        self.scaling.setToolTip("How a resolution smaller than the display fills it. Your graphics driver\n"
                                "decides whether to follow it, so turn GPU scaling on in its control panel.")
        for label, key in scaling_mod.LABELS:
            self.scaling.addItem(label, key)
        self.scaling.setCurrentIndex(max(self.scaling.findData((preset or {}).get("scaling") or ""), 0))
        self.hotkey = QKeySequenceEdit()
        self.hotkey.setMaximumSequenceLength(1)
        if (preset or {}).get("hotkey"):
            self.hotkey.setKeySequence(QKeySequence(preset["hotkey"]))

        size_row = QHBoxLayout()
        size_row.addWidget(self.width)
        size_row.addWidget(QLabel("×"))
        size_row.addWidget(self.height)
        size_row.addStretch()
        hotkey_row = QHBoxLayout()
        hotkey_row.addWidget(self.hotkey, 1)
        hotkey_row.addWidget(QPushButton("Clear", clicked=self.hotkey.clear))

        self.status = QLabel(wordWrap=True)
        form = QFormLayout()
        form.addRow("Name", self.name)
        form.addRow("Display", self.screen)
        form.addRow("Resolution", size_row)
        form.addRow("Refresh rate", self.refresh)
        form.addRow("Scaling", self.scaling)
        form.addRow("Hotkey", hotkey_row)
        form.addRow("", self.status)

        self.buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        self.buttons.accepted.connect(self.accept)
        self.buttons.rejected.connect(self.reject)
        layout = QVBoxLayout(self)
        layout.addLayout(form)
        layout.addWidget(self.buttons)

        self.width.valueChanged.connect(self._refresh_rates)
        self.height.valueChanged.connect(self._refresh_rates)
        self.screen.currentIndexChanged.connect(self._on_screen)
        self._refresh_rates(select=int((preset or {}).get("refresh") or 0))

    def _mode_of(self, device: str | None) -> display.Mode:
        try:
            return display.current_mode(device)
        except display.DisplayError:
            return display.current_mode()   # it went away; the primary is the safe answer

    def device(self) -> str | None:
        return (self.screen.currentData() or "") or None

    def _modes(self) -> list[display.Mode]:
        """The chosen screen's modes; the passed-in list is the primary's."""
        chosen = self.device()
        if not chosen:
            return self.modes
        try:
            return display.list_modes(chosen) or self.modes
        except display.DisplayError:
            return self.modes

    def _on_screen(self) -> None:
        """Follow the screen: show what it is running if it can't do the current size."""
        modes = self._modes()
        if modes and not display.is_size_available(self.width.value(), self.height.value(), modes):
            here = self._mode_of(self.device())
            self.width.blockSignals(True)
            self.height.blockSignals(True)
            self.width.setValue(here.width)
            self.height.setValue(here.height)
            self.width.blockSignals(False)
            self.height.blockSignals(False)
        self._refresh_rates(select=0)

    def _refresh_rates(self, *_args, select: int | None = None) -> None:
        want = select if select is not None else int(self.refresh.currentData() or 0)
        rates = display.refresh_rates(self.width.value(), self.height.value(), self._modes())
        self.refresh.blockSignals(True)
        self.refresh.clear()
        self.refresh.addItem("Same as desktop", 0)
        for rate in rates:
            self.refresh.addItem(f"{rate} Hz", rate)
        self.refresh.setCurrentIndex(max(self.refresh.findData(want), 0))
        self.refresh.blockSignals(False)

        if display.is_size_available(self.width.value(), self.height.value(), self._modes()):
            theme.set_state(self.status, "ok", "✓  Windows offers this resolution.")
        else:
            theme.set_state(self.status, "warn",
                            "Windows isn't offering this resolution. Create it as a custom resolution in your "
                            "graphics control panel (NVIDIA, AMD or Intel) first, or the preset won't switch.")

    def preset(self) -> dict:
        return {"name": self.name.text().strip(), "width": self.width.value(), "height": self.height.value(),
                "refresh": int(self.refresh.currentData() or 0), "display": self.screen.currentData() or "",
                "scaling": self.scaling.currentData() or "", "hotkey": self.hotkey.keySequence().toString()}


class PresetsDialog(QDialog):
    """Manage the quick-switch presets and apply any of them."""

    def __init__(self, win):
        super().__init__(win)
        self.win = win
        self.setWindowTitle("Resolution presets")
        self.setMinimumSize(520, 400)
        self.presets: list[dict] = [dict(p) for p in win.cfg.get("presets", [])]

        intro = QLabel("Presets switch a display instantly — the primary one unless the preset names "
                       "another, including when its hotkey fires. Applying one asks you to keep it, and "
                       "reverts on its own if you don't, so a bad mode can't strand you.", wordWrap=True)
        intro.setObjectName("muted")
        self.list = QListWidget()
        self.list.itemSelectionChanged.connect(self._sync_buttons)
        self.list.itemDoubleClicked.connect(lambda _i: self._apply())

        self.apply_btn = QPushButton("Apply", objectName="primary", clicked=self._apply)
        add = QPushButton("Add…", clicked=self._add)
        from_current = QPushButton("Add current", clicked=self._add_current)
        self.edit_btn = QPushButton("Edit…", clicked=self._edit)
        self.remove_btn = QPushButton("Remove", clicked=self._remove)
        self.up_btn = QPushButton("↑", clicked=lambda: self._move(-1))
        self.down_btn = QPushButton("↓", clicked=lambda: self._move(1))
        buttons = QVBoxLayout()
        for b in (self.apply_btn, add, from_current, self.edit_btn, self.remove_btn, self.up_btn, self.down_btn):
            buttons.addWidget(b)
        buttons.addStretch()

        body = QHBoxLayout()
        body.addWidget(self.list, 1)
        body.addLayout(buttons)

        close = QDialogButtonBox(QDialogButtonBox.StandardButton.Close)
        close.rejected.connect(self.reject)
        layout = QVBoxLayout(self)
        layout.addWidget(intro)
        layout.addLayout(body, 1)
        layout.addWidget(close)
        self._reload()

    def _reload(self, select: int | None = None) -> None:
        self.list.clear()
        for preset in self.presets:
            available = display.is_size_available(preset["width"], preset["height"],
                                                  self.win.modes_for(preset_device(preset)))
            text = f"{preset_name(preset)}    ·    {preset_label(preset)}"
            if preset_scaling(preset) is not None:
                text += "    ·    " + next(label for label, key in scaling_mod.LABELS if key == preset["scaling"])
            if preset.get("hotkey"):
                text += f"    ·    {preset['hotkey']}"
            if not available:
                text += "    ·    needs a custom resolution"
            item = QListWidgetItem(text)
            if not available:
                item.setForeground(theme.QColor(theme.WARN))
            self.list.addItem(item)
        if self.presets:
            self.list.setCurrentRow(min(select if select is not None else 0, len(self.presets) - 1))
        self._sync_buttons()

    def _sync_buttons(self) -> None:
        row = self.list.currentRow()
        has = row >= 0
        for b in (self.apply_btn, self.edit_btn, self.remove_btn):
            b.setEnabled(has)
        self.up_btn.setEnabled(has and row > 0)
        self.down_btn.setEnabled(has and row < len(self.presets) - 1)

    def _save(self) -> None:
        self.win.cfg["presets"] = [dict(p) for p in self.presets]
        self.win.save_presets()

    def _add(self) -> None:
        editor = PresetEditor(self, self.win.modes, displays=self.win.displays)
        if editor.exec():
            self.presets.append(editor.preset())
            self._save()
            self._reload(len(self.presets) - 1)

    def _add_current(self) -> None:
        mode = display.current_mode()   # the primary's, which is what "current" reads as here
        self.presets.append({"name": "", "width": mode.width, "height": mode.height,
                             "refresh": 0, "display": ""})
        self._save()
        self._reload(len(self.presets) - 1)

    def _edit(self) -> None:
        row = self.list.currentRow()
        editor = PresetEditor(self, self.win.modes, self.presets[row], displays=self.win.displays)
        if editor.exec():
            self.presets[row] = editor.preset()
            self._save()
            self._reload(row)

    def _remove(self) -> None:
        row = self.list.currentRow()
        del self.presets[row]
        self._save()
        self._reload(row)

    def _move(self, delta: int) -> None:
        row = self.list.currentRow()
        new = row + delta
        self.presets[row], self.presets[new] = self.presets[new], self.presets[row]
        self._save()
        self._reload(new)

    def _apply(self) -> None:
        row = self.list.currentRow()
        if row >= 0:
            self.win.apply_preset(self.presets[row])
