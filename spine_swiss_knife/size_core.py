"""Size Analyzer: how large does every image really need to be? (pure logic, no Qt)

Plays the setup pose and every animation in every skin, measures the largest
size each image is drawn on screen and turns it into a downscale percentage:

* region: the image axes are mapped through the bone's world matrix and the
  attachment's own rotation / scale; the drawn length of each axis divided by
  the image's pixel size is the scale along that axis;
* mesh: every triangle is mapped from image pixels (UVs) to world space; the
  per-triangle scale along the image axes is reduced to one value per frame
  with a percentile (``mesh_percentile``), so a single extremely stretched
  triangle does not decide the size of the whole image.

The scale of an image is the maximum over all frames, skins and attachments
that use it.  ``apply_size_plan`` resizes the images in place (sources go to
``<images>/_ORIGINALS/``) and compensates the JSON exactly like the Image
Downscaler, so the rig looks the same.

Known limits (reported as warnings): transform / path constraints and physics
are not simulated, IK mix timelines are ignored, weighted mesh deform keys and
sequences are not measured.
"""

from __future__ import annotations

import math
import os

from .atlas_parser import collect_images
from .downscale_core import (
    apply_downscale_to_attachment, build_attachment_lookup, match_attachments,
    move_to_originals, resize_image,
)
from .pose_core import (
    AnimationState, _color_to_floats, _evaluate_draw_order, build_draw_list,
    solve_ik_constraints, solve_world_transforms,
)
from .spine_json import (
    attachment_image_key, attachment_image_keys, sequence_frame_keys, create_backup, iter_image_attachments,
    load_spine_json, normalize_skins, save_spine_json,
)

try:
    from PIL import Image
except ImportError:  # pragma: no cover
    Image = None
try:
    import numpy as np
except ImportError:  # pragma: no cover
    np = None

DEFAULTS = {
    "fps": 60,
    "margin": 0.05,
    "step": 1,
    "min_percent": 10,
    "skeleton_scale": 1.0,
    "mesh_percentile": 50.0,
    "skip_invisible": True,
}


class _AnyTexture(dict):
    """Texture map for ``build_draw_list`` that knows every image."""

    def get(self, key, default=None):  # noqa: D401
        return True


# ---------------------------------------------------------------------------
# geometry
# ---------------------------------------------------------------------------

def region_axis_scales(bt, att: dict, img_w: float, img_h: float) -> tuple:
    """(scale along image x, scale along image y) of a region attachment."""
    w = float(att.get("width", img_w) or 0) * float(att.get("scaleX", 1))
    h = float(att.get("height", img_h) or 0) * float(att.get("scaleY", 1))
    r = math.radians(float(att.get("rotation", 0)))
    cr, sr = math.cos(r), math.sin(r)
    # image axes in bone space, then through the bone's world matrix
    ux, uy = cr * w, sr * w
    vx, vy = -sr * h, cr * h
    wx = math.hypot(bt.a * ux + bt.b * uy, bt.c * ux + bt.d * uy)
    wy = math.hypot(bt.a * vx + bt.b * vy, bt.c * vx + bt.d * vy)
    return (wx / img_w if img_w else 0.0, wy / img_h if img_h else 0.0)


def triangle_jacobian(p0, p1, p2, w0, w1, w2):
    """2x2 matrix (m11, m12, m21, m22) of the affine map image pixel -> world
    for one triangle; None when the pixel triangle is degenerate."""
    ax, ay = p1[0] - p0[0], p1[1] - p0[1]
    bx, by = p2[0] - p0[0], p2[1] - p0[1]
    det = ax * by - bx * ay
    if abs(det) <= 1e-9 * (ax * ax + ay * ay + bx * bx + by * by) or det == 0:
        return None
    cx, cy = w1[0] - w0[0], w1[1] - w0[1]
    dx, dy = w2[0] - w0[0], w2[1] - w0[1]
    inv = 1.0 / det
    # J = W * P^-1, P = [[ax, bx], [ay, by]]
    return ((cx * by - dx * ay) * inv, (dx * ax - cx * bx) * inv,
            (cy * by - dy * ay) * inv, (dy * ax - cy * bx) * inv)


def triangle_axis_scales(p0, p1, p2, w0, w1, w2) -> tuple | None:
    """Scale along the image x / y axes of one triangle (None if degenerate)."""
    j = triangle_jacobian(p0, p1, p2, w0, w1, w2)
    if j is None:
        return None
    return math.hypot(j[0], j[2]), math.hypot(j[1], j[3])


def percentile(values: list, pct: float) -> float:
    if not values:
        return 0.0
    vals = sorted(values)
    if pct >= 100:
        return vals[-1]
    k = (len(vals) - 1) * max(0.0, pct) / 100.0
    lo = int(math.floor(k))
    hi = min(lo + 1, len(vals) - 1)
    return vals[lo] + (vals[hi] - vals[lo]) * (k - lo)


def weighted_quantile(values: list, weights: list, pct: float) -> float:
    """Smallest value whose cumulative weight reaches ``pct`` % of the total."""
    pairs = sorted((v, w) for v, w in zip(values, weights) if w > 0)
    if not pairs:
        return 0.0
    if pct >= 100:
        return pairs[-1][0]
    total = sum(w for _v, w in pairs)
    target = total * max(0.0, pct) / 100.0
    acc = 0.0
    for v, w in pairs:
        acc += w
        if acc >= target - 1e-12 * total:
            return v
    return pairs[-1][0]


def load_alpha_mask(path: str):
    """Boolean numpy mask of painted pixels (alpha > 0), or None when the image
    has no alpha (every pixel counts) or cannot be read."""
    if Image is None or np is None or not path:
        return None
    try:
        with Image.open(path) as img:
            if img.mode not in ("RGBA", "LA", "PA") and "transparency" not in img.info:
                return None
            return np.asarray(img.convert("RGBA").getchannel("A")) > 0
    except Exception:
        return None


def painted_triangle_weights(pix: list, tris: list, mask) -> list:
    """Per triangle: number of painted pixels it covers (pixel centres inside
    the triangle where ``mask`` is set).  Without a mask: the triangle's area."""
    out = []
    h, w = (mask.shape if mask is not None else (0, 0))
    for t in range(0, len(tris) - 2, 3):
        i, j, k = tris[t], tris[t + 1], tris[t + 2]
        if max(i, j, k) >= len(pix):
            out.append(0.0)
            continue
        (x0, y0), (x1, y1), (x2, y2) = pix[i], pix[j], pix[k]
        area = abs((x1 - x0) * (y2 - y0) - (x2 - x0) * (y1 - y0)) / 2.0
        if mask is None or area <= 0:
            out.append(area)
            continue
        c0 = max(0, int(math.floor(min(x0, x1, x2))))
        c1 = min(w, int(math.ceil(max(x0, x1, x2))))
        r0 = max(0, int(math.floor(min(y0, y1, y2))))
        r1 = min(h, int(math.ceil(max(y0, y1, y2))))
        if c1 <= c0 or r1 <= r0:
            out.append(0.0)
            continue
        xs = np.arange(c0, c1) + 0.5
        ys = np.arange(r0, r1)[:, None] + 0.5
        d = (y1 - y2) * (x0 - x2) + (x2 - x1) * (y0 - y2)
        l0 = ((y1 - y2) * (xs - x2) + (x2 - x1) * (ys - y2)) / d
        l1 = ((y2 - y0) * (xs - x2) + (x0 - x2) * (ys - y2)) / d
        inside = (l0 >= 0) & (l1 >= 0) & (l0 + l1 <= 1)
        out.append(float(np.count_nonzero(inside & mask[r0:r1, c0:c1])))
    return out


def mesh_axis_scales(item: dict, bt, img_w: float, img_h: float, pct: float,
                     weights: list | None = None) -> tuple:
    """Uniform "typical" scale of a mesh: the smaller of

    * T: the weighted ``pct``-quantile (default median) of the per-triangle
      stretch along the image x and y axes, weighted by the painted pixels each
      triangle covers (``weights``; source area when None), larger axis wins;
    * F: the mesh's extent in its own world orientation (closest rotation of
      the mean triangle map) divided by the extent of the painted source.

    A single extremely stretched triangle therefore does not decide the size
    of the whole image.  Returns (scale, scale).
    """
    uvs = item.get("uvs") or []
    verts = item.get("vertices") or []
    tris = item.get("triangles") or []
    n = min(len(uvs), len(verts)) // 2
    if item.get("world_space") or bt is None:
        world = [(verts[2 * i], verts[2 * i + 1]) for i in range(n)]
    else:
        world = [(bt.a * verts[2 * i] + bt.b * verts[2 * i + 1],
                  bt.c * verts[2 * i] + bt.d * verts[2 * i + 1])
                 for i in range(n)]
    pix = [(uvs[2 * i] * img_w, uvs[2 * i + 1] * img_h) for i in range(n)]
    if weights is None:
        weights = painted_triangle_weights(pix, tris, None)
    rx, ry, wts = [], [], []
    s00 = s01 = s10 = s11 = s_area = 0.0
    painted_verts, rendered_verts = set(), set()
    for ti, t in enumerate(range(0, len(tris) - 2, 3)):
        i, j, k = tris[t], tris[t + 1], tris[t + 2]
        if i >= n or j >= n or k >= n:
            continue
        rendered_verts.update((i, j, k))
        jac = triangle_jacobian(pix[i], pix[j], pix[k], world[i], world[j], world[k])
        if jac is None:
            continue
        (x0, y0), (x1, y1), (x2, y2) = pix[i], pix[j], pix[k]
        area = abs((x1 - x0) * (y2 - y0) - (x2 - x0) * (y1 - y0)) / 2.0
        s00 += area * jac[0]
        s01 += area * jac[1]
        s10 += area * jac[2]
        s11 += area * jac[3]
        s_area += area
        wgt = weights[ti] if ti < len(weights) else area
        if wgt > 0:
            painted_verts.update((i, j, k))
            rx.append(math.hypot(jac[0], jac[2]))
            ry.append(math.hypot(jac[1], jac[3]))
            wts.append(wgt)
    if not wts or s_area <= 0:
        return 0.0, 0.0
    t_scale = max(weighted_quantile(rx, wts, pct), weighted_quantile(ry, wts, pct))

    # F: extent in the mesh's own orientation / painted source extent
    m00, m01, m10, m11 = s00 / s_area, s01 / s_area, s10 / s_area, s11 / s_area
    if m00 * m11 - m01 * m10 >= 0:
        fa, fb = m00 + m11, m10 - m01
    else:
        fa, fb = m00 - m11, m10 + m01
    norm = math.hypot(fa, fb)
    f_scale = math.inf
    if norm > 0:
        ux, uy = fa / norm, fb / norm
        vx, vy = -uy, ux
        pu = [world[v][0] * ux + world[v][1] * uy for v in rendered_verts]
        pv = [world[v][0] * vx + world[v][1] * vy for v in rendered_verts]
        sxs = [pix[v][0] for v in painted_verts]
        sys_ = [pix[v][1] for v in painted_verts]
        ex, ey = max(sxs) - min(sxs), max(sys_) - min(sys_)
        fx = (max(pu) - min(pu)) / ex if ex > 0 else 0.0
        fy = (max(pv) - min(pv)) / ey if ey > 0 else 0.0
        if fx > 0 or fy > 0:
            f_scale = max(fx, fy)
    # pct 100 asks for the most stretched triangle: no footprint cap then.
    scale = t_scale if pct >= 100 else min(t_scale, f_scale)
    return scale, scale


# ---------------------------------------------------------------------------
# analysis
# ---------------------------------------------------------------------------

def _json_image_entries(spine_data: dict) -> list:
    """[(image keys, width, height)] of every region / mesh attachment."""
    return [(attachment_image_keys(att_name, att), att.get("width"), att.get("height"))
            for _sk, _sl, att_name, att in iter_image_attachments(
                normalize_skins(spine_data.get("skins", {})))]


def _image_sizes(entries, images_dir: str | None) -> dict:
    """image key -> (width, height, file or None); file sizes win over the
    skeleton's declared width / height."""
    if isinstance(entries, dict):
        entries = _json_image_entries(entries)
    files = collect_images(images_dir) if images_dir and os.path.isdir(images_dir) else {}
    lower = {k.lower(): v for k, v in files.items()}
    sizes: dict = {}
    for keys, w, h in entries:
        for key in keys:
            if key in sizes and sizes[key][2]:
                continue
            path = files.get(key) or lower.get(key.lower())
            if path and Image is not None:
                try:
                    with Image.open(path) as img:
                        sizes[key] = (img.width, img.height, path)
                        continue
                except Exception:
                    pass
            if key not in sizes and w and h:
                sizes[key] = (float(w), float(h), None)
    return sizes


def sequence_keys(base: str, att: dict) -> list:
    """Image keys of an attachment: the frames of its sequence, else ``base``."""
    return sequence_frame_keys(base, att)


def region_scales_from_corners(v: list, img_w: float, img_h: float) -> tuple:
    """Scale along image x / y of a region from its 4 world corners
    (spine-core order: BL, UL, UR, BR)."""
    ux, uy = v[4] - v[2], v[5] - v[3]
    vx, vy = v[2] - v[0], v[3] - v[1]
    return (math.hypot(ux, uy) / img_w if img_w else 0.0,
            math.hypot(vx, vy) / img_h if img_h else 0.0)


def _limit_warnings(spine_data: dict) -> list:
    warnings = []
    for key, label in (("transform", "transform constraints"),
                       ("path", "path constraints"),
                       ("physics", "physics constraints")):
        items = spine_data.get(key) or []
        if items:
            warnings.append(
                "%d %s are not simulated (%s): sizes driven by them can be too "
                "small; raise the margin or check those images."
                % (len(items), label,
                   ", ".join(str(c.get("name", "?")) for c in items[:5])))
    anims = spine_data.get("animations") or {}
    ik_anims = [n for n, a in anims.items() if isinstance(a, dict) and a.get("ik")]
    if ik_anims:
        warnings.append("IK mix timelines are ignored (animations: %s)."
                        % ", ".join(ik_anims[:5]))
    seq = sorted({att_name for _s, _sl, att_name, att in iter_image_attachments(
        normalize_skins(spine_data.get("skins", {}))) if att.get("sequence")})
    if seq:
        warnings.append("Sequence frames get the size of their attachment; frame "
                        "timing is not simulated: %s" % ", ".join(seq[:5]))
    return warnings


def _skin_names(spine_data: dict, skins) -> list:
    names = list(normalize_skins(spine_data.get("skins", {})).keys())
    if skins:
        unknown = [s for s in skins if s not in names]
        if unknown:
            raise ValueError("Unknown skin(s): %s" % ", ".join(unknown))
        return list(skins)
    others = [n for n in names if n != "default"]
    return others or ["default"]


def suggested_percent(scale: float, margin: float, step: int,
                      min_percent: int) -> int:
    pct = scale * (1.0 + margin) * 100.0
    step = max(1, int(step))
    pct = int(math.ceil(pct / step - 1e-9) * step)
    return max(int(min_percent), min(100, pct))


def analyze_sizes(spine_data, images_dir: str | None = None,
                  fps: float = DEFAULTS["fps"],
                  margin: float = DEFAULTS["margin"],
                  step: int = DEFAULTS["step"],
                  min_percent: int = DEFAULTS["min_percent"],
                  skeleton_scale: float = DEFAULTS["skeleton_scale"],
                  mesh_percentile: float = DEFAULTS["mesh_percentile"],
                  skip_invisible: bool = DEFAULTS["skip_invisible"],
                  skins=None, animations=None, progress=None,
                  backend: str = "auto") -> dict:
    """Measure the largest on-screen scale of every image.

    Returns ``{"images": [...], "warnings": [...], "frames": n, "settings": {}}``.
    Each image row: image, file, width, height, scale, scale_x, scale_y,
    percent, new_w, new_h, visible, where {skin, animation, time, slot,
    attachment}, per_animation {name: scale}.
    ``progress(done, total)`` is called after every animation / skin pass.

    backend: "runtime" = official Spine Runtimes via Node (exact: all
    constraints, physics, sequences, weighted deform), "python" = built-in
    evaluator, "auto" = runtime when installed and the version is supported.
    ``spine_data`` may also be a path to a binary ``.skel`` (runtime only).
    """
    if fps <= 0:
        raise ValueError("fps must be > 0")
    if backend not in ("auto", "runtime", "python"):
        raise ValueError("backend must be auto, runtime or python")
    source = spine_data
    warnings = []
    used_backend = "python"
    runtime_note = None
    if not isinstance(spine_data, dict):
        # binary .skel: only the runtime can read it
        from . import spine_runtime
        if backend == "python":
            raise ValueError("Binary .skel files need the Spine runtime engine.")
        try:
            meta = spine_runtime.info(spine_data)
        except spine_runtime.RuntimeUnavailable as e:
            raise ValueError(str(e))
        sizes = _image_sizes([(a["keys"], a["w"], a["h"]) for a in meta["attachments"]],
                             images_dir)
        spine_data = {"skeleton": {"spine": meta["version"]},
                      "skins": {n: {} for n in meta["skins"]},
                      "animations": {a["name"]: {} for a in meta["animations"]}}
        used_backend = "runtime"
    else:
        sizes = _image_sizes(spine_data, images_dir)
    if backend in ("auto", "runtime") and used_backend == "python":
        from . import spine_runtime
        st = spine_runtime.status()
        key = spine_runtime.version_key(spine_runtime.source_version(spine_data))
        if st["ok"] and key in st["versions"]:
            used_backend = "runtime"
        elif backend == "runtime":
            raise ValueError(st["reason"] or "No installed Spine runtime for skeleton version "
                             "%s (supported: %s)." % (
                                 spine_runtime.source_version(spine_data),
                                 ", ".join(spine_runtime.SUPPORTED_VERSIONS)))
        else:
            runtime_note = st["reason"] or "no runtime for this skeleton version"
    bones = spine_data.get("bones", [])
    ik = spine_data.get("ik", [])
    base_slots = spine_data.get("slots", [])
    textures = _AnyTexture()
    all_anims = spine_data.get("animations") or {}
    if animations:
        unknown = [a for a in animations if a not in all_anims]
        if unknown:
            raise ValueError("Unknown animation(s): %s" % ", ".join(unknown))
        anim_names = list(animations)
    else:
        anim_names = list(all_anims)
    skin_names = _skin_names(spine_data, skins)

    best: dict = {}        # key -> dict(scale, sx, sy, where)
    per_anim: dict = {}    # key -> {anim: scale}
    weighted_deform: set = set()
    missing_size: set = set()
    masks: dict = {}       # image key -> painted mask (or None)
    tri_weights: dict = {} # (image key, id(mesh geometry)) -> painted weights
    frames = 0

    def mesh_weights(key, item, img_w, img_h):
        geom_id = (key, id(item.get("uvs")), id(item.get("triangles")))
        cached = tri_weights.get(geom_id)
        if cached is None:
            if key not in masks:
                mask = load_alpha_mask(sizes[key][2])
                if mask is not None and mask.shape != (int(img_h), int(img_w)):
                    mask = None
                masks[key] = mask
            uvs = item.get("uvs") or []
            pix = [(uvs[2 * i] * img_w, uvs[2 * i + 1] * img_h)
                   for i in range(len(uvs) // 2)]
            cached = painted_triangle_weights(pix, item.get("triangles") or [],
                                              masks[key])
            tri_weights[geom_id] = cached
        return cached

    def item_scales(item, bt, key):
        img_w, img_h = sizes[key][0], sizes[key][1]
        if item.get("type") == "mesh":
            if item.get("weighted_deform"):
                weighted_deform.add(key)
            return mesh_axis_scales(item, bt, img_w, img_h, mesh_percentile,
                                    mesh_weights(key, item, img_w, img_h))
        if bt is None:
            return None
        return region_axis_scales(bt, item.get("att_data") or {}, img_w, img_h)

    def measure(anim_label, skin, time, bone_ov, slot_st, deform_st, slot_order):
        wt = solve_world_transforms(bones, bone_overrides=bone_ov or None)
        if ik:
            solve_ik_constraints(bones, wt, ik, bone_overrides=bone_ov or None)
        items = build_draw_list(spine_data, wt, textures,
                                slot_states=slot_st or None,
                                slot_order=slot_order,
                                deform_states=deform_st or None,
                                active_skin=skin)
        for item in items:
            key = item.get("image_key")
            if key is None:
                continue
            seq_keys = attachment_image_keys(item.get("att_name") or key,
                                             item.get("att_data") or {})
            if skip_invisible:
                color = item.get("color")
                alpha = color[3] if color else 1.0
                att_color = (item.get("att_data") or {}).get("color")
                if att_color:
                    alpha *= _color_to_floats(att_color)[3]
                if alpha <= 0.0:
                    continue
            for k in seq_keys:
                if k not in sizes:
                    missing_size.add(k)
                    continue
                res = item_scales(item, wt.get(item.get("bone")), k)
                if res is None:
                    continue
                note(best, k, res, anim_label, skin, time,
                     item.get("slot_name"), item.get("att_name"))

    def note(target, key, res, anim_label, skin, time, slot, att):
        sx, sy = res[0] * skeleton_scale, res[1] * skeleton_scale
        scale = max(sx, sy)
        if target is best:
            pa = per_anim.setdefault(key, {})
            if scale > pa.get(anim_label, -1.0):
                pa[anim_label] = scale
        cur = target.get(key)
        if cur is None or scale > cur["scale"]:
            target[key] = {"scale": scale, "scale_x": sx, "scale_y": sy,
                           "where": {"skin": skin, "animation": anim_label,
                                     "time": round(time, 4), "slot": slot,
                                     "attachment": att}}

    defs: dict = {}        # runtime attachment id -> definition
    setup_items: list = [] # runtime: (skin, items) of every skin entry at setup

    def runtime_scales(d, key, verts):
        img_w, img_h = sizes[key][0], sizes[key][1]
        if d["kind"] == "mesh":
            item = {"type": "mesh", "vertices": verts, "uvs": d["uvs"],
                    "triangles": d["tris"], "world_space": True}
            return mesh_axis_scales(item, None, img_w, img_h, mesh_percentile,
                                    mesh_weights(key, item, img_w, img_h))
        if len(verts) < 8:
            return None
        return region_scales_from_corners(verts, img_w, img_h)

    total = len(skin_names) * (len(anim_names) + 1)
    done = 0
    if used_backend == "runtime":
        from . import spine_runtime
        try:
            for rec in spine_runtime.iter_samples(source, fps, skins=skins,
                                                 animations=animations):
                t = rec.get("t")
                if t == "att":
                    defs[rec["id"]] = rec
                elif t == "f":
                    frames += 1
                    for att_id, key, alpha, verts in rec["i"]:
                        if skip_invisible and alpha <= 0.0:
                            continue
                        d = defs[att_id]
                        for k in d.get("seq") or [key]:
                            if k not in sizes:
                                missing_size.add(k)
                                continue
                            res = runtime_scales(d, k, verts)
                            if res is not None:
                                note(best, k, res, rec.get("a"), rec["s"], rec["tm"],
                                     d["slot"], d["name"])
                elif t == "setup":
                    setup_items.append((rec["s"], rec["i"]))
                elif t == "p" and progress:
                    progress(rec["done"], rec["total"])
        except spine_runtime.RuntimeUnavailable as e:
            raise ValueError(str(e))
    skins_to_walk = skin_names if used_backend == "python" else []
    for skin in skins_to_walk:
        # setup pose
        measure(None, skin, 0.0, None, None, None, None)
        frames += 1
        done += 1
        if progress:
            progress(done, total)
        for anim_name in anim_names:
            state = AnimationState(spine_data, all_anims[anim_name])
            dur = state.duration if state.duration > 0.001 else 0.0
            n = max(1, int(math.ceil(dur * fps)))
            times = sorted({min(dur, i / fps) for i in range(n + 1)})
            for t in times:
                bone_ov, slot_st, deform_st = state.evaluate(t)
                order = _evaluate_draw_order(base_slots, state._draw_order_keys, t)
                measure(anim_name, skin, t, bone_ov, slot_st, deform_st, order)
                frames += 1
            done += 1
            if progress:
                progress(done, total)

    # Attachments no slot ever shows: measure them at the setup pose so they
    # still get a size (flagged hidden_at_setup, not selected by default).
    hidden: dict = {}
    unseen = [k for k in sizes if k not in best]
    if unseen and used_backend == "runtime":
        unseen_set = set(unseen)
        for skin, items in setup_items:
            for att_id, key, slot_name, verts in items:
                d = defs[att_id]
                for k in d.get("seq") or [key]:
                    if k in unseen_set and k in sizes:
                        res = runtime_scales(d, k, verts)
                        if res is not None:
                            note(hidden, k, res, None, skin, 0.0, slot_name, d["name"])
    elif unseen:
        unseen_set = set(unseen)
        wt = solve_world_transforms(bones)
        if ik:
            solve_ik_constraints(bones, wt, ik)
        skins_n = normalize_skins(spine_data.get("skins", {}))
        slot_by_name = {sl.get("name"): sl for sl in base_slots}
        for skin in skin_names:
            for skin_name in dict.fromkeys([skin, "default"]):
                for slot_name, atts in (skins_n.get(skin_name) or {}).items():
                    slot = slot_by_name.get(slot_name)
                    if slot is None:
                        continue
                    for att_name, att in atts.items():
                        if not isinstance(att, dict):
                            continue
                        base = attachment_image_key(att_name, att)
                        keys = [k for k in sequence_keys(base, att)
                                if k in unseen_set and k not in hidden]
                        if not keys:
                            continue
                        items = build_draw_list(
                            spine_data, wt, textures,
                            slot_states={slot_name: {"attachment": att_name}},
                            slot_order=[slot], active_skin=skin)
                        for item in items:
                            if item.get("att_name") != att_name:
                                continue
                            for k in keys:
                                res = item_scales(item, wt.get(item.get("bone")), k)
                                if res is not None:
                                    note(hidden, k, res, None, skin, 0.0,
                                         slot_name, att_name)

    if used_backend == "python":
        limits = _limit_warnings(spine_data)
        if limits and runtime_note:
            limits.append("Install the Spine runtime backend for exact results (%s)."
                          % runtime_note)
        warnings = limits + warnings
    if weighted_deform:
        warnings.append("Deform keys of weighted meshes are not measured: %s"
                        % ", ".join(sorted(weighted_deform)[:5]))
    if missing_size:
        warnings.append("No image file or size for: %s"
                        % ", ".join(sorted(missing_size)[:5]))

    rows = []
    for key, (w, h, path) in sorted(sizes.items(), key=lambda kv: kv[0].lower()):
        b = best.get(key) or hidden.get(key)
        row = {"image": key, "file": path, "width": int(round(w)),
               "height": int(round(h)), "visible": key in best,
               "hidden_at_setup": key in hidden}
        if b is None:
            row.update(scale=0.0, scale_x=0.0, scale_y=0.0, percent=None,
                       new_w=None, new_h=None, where=None, per_animation={})
        else:
            pct = suggested_percent(b["scale"], margin, step, min_percent)
            row.update(scale=round(b["scale"], 4), scale_x=round(b["scale_x"], 4),
                       scale_y=round(b["scale_y"], 4), percent=pct,
                       new_w=max(1, round(w * pct / 100)),
                       new_h=max(1, round(h * pct / 100)),
                       where=b["where"],
                       per_animation={("(setup)" if k is None else k): round(v, 4)
                                      for k, v in per_anim.get(key, {}).items()})
            if b.get("scale", 0) <= 0:
                row.update(percent=None, new_w=None, new_h=None)
        rows.append(row)
    return {"images": rows, "warnings": warnings, "frames": frames,
            "settings": {"fps": fps, "margin": margin, "step": step,
                         "min_percent": min_percent,
                         "skeleton_scale": skeleton_scale,
                         "mesh_percentile": mesh_percentile,
                         "skip_invisible": skip_invisible,
                         "skins": skin_names, "backend": used_backend}}


def summarize(rows: list) -> dict:
    """Pixel totals before / after for the rows that would be downscaled."""
    before = sum(r["width"] * r["height"] for r in rows)
    def down(r):
        return bool(r.get("visible") and r.get("percent") and r["percent"] < 100)
    after = sum((r["new_w"] * r["new_h"]) if down(r) else r["width"] * r["height"]
                for r in rows)
    return {"images": len(rows),
            "to_downscale": sum(1 for r in rows if down(r)),
            "never_visible": sum(1 for r in rows if not r.get("visible")),
            "hidden_at_setup": sum(1 for r in rows if r.get("hidden_at_setup")),
            "pixels_before": before, "pixels_after": after,
            "pixel_saving": round(1 - after / before, 4) if before else 0.0}


# ---------------------------------------------------------------------------
# apply
# ---------------------------------------------------------------------------

def build_size_plan(rows: list, images_dir: str) -> list:
    """Plan items (image files resized in place) for rows with percent < 100."""
    plan = []
    for r in rows:
        pct = r.get("percent")
        path = r.get("file")
        if not pct or pct >= 100 or not path:
            continue
        plan.append({"src_path": path,
                     "rel_path": os.path.relpath(path, images_dir),
                     "image_key": r["image"], "percent": int(pct),
                     "inv_factor": 100.0 / int(pct)})
    return plan


def _tmp_path(path: str) -> str:
    d, name = os.path.split(path)
    base, ext = os.path.splitext(name)
    return os.path.join(d, ".%s.ssk-size-tmp%s" % (base, ext))


def apply_size_plan(json_path: str, images_dir: str, plan: list) -> dict:
    """Resize to temp files -> update JSON (backup + save) -> move the sources
    to ``_ORIGINALS`` -> move the resized files into place.

    Nothing on disk changes when a resize or the JSON save fails.
    Returns dict(resized, json_updated, moved, errors, json_saved, save_error, backup).
    """
    result = {"resized": 0, "json_updated": 0, "moved": 0, "errors": [],
              "json_saved": False, "save_error": None, "backup": None}
    spine_data = load_spine_json(json_path)
    lookup = build_attachment_lookup(spine_data)
    done = []

    def cleanup():
        for item, tmp, _wh in done:
            try:
                os.remove(tmp)
            except OSError:
                pass

    for item in plan:
        tmp = _tmp_path(item["src_path"])
        try:
            new_w, new_h = resize_image(item["src_path"], tmp, item["percent"])
        except Exception as e:
            result["errors"].append("Resize %s: %s" % (item["image_key"], e))
            cleanup()
            return result
        done.append((item, tmp, (new_w, new_h)))
        for _s, _sl, _n, att in match_attachments(lookup, item["image_key"]):
            if apply_downscale_to_attachment(att, item["inv_factor"], new_w, new_h):
                result["json_updated"] += 1
    result["resized"] = len(done)

    try:
        result["backup"] = create_backup(json_path)
        save_spine_json(json_path, spine_data)
    except Exception as e:
        result["save_error"] = str(e)
        cleanup()
        return result
    result["json_saved"] = True

    for item, tmp, _wh in done:
        try:
            move_to_originals(item["src_path"], item["rel_path"], images_dir)
            os.replace(tmp, item["src_path"])
            result["moved"] += 1
        except OSError as e:
            result["errors"].append("Move %s: %s" % (item["image_key"], e))
    return result
