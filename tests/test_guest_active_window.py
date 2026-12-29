from array import array
from pathlib import Path
import runpy
from types import ModuleType, SimpleNamespace
import unittest
from unittest.mock import Mock, patch


AGENT = Path(__file__).resolve().parents[1] / "guest" / "desktop-agent.py"
query_active_window = runpy.run_path(str(AGENT))["query_active_window"]


class ActiveWindowPropertyTests(unittest.TestCase):
    def query(self, window_ids):
        root = Mock(id=1)

        def get_property(atom, kind, offset, length):
            end = offset + length
            return SimpleNamespace(format=32, property_type=kind,
                                   bytes_after=max(0, len(window_ids) - end) * 4,
                                   value=array("I", window_ids[offset:end]))

        root.get_property.side_effect = get_property
        window = Mock()
        window.get_attributes.return_value = SimpleNamespace(map_state=2)
        window.get_property.return_value = None
        window.query_tree.return_value = SimpleNamespace(parent=root)
        window.get_geometry.return_value = SimpleNamespace(
            x=5, y=7, width=200, height=100, border_width=1)

        connection = Mock()
        connection.screen.return_value = SimpleNamespace(root=root)
        connection.intern_atom.side_effect = [40, 41, 42]
        connection.create_resource_object.return_value = window
        xlib = ModuleType("Xlib")
        xlib.display = SimpleNamespace(Display=lambda: connection)
        xlib.X = SimpleNamespace(IsViewable=2)
        xlib.Xatom = SimpleNamespace(WINDOW=33, WM_NAME=39, STRING=31)
        xlib.error = SimpleNamespace(BadWindow=RuntimeError, BadDrawable=RuntimeError)
        with patch.dict("sys.modules", {"Xlib": xlib}):
            return query_active_window()

    def test_reads_standard_and_xfwm_padded_active_window(self):
        for values in ([23], [23, 0]):
            with self.subTest(values=values):
                self.assertEqual(self.query(values), {
                    "id": 23, "title": None,
                    "bounds": {"x": 5, "y": 7, "width": 202, "height": 102},
                })

    def test_padded_none_does_not_report_a_window(self):
        self.assertIsNone(self.query([0, 0]))

    def test_rejects_extra_ids_and_unread_property_data(self):
        for values in ([23, 24], [23, 0, 0]):
            with self.subTest(values=values):
                with self.assertRaisesRegex(ValueError, "invalid active window property"):
                    self.query(values)
