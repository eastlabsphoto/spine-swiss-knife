"""Official Spine Runtimes (Node + spine-ts 3.6 – 4.2): sizes, visual check,
load check, bounds, .skel.

The integration tests run only when the runtimes are installed
(``api.setup_spine_runtime()`` or ``SSK_RUNTIME_DIR`` pointing at an
installed runtime folder).
"""

import copy
import json
import os
import tempfile
import unittest
from unittest import mock

from spine_swiss_knife import api, spine_runtime
from spine_swiss_knife.size_core import analyze_sizes
from spine_swiss_knife.verify_core import compare

FIXTURES = os.path.join(os.path.dirname(os.path.abspath(__file__)), "fixtures")


def skel(version="4.2.40", **kw):
    atts = {"s": {"img": {"width": 100, "height": 50}}}
    list_skins = not version.startswith(("3.6", "3.7"))
    d = {
        "skeleton": {"spine": version},
        "bones": [{"name": "root"}, {"name": "b", "parent": "root"}],
        "slots": [{"name": "s", "bone": "b", "attachment": "img"}],
        "skins": [{"name": "default", "attachments": atts}] if list_skins else {"default": atts},
        "animations": {},
    }
    d.update(kw)
    return d


def _dump(data, path):
    with open(path, "w") as f:
        json.dump(data, f)


def _write(path, text):
    with open(path, "w") as f:
        f.write(text)


def _read(path):
    with open(path) as f:
        return f.read()


def row(res, key):
    return next(r for r in res["images"] if r["image"] == key)


def _skel_bytes_4x(version: str) -> bytes:
    s = version.encode()
    return b"\x01" * 8 + bytes([len(s) + 1]) + s + b"\x00" * 16


def _skel_bytes_3x(version: str) -> bytes:
    h = b"abcdefgh"
    s = version.encode()
    return bytes([len(h) + 1]) + h + bytes([len(s) + 1]) + s + b"\x00" * 16


class VersionTests(unittest.TestCase):
    def test_version_key(self):
        self.assertEqual(spine_runtime.version_key("4.2.43"), "4.2")
        self.assertEqual(spine_runtime.version_key("3.6.53"), "3.6")
        self.assertIsNone(spine_runtime.version_key("3.5.51"))
        self.assertIsNone(spine_runtime.version_key("4.3.01"))
        self.assertIsNone(spine_runtime.version_key(""))

    def test_supports(self):
        for v in ("3.6.53", "3.7.94", "3.8.99", "4.0.64", "4.1.24", "4.2.40"):
            self.assertTrue(spine_runtime.supports(skel(v)), v)
        self.assertFalse(spine_runtime.supports(skel("4.3.10")))

    def test_skel_version_sniffing(self):
        with tempfile.TemporaryDirectory() as d:
            for name, data, want in (("a.skel", _skel_bytes_4x("4.2.43"), "4.2.43"),
                                     ("b.skel", _skel_bytes_3x("3.8.99"), "3.8.99")):
                p = os.path.join(d, name)
                with open(p, "wb") as f:
                    f.write(data)
                self.assertEqual(spine_runtime.skel_version(p), want)
        self.assertEqual(spine_runtime.skel_version(os.path.join(FIXTURES, "scale_4.2.skel")), "4.2.43")
        self.assertEqual(spine_runtime.skel_version(os.path.join(FIXTURES, "scale_3.8.skel")), "3.8.99")

    def test_binary_needs_38_plus(self):
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "old.skel")
            with open(p, "wb") as f:
                f.write(_skel_bytes_3x("3.7.94"))
            self.assertFalse(spine_runtime.supports(p))


class BackendSelectionTests(unittest.TestCase):
    NO_RUNTIME = {"ok": False, "node": None, "versions": [], "spine_core": None,
                  "runtime_dir": "/x", "reason": "Node.js was not found, install it from nodejs.org"}

    def test_auto_falls_back_to_python(self):
        with mock.patch.object(spine_runtime, "status", return_value=self.NO_RUNTIME):
            res = analyze_sizes(skel(transform=[{"name": "tc", "bones": ["b"],
                                                 "target": "root"}]))
            self.assertEqual(res["settings"]["backend"], "python")
            self.assertTrue(any("Node.js was not found" in w for w in res["warnings"]))
            with self.assertRaises(ValueError):
                analyze_sizes(skel(), backend="runtime")

    def test_visual_check_skipped_without_runtime(self):
        with mock.patch.object(spine_runtime, "status", return_value=self.NO_RUNTIME):
            self.assertIsNone(api.visual_check("/a.json", "/b.json"))

    def test_bad_backend_name(self):
        with self.assertRaises(ValueError):
            analyze_sizes(skel(), backend="nope")

    def test_install_runs_npm_and_verified_downloads(self):
        with tempfile.TemporaryDirectory() as d, \
                mock.patch.dict(os.environ, {"SSK_RUNTIME_DIR": d}), \
                mock.patch.object(spine_runtime, "find_npm", return_value="npm"), \
                mock.patch.object(spine_runtime, "_download") as download, \
                mock.patch.object(spine_runtime.subprocess, "run") as run:
            run.return_value = mock.Mock(returncode=0, stdout="", stderr="")
            spine_runtime.install_runtime()
            args, kwargs = run.call_args
            self.assertEqual(args[0][:2], ["npm", "install"])
            self.assertEqual(kwargs["cwd"], d)
            with open(os.path.join(d, "package.json")) as f:
                pkg = json.load(f)["dependencies"]
            for v, npm_ver in spine_runtime.NPM_VERSIONS.items():
                key = v.replace(".", "")
                self.assertEqual(pkg["spine-core-" + key],
                                 "npm:@esotericsoftware/spine-core@" + npm_ver)
            urls = [c.args[0] for c in download.call_args_list]
            self.assertEqual(len(urls), 7)  # 3.6 core, 3.7/3.8 core+player+css
            self.assertTrue(all(u.startswith("https://raw.githubusercontent.com/"
                                             "EsotericSoftware/spine-runtimes/") for u in urls))
            self.assertTrue(all(len(c.args[1]) == 64 for c in download.call_args_list))

    def test_checksum_mismatch_is_refused(self):
        class Resp:
            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def read(self):
                return b"tampered"

        with tempfile.TemporaryDirectory() as d, \
                mock.patch.object(spine_runtime.urllib.request, "urlopen", return_value=Resp()):
            dest = spine_runtime.Path(d) / "x.js"
            with self.assertRaises(spine_runtime.RuntimeUnavailable):
                spine_runtime._download("https://example.invalid/x.js", "0" * 64, dest)
            self.assertFalse(dest.exists())


_ST = spine_runtime.status()


def needs(version):
    return unittest.skipUnless(_ST["ok"] and version in _ST["versions"],
                               "Spine %s runtime not installed" % version)


@unittest.skipUnless(_ST["ok"], "Spine runtimes not installed")
class RuntimeSizeTests(unittest.TestCase):
    def test_every_version_matches_python(self):
        for v in ("3.6.53", "3.7.94", "3.8.99", "4.0.64", "4.1.24", "4.2.40"):
            if spine_runtime.version_key(v) not in _ST["versions"]:
                continue
            with self.subTest(version=v):
                d = skel(v, bones=[{"name": "root"},
                                   {"name": "b", "parent": "root", "scaleX": 0.5,
                                    "scaleY": 0.25, "rotation": 30}],
                         animations={"grow": {"bones": {"b": {"scale": [
                             {"time": 0, "x": 1, "y": 1}, {"time": 1, "x": 3, "y": 3}]}}}})
                rt = analyze_sizes(d, backend="runtime", fps=30)
                py = analyze_sizes(d, backend="python", fps=30)
                self.assertEqual(rt["settings"]["backend"], "runtime")
                self.assertAlmostEqual(row(rt, "img")["scale"], 1.5, places=3)
                self.assertAlmostEqual(row(rt, "img")["scale"], row(py, "img")["scale"], places=3)

    @needs("4.2")
    def test_transform_constraint_is_simulated(self):
        d = skel(bones=[{"name": "root"}, {"name": "b", "parent": "root"},
                        {"name": "t", "parent": "root", "scaleX": 2, "scaleY": 2}],
                 transform=[{"name": "tc", "bones": ["b"], "target": "t",
                             "mixRotate": 0, "mixX": 0, "mixY": 0,
                             "mixScaleX": 1, "mixScaleY": 1, "mixShearY": 0}])
        rt = analyze_sizes(d, backend="runtime")
        py = analyze_sizes(d, backend="python")
        self.assertAlmostEqual(row(rt, "img")["scale"], 2.0, places=3)
        self.assertAlmostEqual(row(py, "img")["scale"], 1.0, places=3)
        self.assertFalse(any("transform constraints" in w for w in rt["warnings"]))

    @needs("4.2")
    def test_mesh_and_hidden_attachment(self):
        mesh = {"type": "mesh", "width": 100, "height": 100,
                "uvs": [0, 0, 1, 0, 1, 1, 0, 1], "triangles": [0, 1, 2, 0, 2, 3],
                "vertices": [0, 0, 25, 0, 25, -25, 0, -25]}
        d = skel(slots=[{"name": "s", "bone": "b", "attachment": "m"},
                        {"name": "h", "bone": "b"}])
        d["skins"][0]["attachments"] = {"s": {"m": mesh},
                                        "h": {"hid": {"width": 10, "height": 10,
                                                      "scaleX": 0.5, "scaleY": 0.5}}}
        res = analyze_sizes(d, backend="runtime")
        self.assertAlmostEqual(row(res, "m")["scale"], 0.25, places=3)
        h = row(res, "hid")
        self.assertTrue(h["hidden_at_setup"])
        self.assertAlmostEqual(h["scale"], 0.5, places=3)

    @needs("4.2")
    def test_sequence_frames(self):
        d = skel()
        d["skins"][0]["attachments"]["s"]["img"] = {
            "width": 100, "height": 50, "path": "fx",
            "sequence": {"count": 3, "start": 1, "digits": 2}}
        res = analyze_sizes(d, backend="runtime")
        self.assertEqual(sorted(r["image"] for r in res["images"]), ["fx01", "fx02", "fx03"])

    def test_binary_skel(self):
        for name in ("scale_4.2.skel", "scale_3.8.skel"):
            p = os.path.join(FIXTURES, name)
            if spine_runtime.version_key(spine_runtime.skel_version(p)) not in _ST["versions"]:
                continue
            with self.subTest(skel=name):
                res = api.analyze_sizes(p)
                self.assertEqual(res["settings"]["backend"], "runtime")
                img = next(r for r in res["images"] if r["image"] == "img")
                self.assertAlmostEqual(img["scale"], 1.5, places=3)
                info = api.skeleton_info(p)
                self.assertEqual(info["bones"], 2)
                self.assertEqual([a["name"] for a in info["animations"]], ["grow"])
                with self.assertRaises(api.SpineError):
                    api.analyze_sizes(p, images_dir=FIXTURES, apply=True)


@unittest.skipUnless(_ST["ok"], "Spine runtimes not installed")
class VerifyTests(unittest.TestCase):
    def base(self, version="4.2.40"):
        field = "angle" if version.startswith("3.") else "value"
        return skel(version, bones=[{"name": "root"}, {"name": "b", "parent": "root"},
                                    {"name": "dead", "parent": "root"}],
                    animations={"move": {"bones": {"b": {"rotate": [
                        {"time": 0, field: 0}, {"time": 1, field: 90}]}}}})

    def test_identical_after_harmless_change(self):
        for v in ("3.6.53", "3.8.99", "4.2.40"):
            if spine_runtime.version_key(v) not in _ST["versions"]:
                continue
            with self.subTest(version=v):
                a = self.base(v)
                b = copy.deepcopy(a)
                b["bones"] = [x for x in b["bones"] if x["name"] != "dead"]
                b["slots"][0]["name"] = "renamed"
                skins = b["skins"]
                atts = skins[0]["attachments"] if isinstance(skins, list) else skins["default"]
                atts["renamed"] = atts.pop("s")
                r = compare(a, b)
                self.assertTrue(r["identical"], r["differences"][:3])
                self.assertGreater(r["frames"], 10)

    @needs("4.2")
    def test_detects_changes(self):
        a = self.base()
        b = copy.deepcopy(a)
        b["animations"]["move"]["bones"]["b"]["rotate"][1]["value"] = 80
        r = compare(a, b)
        self.assertFalse(r["visually_identical"])
        self.assertIn("vertices", r["counts"])
        c = copy.deepcopy(a)
        c["slots"][0]["color"] = "ff000080"
        self.assertIn("color", compare(a, c)["counts"])
        d = copy.deepcopy(a)
        d["animations"]["move"]["bones"]["b"]["rotate"].append({"time": 2, "value": 90})
        self.assertIn("duration", compare(a, d)["counts"])
        e = copy.deepcopy(a)
        e["slots"][0]["attachment"] = None
        self.assertIn("drawables", compare(a, e)["counts"])

    @needs("4.2")
    def test_api_tools(self):
        with tempfile.TemporaryDirectory() as tmp:
            pa, pb = os.path.join(tmp, "a.json"), os.path.join(tmp, "b.json")
            a = self.base()
            _dump(a, pa)
            a["bones"][1]["x"] = 5
            _dump(a, pb)
            r = api.verify_change(pa, pb)
            self.assertFalse(r["visually_identical"])
            self.assertAlmostEqual(r["max_vertex_delta"], 5.0, places=2)

    @needs("4.2")
    def test_optimizer_keeps_result_when_identical(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = os.path.join(tmp, "a.json")
            _dump(self.base(), p)
            r = api.remove_dead_bones(p, apply=True)
            self.assertTrue(r["applied"])
            self.assertTrue(r["visual_check"]["identical"])

    @needs("4.2")
    def test_optimizer_restores_on_visual_change(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = os.path.join(tmp, "a.json")
            _dump(self.base(), p)
            before = _read(p)

            def mutate(data, work):
                data["bones"][1]["x"] = 50

            with self.assertRaises(api.SpineError) as cm:
                api._run_optimizer(p, True, lambda d: ({}, ["x"], None), mutate)
            self.assertIn("look", str(cm.exception))
            self.assertEqual(_read(p), before)


@unittest.skipUnless(_ST["ok"], "Spine runtimes not installed")
class LoadAndBoundsTests(unittest.TestCase):
    @needs("4.2")
    def test_load_check_and_validate(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = os.path.join(tmp, "a.json")
            _dump(skel(), p)
            atlas = os.path.join(tmp, "a.atlas")
            _write(atlas, "a.png\nsize: 8,8\nformat: RGBA8888\nfilter: Linear,Linear\n"
                                   "repeat: none\nother\n  rotate: false\n  xy: 0, 0\n"
                                   "  size: 4, 4\n  orig: 4, 4\n  offset: 0, 0\n  index: -1\n")
            self.assertTrue(api.runtime_load_check(p)["ok"])
            bad = api.runtime_load_check(p, atlas)
            self.assertFalse(bad["ok"])
            self.assertIn("img", bad["error"])
            v = api.validate(p, atlas)
            self.assertFalse(v["ok"])
            self.assertTrue(any(e["code"] == "runtime_load" for e in v["errors"]))
            broken = skel(slots=[{"name": "s", "bone": "nope", "attachment": "img"}])
            _dump(broken, p)
            self.assertFalse(api.runtime_load_check(p)["ok"])

    def test_bounds_every_version(self):
        for v in ("3.6.53", "3.7.94", "3.8.99", "4.0.64", "4.1.24", "4.2.40"):
            if spine_runtime.version_key(v) not in _ST["versions"]:
                continue
            with self.subTest(version=v):
                d = skel(v, animations={"grow": {"bones": {"b": {"scale": [
                    {"time": 0, "x": 1, "y": 1}, {"time": 1, "x": 2, "y": 2}]}}}})
                rows = {r["animation"]: r for r in spine_runtime.animation_bounds(d)}
                self.assertAlmostEqual(rows[None]["w"], 100, places=2)
                self.assertAlmostEqual(rows["grow"]["w"], 200, places=2)
                self.assertAlmostEqual(rows["grow"]["h"], 100, places=2)


if __name__ == "__main__":
    unittest.main()
