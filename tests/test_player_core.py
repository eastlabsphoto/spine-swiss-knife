"""Official Spine Web Player page (player_core)."""

import json
import os
import tempfile
import unittest
import urllib.request

from PIL import Image

from spine_swiss_knife import player_core, spine_runtime
from spine_swiss_knife.atlas_parser import parse_atlas


def make_project(root, version="4.2.40"):
    images = os.path.join(root, "images")
    os.makedirs(os.path.join(images, "sub"))
    Image.new("RGBA", (40, 20), (255, 0, 0, 255)).save(os.path.join(images, "sub", "a.png"))
    skel = {"skeleton": {"spine": version}, "bones": [{"name": "root"}],
            "slots": [{"name": "s", "bone": "root", "attachment": "sub/a"}],
            "skins": [{"name": "default", "attachments": {"s": {"sub/a": {"width": 40, "height": 20}}}}],
            "animations": {"idle": {}}}
    path = os.path.join(root, "sk.json")
    with open(path, "w") as f:
        json.dump(skel, f)
    return path, images


class GeneratedAtlasTests(unittest.TestCase):
    def test_one_page_per_image(self):
        with tempfile.TemporaryDirectory() as d:
            _p, images = make_project(d)
            out = player_core.Path(d) / "out"
            atlas = player_core.generate_atlas(images, out)
            self.assertTrue((out / "images" / "sub" / "a.png").is_file())
            self.assertIn("sub/a", parse_atlas(str(atlas)))
            self.assertEqual(player_core._atlas_pages(str(atlas)), ["images/sub/a.png"])

    def test_pma_flag(self):
        with tempfile.TemporaryDirectory() as d:
            a = os.path.join(d, "x.atlas")
            with open(a, "w") as f:
                f.write("x.png\nsize:4,4\npma:true\n")
            self.assertTrue(player_core._atlas_pma(a))


_ST = spine_runtime.status()


@unittest.skipUnless(_ST["ok"] and spine_runtime.player_files("4.2")[0] is not None,
                     "Spine 4.2 player not installed")
class PlayerPageTests(unittest.TestCase):
    def test_page_is_served_and_atlas_loads_in_runtime(self):
        with tempfile.TemporaryDirectory() as d:
            path, images = make_project(d)
            out = player_core.prepare_player(path, None, images, out_dir=os.path.join(d, "page"))
            html = (out / "index.html").read_text()
            self.assertIn('"jsonUrl": "skeleton.json"', html)
            self.assertIn('"animation": "idle"', html)
            for name in ("spine-player.js", "spine-player.css", "skeleton.json", "skeleton.atlas"):
                self.assertTrue((out / name).is_file(), name)
            self.assertTrue(spine_runtime.load_check(str(out / "skeleton.json"),
                                                     str(out / "skeleton.atlas"))["ok"])
            url = player_core.serve(out)
            with urllib.request.urlopen(url) as resp:
                self.assertEqual(resp.status, 200)

    def test_unsupported_version(self):
        with tempfile.TemporaryDirectory() as d:
            path, images = make_project(d, version="3.6.53")
            with self.assertRaises(player_core.PlayerUnavailable):
                player_core.prepare_player(path, None, images)


if __name__ == "__main__":
    unittest.main()
