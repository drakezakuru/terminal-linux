"""The VM's two-message guest service: readiness and guest-only clipboard."""

import time
import uuid

from .common import JSONChannel, TerminalLinuxError, deadline_left, lock, unix_connect

MAX_TEXT_BYTES = 16 * 1024


def request(instance, op, *, text=None, timeout=3.0):
    if op == "clipboard":
        try:
            valid = isinstance(text, str) and 0 < len(text.encode("utf-8")) <= MAX_TEXT_BYTES and "\0" not in text
        except UnicodeError:
            valid = False
        if not valid:
            raise TerminalLinuxError("Text must be valid UTF-8, nonempty, NUL-free, and at most 16 KiB.")
    elif op != "ping" or text is not None:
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
                    error = "Guest clipboard is not ready." if op == "clipboard" else "Guest desktop is not ready yet."
                    raise TerminalLinuxError(error)
                return
