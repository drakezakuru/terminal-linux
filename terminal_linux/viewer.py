"""Local Kitty Graphics Protocol viewer for an RFB desktop.

Keyboard input uses traditional terminal encodings (ASCII and common keys).
Use the CLI/guest helper for Unicode; the viewer does not access the host
clipboard. Mouse coordinates have terminal-cell precision.
"""

from __future__ import annotations

import base64
import fcntl
import math
import os
import re
import secrets
import select
import struct
import sys
import termios
import time
import tty
from collections.abc import Iterator
from contextlib import ExitStack, suppress
from dataclasses import dataclass

_CSI = b"\x1b["
_ST = b"\x1b\\"
_KGP = b"\x1b_G"
_PNG_CHUNK = 3072  # 4096 base64 bytes; only the final chunk can have padding.


def supported_terminal() -> bool:
    """Recognize direct Kitty/Ghostty sessions by environment, not by TTY I/O."""
    term = os.environ.get("TERM", "").lower()
    program = os.environ.get("TERM_PROGRAM", "").lower()
    if (
        term.startswith(("tmux", "screen"))
        or program in {"tmux", "screen"}
        or any(os.environ.get(name) for name in ("TMUX", "TMUX_PANE", "STY"))
    ):
        return False
    return bool(
        term in {"xterm-kitty", "xterm-ghostty", "kitty", "ghostty"}
        or program in {"kitty", "ghostty"}
        or os.environ.get("KITTY_WINDOW_ID")
        or os.environ.get("GHOSTTY_RESOURCES_DIR")
    )


@dataclass(frozen=True)
class _Viewport:
    left: int
    top: int
    columns: int
    rows: int
    width: int
    height: int

    def point(self, column: int, row: int) -> tuple[int, int] | None:
        """Map a zero-based terminal cell, excluding all letterbox space."""
        col, line = column - self.left, row - self.top
        if not (0 <= col < self.columns and 0 <= line < self.rows):
            return None
        # Preserve both endpoints so edge controls remain reachable. A single
        # cell represents the middle of that axis.
        x = col * (self.width - 1) // (self.columns - 1) if self.columns > 1 else self.width // 2
        y = line * (self.height - 1) // (self.rows - 1) if self.rows > 1 else self.height // 2
        return x, y


def _fit(
    width: int, height: int, columns: int, rows: int, pixel_width: int = 0, pixel_height: int = 0
) -> _Viewport | None:
    """Center the frame at its aspect ratio, quantizing to whole terminal cells."""
    if min(width, height, columns, rows) <= 0:
        return None
    if pixel_width > 0 and pixel_height > 0:
        # Convert the source aspect into a ratio of cells, using TIOCGWINSZ.
        x, y = width * pixel_height * columns, height * pixel_width * rows
    else:
        x, y = 2 * width, height  # Typical terminal cells are twice as tall as wide.
    drawn_columns, drawn_rows = columns, rows
    if x * rows >= y * columns:
        drawn_rows = max(1, (columns * y + x // 2) // x)
    else:
        drawn_columns = max(1, (rows * x + y // 2) // y)
    return _Viewport(
        (columns - drawn_columns) // 2, (rows - drawn_rows) // 2,
        drawn_columns, drawn_rows, width, height,
    )


def _kgp_chunks(png: bytes, image_id: int, viewport: _Viewport) -> Iterator[bytes]:
    """Yield direct PNG transmit/display commands with bounded base64 payloads."""
    if not png:
        raise ValueError("empty framebuffer PNG")
    first = (
        f"a=T,t=d,f=100,i={image_id},c={viewport.columns},r={viewport.rows},C=1,"
    ).encode("ascii")
    for offset in range(0, len(png), _PNG_CHUNK):
        end = offset + _PNG_CHUNK
        more = b"1" if end < len(png) else b"0"
        controls = (first if offset == 0 else b"") + b"q=2,m=" + more
        yield _KGP + controls + b";" + base64.b64encode(png[offset:end]) + _ST


@dataclass(frozen=True)
class _Key:
    keysym: int
    modifiers: int = 0  # xterm modifier bits: Shift, Alt, Control, Super


@dataclass(frozen=True)
class _Mouse:
    code: int
    column: int
    row: int
    released: bool


_ARROWS = {
    ord("A"): 0xFF52, ord("B"): 0xFF54, ord("C"): 0xFF53, ord("D"): 0xFF51,
    ord("H"): 0xFF50, ord("F"): 0xFF57,
    ord("P"): 0xFFBE, ord("Q"): 0xFFBF, ord("R"): 0xFFC0, ord("S"): 0xFFC1,
}
_TILDE = {
    1: 0xFF50, 2: 0xFF63, 3: 0xFFFF, 4: 0xFF57, 5: 0xFF55, 6: 0xFF56,
    7: 0xFF50, 8: 0xFF57,
    **dict(zip((11, 12, 13, 14, 15, 17, 18, 19, 20, 21, 23, 24), range(0xFFBE, 0xFFCA))),
}
_CONTROL = {8: 0xFF08, 9: 0xFF09, 10: 0xFF0D, 13: 0xFF0D, 127: 0xFF08}
_MODIFIERS = (0xFFE1, 0xFFE9, 0xFFE3, 0xFFEB)
_SGR_MOUSE = re.compile(rb"<(\d{1,3});(\d{1,5});(\d{1,5})")
_KEY_PARAMS = re.compile(rb"(?:[0-9]{1,2}(?:;[0-9]{1,2})?)?")


def _byte_key(byte: int, modifiers: int = 0) -> _Key | None:
    if byte in _CONTROL:
        return _Key(_CONTROL[byte], modifiers)
    if 32 <= byte < 127:
        return _Key(byte, modifiers)
    if 1 <= byte <= 26:
        return _Key(ord("a") + byte - 1, modifiers | 4)
    if byte in (0, 28, 30, 31):  # Ctrl+Space, Ctrl+Backslash, Ctrl+^, Ctrl+_
        return _Key({0: 32, 28: 92, 30: 94, 31: 95}[byte], modifiers | 4)
    return None


def _escape_event(seq: bytes, final: int) -> _Key | _Mouse | None:
    params = seq[1:]
    if seq.startswith(b"[") and final in b"Mm" and (match := _SGR_MOUSE.fullmatch(params)):
        code, col, row = map(int, match.groups())
        if col and row:
            return _Mouse(code, col - 1, row - 1, final == ord("m"))
        return None
    if not _KEY_PARAMS.fullmatch(params):
        return None
    parsed = [int(value) for value in params.split(b";")] if params else []
    modifiers = parsed[1] - 1 if len(parsed) == 2 else 0
    if not 0 <= modifiers <= 15:
        return None
    if final == ord("Z") and parsed in ([], [1]):
        return _Key(0xFF09, 1)  # Backtab
    if final == ord("~") and parsed:
        keysym = _TILDE.get(parsed[0])
    elif not parsed or parsed[0] == 1:
        keysym = _ARROWS.get(final)
    else:
        keysym = None
    return _Key(keysym, modifiers) if keysym is not None else None


class _Input:
    """Incremental decoder for traditional keyboard and xterm SGR mouse data."""

    def __init__(self) -> None:
        self.escape: bytearray | None = None
        self.escape_at = 0.0
        self.discard = b""
        self.discard_at = 0.0
        self.matched = 0
        self.ends_on_bell = False

    def _start_discard(self, end: bytes, now: float, *, bell: bool = False) -> None:
        self.discard, self.discard_at = end, now
        self.matched, self.ends_on_bell = 0, bell

    def feed(self, data: bytes, now: float) -> Iterator[_Key | _Mouse | None]:
        """Yield decoded events; None is the local Ctrl+] detach command."""
        if self.escape == b"" and now - self.escape_at >= 0.045:
            self.escape = None
            yield _Key(0xFF1B)
        elif self.escape and now - self.escape_at >= 0.25:
            self.escape = None
        if self.discard == _ST and now - self.discard_at >= 0.25:
            # Alt plus an OSC/APC introducer is ambiguous in legacy mode. An
            # unterminated control string must not swallow all later input.
            self.discard = b""
        for byte in data:
            if byte == 29:
                yield None
                return
            if self.discard:
                self.discard_at = now
                if self.ends_on_bell and byte == 7:
                    self.discard = b""
                elif byte == self.discard[self.matched]:
                    self.matched += 1
                    if self.matched == len(self.discard):
                        self.discard = b""
                else:
                    self.matched = int(byte == self.discard[0])
                continue
            if byte == 27:
                if self.escape == b"":
                    yield _Key(0xFF1B)
                self.escape, self.escape_at = bytearray(), now
                continue
            if self.escape is None:
                event = _byte_key(byte)
            elif not self.escape:
                if byte in b"[O":
                    self.escape.append(byte)
                    continue
                self.escape = None
                if byte in b"]P_^X":
                    self._start_discard(_ST, now, bell=byte == ord("]"))
                    continue
                event = _byte_key(byte, 2)  # Escape prefix is traditional Alt.
            elif 0x40 <= byte <= 0x7E:
                seq = bytes(self.escape)
                self.escape = None
                if seq == b"[200" and byte == ord("~"):
                    # Don't forward terminal bracketed paste to the guest.
                    self._start_discard(_CSI + b"201~", now)
                    continue
                event = _escape_event(seq, byte)
            elif 0x20 <= byte <= 0x3F:
                if len(self.escape) < 64:
                    self.escape.append(byte)
                else:
                    self.escape[-1] = 0  # Keep overflow invalid and bounded.
                continue
            else:
                self.escape = None
                continue
            if event is not None:
                yield event


def _send_key(client, key: _Key) -> None:
    with ExitStack() as release:
        for index, keysym in enumerate(_MODIFIERS):
            if key.modifiers & (1 << index):
                release.callback(client.key, keysym, False)
                client.key(keysym, True)
        release.callback(client.key, key.keysym, False)
        client.key(key.keysym, True)


class _Pointer:
    def __init__(self, client) -> None:
        self.client = client
        self.mask = 0
        self.last = (0, 0)

    def _send(self, position: tuple[int, int], mask: int) -> None:
        self.last = position
        self.mask |= mask  # Keep both masks for best-effort release on send failure.
        self.client.pointer(*position, mask)
        self.mask = mask

    def _last_valid(self) -> tuple[int, int]:
        return (
            min(self.last[0], max(0, self.client.width - 1)),
            min(self.last[1], max(0, self.client.height - 1)),
        )

    def release(self) -> None:
        if self.mask:
            self._send(self._last_valid(), 0)

    def handle(self, event: _Mouse, viewport: _Viewport) -> None:
        code = event.code & ~(4 | 8 | 16)  # Ignore the mouse modifier bits.
        if code >= 128:
            return
        position = viewport.point(event.column, event.row)
        button = (1, 2, 4, 0)[code & 3]
        if code & 64:
            if position is not None and not event.released and code in (64, 65):
                held = self.mask
                self._send(position, held | (8 if code == 64 else 16))
                self._send(position, held)
        elif event.released:
            if self.mask & button:
                self._send(position if position is not None else self._last_valid(), self.mask & ~button)
        elif position is not None:
            mask = self.mask if code & 32 else self.mask | button
            self._send(position, mask)


def _write(fd: int, data: bytes) -> None:
    remaining = memoryview(data)
    while remaining:
        written = os.write(fd, remaining)
        if not written:
            raise OSError("terminal write made no progress")
        remaining = remaining[written:]


def _window_size(fd: int) -> tuple[int, int, int, int]:
    rows, columns, pixel_width, pixel_height = struct.unpack(
        "HHHH", fcntl.ioctl(fd, termios.TIOCGWINSZ, b"\0" * 8)
    )
    return columns, rows, pixel_width, pixel_height


def _cursor(column: int, row: int) -> bytes:
    return f"\x1b[{row + 1};{column + 1}H".encode("ascii")


def _delete_image(image_id: int) -> bytes:
    return _KGP + f"a=d,d=I,i={image_id},q=2;".encode("ascii") + _ST


class _Screen:
    # Report any mouse motion in SGR cell coordinates, and detect bracketed paste.
    _ENTER = b"\x1b[?1049h\x1b[?25l\x1b[?2004h\x1b[?1006h\x1b[?1003h"
    _LEAVE = b"\x1b[?1003l\x1b[?1006l\x1b[?2004l\x1b[?1049l\x1b[?25h"
    _HELP = b" Ctrl+] detach | ASCII keys; use the CLI for Unicode "

    def __init__(self, fd: int) -> None:
        self.fd = fd
        first = secrets.randbelow((1 << 32) - 2) + 1
        self.ids = (first, first + 1)
        self.visible: int | None = None
        self.transmitting = False

    def open(self) -> None:
        _write(self.fd, self._ENTER)

    def erase(self) -> None:
        if self.visible is not None:
            _write(self.fd, _delete_image(self.visible))
            self.visible = None

    def reset(self, columns: int, rows: int) -> None:
        self.erase()
        _write(self.fd, _CSI + b"2J")
        if rows > 1 and columns:
            _write(self.fd, _cursor(0, rows - 1) + self._HELP[:columns])

    def draw(self, png: bytes, viewport: _Viewport) -> None:
        previous = self.visible
        image_id = self.ids[1] if previous == self.ids[0] else self.ids[0]
        _write(self.fd, _cursor(viewport.left, viewport.top))
        self.transmitting = True
        for packet in _kgp_chunks(png, image_id, viewport):
            _write(self.fd, packet)
        self.transmitting = False
        self.visible = image_id
        if previous is not None:
            _write(self.fd, _delete_image(previous))

    def close(self) -> None:
        try:
            # Finish a possible partial APC/transfer before deleting our two IDs.
            finish = _KGP + b"q=2,m=0;" + _ST if self.transmitting else b""
            _write(self.fd, _ST + finish + b"".join(map(_delete_image, self.ids)))
        finally:
            _write(self.fd, self._LEAVE)


def _interact(client, input_fd: int, screen: _Screen, pointer: _Pointer, period: float) -> None:
    decoder = _Input()
    viewport = window = frame = png = None
    poll_at = 0.0
    while True:
        wait = min(0.06, max(0.0, poll_at - time.monotonic()))
        ready, _, _ = select.select([input_fd], [], [], wait)
        data = os.read(input_fd, 4096) if ready else b""
        if ready and not data:
            return

        # Invalidate the visible mapping before handling input on a new window size.
        size = _window_size(screen.fd)
        if size != window:
            pointer.release()
            viewport = None
            screen.reset(*size[:2])
            window = size
        for event in decoder.feed(data, time.monotonic()):
            if event is None:
                return
            if viewport is not None:
                if isinstance(event, _Mouse):
                    pointer.handle(event, viewport)
                else:
                    _send_key(client, event)

        now = time.monotonic()
        update = None
        if now >= poll_at:
            poll_at = now + period
            update = client.next_frame(timeout=0.06)
            if update is not None:
                frame, png = update, None
        dimensions = client.width, client.height
        if viewport is not None and (viewport.width, viewport.height) != dimensions:
            pointer.release()
            screen.erase()
            viewport = None
        if frame is None or ((frame.width, frame.height) != dimensions):
            frame = png = None
            continue
        if update is None and viewport is not None:
            continue

        columns, rows, pixel_width, pixel_height = window
        content_rows = rows - 1 if rows > 1 else rows
        new = _fit(frame.width, frame.height, columns, content_rows, pixel_width,
                   pixel_height * content_rows // rows if rows else 0)
        if new is not None:
            if png is None:
                png = frame.png()
            # The socket and PNG can take time; don't place using obsolete geometry.
            if _window_size(screen.fd) == window:
                screen.draw(png, new)
                viewport = new


def view(desktop, *, fps: float = 8.0) -> None:
    """View the guest in a direct Kitty/Ghostty TTY; Ctrl+] detaches locally.

    The terminal sends ASCII, common special keys, and cell-level mouse input.
    Use the CLI/guest helper for Unicode; the host clipboard is not read and
    bracketed paste is ignored. The caller can choose a fallback for unsupported
    terminals; opening this viewer never uses host GUI automation.
    """
    if not math.isfinite(fps) or fps <= 0:
        raise ValueError("fps must be finite and positive")
    if not supported_terminal() or not (sys.stdin.isatty() and sys.stdout.isatty()):
        raise RuntimeError("the viewer needs a direct Kitty or Ghostty terminal on stdin and stdout")
    input_fd, output_fd = sys.stdin.fileno(), sys.stdout.fileno()
    with desktop.stream() as client, ExitStack() as restore:
        screen = _Screen(output_fd)
        pointer = _Pointer(client)

        def release_mouse() -> None:
            with suppress(OSError, RuntimeError, EOFError):
                pointer.release()

        restore.callback(release_mouse)
        original = termios.tcgetattr(input_fd)
        sys.stdout.flush()
        restore.callback(termios.tcsetattr, input_fd, termios.TCSAFLUSH, original)
        tty.setraw(input_fd, termios.TCSANOW)
        restore.callback(screen.close)
        screen.open()
        _interact(client, input_fd, screen, pointer, 1.0 / fps)
