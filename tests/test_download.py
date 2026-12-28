import hashlib
import io
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch
from urllib.error import HTTPError

from terminal_linux import bootstrap
from terminal_linux.common import TerminalLinuxError


def reply(body, *, status=200, length=None, span=None):
    response = io.BytesIO(body)
    response.status = status
    response.headers = {"Content-Length": str(len(body) if length is None else length)}
    if span is not None:
        response.headers["Content-Range"] = span
    return response


class DownloadTest(unittest.TestCase):
    url = bootstrap.BASE + "test.qcow2"
    payload = b"prefix and the rest of the image"
    offset = len(b"prefix")

    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.digest = hashlib.sha512(self.payload).hexdigest()
        self.cache = self.root / "cache"
        self.partial = self.cache / f".debian-{self.digest}.part"
        self.image = self.cache / bootstrap.IMAGE
        self.report = Mock()
        self.client = Mock()
        self.enterContext(patch.object(bootstrap.urllib.request, "build_opener", return_value=self.client))
        self.enterContext(patch.object(bootstrap, "release_source", return_value=(self.url, self.digest)))
        self.enterContext(patch.object(bootstrap.time, "sleep"))

    def seed_partial(self, data):
        self.cache.mkdir(mode=0o700)
        self.partial.write_bytes(data)

    def ranged_reply(self, start):
        total = len(self.payload)
        return reply(self.payload[start:], status=206, span=f"bytes {start}-{total - 1}/{total}")

    def short_reply(self):
        return reply(self.payload[:self.offset], length=len(self.payload))

    def ranges(self):
        return [args[0].get_header("Range") for args, _ in self.client.open.call_args_list]

    def assert_image_published(self):
        self.assertEqual(self.image.read_bytes(), self.payload)
        self.assertEqual(self.image.with_suffix(".qcow2.sha512").read_text().strip(), self.digest)
        self.assertFalse(self.partial.exists())

    def test_retries_a_short_response_from_the_bytes_already_written(self):
        self.client.open.side_effect = [self.short_reply(), self.ranged_reply(self.offset)]
        self.assertEqual(bootstrap.official_image(self.root, self.report), self.image)
        self.assertEqual(self.ranges(), [None, f"bytes={self.offset}-"])
        self.assert_image_published()

    def test_exhausted_transfer_preserves_the_partial_for_the_next_run(self):
        self.client.open.side_effect = [self.short_reply(), self.ranged_reply(self.offset)]
        with patch.object(bootstrap, "DOWNLOAD_ATTEMPTS", 1):
            with self.assertRaisesRegex(TerminalLinuxError, "Run up again"):
                bootstrap.official_image(self.root, self.report)
        self.assertFalse(self.image.exists())
        self.assertEqual(self.partial.read_bytes(), self.payload[:self.offset])

        self.assertEqual(bootstrap.official_image(self.root, self.report), self.image)
        self.assertEqual(self.ranges(), [None, f"bytes={self.offset}-"])
        self.assert_image_published()

    def test_full_response_replaces_partial_instead_of_appending(self):
        self.seed_partial(b"wrong!")
        self.client.open.return_value = reply(self.payload)
        self.assertEqual(bootstrap.official_image(self.root, self.report), self.image)
        self.assertEqual(self.ranges(), [f"bytes={self.offset}-"])
        self.assert_image_published()

    def test_wrong_range_does_not_touch_the_partial(self):
        self.seed_partial(self.payload[:self.offset])
        self.client.open.return_value = self.ranged_reply(self.offset - 1)
        with self.assertRaisesRegex(TerminalLinuxError, "unexpected range"):
            bootstrap.official_image(self.root, self.report)
        self.assertFalse(self.image.exists())
        self.assertEqual(self.partial.read_bytes(), self.payload[:self.offset])

    def test_range_not_satisfiable_does_not_publish_a_bad_full_length_file(self):
        self.seed_partial(bytes(len(self.payload)))
        self.client.open.side_effect = HTTPError(
            self.url, 416, "Range Not Satisfiable", {"Content-Range": f"bytes */{len(self.payload)}"}, io.BytesIO()
        )
        with self.assertRaisesRegex(TerminalLinuxError, "SHA-512 did not match"):
            bootstrap.official_image(self.root, self.report)
        self.assertFalse(self.image.exists())
        self.assertFalse(self.partial.exists())
