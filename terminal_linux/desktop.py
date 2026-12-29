"""Guest display and input operations shared by the CLI and the MCP server."""

import time
from contextlib import contextmanager

from . import guest
from .common import TerminalLinuxError, lock
from .rfb import RFB

BUTTONS = {"left": 1, "middle": 2, "right": 4}
MODIFIERS = {"ctrl": 0xFFE3, "alt": 0xFFE9, "shift": 0xFFE1, "super": 0xFFEB}
KEYS = {
    "backspace": 0xFF08, "tab": 0xFF09, "enter": 0xFF0D, "esc": 0xFF1B, "escape": 0xFF1B,
    "home": 0xFF50, "left": 0xFF51, "up": 0xFF52, "right": 0xFF53, "down": 0xFF54,
    "pageup": 0xFF55, "pagedown": 0xFF56, "end": 0xFF57, "insert": 0xFF63, "delete": 0xFFFF,
    "space": 32, "plus": 43, **{f"f{i}": 0xFFBD + i for i in range(1, 13)},
}


def chord_keys(chord):
    if not isinstance(chord, str) or not 1 <= len(chord) <= 64:
        raise TerminalLinuxError("Specify a key such as Enter, Left, Ctrl+a, or Ctrl+Shift+Tab.")
    *mods, key = chord.split("+") if len(chord) > 1 else [chord]
    mods = [mod.strip().lower() for mod in mods]
    key = key.strip().lower() if len(key) != 1 else key
    if len(set(mods)) != len(mods) or any(mod not in MODIFIERS for mod in mods):
        raise TerminalLinuxError("Key modifiers must be Ctrl, Alt, Shift, or Super, each at most once.")
    keysym = KEYS.get(key.lower())
    if keysym is None and len(key) == 1 and 32 <= ord(key) <= 126:
        keysym = ord(key)
    if keysym is None:
        raise TerminalLinuxError("Unknown key. Use a named key, or type to enter Unicode text.")
    return [*(MODIFIERS[mod] for mod in mods), keysym]


def send_chord(client, keys):
    held = []
    try:
        for key in keys:
            client.key(key, True)
            held.append(key)
    finally:
        # Attempt to release every pressed key, even if a release fails.
        error = None
        for key in reversed(held):
            try:
                client.key(key, False)
            except OSError as exc:
                error = exc
        if error:
            raise error


def coordinates(client, x, y):
    if type(x) is not int or type(y) is not int or not (0 <= x < client.width and 0 <= y < client.height):
        raise TerminalLinuxError(f"Coordinates must be inside the current guest display ({client.width}x{client.height}); take a new screenshot.")


_WINDOW_UNAVAILABLE = object()


def _active_window(directory):
    try:
        return guest.request(directory, "active_window")
    except (OSError, TerminalLinuxError, RecursionError):
        # Older guests, disconnected channels and invalid replies still allow a full frame.
        return _WINDOW_UNAVAILABLE


class Desktop:
    def __init__(self, vm):
        self.vm = vm

    def stream(self):
        return RFB(self.vm.desktop_directory() / "vnc.sock")

    def screenshot(self):
        return self._capture(self.stream())

    @staticmethod
    def _capture(stream):
        with stream as client:
            end = time.monotonic() + 4
            while (left := end - time.monotonic()) > 0:
                if (frame := client.next_frame(timeout=min(0.25, left))) is not None:
                    return frame
        raise TerminalLinuxError("No guest display frame arrived. Wait for XFCE to load and try again.")

    def observe(self, *, view="desktop"):
        directory = self.vm.desktop_directory()
        before = _active_window(directory)
        frame = self._capture(RFB(directory / "vnc.sock"))
        # The metadata and pixels come from separate channels. Do not use a
        # crop if the two samples disagree on the window, title or bounds.
        after = _active_window(directory) if before is not _WINDOW_UNAVAILABLE else before
        active = None
        if after is _WINDOW_UNAVAILABLE:
            focus = "unavailable"
        elif before != after:
            focus = "changed"
        elif after is None:
            focus = "none"
        else:
            focus, active = "stable", after

        metadata = {
            "view": "desktop", "focus": focus, "active_window": active,
            "desktop": {"width": frame.width, "height": frame.height},
            "image": {"x": 0, "y": 0, "width": frame.width, "height": frame.height},
        }
        if view == "window":
            if active is None:
                metadata["fallback"] = focus
            else:
                bounds = active["bounds"]
                x, y = max(0, bounds["x"]), max(0, bounds["y"])
                right = min(frame.width, bounds["x"] + bounds["width"])
                bottom = min(frame.height, bounds["y"] + bounds["height"])
                if x < right and y < bottom:
                    width, height = right - x, bottom - y
                    frame = frame.crop(x, y, width, height)
                    metadata.update(view="window", image={"x": x, "y": y, "width": width, "height": height})
                else:
                    metadata["fallback"] = "outside_desktop"
        return frame, metadata

    @contextmanager
    def _input(self):
        directory = self.vm.desktop_directory()
        with lock(directory / "input.lock", timeout=5), RFB(directory / "vnc.sock") as client:
            yield directory, client

    def click(self, x, y, *, button="left", count=1):
        if not isinstance(button, str) or button not in BUTTONS or type(count) is not int or not 1 <= count <= 3:
            raise TerminalLinuxError("Choose left, middle, or right and a click count from 1 to 3.")
        with self._input() as (_, client):
            coordinates(client, x, y)
            client.pointer(x, y, 0)
            for index in range(count):
                if index:
                    time.sleep(0.06)
                client.pointer(x, y, BUTTONS[button])
                client.pointer(x, y, 0)

    def drag(self, x1, y1, x2, y2):
        with self._input() as (_, client):
            coordinates(client, x1, y1)
            coordinates(client, x2, y2)
            client.pointer(x1, y1, 0)
            x, y = x1, y1
            client.pointer(x, y, BUTTONS["left"])
            try:
                steps = 12
                for step in range(1, steps + 1):
                    time.sleep(0.015)
                    x = round(x1 + (x2 - x1) * step / steps)
                    y = round(y1 + (y2 - y1) * step / steps)
                    client.pointer(x, y, BUTTONS["left"])
            finally:
                client.pointer(x, y, 0)

    def scroll(self, x, y, steps):
        if type(steps) is not int or not 1 <= abs(steps) <= 20:
            raise TerminalLinuxError("Use 1 to 20 steps to scroll down, or -1 to -20 to scroll up.")
        with self._input() as (_, client):
            coordinates(client, x, y)
            mask = 16 if steps > 0 else 8
            client.pointer(x, y, 0)
            for _ in range(abs(steps)):
                client.pointer(x, y, mask)
                client.pointer(x, y, 0)

    def key(self, chord):
        keys = chord_keys(chord)
        with self._input() as (_, client):
            send_chord(client, keys)

    def type_text(self, text, *, paste="standard"):
        if paste not in ("standard", "terminal"):
            raise TerminalLinuxError("Paste mode must be standard or terminal.")
        with self._input() as (directory, client):
            guest.request(directory, "clipboard", text=text)
            send_chord(client, chord_keys("Ctrl+Shift+v" if paste == "terminal" else "Ctrl+v"))
