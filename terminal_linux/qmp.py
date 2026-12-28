"""Only the QEMU monitor operations required by the VM lifecycle."""

import time

from .common import JSONChannel, TerminalLinuxError, unix_connect


def command(socket_path, action: str, timeout: float = 3) -> None:
    end = time.monotonic() + timeout
    with unix_connect(socket_path, timeout) as sock:
        channel = JSONChannel(sock)
        if "QMP" not in channel.receive(end):
            raise TerminalLinuxError("Missing greeting from the local QEMU monitor.")
        for request_id, method in enumerate(("qmp_capabilities", action), 1):
            channel.send({"execute": method, "id": request_id}, end)
            while True:
                message = channel.receive(end)
                if message.get("id") != request_id:
                    continue  # Discard asynchronous QMP events.
                if "return" not in message:
                    raise TerminalLinuxError(f"QEMU could not run {method}.")
                break
