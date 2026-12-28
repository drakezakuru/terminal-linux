"""Viewer tests: no terminal, virtual machine, or RFB client required."""

import base64
import os
import unittest
from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import Mock, call, patch

from terminal_linux import viewer


class GeometryTest(unittest.TestCase):
    def test_pixel_aspect_and_centering(self):
        # 100 x 50 cells of 10 x 20 pixels make a square window.
        wide = viewer._fit(1600, 800, 100, 50, 1000, 1000)
        self.assertEqual((wide.left, wide.top, wide.columns, wide.rows), (0, 12, 100, 25))
        tall = viewer._fit(600, 1200, 100, 50, 1000, 1000)
        self.assertEqual((tall.left, tall.top, tall.columns, tall.rows), (25, 0, 50, 50))
        square_cells = viewer._fit(100, 100, 100, 50, 1000, 500)
        self.assertEqual((square_cells.left, square_cells.columns), (25, 50))

    def test_mapping_preserves_edges_and_rejects_letterbox(self):
        rect = viewer._fit(800, 400, 80, 40)
        self.assertEqual(rect.point(0, 10), (0, 0))
        self.assertEqual(rect.point(79, 29), (799, 399))
        self.assertEqual(rect.point(40, 20), (404, 210))
        for cell in [(-1, 10), (80, 10), (0, 9), (0, 30)]:
            with self.subTest(cell=cell):
                self.assertIsNone(rect.point(*cell))

    def test_degenerate_window(self):
        rect = viewer._fit(80, 60, 1, 1)
        self.assertEqual(rect.point(0, 0), (40, 30))
        self.assertIsNone(viewer._fit(80, 60, 0, 0))


class GraphicsTest(unittest.TestCase):
    @staticmethod
    def unpack(packet):
        assert packet.startswith(b"\x1b_G") and packet.endswith(b"\x1b\\")
        header, payload = packet[3:-2].split(b";", 1)
        return dict(item.split(b"=") for item in header.split(b",")), payload

    def test_single_chunk(self):
        rect = viewer._fit(80, 60, 80, 60)
        raw = b"\x89PNG\r\n\x1a\n"
        packet, = viewer._kgp_chunks(raw, 42, rect)
        header, payload = self.unpack(packet)
        self.assertEqual(header, {
            b"a": b"T", b"t": b"d", b"f": b"100", b"i": b"42",
            b"c": str(rect.columns).encode(), b"r": str(rect.rows).encode(),
            b"C": b"1", b"q": b"2", b"m": b"0",
        })
        self.assertEqual(base64.b64decode(payload, validate=True), raw)

    def test_chunk_boundaries_and_round_trip(self):
        rect = viewer._fit(80, 60, 80, 60)
        for n in (3072, 3073, 6144, 6145):
            with self.subTest(n=n):
                raw = (bytes(range(256)) * 25)[:n]
                parts = [self.unpack(packet) for packet in viewer._kgp_chunks(raw, 42, rect)]
                self.assertEqual(len(parts), (n + 3071) // 3072)
                for index, (header, payload) in enumerate(parts):
                    self.assertLessEqual(len(payload), 4096)
                    self.assertEqual(header[b"q"], b"2")
                    self.assertEqual(header[b"m"], b"1" if index + 1 < len(parts) else b"0")
                    if index:
                        self.assertEqual(set(header), {b"q", b"m"})
                    if index + 1 < len(parts):
                        self.assertEqual(len(payload), 4096)
                        self.assertNotIn(b"=", payload)
                self.assertEqual(base64.b64decode(b"".join(payload for _, payload in parts), validate=True), raw)


class TerminalDetectionTest(unittest.TestCase):
    def test_direct_and_multiplexed_sessions(self):
        cases = [
            ({"TERM": "xterm-kitty"}, True),
            ({"TERM": "xterm-ghostty"}, True),
            ({"TERM": "xterm-256color", "TERM_PROGRAM": "ghostty"}, True),
            ({"TERM": "xterm-kitty", "TMUX": "socket"}, False),
            ({"TERM": "xterm-ghostty", "STY": "session"}, False),
            ({"TERM": "screen-256color", "TERM_PROGRAM": "ghostty"}, False),
            ({"TERM": "tmux-256color", "KITTY_WINDOW_ID": "1"}, False),
            ({"TERM": "xterm-256color"}, False),
        ]
        for env, expected in cases:
            with self.subTest(env=env), patch.dict(os.environ, env, clear=True):
                self.assertEqual(viewer.supported_terminal(), expected)


class InputTest(unittest.TestCase):
    def test_split_sequences_and_local_detach(self):
        decoder = viewer._Input()
        self.assertEqual(list(decoder.feed(b"a\x1b[", 0)), [viewer._Key(ord("a"))])
        self.assertEqual(list(decoder.feed(b"A\x1b[<2;5", 0.01)), [viewer._Key(0xFF52)])
        events = list(decoder.feed(b";7M\x1dignored", 0.02))
        self.assertEqual(events, [viewer._Mouse(code=2, column=4, row=6, released=False), None])

    def test_escape_unicode_and_bracketed_paste(self):
        decoder = viewer._Input()
        self.assertEqual(list(decoder.feed(b"\x1b", 0)), [])
        self.assertEqual(list(decoder.feed(b"", 0.06)), [viewer._Key(0xFF1B)])
        self.assertEqual(list(decoder.feed(b"\xc3\xa9\x1b[200~not guest input\x1b[20", 0.1)), [])
        self.assertEqual(list(decoder.feed(b"1~\t", 0.11)), [viewer._Key(0xFF09)])

    def test_pointer_masks_and_release_from_letterbox(self):
        client = Mock(width=800, height=400)
        pointer = viewer._Pointer(client)
        rect = viewer._fit(800, 400, 80, 40)

        def mouse(code, column, row, released=False):
            pointer.handle(viewer._Mouse(code=code, column=column, row=row, released=released), rect)

        mouse(0, 0, 9)  # Outside: no press, move, or scroll is sent.
        mouse(35, 0, 9)
        mouse(64, 0, 9)
        mouse(0, 0, 10)
        mouse(2, 79, 29)
        mouse(64, 79, 29)
        mouse(65, 79, 29)
        mouse(2, 80, 29, released=True)  # Release at the last valid position.
        pointer.release()
        self.assertEqual(client.pointer.call_args_list, [
            call(0, 0, 1), call(799, 399, 5),
            call(799, 399, 13), call(799, 399, 5),
            call(799, 399, 21), call(799, 399, 5),
            call(799, 399, 1), call(799, 399, 0),
        ])


class InteractionTest(unittest.TestCase):
    def test_wait_for_frame_then_release_and_remap_on_resize(self):
        frame = SimpleNamespace(width=100, height=100, png=Mock(return_value=b"png"))
        client = Mock(width=100, height=100)
        client.next_frame.side_effect = [frame, None, None]
        screen = Mock(fd=2)
        initial, resized = (20, 11, 200, 220), (22, 11, 220, 220)
        input_reads = [
            b"x\x1b[<0;1;1M",  # Before the first render.
            b"a\x1b[<0;1;1M",
            b"y\x1b[<2;1;1M",  # Invalidate the viewport while resizing.
            b"\x1b[<2;2;1M\x1d",
        ]
        with (
            patch.object(viewer.select, "select", return_value=([1], [], [])),
            patch.object(viewer.os, "read", side_effect=input_reads),
            patch.object(viewer, "_window_size", side_effect=[initial] * 3 + [resized] * 3),
            patch.object(viewer.time, "monotonic", side_effect=range(12)),
        ):
            viewer._interact(client, 1, screen, viewer._Pointer(client), 0.125)

        self.assertEqual(client.key.call_args_list, [call(ord("a"), True), call(ord("a"), False)])
        self.assertEqual(client.pointer.call_args_list, [call(0, 0, 1), call(0, 0, 0), call(0, 0, 4)])
        self.assertEqual(screen.reset.call_args_list, [call(20, 11), call(22, 11)])
        self.assertEqual([args[1].left for args, _ in screen.draw.call_args_list], [0, 1])
        frame.png.assert_called_once_with()

    def test_view_restores_terminal_and_releases_button_on_error(self):
        trace = []
        client = Mock()
        client.pointer.side_effect = lambda x, y, mask: trace.append(mask)
        client.width = client.height = 100
        original = object()

        @contextmanager
        def stream():
            try:
                yield client
            finally:
                trace.append("disconnect")

        def fail(_client, _fd, _screen, pointer, _period):
            rect = viewer._fit(100, 100, 1, 1)
            pointer.handle(viewer._Mouse(code=0, column=0, row=0, released=False), rect)
            raise OSError("stream failed")

        stdin = Mock(isatty=Mock(return_value=True), fileno=Mock(return_value=1))
        stdout = Mock(isatty=Mock(return_value=True), fileno=Mock(return_value=2))
        with (
            patch.object(viewer, "sys", SimpleNamespace(stdin=stdin, stdout=stdout)),
            patch.object(viewer, "supported_terminal", return_value=True),
            patch.object(viewer, "_interact", side_effect=fail),
            patch.object(viewer, "_write", side_effect=lambda fd, data: trace.append(data)),
            patch.object(viewer, "_Screen", wraps=viewer._Screen),
            patch.object(viewer.secrets, "randbelow", return_value=41),
            patch.object(viewer.tty, "setraw") as setraw,
            patch.object(viewer.termios, "tcgetattr", return_value=original),
            patch.object(viewer.termios, "tcsetattr", side_effect=lambda *args: trace.append(args)),
        ):
            with self.assertRaisesRegex(OSError, "stream failed"):
                viewer.view(SimpleNamespace(stream=stream))
            setraw.assert_called_once_with(1, viewer.termios.TCSANOW)

        self.assertEqual(len(trace), 7)
        self.assertIn(b"\x1b[?1049h", trace[0])
        self.assertIn(b"\x1b[?1003h", trace[0])
        self.assertEqual(trace[1], 1)
        self.assertIn(b"a=d,d=I,i=42", trace[2])
        self.assertIn(b"a=d,d=I,i=43", trace[2])
        for sequence in (b"\x1b[?1003l", b"\x1b[?1006l", b"\x1b[?1049l", b"\x1b[?25h"):
            self.assertIn(sequence, trace[3])
        self.assertEqual(trace[4:], [(1, viewer.termios.TCSAFLUSH, original), 0, "disconnect"])


if __name__ == "__main__":
    unittest.main()
