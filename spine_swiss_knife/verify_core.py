"""Visual equivalence check of two skeletons on the official Spine Runtimes.

Both skeletons (e.g. the backup before an optimizer ran and the result) are
played by the runtime of their Spine version, frame by frame, every skin and
animation; the drawn result is compared:

* the visible drawables in draw order (alpha > 0): image, blend mode, colour
  and world vertices;
* clipping polygons (reported separately: mask tools change them on purpose);
* animation durations (a shorter animation loops differently).

Slot and bone names are not compared, so renames are fine.  Pure Python; the
work is done by ``spine_runtime``.
"""

from __future__ import annotations

import math
import os

from . import spine_runtime

MAX_LISTED = 50


def _next_frame(gen, defs: dict, info: dict):
    for rec in gen:
        t = rec.get("t")
        if t == "f":
            return rec
        if t == "att":
            defs[rec["id"]] = rec
        elif t == "info":
            info.update(rec)
    return None


def _norm_key(key, mode: str):
    if key is None or mode == "ignore":
        return None
    if mode == "basename":
        return os.path.basename(key)
    return key


def _split(items):
    """(drawables, clips) of one frame; drawables with alpha <= 0 dropped."""
    draw, clips = [], []
    for att_id, key, color, blend, verts, clip_end in items:
        if key is None:
            clips.append(verts)
        elif color[3] > 0:
            draw.append((key, color, blend, verts))
    return draw, clips


def _max_delta(a: list, b: list) -> float:
    if len(a) != len(b):
        return math.inf
    return max((abs(x - y) for x, y in zip(a, b)), default=0.0)


def _bbox(v: list):
    xs, ys = v[0::2], v[1::2]
    return (min(xs), min(ys), max(xs), max(ys)) if xs else (0, 0, 0, 0)


def compare(before, after, fps: float = 30, tolerance: float = 1.0,
            color_tolerance: float = 2.0 / 255, keys: str = "exact",
            skins=None, animations=None, ignore_order: bool = False,
            expected=()) -> dict:
    """Compare two skeletons (dicts or .json / .skel paths).

    tolerance: largest allowed vertex movement in skeleton units (pixels).
    keys: "exact", "basename" (image moved to another folder is fine) or "ignore".
    ignore_order: compare the visible attachments of a frame as a set (for
    draw order changes that do not change the picture).
    expected: kinds of differences the change makes on purpose (e.g. "blend"
    for the Blend Switcher, "clip" for mask tools); they are reported but do
    not make the result fail ("visually_identical").
    Raises spine_runtime.RuntimeUnavailable when the runtime cannot be used.
    """
    gen_a = spine_runtime.run("frames", before, fps=fps, skins=skins, animations=animations)
    gen_b = spine_runtime.run("frames", after, fps=fps, skins=skins, animations=animations)
    defs_a, defs_b, info_a, info_b = {}, {}, {}, {}
    diffs: list = []
    counts: dict = {}
    max_vdelta = 0.0
    max_cdelta = 0.0
    max_clip = 0.0
    frames = 0

    def note(kind, fa, detail):
        counts[kind] = counts.get(kind, 0) + 1
        if len(diffs) < MAX_LISTED:
            diffs.append({"kind": kind, "skin": fa.get("s"), "animation": fa.get("a"),
                          "time": fa.get("tm"), "detail": detail})

    try:
        while True:
            fa = _next_frame(gen_a, defs_a, info_a)
            fb = _next_frame(gen_b, defs_b, info_b)
            if fa is None or fb is None:
                if fa is not None or fb is not None:
                    note("frames", fa or fb, "one skeleton has more frames "
                         "(different skins, animations or durations)")
                break
            frames += 1
            if (fa["s"], fa["a"]) != (fb["s"], fb["a"]):
                note("frames", fa, "frame order differs: %s/%s vs %s/%s"
                     % (fa["s"], fa["a"], fb["s"], fb["a"]))
                break
            da, ca = _split(fa["i"])
            db, cb = _split(fb["i"])
            if ignore_order:
                def order_key(d):
                    return (str(_norm_key(d[0], keys)), [round(x, 1) for x in d[3][:4]])
                da.sort(key=order_key)
                db.sort(key=order_key)
            if len(da) != len(db):
                ka = [k for k, *_ in da]
                kb = [k for k, *_ in db]
                note("drawables", fa, "%d vs %d visible attachments (missing: %s, extra: %s)"
                     % (len(da), len(db),
                        ", ".join(sorted(set(ka) - set(kb)))[:200] or "-",
                        ", ".join(sorted(set(kb) - set(ka)))[:200] or "-"))
                continue
            for i, ((ka, cola, bla, va), (kb, colb, blb, vb)) in enumerate(zip(da, db)):
                if _norm_key(ka, keys) != _norm_key(kb, keys):
                    note("image", fa, "draw position %d: %s vs %s" % (i, ka, kb))
                    continue
                if bla != blb:
                    note("blend", fa, "%s: blend %s vs %s" % (ka, bla, blb))
                cd = max(abs(x - y) for x, y in zip(cola, colb))
                max_cdelta = max(max_cdelta, cd)
                if cd > color_tolerance:
                    note("color", fa, "%s: colour %s vs %s" % (ka, cola, colb))
                vd = _max_delta(va, vb)
                if vd == math.inf:
                    note("vertices", fa, "%s: %d vs %d vertices" % (ka, len(va) // 2, len(vb) // 2))
                    continue
                max_vdelta = max(max_vdelta, vd)
                if vd > tolerance:
                    note("vertices", fa, "%s moved by %.3f" % (ka, vd))
            if len(ca) != len(cb):
                note("clip", fa, "%d vs %d clipping masks" % (len(ca), len(cb)))
            else:
                for pa, pb in zip(ca, cb):
                    d = _max_delta(list(_bbox(pa)), list(_bbox(pb)))
                    max_clip = max(max_clip, d)
                    if d > tolerance:
                        note("clip", fa, "clipping mask bounds moved by %.3f" % d)
    finally:
        gen_a.close()
        gen_b.close()

    dur_a = {a["name"]: a["duration"] for a in info_a.get("animations", [])}
    dur_b = {a["name"]: a["duration"] for a in info_b.get("animations", [])}
    for name in sorted(set(dur_a) | set(dur_b)):
        if name not in dur_a or name not in dur_b:
            note("animations", {"a": name}, "animation only in %s"
                 % ("the first" if name in dur_a else "the second"))
        elif abs(dur_a[name] - dur_b[name]) > 1e-3:
            note("duration", {"a": name}, "duration %.3fs vs %.3fs" % (dur_a[name], dur_b[name]))

    expected = set(expected) | {"clip"}
    visual = {k: v for k, v in counts.items() if k not in expected}
    return {"identical": not counts, "visually_identical": not visual,
            "frames": frames, "fps": fps, "tolerance": tolerance,
            "max_vertex_delta": round(max_vdelta, 4),
            "max_color_delta": round(max_cdelta, 4),
            "max_clip_delta": round(max_clip, 4),
            "counts": counts, "differences": diffs,
            "version": info_a.get("version")}
