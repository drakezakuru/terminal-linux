"""QEMU arguments and native / rootless Podman runtimes."""

import hashlib
import os
import platform
import shutil
import subprocess
from pathlib import Path

from .bootstrap import PROJECT
from .common import TerminalLinuxError

NATIVE = ("qemu-system-x86_64", "qemu-img", "xorriso")
KVM = Path("/dev/kvm")
PODMAN = ("podman", "--remote=false")
SOCKETS = ("qmp.sock", "vnc.sock", "desktop.sock")


def command(args, *, directory=None, timeout=20, check=True):
    try:
        result = subprocess.run(args, cwd=directory, stdin=subprocess.DEVNULL,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                                encoding="utf-8", errors="replace", timeout=timeout)
    except subprocess.TimeoutExpired:
        raise TerminalLinuxError(f"{args[0]} timed out after {timeout} seconds.") from None
    if check and result.returncode:
        detail = (result.stderr.strip() or result.stdout.strip())[-2400:]
        raise TerminalLinuxError(f"{args[0]} exited with code {result.returncode}." + (f"\n{detail}" if detail else ""))
    return result


def doctor():
    native = {program: bool(shutil.which(program)) for program in NATIVE}
    podman = bool(shutil.which(PODMAN[0]))
    rootless = False
    if podman:
        try:
            info = command([*PODMAN, "info", "--format", "{{.Host.Security.Rootless}}"], timeout=12, check=False)
            rootless = info.returncode == 0 and info.stdout.strip() == "true"
        except TerminalLinuxError:
            pass
    architecture = platform.machine()
    kvm = os.getuid() != 0 and KVM.is_char_device() and os.access(KVM, os.R_OK | os.W_OK)
    return {
        "architecture": architecture, "kvm_access": kvm, "native_packages": native,
        "podman_installed": podman, "podman_rootless": rootless,
        "backend": ("native" if all(native.values()) else "podman" if rootless else None)
        if architecture == "x86_64" and kvm else None,
    }


def qemu_args(network):
    return [
        NATIVE[0], "-machine", "q35,accel=kvm", "-cpu", "host", "-smp", "2", "-m", "2048",
        "-name", "terminal-linux", "-nodefaults", "-no-user-config", "-no-reboot",
        "-display", "none", "-monitor", "none", "-device", "VGA",
        "-vnc", "unix:vnc.sock,share=force-shared", "-qmp", "unix:qmp.sock,server=on,wait=off",
        "-drive", "file=disk.qcow2,if=none,format=qcow2,id=osdisk",
        "-device", "virtio-blk-pci,drive=osdisk,bootindex=1",
        "-drive", "file=seed.iso,media=cdrom,format=raw,readonly=on",
        "-device", "qemu-xhci", "-device", "usb-tablet",
        "-device", "virtio-serial-pci",
        "-chardev", "socket,id=desktop,path=desktop.sock,server=on,wait=off",
        "-device", "virtserialport,chardev=desktop,name=org.terminal_linux.desktop",
        "-chardev", "ringbuf,id=bootlog,size=262144", "-serial", "chardev:bootlog",
        "-nic", "user,model=virtio-net-pci" if network else "none",
    ]


def container_name(instance):
    digest = hashlib.sha256(os.fsencode(instance.resolve())).hexdigest()[:24]
    return f"terminal-linux-{digest}"


def pid_identity(pid):
    try:
        fields = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()
        if fields[0] != "Z":
            return fields[19]  # starttime, not just the reusable PID
    except (OSError, ValueError, IndexError):
        pass
    return None


class Runtime:
    def __init__(self, backend, report):
        self.backend = backend
        self.report = report
        self.child = None
        self.image = None

    @classmethod
    def select(cls, report):
        check = doctor()
        if not check["backend"]:
            raise TerminalLinuxError("Need a non-root x86_64 host with access to /dev/kvm, plus native QEMU/xorriso or rootless Podman. Run doctor.")
        return cls(check["backend"], report)

    def prepare(self):
        if self.backend == "native" or self.image:
            return
        directory = PROJECT / "runtime"
        revision = hashlib.sha256((directory / "Containerfile").read_bytes()).hexdigest()[:16]
        image = f"localhost/terminal-linux-runtime:{revision}"
        probe = command([*PODMAN, "image", "exists", image], check=False)
        if probe.returncode == 1:
            self.report("Building the rootless QEMU runtime (one time, without sudo)…")
            command([*PODMAN, "build", "--quiet", "--tag", image, directory], timeout=1200)
        elif probe.returncode != 0:
            raise TerminalLinuxError(f"Cannot inspect the local Podman image store: {probe.stderr.strip()[-1200:]}")
        self.image = image

    def container_args(self, instance, network, *, vm=False):
        # Only this VM's directory is mounted. No host home, displays, agent sockets, or extra devices.
        # Do not use Podman's volume shorthand: XDG paths can contain a colon.
        if any(char in os.fspath(instance) for char in ",\r\n"):
            raise TerminalLinuxError("The VM state path must not contain commas or line breaks with Podman.")
        args = [*PODMAN, "run", "--rm", "--pull=never", "--userns=keep-id",
                "--user", f"{os.getuid()}:{os.getgid()}", "--cap-drop=all",
                "--security-opt=no-new-privileges", "--read-only",
                "--network", "pasta" if network else "none",
                "--no-hosts", "--http-proxy=false",
                "--mount", f"type=bind,source={instance},target=/vm,relabel=private",
                "--workdir", "/vm"]
        if vm:
            args.extend(["--detach", "--name", container_name(instance), "--device", str(KVM),
                         "--log-driver=k8s-file", "--log-opt", "max-size=1m"])
        return [*args, self.image]

    def offline(self, instance, args):
        if self.backend == "native":
            return command(args, directory=instance, timeout=90)
        self.prepare()
        return command([*self.container_args(instance, False), *args], timeout=90)

    def launch(self, instance, network):
        self.prepare()
        args = qemu_args(network)
        if self.backend == "podman":
            command([*self.container_args(instance, network, vm=True), *args], timeout=45)
            return {"container": container_name(instance)}
        with (instance / "qemu.log").open("wb") as log:
            self.child = subprocess.Popen(args, cwd=instance, stdin=subprocess.DEVNULL, stdout=log,
                                          stderr=log, start_new_session=True, umask=0o077)
        return {"pid": self.child.pid, "starttime": pid_identity(self.child.pid)}

    def launch_error(self, instance):
        if self.backend == "podman":
            # --rm may already have removed a container that failed immediately.
            result = command([*PODMAN, "logs", "--tail", "12", container_name(instance)], timeout=4, check=False)
            return result.stderr[-1200:].strip() if result.returncode == 0 else "Check Podman and /dev/kvm access."
        try:
            with (instance / "qemu.log").open("rb") as log:
                return log.read(1200).decode("utf-8", "replace").strip()
        except OSError:
            return ""


def process_alive(instance, state):
    if state.get("backend") == "podman":
        result = command([*PODMAN, "container", "exists", container_name(instance)], timeout=6, check=False)
        if result.returncode not in (0, 1):
            raise TerminalLinuxError("Cannot determine whether the VM's local Podman container is running.")
        return result.returncode == 0
    pid, started = state.get("pid"), state.get("starttime")
    return type(pid) is int and pid > 0 and isinstance(started, str) and started == pid_identity(pid)
