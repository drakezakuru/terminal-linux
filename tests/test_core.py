import base64
import hashlib
import io
import json
import os
import socket
import struct
import subprocess
import sys
import tempfile
import unittest
import zlib
from pathlib import Path
from unittest.mock import patch

from terminal_linux import bootstrap
from terminal_linux.common import TerminalLinuxError
from terminal_linux.desktop import chord_keys, send_chord
from terminal_linux.mcp_server import PREFIX, call
from terminal_linux.rfb import Frame, RFB
from terminal_linux.runtime import qemu_args


class ImageTest(unittest.TestCase):
    class Response(io.BytesIO):
        status = 200
        headers = {}

        def __init__(self, data):
            super().__init__(data)
            self.length = len(data)

    def server(self, payload, checksum):
        dated = bootstrap.BASE + "20261103-10/"
        name = "debian-13-generic-amd64-20261103-10.qcow2"
        files = {
            bootstrap.BASE: b'<a href="20261103-9/">old</a><a href="latest/">latest</a>'
                            b'<a href="20261103-10/">new</a>',
            dated + "SHA512SUMS": f"{checksum}  {name}\n".encode("ascii"),
            dated + name: payload,
        }
        seen = []

        class Client:
            def open(self, request, *, timeout):
                seen.append(request.full_url)
                return ImageTest.Response(files[request.full_url])

        return Client(), list(files), seen

    def test_verified_image_is_cached_by_content(self):
        payload = b"sample cloud image fixture"
        client, expected_urls, seen = self.server(payload, hashlib.sha512(payload).hexdigest())
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            with patch.object(bootstrap.urllib.request, "build_opener", return_value=client):
                image = bootstrap.official_image(root, lambda _: None)
                self.assertEqual(image.read_bytes(), payload)
                self.assertEqual(bootstrap.official_image(root, lambda _: None), image)
                self.assertEqual(seen, expected_urls)

    def test_corrupt_image_is_not_cached(self):
        client, _, _ = self.server(b"wrong contents", hashlib.sha512(b"expected contents").hexdigest())
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            with patch.object(bootstrap.urllib.request, "build_opener", return_value=client):
                with self.assertRaisesRegex(TerminalLinuxError, "SHA-512 did not match"):
                    bootstrap.official_image(root, lambda _: None)
            self.assertEqual({path.name for path in (root / "cache").iterdir()}, {"download.lock"})


class RuntimeTest(unittest.TestCase):
    @staticmethod
    def values(args, flag):
        return [args[index + 1] for index, value in enumerate(args) if value == flag]

    def test_private_display_monitor_and_offline_default(self):
        args = qemu_args(False)
        self.assertTrue(self.values(args, "-vnc")[0].startswith("unix:vnc.sock"))
        self.assertTrue(self.values(args, "-qmp")[0].startswith("unix:qmp.sock"))
        self.assertFalse(self.values(args, "-netdev"))
        self.assertIn("none", self.values(args, "-nic") + self.values(args, "-net"))
        for option in ("-virtfs", "-fsdev", "-usbdevice", "-spice"):
            self.assertNotIn(option, args)

    def test_online_mode_does_not_forward_inbound_ports(self):
        args = qemu_args(True)
        network = self.values(args, "-netdev") + self.values(args, "-nic")
        self.assertTrue(any(value.startswith("user") for value in network))
        self.assertNotIn("hostfwd=", " ".join(network))


class DisplayTest(unittest.TestCase):
    def test_raw_frame_round_trips_to_png(self):
        pixels = b"\xff\x00\x00\x00\x00\x80\xff\x00"
        sock, peer = socket.socketpair()
        with sock, peer:
            peer.settimeout(1)
            client = RFB("unused.sock")
            client.sock = sock
            client._resize(2, 1)
            peer.sendall(struct.pack("!BBH", 0, 0, 1) + struct.pack("!HHHHi", 0, 0, 2, 1, 0) + pixels)
            frame = client.next_frame(timeout=1)
            self.assertEqual(frame, Frame(2, 1, pixels))
            self.assertEqual(peer.recv(10, socket.MSG_WAITALL), struct.pack("!BBHHHH", 3, 0, 0, 0, 2, 1))
        png = frame.png()
        self.assertEqual(png[:8], b"\x89PNG\r\n\x1a\n")
        size, chunk = struct.unpack("!I4s", png[33:41])
        self.assertEqual(chunk, b"IDAT")
        self.assertEqual(zlib.decompress(png[41:41 + size]), b"\x00\xff\x00\x00\x00\x80\xff")

    def test_chord_releases_keys_in_reverse_order(self):
        events = []

        class Client:
            def key(self, value, pressed):
                events.append((value, pressed))

        keys = chord_keys("Ctrl+Shift+v")
        send_chord(Client(), keys)
        self.assertEqual(events, [(value, True) for value in keys] + [(value, False) for value in reversed(keys)])
        with self.assertRaises(TerminalLinuxError):
            chord_keys("Ctrl+Ctrl+a")


class MCPTest(unittest.TestCase):
    def test_cli_stdio_connection_without_vm(self):
        requests = [
            {"id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18",
                                                          "capabilities": {}, "clientInfo": {"name": "test", "version": "1"}}},
            {"method": "notifications/initialized"},
            {"id": 2, "method": "tools/list"},
            {"id": 3, "method": "tools/call", "params": {"name": PREFIX + "status"}},
            {"id": 4, "method": "tools/call", "params": {"name": PREFIX + "click", "arguments": {"x": True, "y": 1}}},
            {"id": 5, "method": "tools/call", "params": {"name": PREFIX + "screenshot"}},
        ]
        wire = "".join(json.dumps({"jsonrpc": "2.0", **request}) + "\n" for request in requests).encode("utf-8")
        with tempfile.TemporaryDirectory() as directory:
            launcher = Path(__file__).resolve().parents[1] / "terminal-linux"
            result = subprocess.run([sys.executable, "-B", str(launcher), "mcp", "isolated-test"],
                                    env={**os.environ, "XDG_STATE_HOME": directory}, input=wire,
                                    capture_output=True, timeout=10, check=True)
            self.assertEqual(list(Path(directory).iterdir()), [])
        self.assertEqual(result.stderr, b"")
        replies = [json.loads(line) for line in result.stdout.splitlines()]
        self.assertEqual([reply["id"] for reply in replies], [1, 2, 3, 4, 5])
        self.assertEqual(replies[0]["result"]["protocolVersion"], "2025-06-18")
        self.assertEqual({tool["name"] for tool in replies[1]["result"]["tools"]},
                         {PREFIX + name for name in ("status", "screenshot", "observe", "click",
                                                      "drag", "scroll", "key", "type")})
        status = json.loads(replies[2]["result"]["content"][0]["text"])
        self.assertEqual((status["name"], status["state"]), ("isolated-test", "stopped"))
        self.assertTrue(replies[3]["result"]["isError"])
        self.assertIn("Invalid argument: x", replies[3]["result"]["content"][0]["text"])
        self.assertTrue(replies[4]["result"]["isError"])

    def test_screenshot_is_an_mcp_png_content_block(self):
        frame = Frame(1, 1, b"\xff\xff\xff\x00")

        class Desktop:
            def screenshot(self):
                return frame

        result = call(None, Desktop(), PREFIX + "screenshot", {})
        self.assertFalse(result["isError"])
        content = result["content"][1]
        self.assertEqual((content["type"], content["mimeType"]), ("image", "image/png"))
        self.assertEqual(base64.b64decode(content["data"], validate=True), frame.png())
