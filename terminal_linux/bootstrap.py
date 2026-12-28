"""Debian base-image cache and NoCloud seed for a new guest."""

import hashlib
import http.client
import json
import os
import re
import shutil
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from pathlib import Path

from .common import TerminalLinuxError, atomic_write, lock, private_dir

PROJECT = Path(__file__).resolve().parent.parent
BASE = "https://cloud.debian.org/images/cloud/trixie/"
# The generic kernel includes DRM drivers needed by the XFCE desktop.
IMAGE = "debian-13-generic-amd64.qcow2"
IMAGELIMIT = 1024 * 1024 * 1024
INDEXLIMIT = 256 * 1024
DOWNLOAD_TIMEOUT = 45 * 60
DOWNLOAD_ATTEMPTS = 4
BLOCKSIZE = 1024 * 1024


class HTTPSRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if urllib.parse.urlparse(newurl).scheme != "https":
            raise TerminalLinuxError("Debian image download redirected away from HTTPS.")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def read_index(client, url, *, encoding="ascii"):
    request = urllib.request.Request(url, headers={"Accept-Encoding": "identity"})
    with client.open(request, timeout=30) as response:
        data = response.read(INDEXLIMIT + 1)
    if len(data) > INDEXLIMIT:
        raise TerminalLinuxError("Debian image index is too large.")
    return data.decode(encoding, errors="replace")


def release_source(client):
    # A dated build keeps the image and its checksum together even if /latest/ changes
    # or a redirect sends the image transfer to a different Debian mirror.
    builds = re.findall(r'''\bhref=["']([0-9]{8}-[0-9]{1,12})/["']''', read_index(client, BASE, encoding="utf-8"))
    if not builds:
        raise TerminalLinuxError("No dated Debian 13 builds found in the official image index.")
    release = max(builds, key=lambda name: tuple(map(int, name.split("-"))))
    name = f"{IMAGE.removesuffix('.qcow2')}-{release}.qcow2"
    directory = f"{BASE}{release}/"
    for line in read_index(client, directory + "SHA512SUMS").splitlines():
        cols = line.split()
        if len(cols) == 2 and cols[1].lstrip("*") == name and re.fullmatch(r"[0-9a-f]{128}", cols[0]):
            return directory + name, cols[0]
    raise TerminalLinuxError(f"No SHA-512 checksum for {name} in the Debian index.")


class IncompleteDownload(TerminalLinuxError):
    """A failed transfer that can resume from the last bytes written."""


def download_part(client, url, partial: Path, deadline: float) -> None:
    offset = partial.stat().st_size if partial.exists() else 0
    headers = {"Accept-Encoding": "identity"}
    if offset:
        headers["Range"] = f"bytes={offset}-"
    request = urllib.request.Request(url, headers=headers)
    try:
        response = client.open(request, timeout=30)
    except urllib.error.HTTPError as exc:
        with exc:
            size = re.fullmatch(r"bytes \*/([0-9]{1,10})", exc.headers.get("Content-Range", ""))
            if exc.code == 416 and offset and size and 0 < int(size[1]) <= IMAGELIMIT:
                if offset == int(size[1]):
                    return  # Complete file left by an interrupted run; verify its digest below.
                if offset > int(size[1]):
                    partial.unlink()
                    raise IncompleteDownload("The partial Debian image is longer than the mirror's file.") from exc
            if exc.code in (408, 429, 500, 502, 503, 504):
                raise IncompleteDownload(f"Debian mirror returned HTTP {exc.code}.") from exc
            raise TerminalLinuxError(f"Debian mirror returned HTTP {exc.code}.") from exc
    except (OSError, http.client.HTTPException) as exc:
        raise IncompleteDownload(f"Debian mirror connection failed: {exc}") from exc

    with response:
        if response.headers.get("Content-Encoding", "identity").lower() != "identity":
            raise TerminalLinuxError("Unexpected encoding for the Debian image.")
        length = response.headers.get("Content-Length")
        if length is not None:
            if not re.fullmatch(r"[0-9]{1,10}", length):
                raise TerminalLinuxError("Invalid Debian image Content-Length.")
            length = int(length)
        span = response.headers.get("Content-Range", "")
        if response.status == 206 and offset:
            match = re.fullmatch(r"bytes ([0-9]{1,10})-([0-9]{1,10})/([0-9]{1,10})", span)
            if not match:
                raise TerminalLinuxError("Invalid Content-Range while resuming the Debian image.")
            start, end, total = map(int, match.groups())
            if start != offset or not start <= end < total or length not in (None, end - start + 1):
                raise TerminalLinuxError("Debian mirror returned an unexpected range; partial image kept.")
            limit = end + 1
        elif response.status == 200 and not span:
            offset = 0  # The mirror ignored Range; do not append a full response.
            total = length
            limit = length if length is not None else IMAGELIMIT
        else:
            raise TerminalLinuxError(f"Unexpected HTTP {response.status} response for the Debian image.")
        if total is not None and not 0 < total <= IMAGELIMIT:
            raise TerminalLinuxError("Debian image size is outside the allowed limit.")

        flags = os.O_APPEND if offset else os.O_TRUNC
        fd = os.open(partial, flags | os.O_CREAT | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
        received = offset
        with os.fdopen(fd, "ab" if offset else "wb") as dest:
            while True:
                if time.monotonic() >= deadline:
                    raise IncompleteDownload(f"Debian image download timed out at {received} bytes.")
                try:
                    block = response.read(BLOCKSIZE)
                except (OSError, http.client.HTTPException) as exc:
                    raise IncompleteDownload(f"Debian image transfer broke at {received} bytes: {exc}") from exc
                if not block:
                    break
                if received + len(block) > limit:
                    raise TerminalLinuxError("Debian mirror sent more data than declared or allowed.")
                dest.write(block)
                received += len(block)
    if not received:
        raise IncompleteDownload("Debian mirror returned an empty image.")
    if total is not None and received != total:
        raise IncompleteDownload(f"Incomplete Debian image download: received {received} of {total} bytes.")


def download_image(client, url, partial: Path, report) -> None:
    deadline = time.monotonic() + DOWNLOAD_TIMEOUT
    for attempt in range(DOWNLOAD_ATTEMPTS):
        if partial.is_file() and partial.stat().st_size:
            report(f"Resuming Debian image at {partial.stat().st_size:,} bytes…")
        try:
            download_part(client, url, partial, deadline)
        except IncompleteDownload as exc:
            delay = 2 ** attempt
            if attempt + 1 == DOWNLOAD_ATTEMPTS or time.monotonic() + delay >= deadline:
                raise TerminalLinuxError(f"{exc} Run up again to retry without losing downloaded bytes.") from exc
            report(f"{exc} Retrying…")
            time.sleep(delay)
        else:
            return


def official_image(root: Path, report) -> Path:
    cache = private_dir(root / "cache")
    image, recorded = cache / IMAGE, cache / f"{IMAGE}.sha512"
    with lock(cache / "download.lock", timeout=DOWNLOAD_TIMEOUT):
        if image.is_file() and recorded.is_file():
            expected = recorded.read_text(encoding="ascii", errors="replace").strip()
            if re.fullmatch(r"[0-9a-f]{128}", expected):
                with image.open("rb") as source:
                    if hashlib.file_digest(source, "sha512").hexdigest() == expected:
                        return image
        client = urllib.request.build_opener(HTTPSRedirect())
        url, expected = release_source(client)
        # A partial file can only resume a release with the same checksum.
        partial = cache / f".debian-{expected}.part"
        for old in cache.glob(".debian-*.part"):
            if old != partial and re.fullmatch(r"\.debian-[0-9a-f]{128}\.part", old.name):
                old.unlink()
        if partial.is_file() and partial.stat().st_size > IMAGELIMIT:
            partial.unlink()
        report(f"Downloading {url.rsplit('/', 1)[-1]}…")
        download_image(client, url, partial, report)
        with partial.open("r+b") as source:
            digest = hashlib.file_digest(source, "sha512").hexdigest()
            if digest == expected:
                os.fsync(source.fileno())
        if digest != expected:
            count = partial.stat().st_size
            partial.unlink()
            raise TerminalLinuxError(f"Debian image SHA-512 did not match ({count} bytes downloaded); image discarded.")
        os.replace(partial, image)
        atomic_write(recorded, (expected + "\n").encode("ascii"))
        return image


def cloud_config() -> dict:
    def entry(path, content, permissions="0644"):
        return dict(path=path, content=content, owner="root:root", permissions=permissions)

    return {
        "users": [{"name": "agent", "gecos": "Terminal Linux", "shell": "/bin/bash", "lock_passwd": True}],
        "ssh_pwauth": False,
        "disable_root": True,
        "write_files": [
            entry("/usr/local/lib/terminal-linux/desktop-agent.py", (PROJECT / "guest/desktop-agent.py").read_text()),
            entry("/usr/local/lib/terminal-linux/setup.sh", (PROJECT / "guest/setup.sh").read_text(), "0755"),
            entry("/etc/udev/rules.d/99-terminal-linux.rules", 'SUBSYSTEM=="virtio-ports", ATTR{name}=="org.terminal_linux.desktop", GROUP="agent", MODE="0660"\n'),
            entry("/etc/lightdm/lightdm.conf.d/90-terminal-linux.conf", "[Seat:*]\nautologin-user=agent\nautologin-user-timeout=0\nuser-session=xfce\n"),
            entry("/etc/xdg/autostart/terminal-linux-desktop-agent.desktop", "[Desktop Entry]\nType=Application\nName=Terminal Linux Desktop Agent\nExec=/usr/bin/python3 /usr/local/lib/terminal-linux/desktop-agent.py\nTerminal=false\n"),
            entry("/etc/systemd/logind.conf.d/90-terminal-linux.conf", "[Login]\nHandlePowerKey=poweroff\nPowerKeyIgnoreInhibited=yes\n"),
            entry("/etc/systemd/system/terminal-linux-setup.service", """[Unit]
Description=Provision Terminal Linux desktop
Wants=network-online.target
After=network-online.target
ConditionPathExists=!/var/lib/terminal-linux/provisioned

[Service]
Type=oneshot
ExecStart=/bin/bash /usr/local/lib/terminal-linux/setup.sh
TimeoutStartSec=30min
StandardOutput=journal+console
StandardError=journal+console

[Install]
WantedBy=multi-user.target
"""),
        ],
        "runcmd": [["systemctl", "daemon-reload"], ["systemctl", "enable", "terminal-linux-setup.service"],
                   ["systemctl", "start", "--no-block", "terminal-linux-setup.service"]],
    }


def prepare_disk(root: Path, instance: Path, runtime, report) -> None:
    disk, seed = instance / "disk.qcow2", instance / "seed.iso"
    if disk.is_file() and seed.is_file():
        return
    if disk.exists():
        raise TerminalLinuxError(f"VM disk has no NoCloud seed: {instance}. Refusing to replace an existing disk.")
    if shutil.disk_usage(instance).free < 3 * 1024**3:
        raise TerminalLinuxError(f"Need at least 3 GiB free to set up the VM: {instance}")
    base = official_image(root, report)
    report("Preparing the guest disk and the XFCE setup seed…")
    source = private_dir(instance / "cloud-seed")
    atomic_write(source / "user-data", ("#cloud-config\n" + json.dumps(cloud_config(), ensure_ascii=False) + "\n").encode("utf-8"))
    atomic_write(source / "meta-data", json.dumps({"instance-id": f"terminal-linux-{uuid.uuid4().hex}", "local-hostname": "terminal-linux"}).encode("utf-8") + b"\n")
    staging_disk, staging_seed = instance / ".disk.qcow2", instance / ".seed.iso"
    try:
        fd = os.open(staging_disk, os.O_CREAT | os.O_TRUNC | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, "wb") as dest, base.open("rb") as src:
            shutil.copyfileobj(src, dest, length=1024 * 1024)
        runtime.offline(instance, ["qemu-img", "resize", "-f", "qcow2", staging_disk.name, "16G"])
        runtime.offline(instance, ["xorriso", "-as", "mkisofs", "-quiet", "-volid", "cidata", "-joliet", "-rock", "-output", staging_seed.name, source.name])
        os.replace(staging_seed, seed)
        os.replace(staging_disk, disk)
    finally:
        staging_disk.unlink(missing_ok=True)
        staging_seed.unlink(missing_ok=True)
