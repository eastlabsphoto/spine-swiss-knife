"""Offscreen test of the Size Analyzer tab (analyze -> apply)."""

import json
import os
import tempfile
import unittest
from unittest import mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

try:
    from PySide6.QtCore import Qt
    from PySide6.QtWidgets import QApplication, QMessageBox, QTabWidget
    from PIL import Image
    HAVE_QT = True
except ImportError:  # pragma: no cover
    HAVE_QT = False


@unittest.skipUnless(HAVE_QT, "PySide6 not installed")
class SizeAnalyzerTabTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.qapp = QApplication.instance() or QApplication([])

    def setUp(self):
        from spine_swiss_knife.size_analyzer import SizeAnalyzerTab
        self.tmp = tempfile.TemporaryDirectory()
        root = self.tmp.name
        self.images = os.path.join(root, "images")
        os.makedirs(self.images)
        Image.new("RGBA", (200, 100)).save(os.path.join(self.images, "a.png"))
        Image.new("RGBA", (10, 10)).save(os.path.join(self.images, "b.png"))
        self.json = os.path.join(root, "sk.json")
        with open(self.json, "w") as f:
            json.dump({
                "skeleton": {"spine": "4.2.40"},
                "bones": [{"name": "root"},
                          {"name": "small", "parent": "root", "scaleX": 0.3, "scaleY": 0.3}],
                "slots": [{"name": "s", "bone": "small", "attachment": "a"},
                          {"name": "t", "bone": "root", "attachment": "b"}],
                "skins": [{"name": "default", "attachments": {
                    "s": {"a": {"width": 200, "height": 100}},
                    "t": {"b": {"width": 10, "height": 10}}}}],
                "animations": {"idle": {}},
            }, f)
        cfg = {"json": self.json, "images": self.images}
        self.modified = []
        self.tabs = QTabWidget()
        self.tab = SizeAnalyzerTab(self.tabs, cfg.get,
                                   on_modified=lambda: self.modified.append(1))

    def tearDown(self):
        self.tmp.cleanup()

    def test_analyze_and_apply(self):
        fail = mock.Mock(side_effect=AssertionError("unexpected dialog"))
        with mock.patch.object(QMessageBox, "critical", fail):
            self.tab._analyze()
        tree = self.tab._tree
        self.assertEqual(tree.topLevelItemCount(), 2)
        top = tree.topLevelItem(0)  # sorted by suggested % ascending
        self.assertEqual(top.text(0), "a")
        self.assertEqual(top.checkState(0), Qt.Checked)
        self.assertEqual(top.text(3), "32 %")
        self.assertEqual(tree.topLevelItem(1).checkState(0), Qt.Unchecked)
        self.assertTrue(self.tab._apply_btn.isEnabled())

        with mock.patch.object(QMessageBox, "question", return_value=QMessageBox.Yes), \
                mock.patch.object(QMessageBox, "information"), \
                mock.patch.object(QMessageBox, "critical", fail):
            self.tab._apply()
        with Image.open(os.path.join(self.images, "a.png")) as img:
            self.assertEqual(img.size, (64, 32))
        with Image.open(os.path.join(self.images, "b.png")) as img:
            self.assertEqual(img.size, (10, 10))
        self.assertEqual(self.modified, [1])

    def test_unchecked_rows_are_not_applied(self):
        self.tab._analyze()
        self.tab._set_all(Qt.Unchecked)
        self.assertFalse(self.tab._apply_btn.isEnabled())


if __name__ == "__main__":
    unittest.main()
