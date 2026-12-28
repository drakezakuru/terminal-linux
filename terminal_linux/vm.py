"""Named VM lifecycle; installations run online, normal boots are offline by default."""

import json
import os
import re
import time
from pathlib import Path

from . import guest, qmp
from .bootstrap import prepare_disk
from .common import TerminalLinuxError, atomic_write, lock, private_dir, socket_live
from .runtime import SOCKETS, Runtime, process_alive

DEFAULT_WAIT = 1800
STOP_WAIT = 60


def state_root():
    configured = Path(os.environ.get("XDG_STATE_HOME", ""))
    return (configured if configured.is_absolute() else Path.home() / ".local/state") / "terminal-linux"


class VM:
    def __init__(self, name="default", *, root=None, report=lambda _message: None):
        if not isinstance(name, str) or not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,31}", name):
            raise TerminalLinuxError("VM names must be 1–32 lowercase letters, digits, or hyphens and start with a letter or digit.")
        self.name = name
        self.root = state_root() if root is None else Path(root).absolute()
        self.path = self.root / "vms" / name
        if len(os.fsencode(self.path / "desktop.sock")) >= 108:
            raise TerminalLinuxError("VM socket path is too long. Use a shorter XDG_STATE_HOME or VM name.")
        self.qmp = self.path / "qmp.sock"
        self.meta = self.path / "run.json"
        self.marker = self.path / "provisioned"
        self.report = report

    def _directory(self, *, create=False):
        for path in (self.root, self.path.parent, self.path):
            if not create and not os.path.lexists(path):
                return False
            private_dir(path)
        return True

    def _metadata(self):
        try:
            with self.meta.open("rb") as stream:
                data = stream.read(8193)
        except FileNotFoundError:
            return None
        try:
            if len(data) > 8192:
                raise ValueError
            state = json.loads(data)
            if (not isinstance(state, dict) or state.get("backend") not in ("native", "podman")
                    or type(state.get("network")) is not bool or type(state.get("setup")) is not bool):
                raise ValueError
        except (ValueError, RecursionError):
            raise TerminalLinuxError(f"Invalid VM runtime state: {self.meta}") from None
        return state

    def _inspect(self):
        """Return (state, monitor available, process alive) without changing VM state."""
        state = self._metadata()
        monitor = socket_live(self.qmp)
        if state is None and monitor:
            raise TerminalLinuxError(f"A QEMU monitor is live without VM runtime state: {self.path}")
        return state, monitor, monitor or bool(state and process_alive(self.path, state))

    def _ping(self, timeout):
        try:
            guest.request(self.path, "ping", timeout=timeout)
            return True
        except (OSError, TerminalLinuxError):
            return False

    def status(self):
        exists = self._directory()
        state, monitor, alive = self._inspect() if exists else (None, False, False)
        provisioned = exists and self.marker.is_file()
        if not alive:
            phase = "stopped"
        elif state["setup"]:
            phase = "provisioning"
        elif monitor and provisioned and self._ping(0.8):
            phase = "ready"
        else:
            phase = "starting"
        return {"name": self.name, "state": phase, "provisioned": provisioned,
                "backend": state["backend"] if alive else None,
                "network": state["network"] if alive else None}

    def desktop_directory(self):
        if self._directory():
            state, monitor, _ = self._inspect()
            if monitor and not state["setup"] and self.marker.is_file():
                return self.path
        raise TerminalLinuxError(f"VM '{self.name}' has no desktop available. Run terminal-linux up {self.name} --no-view first.")

    def _launch(self, runtime, *, setup, network):
        # Refuse to remove anything unexpected, even in our private per-VM directory.
        for name in SOCKETS:
            path = self.path / name
            if os.path.lexists(path):
                if path.is_symlink() or not path.is_socket():
                    raise TerminalLinuxError(f"Not a VM socket; refusing to remove {path}")
                path.unlink()
        state = {"backend": runtime.backend, "setup": setup, "network": network}
        atomic_write(self.meta, json.dumps(state).encode("utf-8"))
        state.update(runtime.launch(self.path, network))
        atomic_write(self.meta, json.dumps(state).encode("utf-8"))

    def _await_monitor(self, end):
        # A backend may be slow to start, but a dead one should fail without waiting for XFCE.
        wait_until = min(end, time.monotonic() + 20)
        while time.monotonic() < wait_until:
            state, monitor, alive = self._inspect()
            if monitor:
                return
            if not alive:
                runtime = Runtime(state["backend"], self.report)
                detail = runtime.launch_error(self.path)
                raise TerminalLinuxError("QEMU exited before exposing its local monitor." + (f"\n{detail}" if detail else ""))
            time.sleep(0.25)
        raise TerminalLinuxError(f"QEMU did not expose its monitor: {self.path}")

    def _await_desktop(self, end):
        self._await_monitor(end)
        while (left := end - time.monotonic()) > 0:
            if not socket_live(self.qmp):
                raise TerminalLinuxError(f"VM '{self.name}' stopped before the desktop was ready.")
            if self._ping(min(left, 1.25)):
                return
            time.sleep(min(left, 0.9))
        raise TerminalLinuxError(f"XFCE is not ready yet in '{self.name}'. The VM is still running; run up again to resume waiting or stop it to retry provisioning.")

    def _shutdown(self, *, force=False):
        _, monitor, alive = self._inspect()
        if not alive:
            return False
        if not monitor:
            self._await_monitor(time.monotonic() + 5)
        try:
            qmp.command(self.qmp, "quit" if force else "system_powerdown")
        except ConnectionError:
            if not force and socket_live(self.qmp):
                raise
        end = time.monotonic() + (10 if force else STOP_WAIT)
        while time.monotonic() < end:
            if not self._inspect()[2]:
                return True
            time.sleep(0.4)
        option = " Check the VM backend." if force else " The VM is still running; use stop --force only if data loss is acceptable."
        raise TerminalLinuxError(f"VM '{self.name}' did not shut down in time.{option}")

    def up(self, *, network=False, timeout=DEFAULT_WAIT):
        self._directory(create=True)
        with lock(self.path / "lifecycle.lock", timeout=1):
            state, _, alive = self._inspect()
            setup = not self.marker.is_file()
            if not alive:
                runtime = Runtime.select(self.report)
                prepare_disk(self.root, self.path, runtime, self.report)
                if setup:
                    self.report("Booting Debian to install XFCE; temporary guest networking is enabled…")
                else:
                    self.report(f"Booting '{self.name}' ({'network enabled' if network else 'offline'})…")
                self._launch(runtime, setup=setup, network=setup or network)
            elif state["setup"]:
                setup = True  # Resume an interrupted bootstrap or its offline handoff.
                runtime = Runtime(state["backend"], self.report)
            elif state["network"] != network:
                raise TerminalLinuxError(f"'{self.name}' is already running in a different network mode. Stop it before changing that mode.")

            if setup:
                self.report("Waiting for the guest to finish installing XFCE. The first run can take several minutes…")
                self._await_desktop(time.monotonic() + timeout)
                atomic_write(self.marker, b"Debian XFCE provisioned\n")
                self.report(f"XFCE installed. Restarting '{self.name}' {'with networking' if network else 'offline'}…")
                self._shutdown()
                self._launch(runtime, setup=False, network=network)

            self._await_desktop(time.monotonic() + min(timeout, 180))
            ready = self.status()
            # A concurrent status probe may use the port, but our readiness ping already succeeded.
            if ready["state"] == "starting":
                ready["state"] = "ready"
            return ready

    def stop(self, *, force=False):
        if not self._directory():
            return False
        with lock(self.path / "lifecycle.lock", timeout=1):
            return self._shutdown(force=force)
