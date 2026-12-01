"""Qt helpers for the skeleton viewer (atlas textures, affine transforms).

The pose evaluation itself lives in :mod:`pose_core` (pure Python) and is
re-exported here for backward compatibility.
"""

from __future__ import annotations

import os

from PySide6.QtCore import Qt
from PySide6.QtGui import QPixmap, QPainter, QTransform

from .texture_unpacker import parse_spine_atlas
from .pose_core import (  # noqa: F401  (re-exported)
    _log, _warned,
    _warn_once, _color_to_floats, _bezier_interpolate, _bezier_absolute,
    _get_bezier_alpha, _segment_alpha, _wrap_angle_delta, _interpolate_vector,
    _interpolate_timeline, _hex_channels, _interpolate_color,
    _interpolate_deform, _evaluate_draw_order, _max_key_time,
    _resolve_linked_mesh, _rotate_field, AnimationState, BoneTransform,
    _INHERIT_MODES, _inherit_mode, _local_matrix, _apply_local_pose,
    _setup_pose, _animated_pose, solve_world_transforms, solve_ik_constraints,
    _current_pose, _to_parent_space, _wrap180, _apply_ik_1bone,
    _apply_ik_2bone, _recompute_bone_world, assign_texture_keys,
    _find_attachment, _resolve_slot_color, _apply_deltas, build_draw_list,
)


def _affine_from_triangles(src, dst) -> QTransform | None:
    """Compute affine QTransform mapping 3 src points to 3 dst points.

    src/dst: [(x0,y0), (x1,y1), (x2,y2)]
    Returns None if the source triangle is degenerate.
    """
    (sx0, sy0), (sx1, sy1), (sx2, sy2) = src
    (dx0, dy0), (dx1, dy1), (dx2, dy2) = dst
    det = sx0 * (sy1 - sy2) + sx1 * (sy2 - sy0) + sx2 * (sy0 - sy1)
    if abs(det) < 1e-10:
        return None
    inv = 1.0 / det
    # Solve for coefficients mapping src → dst_x
    m11 = (dx0 * (sy1 - sy2) + dx1 * (sy2 - sy0) + dx2 * (sy0 - sy1)) * inv
    m12 = (dx0 * (sx2 - sx1) + dx1 * (sx0 - sx2) + dx2 * (sx1 - sx0)) * inv
    tdx = (dx0 * (sx1 * sy2 - sx2 * sy1) + dx1 * (sx2 * sy0 - sx0 * sy2)
           + dx2 * (sx0 * sy1 - sx1 * sy0)) * inv
    # Solve for coefficients mapping src → dst_y
    m21 = (dy0 * (sy1 - sy2) + dy1 * (sy2 - sy0) + dy2 * (sy0 - sy1)) * inv
    m22 = (dy0 * (sx2 - sx1) + dy1 * (sx0 - sx2) + dy2 * (sx1 - sx0)) * inv
    tdy = (dy0 * (sx1 * sy2 - sx2 * sy1) + dy1 * (sx2 * sy0 - sx0 * sy2)
           + dy2 * (sx0 * sy1 - sx1 * sy0)) * inv
    return QTransform(m11, m21, m12, m22, tdx, tdy)

def load_atlas_textures(atlas_path: str) -> dict[str, QPixmap]:
    """Load all frames from a Spine atlas as individual QPixmaps."""
    pages = parse_spine_atlas(atlas_path)
    atlas_dir = os.path.dirname(atlas_path)
    items = []

    def restore_trimmed_frame(frame: dict, cropped: QPixmap) -> QPixmap:
        """Restore a trimmed atlas region onto its original transparent canvas."""
        orig_w = max(1, int(frame.get("orig_w") or cropped.width()))
        orig_h = max(1, int(frame.get("orig_h") or cropped.height()))
        offset_x = int(frame.get("offset_x", 0))
        offset_y = int(frame.get("offset_y", 0))
        paste_y = max(0, orig_h - cropped.height() - offset_y)

        if (
            cropped.width() == orig_w
            and cropped.height() == orig_h
            and offset_x == 0
            and paste_y == 0
        ):
            return cropped

        restored = QPixmap(orig_w, orig_h)
        restored.fill(Qt.transparent)
        painter = QPainter(restored)
        # libGDX/Spine atlas offsetY is measured from the bottom edge.
        painter.drawPixmap(offset_x, paste_y, cropped)
        painter.end()
        return restored

    for image_name, frames, _page_scale in pages:
        image_path = os.path.join(atlas_dir, image_name)
        if not os.path.isfile(image_path):
            image_path = os.path.join(atlas_dir, os.path.basename(image_name))
        page_pixmap = QPixmap(image_path)
        if page_pixmap.isNull():
            continue

        for frame in frames:
            fname = frame.get("filename", "")
            x = frame.get("x", 0)
            y = frame.get("y", 0)
            w = frame.get("w", 0)
            h = frame.get("h", 0)
            rotated = frame.get("rotate", False)

            if w == 0 or h == 0:
                continue

            if rotated:
                # Stored rotated 90 deg CCW, occupying h x w: rotate back clockwise.
                cropped = page_pixmap.copy(x, y, h, w)
                xform = QTransform()
                xform.rotate(90)
                cropped = cropped.transformed(xform)
            else:
                cropped = page_pixmap.copy(x, y, w, h)

            cropped = restore_trimmed_frame(frame, cropped)

            # Atlas region names have no extension: never strip anything.
            items.append((fname, frame.get("index", -1), cropped))

    return assign_texture_keys(items)
