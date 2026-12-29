"""The VM's local service for readiness, guest clipboard, and window metadata."""

import time
import uuid

from .common import JSONChannel, TerminalLinuxError, deadline_left, lock, unix_connect

MAX_TEXT_BYTES = 16 * 1024


def _window(response):
    if "window" in response and response["window"] is None:
        return None  # The guest reported that no window is active.
    window = response.get("window")
    if isinstance(window, dict) and window.keys() == {"id", "title", "bounds"}:
        window_id, title, bounds = window["id"], window["title"], window["bounds"]
        if (type(window_id) is int and 0 < window_id <= 0xFFFFFFFF
                and (title is None or isinstance(title, str) and len(title) <= 384)
                and isinstance(bounds, dict) and bounds.keys() == {"x", "y", "width", "height"}
                and all(type(bounds[key]) is int and -32768 <= bounds[key] <= 32767 for key in ("x", "y"))
                and all(type(bounds[key]) is int and 0 < bounds[key] <= 3 * 65535 for key in ("width", "height"))):
            return window
    raise TerminalLinuxError("Invalid guest active-window metadata.")


def request(instance, op, *, text=None, timeout=3.0):
    if op == "clipboard":
        try:
            valid = isinstance(text, str) and 0 < len(text.encode("utf-8")) <= MAX_TEXT_BYTES and "\0" not in text
        except UnicodeError:
            valid = False
        if not valid:
            raise TerminalLinuxError("Text must be valid UTF-8, nonempty, NUL-free, and at most 16 KiB.")
    elif op not in ("ping", "active_window") or text is not None:
        raise TerminalLinuxError("Unknown guest desktop operation.")

    end = time.monotonic() + timeout
    request_id = uuid.uuid4().hex
    message = {"id": request_id, "op": op}
    if text is not None:
        message["text"] = text
    with lock(instance / "guest.lock", timeout=timeout):
        with unix_connect(instance / "desktop.sock", deadline_left(end)) as sock:
            channel = JSONChannel(sock, limit=4096)
            channel.send(message, end)
            while True:
                response = channel.receive(end)
                if response.get("id") != request_id:
                    continue  # The virtio port can have unread replies from a disconnected caller.
                if response.get("ok") is not True:
                    error = {
                        "clipboard": "Guest clipboard is not ready.",
                        "active_window": "Guest window metadata is not available.",
                    }.get(op, "Guest desktop is not ready yet.")
                    raise TerminalLinuxError(error)
                return _window(response) if op == "active_window" else None
