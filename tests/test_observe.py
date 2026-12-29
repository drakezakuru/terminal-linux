import base64
import json
from pathlib import Path
import struct
import unittest
from unittest.mock import Mock, call, patch

from terminal_linux.common import TerminalLinuxError
from terminal_linux.desktop import Desktop
from terminal_linux.mcp_server import Server
from terminal_linux.rfb import Frame


def window(x=2, y=1, width=3, height=2, *, window_id=0x200001, title="Тест"):
    return {"id": window_id, "title": title,
            "bounds": {"x": x, "y": y, "width": width, "height": height}}


class ObserveTests(unittest.TestCase):
    def setUp(self):
        self.directory = Path("/unused-vm")
        self.vm = Mock()
        self.vm.desktop_directory.return_value = self.directory
        self.desktop = Desktop(self.vm)
        self.frame = Frame(6, 5, bytes(component for y in range(5) for x in range(6)
                                       for component in (x, y, x + y, 0)))

        request = patch("terminal_linux.desktop.guest.request")
        self.request = request.start()
        self.addCleanup(request.stop)
        rfb = patch("terminal_linux.desktop.RFB")
        self.rfb = rfb.start()
        self.addCleanup(rfb.stop)
        self.next_frame = self.rfb.return_value.__enter__.return_value.next_frame
        self.next_frame.return_value = self.frame

    def test_desktop_is_sampled_between_window_queries(self):
        active = window()
        self.request.return_value = active
        order = Mock()
        order.attach_mock(self.request, "request")
        order.attach_mock(self.next_frame, "next_frame")

        frame, metadata = self.desktop.observe()

        self.assertEqual([entry[0] for entry in order.mock_calls],
                         ["request", "next_frame", "request"])
        self.assertEqual(self.request.call_args_list, [call(self.directory, "active_window")] * 2)
        self.rfb.assert_called_once_with(self.directory / "vnc.sock")
        self.assertIs(frame, self.frame)
        self.assertEqual(metadata, {"view": "desktop", "focus": "stable", "active_window": active,
                                    "desktop": {"width": 6, "height": 5},
                                    "image": {"x": 0, "y": 0, "width": 6, "height": 5}})

    def test_window_crop_clips_at_screen_edges_and_matches_the_pixels(self):
        for active, (x, y, width, height) in (
            (window(-2, -1, 5, 3), (0, 0, 3, 2)),
            (window(2, 1, 8, 8), (2, 1, 4, 4)),
        ):
            with self.subTest(bounds=active["bounds"]):
                self.request.return_value = active
                frame, metadata = self.desktop.observe(view="window")
                self.assertEqual(metadata["view"], "window")
                self.assertEqual(metadata["active_window"], active)
                self.assertEqual(metadata["image"], {"x": x, "y": y, "width": width, "height": height})
                self.assertNotIn("fallback", metadata)
                self.assertEqual((frame.width, frame.height), (width, height))
                self.assertEqual(frame.pixels, bytes(
                    component for py in range(y, y + height) for px in range(x, x + width)
                    for component in (px, py, px + py, 0)))

    def assert_desktop_fallback(self, frame, metadata, *, focus, fallback, active=None):
        self.assertIs(frame, self.frame)
        self.assertEqual(metadata["view"], "desktop")
        self.assertEqual(metadata["focus"], focus)
        self.assertEqual(metadata["active_window"], active)
        self.assertEqual(metadata["image"], {"x": 0, "y": 0, "width": 6, "height": 5})
        self.assertEqual(metadata["fallback"], fallback)

    def test_changed_window_is_not_used_as_a_crop(self):
        for after in (window(window_id=0x200002), window(x=3), window(title="Другое"), None):
            with self.subTest(after=after):
                self.request.side_effect = [window(), after]
                self.assert_desktop_fallback(*self.desktop.observe(view="window"),
                                             focus="changed", fallback="changed")

    def test_missing_or_offscreen_window_keeps_the_full_frame(self):
        self.request.return_value = None
        self.assert_desktop_fallback(*self.desktop.observe(view="window"), focus="none", fallback="none")

        active = window(x=-3, width=3)
        self.request.return_value = active
        self.assert_desktop_fallback(*self.desktop.observe(view="window"), focus="stable",
                                     fallback="outside_desktop", active=active)

    def test_unsupported_guest_operation_does_not_prevent_a_full_frame(self):
        self.request.side_effect = TerminalLinuxError("Unknown guest desktop operation.")
        self.assert_desktop_fallback(*self.desktop.observe(view="window"),
                                     focus="unavailable", fallback="unavailable")
        self.request.assert_called_once_with(self.directory, "active_window")

    def test_failed_second_sample_discards_first_window(self):
        self.request.side_effect = [window(), TimeoutError()]
        self.assert_desktop_fallback(*self.desktop.observe(view="window"),
                                     focus="unavailable", fallback="unavailable")

    def test_mcp_lists_observe_and_returns_window_metadata_and_png(self):
        self.request.return_value = window()
        server = Server(self.vm, self.desktop)

        def rpc(request_id, method, params=None):
            reply = server.handle({"jsonrpc": "2.0", "id": request_id, "method": method,
                                   "params": {} if params is None else params})
            self.assertNotIn("error", reply)
            return reply["result"]

        rpc(1, "initialize", {"protocolVersion": "2024-11-05", "capabilities": {},
                              "clientInfo": {"name": "test", "version": "1"}})
        tools = rpc(2, "tools/list")["tools"]
        self.assertIn("terminal_linux_observe", {tool["name"] for tool in tools})
        result = rpc(3, "tools/call", {"name": "terminal_linux_observe", "arguments": {"view": "window"}})
        self.assertFalse(result.get("isError", False))
        context, image = result["content"]
        self.assertEqual(context["type"], "text")
        metadata = json.loads(context["text"])
        self.assertEqual(metadata["view"], "window")
        self.assertEqual(metadata["image"], {"x": 2, "y": 1, "width": 3, "height": 2})
        self.assertEqual((image["type"], image["mimeType"]), ("image", "image/png"))
        png = base64.b64decode(image["data"], validate=True)
        self.assertEqual(png[:8], b"\x89PNG\r\n\x1a\n")
        self.assertEqual(struct.unpack_from(">II", png, 16), (3, 2))
