"""Private on-disk state and bounded local-socket I/O."""

import contextlib
import errno
import fcntl
import json
import os
import socket
import stat
import tempfile
import time
from pathlib import Path


class TerminalLinuxError(RuntimeError):
    pass


def private_dir(path: Path) -> Path:
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    info = path.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise TerminalLinuxError(f"Use a private directory owned by your user (mode 0700): {path}")
    return path


@contextlib.contextmanager
def lock(path: Path, timeout: float = 5):
    fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_CLOEXEC | os.O_NOFOLLOW, 0o600)
    try:
        end = time.monotonic() + timeout
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= end:
                    raise TerminalLinuxError(f"Another terminal-linux command is busy ({path.name}).") from None
                time.sleep(0.05)
        yield
    finally:
        os.close(fd)


def atomic_write(path: Path, data: bytes) -> None:
    with tempfile.NamedTemporaryFile(dir=path.parent, prefix=".write-", delete=False) as file:
        temporary = Path(file.name)
        try:
            file.write(data)
            file.flush()
            os.fsync(file.fileno())
            os.replace(temporary, path)
        finally:
            temporary.unlink(missing_ok=True)


def deadline_left(end: float) -> float:
    left = end - time.monotonic()
    if left <= 0:
        raise TimeoutError("Local VM connection timed out")
    return left


def unix_connect(path: Path, timeout: float = 2) -> socket.socket:
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        sock.settimeout(timeout)
        sock.connect(os.fspath(path))
    except BaseException:
        sock.close()
        raise
    return sock


def socket_live(path: Path, timeout: float = 0.4) -> bool:
    try:
        with unix_connect(path, timeout):
            return True
    except OSError as exc:
        if exc.errno in (errno.ENOENT, errno.ECONNREFUSED):
            return False
        raise


class JSONChannel:
    def __init__(self, sock: socket.socket, limit: int = 64 * 1024):
        self.sock = sock
        self.limit = limit
        self.pending = bytearray()

    def send(self, obj: dict, end: float) -> None:
        self.sock.settimeout(deadline_left(end))
        self.sock.sendall(json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8") + b"\n")

    def receive(self, end: float) -> dict:
        while True:
            boundary = self.pending.find(b"\n")
            if boundary >= 0:
                line = bytes(self.pending[:boundary])
                del self.pending[: boundary + 1]
                try:
                    value = json.loads(line.decode("utf-8"))
                except (ValueError, RecursionError):
                    raise TerminalLinuxError("Invalid JSON from the VM.") from None
                if not isinstance(value, dict):
                    raise TerminalLinuxError("Expected a JSON object from the VM.")
                return value
            if len(self.pending) >= self.limit:
                raise TerminalLinuxError("VM JSON message exceeds its size limit.")
            self.sock.settimeout(deadline_left(end))
            chunk = self.sock.recv(min(4096, self.limit - len(self.pending)))
            if not chunk:
                raise ConnectionError("VM closed its local connection")
            self.pending.extend(chunk)
