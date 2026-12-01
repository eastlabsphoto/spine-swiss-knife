import json
import os
import subprocess
import sys
import tempfile
import unittest

from PIL import Image

from spine_swiss_knife import api, mcp_server
from spine_swiss_knife.size_core import (
    analyze_sizes, suggested_percent, triangle_axis_scales,
)


def skel(bones=None, slots=None, atts=None, animations=None, **extra):
    d = {
        "skeleton": {"spine": "4.2.40"},
        "bones": bones or [{"name": "root"}, {"name": "b", "parent": "root"}],
        "slots": slots or [{"name": "s", "bone": "b", "attachment": "img"}],
        "skins": [{"name": "default", "attachments": {"s": atts or {
            "img": {"width": 100, "height": 50}}}}],
        "animations": animations or {},
    }
    d.update(extra)
    return d


def row(res, key):
    return next(r for r in res["images"] if r["image"] == key)


class GeometryTests(unittest.TestCase):
    def test_triangle_identity_and_scaled(self):
        p = ((0, 0), (10, 0), (0, 10))
        self.assertEqual(triangle_axis_scales(*p, *p), (1.0, 1.0))
        w = ((0, 0), (5, 0), (0, 20))
        sx, sy = triangle_axis_scales(*p, *w)
        self.assertAlmostEqual(sx, 0.5)
        self.assertAlmostEqual(sy, 2.0)

    def test_degenerate_triangle(self):
        p = ((0, 0), (1, 1), (2, 2))
        self.assertIsNone(triangle_axis_scales(*p, *p))

    def test_suggested_percent(self):
        self.assertEqual(suggested_percent(0.5, 0.05, 5, 10), 55)
        self.assertEqual(suggested_percent(0.5, 0.0, 5, 10), 50)
        self.assertEqual(suggested_percent(0.01, 0.05, 5, 10), 10)
        self.assertEqual(suggested_percent(3.0, 0.05, 5, 10), 100)


class AnalyzeTests(unittest.TestCase):
    def test_setup_pose_bone_scale(self):
        d = skel(bones=[{"name": "root"},
                        {"name": "b", "parent": "root", "scaleX": 0.5, "scaleY": 0.5}])
        r = row(analyze_sizes(d), "img")
        self.assertAlmostEqual(r["scale"], 0.5)
        self.assertEqual(r["percent"], 53)
        self.assertEqual((r["new_w"], r["new_h"]), (53, 26))
        self.assertEqual(row(analyze_sizes(d, step=5), "img")["percent"], 55)

    def test_parent_scale_and_attachment_scale(self):
        d = skel(bones=[{"name": "root", "scaleX": 0.5, "scaleY": 0.5},
                        {"name": "b", "parent": "root"}],
                 atts={"img": {"width": 100, "height": 50,
                               "scaleX": 0.5, "scaleY": 0.5}})
        self.assertAlmostEqual(row(analyze_sizes(d), "img")["scale"], 0.25)

    def test_animation_peak_is_found(self):
        d = skel(bones=[{"name": "root"},
                        {"name": "b", "parent": "root", "scaleX": 0.25, "scaleY": 0.25}],
                 animations={"grow": {"bones": {"b": {"scale": [
                     {"time": 0}, {"time": 1, "x": 3, "y": 3}]}}}})
        r = row(analyze_sizes(d, fps=10), "img")
        self.assertAlmostEqual(r["scale"], 0.75, places=4)
        self.assertEqual(r["where"]["animation"], "grow")
        self.assertAlmostEqual(r["where"]["time"], 1.0)
        self.assertAlmostEqual(r["per_animation"]["(setup)"], 0.25)

    def test_region_rotation_maps_axes(self):
        # Image rotated 90 deg on a bone squashed along x: the image's x axis
        # lies along the bone's y axis.
        d = skel(bones=[{"name": "root"},
                        {"name": "b", "parent": "root", "scaleX": 0.5}],
                 atts={"img": {"width": 100, "height": 50, "rotation": 90}})
        r = row(analyze_sizes(d), "img")
        self.assertAlmostEqual(r["scale_x"], 1.0)
        self.assertAlmostEqual(r["scale_y"], 0.5)

    def test_mesh_scale(self):
        mesh = {"type": "mesh", "width": 100, "height": 100,
                "uvs": [0, 0, 1, 0, 1, 1, 0, 1],
                "triangles": [0, 1, 2, 0, 2, 3],
                "vertices": [0, 0, 25, 0, 25, -25, 0, -25]}
        d = skel(atts={"img": mesh})
        self.assertAlmostEqual(row(analyze_sizes(d), "img")["scale"], 0.25)

    def test_mesh_typical_stretch_ignores_outlier(self):
        # 4x1 strip of quads; the last column is stretched 10x along x.
        xs = [0, 6.25, 12.5, 18.75, 81.25]
        uvs, verts = [], []
        for col, x in enumerate(xs):
            for row_ in (0, 1):
                uvs += [col / 4, row_]
                verts += [x, -row_ * 25]
        tris = []
        for c in range(4):
            a, b, cc, dd = 2 * c, 2 * c + 1, 2 * c + 2, 2 * c + 3
            tris += [a, cc, dd, a, dd, b]
        mesh = {"type": "mesh", "width": 100, "height": 100,
                "uvs": uvs, "triangles": tris, "vertices": verts}
        d = skel(atts={"img": mesh})
        typical = row(analyze_sizes(d), "img")["scale"]
        worst = row(analyze_sizes(d, mesh_percentile=100), "img")["scale"]
        self.assertAlmostEqual(typical, 0.25)
        self.assertAlmostEqual(worst, 2.5)

    def test_mesh_weights_by_painted_pixels(self):
        from spine_swiss_knife.size_core import painted_triangle_weights
        import numpy as np
        mask = np.zeros((10, 10), bool)
        mask[:, :5] = True            # only the left half is painted
        pix = [(0, 0), (5, 0), (5, 10), (0, 10), (10, 0), (10, 10)]
        w = painted_triangle_weights(pix, [0, 1, 2, 0, 2, 3, 1, 4, 5, 1, 5, 2], mask)
        self.assertGreater(w[0] + w[1], 40)
        self.assertEqual(w[2] + w[3], 0)

    def test_hidden_attachment_measured_at_setup(self):
        d = skel(bones=[{"name": "root"},
                        {"name": "b", "parent": "root", "scaleX": 0.5, "scaleY": 0.5}],
                 slots=[{"name": "s", "bone": "b"}])
        r = row(analyze_sizes(d), "img")
        self.assertFalse(r["visible"])
        self.assertTrue(r["hidden_at_setup"])
        self.assertAlmostEqual(r["scale"], 0.5)
        self.assertEqual(r["percent"], 53)

    def test_invisible_slot_is_skipped(self):
        d = skel(slots=[{"name": "s", "bone": "b", "attachment": "img",
                         "color": "ffffff00"}])
        r = row(analyze_sizes(d), "img")
        self.assertFalse(r["visible"])
        self.assertTrue(r["hidden_at_setup"])  # still sized at the setup pose
        r = row(analyze_sizes(d, skip_invisible=False), "img")
        self.assertTrue(r["visible"])

    def test_attachment_shown_only_by_animation(self):
        d = skel(slots=[{"name": "s", "bone": "b"}],
                 animations={"show": {"slots": {"s": {"attachment": [
                     {"time": 0, "name": "img"}]}}}})
        r = row(analyze_sizes(d), "img")
        self.assertTrue(r["visible"])
        self.assertEqual(r["where"]["animation"], "show")

    def test_skeleton_scale(self):
        self.assertAlmostEqual(
            row(analyze_sizes(skel(), skeleton_scale=0.5), "img")["scale"], 0.5)

    def test_unsupported_constraints_warn(self):
        d = skel(transform=[{"name": "tc", "bones": ["b"], "target": "root"}])
        self.assertTrue(any("transform constraints" in w
                            for w in analyze_sizes(d, backend="python")["warnings"]))

    def test_skin_attachment(self):
        d = skel()
        d["slots"] = [{"name": "s", "bone": "b", "attachment": "img"}]
        d["skins"] = [{"name": "default", "attachments": {}},
                      {"name": "red", "attachments": {"s": {"img": {
                          "path": "red/img", "width": 10, "height": 10}}}}]
        res = analyze_sizes(d)
        self.assertEqual(res["settings"]["skins"], ["red"])
        self.assertTrue(row(res, "red/img")["visible"])


class ApplyTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = self.tmp.name
        self.images = os.path.join(root, "images")
        os.makedirs(os.path.join(self.images, "sub"))
        Image.new("RGBA", (100, 50)).save(os.path.join(self.images, "sub", "img.png"))
        Image.new("RGBA", (40, 40)).save(os.path.join(self.images, "full.png"))
        self.json = os.path.join(root, "sk.json")
        d = skel(bones=[{"name": "root"},
                        {"name": "b", "parent": "root", "scaleX": 0.5, "scaleY": 0.5},
                        {"name": "c", "parent": "root"}],
                 slots=[{"name": "s", "bone": "b", "attachment": "img"},
                        {"name": "t", "bone": "c", "attachment": "full"}])
        d["skins"][0]["attachments"] = {
            "s": {"img": {"path": "sub/img", "width": 100, "height": 50}},
            "t": {"full": {"width": 40, "height": 40}}}
        with open(self.json, "w") as f:
            json.dump(d, f)

    def tearDown(self):
        self.tmp.cleanup()

    def test_dry_run_changes_nothing(self):
        r = api.analyze_sizes(self.json, self.images)
        self.assertFalse(r["applied"])
        self.assertEqual(r["summary"]["to_downscale"], 1)
        with Image.open(os.path.join(self.images, "sub", "img.png")) as img:
            self.assertEqual(img.size, (100, 50))

    def test_apply_resizes_and_compensates(self):
        r = api.analyze_sizes(self.json, self.images, apply=True)
        self.assertTrue(r["applied"])
        self.assertEqual(r["resized"], 1)
        self.assertEqual(r["new_validation_errors"], [])
        with Image.open(os.path.join(self.images, "sub", "img.png")) as img:
            self.assertEqual(img.size, (53, 26))
        self.assertTrue(os.path.isfile(
            os.path.join(self.images, "_ORIGINALS", "sub", "img.png")))
        with open(self.json) as f:
            att = json.load(f)["skins"][0]["attachments"]["s"]["img"]
        self.assertEqual(att["width"], 53)
        self.assertAlmostEqual(att["width"] * att["scaleX"], 100, places=3)
        # untouched image stays
        with Image.open(os.path.join(self.images, "full.png")) as img:
            self.assertEqual(img.size, (40, 40))
        # no temp files left behind
        self.assertFalse([f for f in os.listdir(os.path.join(self.images, "sub"))
                          if "ssk-size-tmp" in f])
        # running again: already right-sized
        again = api.analyze_sizes(self.json, self.images)
        self.assertEqual(again["summary"]["to_downscale"], 0)

    def test_apply_needs_images_dir(self):
        with self.assertRaises(api.SpineError):
            api.analyze_sizes(self.json, apply=True)

    def test_mcp_lists_tool(self):
        r = mcp_server.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
        names = [t["name"] for t in r["result"]["tools"]]
        self.assertIn("analyze_sizes", names)


class HeadlessImportTests(unittest.TestCase):
    def test_size_core_imports_without_qt(self):
        code = ("import sys; sys.modules['PySide6'] = None; "
                "import spine_swiss_knife.size_core, spine_swiss_knife.api")
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        subprocess.run([sys.executable, "-c", code], check=True, cwd=root)


if __name__ == "__main__":
    unittest.main()
