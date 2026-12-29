"""A small RFB client for QEMU's private Unix-socket VNC endpoint."""

import binascii
import select
import struct
import time
import zlib
from dataclasses import dataclass

from .common import TerminalLinuxError, deadline_left, unix_connect

MAX_EDGE = 4096
MAX_PIXELS = 4 * 1024 * 1024
MAX_RECTS = 4096
PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"


def dimensions(width, height):
    if not (1 <= width <= MAX_EDGE and 1 <= height <= MAX_EDGE and width * height <= MAX_PIXELS):
        raise TerminalLinuxError(f"Unsupported guest display size: {width}x{height} pixels.")


def png_chunk(kind, payload):
    return (struct.pack("!I", len(payload)) + kind + payload
            + struct.pack("!I", binascii.crc32(payload, binascii.crc32(kind))))


@dataclass(frozen=True)
class Frame:
    width: int
    height: int
    pixels: bytes  # R, G, B, padding for each pixel

    def crop(self, x: int, y: int, width: int, height: int) -> "Frame":
        if not (0 <= x < x + width <= self.width and 0 <= y < y + height <= self.height):
            raise TerminalLinuxError("Crop is outside the guest framebuffer.")
        if len(self.pixels) != self.width * self.height * 4:
            raise TerminalLinuxError("Incomplete guest framebuffer.")
        if (width, height) == (self.width, self.height):
            return self
        stride = self.width * 4
        start = y * stride + x * 4
        pixels = memoryview(self.pixels)
        rows = range(start, start + height * stride, stride)
        return Frame(width, height, b"".join(pixels[row : row + width * 4] for row in rows))

    def png(self) -> bytes:
        width, height = self.width, self.height
        dimensions(width, height)
        if len(self.pixels) != width * height * 4:
            raise TerminalLinuxError("Incomplete guest framebuffer.")
        stride = 1 + width * 3
        rows = bytearray(height * stride)
        pixels = memoryview(self.pixels)
        for row in range(height):
            src = pixels[row * width * 4 : (row + 1) * width * 4]
            start, end = row * stride + 1, (row + 1) * stride
            for channel in range(3):
                rows[start + channel : end : 3] = src[channel::4]
        header = struct.pack("!IIBBBBB", width, height, 8, 2, 0, 0, 0)
        return (PNG_SIGNATURE + png_chunk(b"IHDR", header) + png_chunk(b"IDAT", zlib.compress(rows, 3))
                + png_chunk(b"IEND", b""))


class RFB:
    def __init__(self, path):
        self.path = path
        self.sock = None
        self.width = self.height = 0
        self._pending = False
        self._full = True

    def __enter__(self):
        self.sock = unix_connect(self.path, 3)
        try:
            self._handshake(time.monotonic() + 4)
        except BaseException:
            self.sock.close()
            raise
        return self

    def __exit__(self, *_):
        self.sock.close()

    def _read(self, size, end):
        data = bytearray(size)
        remaining = memoryview(data)
        while remaining:
            self.sock.settimeout(deadline_left(end))
            count = self.sock.recv_into(remaining)
            if count == 0:
                raise ConnectionError("Guest display disconnected.")
            remaining = remaining[count:]
        return data

    def _send(self, data, end=None):
        self.sock.settimeout(2 if end is None else deadline_left(end))
        self.sock.sendall(data)

    def _resize(self, width, height):
        dimensions(width, height)
        self.width, self.height = width, height
        self._pixels = bytearray(width * height * 4)
        self._full = True

    def _handshake(self, end):
        version = bytes(self._read(12, end))
        if version not in (b"RFB 003.003\n", b"RFB 003.007\n", b"RFB 003.008\n"):
            raise TerminalLinuxError("Unsupported protocol on the guest display socket.")
        self._send(version, end)
        if version == b"RFB 003.003\n":
            accepted = struct.unpack("!I", self._read(4, end))[0] == 1
        else:
            count = self._read(1, end)[0]
            accepted = 1 in self._read(count, end)
            if accepted:
                self._send(b"\x01", end)  # None; access is restricted to the private Unix socket.
                if version == b"RFB 003.008\n":
                    accepted = self._read(4, end) == b"\0\0\0\0"
        if not accepted:
            raise TerminalLinuxError("Guest display rejected the local RFB connection.")
        self._send(b"\x01", end)  # shared, so viewers and screenshots can coexist
        width, height, name_length = struct.unpack("!HH16xI", self._read(24, end))
        if name_length > 4096:
            raise TerminalLinuxError("Guest display name exceeded its size limit.")
        self._read(name_length, end)
        self._resize(width, height)
        pixel_format = struct.pack("!BBBBHHHBBB3x", 32, 24, 0, 1, 255, 255, 255, 0, 8, 16)
        self._send(b"\x00\0\0\0" + pixel_format, end)
        self._send(struct.pack("!BBHii", 2, 0, 2, -223, 0), end)  # DesktopSize and Raw

    def next_frame(self, timeout=0.06):
        if not self._pending:
            self._send(struct.pack("!BBHHHH", 3, int(not self._full), 0, 0, self.width, self.height))
            self._pending = True
            self._full = False
        if not select.select([self.sock], [], [], max(0, timeout))[0]:
            return None
        end = time.monotonic() + 4
        kind = self._read(1, end)[0]
        if kind == 2:  # Bell
            return None
        if kind == 3:  # ServerCutText: discard; never read or set the host clipboard.
            size = struct.unpack("!3xI", self._read(7, end))[0]
            if size > 256 * 1024:
                raise TerminalLinuxError("Guest clipboard notification exceeded its size limit.")
            self._read(size, end)
            return None
        if kind != 0:
            raise TerminalLinuxError("Unexpected message from the guest display.")
        self._pending = False
        count = struct.unpack("!xH", self._read(3, end))[0]
        if count > MAX_RECTS:
            raise TerminalLinuxError("Too many rectangles in a guest display update.")
        updated = False
        remaining = 2 * MAX_PIXELS * 4
        for _ in range(count):
            x, y, width, height, encoding = struct.unpack("!HHHHi", self._read(12, end))
            if encoding == -223:
                self._resize(width, height)
                updated = False
                continue
            size = width * height * 4
            remaining -= size
            if (encoding != 0 or remaining < 0 or not width or not height
                    or x + width > self.width or y + height > self.height):
                raise TerminalLinuxError("Invalid rectangle in a guest display update.")
            data = memoryview(self._read(size, end))
            stride = width * 4
            if x == 0 and width == self.width:
                start = y * stride
                self._pixels[start : start + size] = data
            else:
                for row in range(height):
                    start = ((y + row) * self.width + x) * 4
                    self._pixels[start : start + stride] = data[row * stride : (row + 1) * stride]
            updated = True
        if updated and not self._full:
            return Frame(self.width, self.height, bytes(self._pixels))
        return None

    def pointer(self, x, y, mask):
        if not (0 <= x < self.width and 0 <= y < self.height and 0 <= mask <= 255):
            raise TerminalLinuxError(f"Pointer is outside the guest display ({self.width}x{self.height}).")
        self._send(struct.pack("!BBHH", 5, mask, x, y))

    def key(self, keysym, pressed):
        self._send(struct.pack("!BB2xI", 4, int(pressed), keysym))
