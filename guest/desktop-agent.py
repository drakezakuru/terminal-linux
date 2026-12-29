#!/usr/bin/env python3
"""Bridge the VM's dedicated virtio port to the logged-in X11 session."""

import json
import math
import os
import select
import subprocess
import sys
import time

PORT = "/dev/virtio-ports/org.terminal_linux.desktop"
PROVISIONED = "/var/lib/terminal-linux/provisioned"
MAX_FRAME_BYTES = 128 * 1024  # Before LF; JSON can escape a byte as six bytes.
MAX_TEXT_BYTES = 16 * 1024
MAX_ID_BYTES = 256  # Bound echoed IDs, including JSON escaping.
MAX_TITLE_BYTES = 384  # Even with JSON escaping, the complete reply fits in 4 KiB.
FRAME_TIMEOUT = 5.0
WRITE_TIMEOUT = 2.0
RETRY_DELAY = 0.25
PORT_DOWN = select.POLLHUP | select.POLLERR | select.POLLNVAL


class Frames:
    def __init__(self):
        self.data = bytearray()
        self.deadline = None
        self.dropping = False

    def discard(self):
        self.data.clear()
        self.deadline = None
        self.dropping = True

    def expire(self, now):
        if self.deadline is not None and now >= self.deadline:
            self.discard()

    def feed(self, chunk):
        start = 0
        while start < len(chunk):
            now = time.monotonic()
            self.expire(now)
            end = chunk.find(b"\n", start)
            part = chunk[start:] if end < 0 else chunk[start:end]
            if len(self.data) + len(part) > MAX_FRAME_BYTES:
                self.discard()
            if not self.dropping:
                self.data.extend(part)
            if end < 0:
                if self.data and self.deadline is None:
                    self.deadline = now + FRAME_TIMEOUT
                return

            # A timed-out or oversized line is ignored through its next LF.
            line = bytes(self.data)
            self.data.clear()
            self.deadline = None
            self.dropping = False
            start = end + 1
            if line:
                yield line


def reject_constant(value):
    raise ValueError("invalid JSON constant")


def unique_fields(pairs):
    obj = {}
    for key, value in pairs:
        if key in obj:
            raise ValueError("duplicate JSON field")
        obj[key] = value
    return obj


def run_x(command, timeout, data=None):
    # Inherit DISPLAY and XAUTHORITY from XFCE; no shell or payload logging.
    try:
        return subprocess.run(
            command,
            input=data,
            stdin=subprocess.DEVNULL if data is None else None,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=timeout,
            check=False,
        ).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def query_active_window():
    # Run in a short-lived child so a stuck X server cannot block the virtio agent.
    from Xlib import X, Xatom, display, error

    connection = display.Display()
    try:
        root = connection.screen().root
        active_atom = connection.intern_atom("_NET_ACTIVE_WINDOW", only_if_exists=True)
        if not active_atom:
            return None
        name_atom = connection.intern_atom("_NET_WM_NAME", only_if_exists=True)
        utf8_atom = connection.intern_atom("UTF8_STRING", only_if_exists=True)

        def active_id():
            # Xfwm can append a trailing None to the EWMH window ID.
            value = root.get_property(active_atom, Xatom.WINDOW, 0, 2)
            if value is None:
                return 0
            if (value.format != 32 or value.property_type != Xatom.WINDOW or value.bytes_after
                    or len(value.value) not in (1, 2)
                    or (len(value.value) == 2 and value.value[1] != 0)):
                raise ValueError("invalid active window property")
            return value.value[0]

        def title(window):
            for prop, kind, encoding in ((name_atom, utf8_atom, "utf-8"), (Xatom.WM_NAME, Xatom.STRING, "latin-1")):
                if prop and kind:
                    value = window.get_property(prop, kind, 0, MAX_TITLE_BYTES // 4)
                    if value is not None and value.format == 8 and value.property_type == kind:
                        return value.value.decode(encoding, errors="replace")
            return None

        def outer_bounds(window):
            # Xfwm reparents decorated clients. Measure the root child, not the client area.
            frame = window
            for _ in range(16):
                parent = frame.query_tree().parent
                if getattr(parent, "id", None) == root.id:
                    geometry = frame.get_geometry()
                    return {"x": geometry.x, "y": geometry.y,
                            "width": geometry.width + 2 * geometry.border_width,
                            "height": geometry.height + 2 * geometry.border_width}
                if not parent:
                    break
                frame = parent
            raise ValueError("no frame on the guest root")

        for _ in range(2):
            window_id = active_id()
            if window_id in (0, root.id):
                return None
            window = connection.create_resource_object("window", window_id)
            try:
                if window.get_attributes().map_state != X.IsViewable:
                    continue
                info = {"id": window_id, "title": title(window), "bounds": outer_bounds(window)}
            except (error.BadWindow, error.BadDrawable):
                continue
            if window_id == active_id():
                return info
        raise ValueError("active window changed or is not visible")
    finally:
        connection.close()


def active_window():
    try:
        completed = subprocess.run(
            [sys.executable, "-I", __file__, "--active-window"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            check=True,
            timeout=1.5,
        )
        return {"window": json.loads(completed.stdout)}
    except (OSError, subprocess.SubprocessError, ValueError):
        return {"error": "window metadata unavailable"}


def dispatch(request):
    op = request.get("op")
    if op in ("ping", "active_window"):
        if request.keys() != {"id", "op"}:
            return {"error": "invalid request"}
        if not os.path.isfile(PROVISIONED):
            return {"error": "not provisioned"}
        if not os.environ.get("DISPLAY"):
            return {"error": "display unavailable"}
        if op == "active_window":
            return active_window()
        if not run_x(["/usr/bin/xset", "q"], 2.0):
            return {"error": "display unavailable"}
        return {}

    if op != "clipboard":
        return {"error": "unsupported operation" if isinstance(op, str) else "invalid request"}
    if request.keys() != {"id", "op", "text"} or not isinstance(request["text"], str):
        return {"error": "invalid request"}
    try:
        text = request["text"].encode("utf-8")
    except UnicodeError:
        return {"error": "invalid text"}
    if len(text) > MAX_TEXT_BYTES:
        return {"error": "text too large"}
    if not os.environ.get("DISPLAY") or not run_x(
        ["/usr/bin/xclip", "-in", "-selection", "clipboard", "-target", "UTF8_STRING", "-silent"],
        3.0,
        text,
    ):
        return {"error": "clipboard unavailable"}
    return {}


def response_for(line):
    # Without a trustworthy ID there is no response the client can correlate.
    try:
        request = json.loads(
            line.decode("utf-8"), parse_constant=reject_constant, object_pairs_hook=unique_fields
        )
        if not isinstance(request, dict):
            return None
        request_id = request.get("id")
        if not isinstance(request_id, str) or len(request_id.encode("utf-8")) > MAX_ID_BYTES:
            return None
    except (ValueError, RecursionError):
        return None

    fields = dispatch(request)
    response = {"id": request_id, "ok": "error" not in fields, **fields}
    return json.dumps(response, separators=(",", ":")).encode("ascii") + b"\n"


def poll_flags(poller, timeout):
    events = poller.poll(timeout)
    return events[0][1] if events else 0


def millis_until(deadline):
    return -1 if deadline is None else max(0, math.ceil((deadline - time.monotonic()) * 1000))


def send(port, writer, response):
    deadline = time.monotonic() + WRITE_TIMEOUT
    while response:
        timeout = millis_until(deadline)
        if not timeout:
            return False
        flags = poll_flags(writer, timeout)
        if flags & PORT_DOWN:
            return False
        if flags & select.POLLOUT:
            try:
                sent = os.write(port, response)
            except BlockingIOError:
                time.sleep(0.01)
                continue
            if not sent:
                return False
            response = response[sent:]
    return True


def serve(port):
    reader = select.poll()
    reader.register(port, select.POLLIN)
    writer = select.poll()
    writer.register(port, select.POLLOUT)
    frames = Frames()
    while True:
        flags = poll_flags(reader, millis_until(frames.deadline))
        frames.expire(time.monotonic())
        if flags & PORT_DOWN:
            return
        if not flags & select.POLLIN:
            continue
        try:
            chunk = os.read(port, 4096)
        except BlockingIOError:
            time.sleep(0.01)
            continue
        if not chunk:
            return
        for line in frames.feed(chunk):
            if poll_flags(reader, 0) & PORT_DOWN:
                return
            response = response_for(line)
            if response is not None and not send(port, writer, response):
                return


def main():
    while True:
        try:
            port = os.open(PORT, os.O_RDWR | os.O_NONBLOCK | os.O_CLOEXEC)
            try:
                serve(port)
            finally:
                os.close(port)
        except OSError:
            pass
        # The device may not be ready yet, and a closed host chardev can
        # yield persistent EOF/POLLHUP. Reopen with a fresh parser and backoff.
        time.sleep(RETRY_DELAY)


if __name__ == "__main__":
    if sys.argv[1:] == ["--active-window"]:
        print(json.dumps(query_active_window(), separators=(",", ":")))
    else:
        main()
