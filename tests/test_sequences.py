"""Spine 4.1+ sequence attachments: every frame image counts as used."""

import unittest

from spine_swiss_knife.downscale_core import build_attachment_lookup
from spine_swiss_knife.spine_json import (
    attachment_image_keys, rename_attachment_image, sequence_frame_keys,
)
from spine_swiss_knife.spine_validate import validate_skeleton
from spine_swiss_knife.unused_core import compare_images, json_image_keys

SEQ = {"width": 10, "height": 10, "path": "fx/flame",
       "sequence": {"count": 3, "start": 1, "digits": 2}}


def skel():
    return {"skeleton": {"spine": "4.2.40"}, "bones": [{"name": "root"}],
            "slots": [{"name": "s", "bone": "root", "attachment": "flame"}],
            "skins": [{"name": "default", "attachments": {"s": {"flame": dict(SEQ)}}}]}


class SequenceKeyTests(unittest.TestCase):
    def test_frame_keys(self):
        self.assertEqual(sequence_frame_keys("fx/flame", SEQ),
                         ["fx/flame01", "fx/flame02", "fx/flame03"])
        self.assertEqual(sequence_frame_keys("a", {"sequence": {"count": 2}}), ["a1", "a2"])
        self.assertEqual(attachment_image_keys("x", {"width": 1}), ["x"])

    def test_unused_images_keeps_frames(self):
        keys = json_image_keys(skel())
        cmp = compare_images(["fx/flame01", "fx/flame02", "fx/flame03", "junk"],
                             json_keys=keys)
        self.assertEqual(cmp["unused"], {"junk"})

    def test_validator_checks_frames(self):
        ok = validate_skeleton(skel(), {"fx/flame01": 1, "fx/flame02": 1, "fx/flame03": 1})
        self.assertFalse([i for i in ok if i["code"] == "missing_region"])
        bad = validate_skeleton(skel(), {"fx/flame01": 1})
        msgs = [i["message"] for i in bad if i["code"] == "missing_region"]
        self.assertEqual(len(msgs), 2)

    def test_downscale_lookup_maps_frames(self):
        lookup = build_attachment_lookup(skel())
        self.assertIn("fx/flame02", lookup)

    def test_rename_sequence_base(self):
        att = dict(SEQ)
        moved = {"fx/flame01": "flame01", "fx/flame02": "flame02", "fx/flame03": "flame03"}
        self.assertTrue(rename_attachment_image("flame", att, moved))
        self.assertNotIn("path", att)  # new base == attachment name
        att = dict(SEQ)
        self.assertFalse(rename_attachment_image("flame", att, {"fx/flame01": "x01"}))
        self.assertEqual(att["path"], "fx/flame")

    def test_rename_plain(self):
        att = {"path": "sub/a"}
        self.assertTrue(rename_attachment_image("a", att, {"sub/a": "b"}))
        self.assertEqual(att["path"], "b")


if __name__ == "__main__":
    unittest.main()
