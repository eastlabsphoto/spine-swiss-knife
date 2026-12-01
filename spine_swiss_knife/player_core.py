"""Preview a skeleton in the official Spine Web Player (3.7 – 4.2) in the browser.

``prepare_player`` builds a small folder (index.html, the player of the
skeleton's Spine version, the skeleton, the atlas and its page images) and
``serve`` hosts it on 127.0.0.1 (browsers block ``fetch`` from file://).
Without an atlas, the loose images get a generated atlas with one page per
image, so JSON + images folder projects work too.  Pure Python (no Qt).
"""

from __future__ import annotations

import functools
import html
import json
import os
import shutil
import tempfile
import threading
import webbrowser
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from . import spine_runtime
from .atlas_parser import collect_images

try:
    from PIL import Image
except ImportError:  # pragma: no cover
    Image = None

_SERVERS: list = []   # keep servers alive for the session


class PlayerUnavailable(RuntimeError):
    pass


def _atlas_pages(atlas_path: str) -> list:
    """Page image names of an atlas (lines naming an existing image file)."""
    base = os.path.dirname(atlas_path)
    pages = []
    with open(atlas_path, "r", encoding="utf-8") as f:
        for line in f:
            name = line.strip()
            if name and ":" not in name and os.path.splitext(name)[1].lower() in (
                    ".png", ".jpg", ".jpeg", ".webp") and os.path.isfile(os.path.join(base, name)):
                pages.append(name)
    return pages


def _atlas_pma(atlas_path: str) -> bool:
    with open(atlas_path, "r", encoding="utf-8") as f:
        for line in f:
            key, _, val = line.strip().partition(":")
            if key.strip().lower() == "pma":
                return val.strip().lower() == "true"
    return False


def generate_atlas(images_dir: str, out_dir: Path) -> Path:
    """Copy the loose images to ``out_dir/images`` and write an atlas with one
    page per image (region name = image key)."""
    if Image is None:
        raise PlayerUnavailable("Pillow is needed to read the images.")
    lines = []
    for key, path in sorted(collect_images(images_dir).items()):
        rel = os.path.relpath(path, images_dir).replace("\\", "/")
        dest = out_dir / "images" / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(path, dest)
        with Image.open(path) as img:
            w, h = img.size
        lines += ["", "images/" + rel, "size: %d,%d" % (w, h), "format: RGBA8888",
                  "filter: Linear,Linear", "repeat: none", key, "  rotate: false",
                  "  xy: 0, 0", "  size: %d, %d" % (w, h), "  orig: %d, %d" % (w, h),
                  "  offset: 0, 0", "  index: -1"]
    if not lines:
        raise PlayerUnavailable("No images found in %s." % images_dir)
    atlas = out_dir / "skeleton.atlas"
    atlas.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return atlas


def prepare_player(skeleton_path: str, atlas_path: str | None = None,
                   images_dir: str | None = None, out_dir: str | None = None) -> Path:
    """Build the player folder; returns it.  Raises PlayerUnavailable."""
    version = spine_runtime.version_key(spine_runtime.source_version(skeleton_path))
    if version not in spine_runtime.PLAYER_VERSIONS:
        raise PlayerUnavailable("The official player supports Spine %s; this skeleton is %s."
                                % (", ".join(spine_runtime.PLAYER_VERSIONS),
                                   spine_runtime.source_version(skeleton_path)))
    js, css = spine_runtime.player_files(version)
    if js is None:
        raise PlayerUnavailable("The Spine %s player is not installed (run the runtime setup)." % version)
    binary = skeleton_path.lower().endswith(".skel")
    out = Path(out_dir or tempfile.mkdtemp(prefix="ssk_player_"))
    out.mkdir(parents=True, exist_ok=True)
    shutil.copy2(js, out / "spine-player.js")
    shutil.copy2(css, out / "spine-player.css")
    skel_name = "skeleton.skel" if binary else "skeleton.json"
    shutil.copy2(skeleton_path, out / skel_name)

    pma = False
    if atlas_path and os.path.isfile(atlas_path):
        for page in _atlas_pages(atlas_path):
            dest = out / page
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(os.path.join(os.path.dirname(atlas_path), page), dest)
        shutil.copy2(atlas_path, out / "skeleton.atlas")
        pma = _atlas_pma(atlas_path)
    elif images_dir and os.path.isdir(images_dir):
        generate_atlas(images_dir, out)
    else:
        raise PlayerUnavailable("The player needs an atlas or an images folder.")

    config = {("skelUrl" if binary else "jsonUrl"): skel_name,
              "atlasUrl": "skeleton.atlas", "premultipliedAlpha": pma,
              "alpha": False, "backgroundColor": "#2b2b2b", "showControls": True}
    config.update(_viewport_config(skeleton_path))
    title = "%s - Spine %s player" % (os.path.basename(skeleton_path), version)
    (out / "index.html").write_text(
        "<!doctype html>\n<html><head><meta charset=\"utf-8\">\n"
        "<title>%s</title>\n<link rel=\"stylesheet\" href=\"spine-player.css\">\n"
        "<script src=\"spine-player.js\"></script>\n"
        "<style>html,body{margin:0;height:100%%;background:#2b2b2b}"
        "#player{width:100%%;height:100%%}</style></head>\n"
        "<body><div id=\"player\"></div><script>\n"
        "new spine.SpinePlayer(document.getElementById(\"player\"), %s);\n"
        "</script></body></html>\n" % (html.escape(title), json.dumps(config)),
        encoding="utf-8")
    return out


def _viewport_config(skeleton_path: str) -> dict:
    """Default animation + viewports from the runtime's exact bounds (the
    player's own estimate fails when the setup pose shows nothing)."""
    try:
        rows = spine_runtime.animation_bounds(skeleton_path, fps=15)
        names = [a["name"] for a in spine_runtime.info(skeleton_path)["animations"]]
    except (spine_runtime.RuntimeUnavailable, OSError, ValueError, KeyError):
        return {}
    rows = [r for r in rows if r["w"] > 0 and r["h"] > 0]
    if not rows:
        return {}
    x0 = min(r["x"] for r in rows)
    y0 = min(r["y"] for r in rows)
    x1 = max(r["x"] + r["w"] for r in rows)
    y1 = max(r["y"] + r["h"] for r in rows)
    per_anim = {}
    for r in rows:
        if r["animation"] is None or r["animation"] in per_anim:
            continue
        per_anim[r["animation"]] = {"x": r["x"], "y": r["y"], "width": r["w"], "height": r["h"]}
    out = {"viewport": {"x": x0, "y": y0, "width": x1 - x0, "height": y1 - y0,
                        "padLeft": "5%", "padRight": "5%", "padTop": "5%", "padBottom": "5%",
                        "animations": per_anim}}
    first = next((n for n in names if n in per_anim), None)
    if first:
        out["animation"] = first
    return out


class _QuietHandler(SimpleHTTPRequestHandler):
    def log_message(self, *args):  # noqa: D401
        pass


def serve(folder: Path) -> str:
    """Serve ``folder`` on 127.0.0.1 (random port) in a daemon thread; returns the URL."""
    handler = functools.partial(_QuietHandler, directory=str(folder))
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    _SERVERS.append(server)
    return "http://127.0.0.1:%d/index.html" % server.server_address[1]


def open_player(skeleton_path: str, atlas_path: str | None = None,
                images_dir: str | None = None, browser: bool = True) -> str:
    url = serve(prepare_player(skeleton_path, atlas_path, images_dir))
    if browser:
        webbrowser.open(url)
    return url
