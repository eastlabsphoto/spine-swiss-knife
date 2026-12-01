"""Official Spine Runtimes (spine-ts 3.6 – 4.2) driven from Python (no Qt).

``runtime_sampler/sampler.mjs`` runs with Node.js on the official runtime of
the skeleton's Spine version and streams JSON records; this module installs
the runtimes, picks the version and parses the records.

Runtimes are not bundled.  ``install_runtime()`` puts them into a per-user
folder (``~/.spine-swiss-knife/runtime-sampler`` or ``$SSK_RUNTIME_DIR``):

* 4.0 / 4.1 / 4.2: ``@esotericsoftware/spine-core`` and ``spine-player`` from
  npm (aliases ``spine-core-40`` ...);
* 3.6 / 3.7 / 3.8: the prebuilt ``spine-ts/build`` files of the official
  ``EsotericSoftware/spine-runtimes`` repository at pinned commits, verified
  with SHA-256.

Each user needs their own Spine Editor license (Spine Runtimes License).
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import sys
import threading
import urllib.request
from pathlib import Path

SUPPORTED_VERSIONS = ("3.6", "3.7", "3.8", "4.0", "4.1", "4.2")
BINARY_VERSIONS = ("3.8", "4.0", "4.1", "4.2")      # runtimes with SkeletonBinary
PLAYER_VERSIONS = ("3.7", "3.8", "4.0", "4.1", "4.2")
NPM_VERSIONS = {"4.0": "4.0.31", "4.1": "4.1.55", "4.2": "4.2.111"}
SPINE_CORE_VERSION = NPM_VERSIONS["4.2"]   # kept for callers of the 4.2-only API

_RAW = "https://raw.githubusercontent.com/EsotericSoftware/spine-runtimes/%s/spine-ts/%s"
LEGACY_FILES = {
    "3.6": ("681584056b38074942c3fa8dc3cabb486f0c2bd0", {
        "spine-core.js": ("build/spine-core.js",
                          "8e93b04052f1960a81f66e79be881141fdb5e6b8e3b19cfba069da2056d36b42"),
    }),
    "3.7": ("6090d84a5e56c972e4a3a1e56590fce26f2b0878", {
        "spine-core.js": ("build/spine-core.js",
                          "f26ec20084158cd2a4ae42e3032b3389146a2044014e076b5598e78dd35db80a"),
        "spine-player.js": ("build/spine-player.js",
                            "7e94ec3760c98013b2eb4449fc9ad0fe84b7a3cbe9c4368e326c7339628a3feb"),
        "spine-player.css": ("player/css/spine-player.css",
                             "cdade32ebe78146a24f4215051ca8fa590d92b8407f30465a15f1f2b9bb1009a"),
    }),
    "3.8": ("28727aff223afd731effbdee2b8f745211c95423", {
        "spine-core.js": ("build/spine-core.js",
                          "f1e0a31b9906e4d4daf2733857d21381ddbbe75adec7f4d83e1cc9b2b070dfc1"),
        "spine-player.js": ("build/spine-player.js",
                            "3f335337a8fa9c51c6502a7557ea44cd2bcb4f22483adae275e4ecf5ec69faec"),
        "spine-player.css": ("player/css/spine-player.css",
                             "cdade32ebe78146a24f4215051ca8fa590d92b8407f30465a15f1f2b9bb1009a"),
    }),
}

_PKG_DIR = Path(__file__).parent / "runtime_sampler"


class RuntimeUnavailable(RuntimeError):
    """The Node / Spine runtime backend cannot be used (reason in the message)."""


# ---------------------------------------------------------------------------
# locations
# ---------------------------------------------------------------------------

def _resource_dir() -> Path:
    base = getattr(sys, "_MEIPASS", None)  # PyInstaller bundle
    if base:
        p = Path(base) / "spine_swiss_knife" / "runtime_sampler"
        if p.is_dir():
            return p
    return _PKG_DIR


def runtime_dir() -> Path:
    env = os.environ.get("SSK_RUNTIME_DIR")
    return Path(env) if env else Path.home() / ".spine-swiss-knife" / "runtime-sampler"


def _candidates(name: str) -> list:
    exe = name + (".cmd" if os.name == "nt" and name == "npm" else "")
    found = shutil.which(exe) or shutil.which(name)
    out = [found] if found else []
    if os.name == "nt":
        dirs = [os.path.expandvars(r"%ProgramFiles%\nodejs"),
                os.path.expandvars(r"%LOCALAPPDATA%\Programs\nodejs")]
    else:
        dirs = ["/opt/homebrew/bin", "/usr/local/bin", "/usr/bin",
                str(Path.home() / ".local" / "bin"),
                str(Path.home() / ".volta" / "bin")]
        nvm = Path.home() / ".nvm" / "versions" / "node"
        if nvm.is_dir():
            dirs += [str(p / "bin") for p in sorted(nvm.iterdir(), reverse=True)]
    for d in dirs:
        p = os.path.join(d, exe)
        if os.path.isfile(p) and p not in out:
            out.append(p)
    return out


def find_node() -> str | None:
    c = _candidates("node")
    return c[0] if c else None


def find_npm() -> str | None:
    node = find_node()
    if node:  # npm next to the node that will run the sampler
        for name in ("npm.cmd", "npm") if os.name == "nt" else ("npm",):
            p = os.path.join(os.path.dirname(node), name)
            if os.path.isfile(p):
                return p
    c = _candidates("npm")
    return c[0] if c else None


def core_file(version: str, rdir: Path | None = None) -> Path:
    rdir = rdir or runtime_dir()
    if version.startswith("3."):
        return rdir / "legacy" / version / "spine-core.js"
    return rdir / "node_modules" / ("spine-core-" + version.replace(".", "")) / "dist" / "iife" / "spine-core.js"


def player_files(version: str, rdir: Path | None = None) -> tuple:
    """(spine-player.js, spine-player.css) of a version, or (None, None)."""
    rdir = rdir or runtime_dir()
    if version.startswith("3."):
        d = rdir / "legacy" / version
        js, css = d / "spine-player.js", d / "spine-player.css"
    else:
        d = rdir / "node_modules" / ("spine-player-" + version.replace(".", "")) / "dist"
        js, css = d / "iife" / "spine-player.js", d / "spine-player.css"
    return (js, css) if js.is_file() and css.is_file() else (None, None)


def installed_versions(rdir: Path | None = None) -> list:
    return [v for v in SUPPORTED_VERSIONS if core_file(v, rdir).is_file()]


def installed_version(rdir: Path | None = None) -> str | None:
    """npm version of the installed 4.2 runtime (None when missing)."""
    pkg = (rdir or runtime_dir()) / "node_modules" / "spine-core-42" / "package.json"
    try:
        return json.loads(pkg.read_text(encoding="utf-8")).get("version")
    except (OSError, ValueError):
        return None


def status() -> dict:
    """{"ok", "node", "versions", "spine_core", "runtime_dir", "reason"}."""
    node = find_node()
    rdir = runtime_dir()
    versions = installed_versions(rdir)
    reason = None
    if not node:
        reason = "Node.js was not found, install it from nodejs.org"
    elif not versions:
        reason = "the Spine runtimes are not installed"
    return {"ok": reason is None, "node": node, "versions": versions,
            "spine_core": installed_version(rdir), "runtime_dir": str(rdir),
            "reason": reason}


# ---------------------------------------------------------------------------
# install
# ---------------------------------------------------------------------------

def _download(url: str, sha256: str, dest: Path, timeout: int = 60) -> None:
    req = urllib.request.Request(url, headers={"User-Agent": "spine-swiss-knife"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310 (pinned https URL)
        data = resp.read()
    got = hashlib.sha256(data).hexdigest()
    if got != sha256:
        raise RuntimeUnavailable("Checksum mismatch for %s (got %s)" % (url, got))
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_suffix(dest.suffix + ".part")
    tmp.write_bytes(data)
    os.replace(tmp, dest)


def install_runtime(timeout: int = 900, legacy: bool = True) -> dict:
    """Install the 4.x runtimes with npm and download the pinned 3.6–3.8 builds."""
    npm = find_npm()
    if not npm:
        raise RuntimeUnavailable("npm was not found (install Node.js from nodejs.org).")
    rdir = runtime_dir()
    rdir.mkdir(parents=True, exist_ok=True)
    shutil.copy2(_resource_dir() / "package.json", rdir / "package.json")
    proc = subprocess.run(
        [npm, "install", "--ignore-scripts", "--no-audit", "--no-fund",
         "--omit=dev", "--loglevel=error"],
        cwd=str(rdir), capture_output=True, text=True, timeout=timeout)
    if proc.returncode != 0:
        raise RuntimeUnavailable("npm install failed: %s"
                                 % (proc.stderr or proc.stdout).strip()[-2000:])
    if legacy:
        for version, (commit, files) in LEGACY_FILES.items():
            for name, (path, sha) in files.items():
                dest = rdir / "legacy" / version / name
                if dest.is_file() and hashlib.sha256(dest.read_bytes()).hexdigest() == sha:
                    continue
                _download(_RAW % (commit, path), sha, dest)
    return status()


# ---------------------------------------------------------------------------
# versions
# ---------------------------------------------------------------------------

def version_key(spine_version) -> str | None:
    """"4.2.43" -> "4.2"; None when the major.minor has no runtime here."""
    parts = str(spine_version or "").split(".")
    if len(parts) < 2:
        return None
    key = "%s.%s" % (parts[0], parts[1])
    return key if key in SUPPORTED_VERSIONS else None


def _read_varint(data: bytes, pos: int) -> tuple:
    result = shift = 0
    while pos < len(data):
        b = data[pos]
        pos += 1
        result |= (b & 0x7F) << shift
        if not b & 0x80:
            return result, pos
        shift += 7
    raise ValueError("truncated varint")


def _read_string(data: bytes, pos: int) -> tuple:
    n, pos = _read_varint(data, pos)
    if n == 0:
        return None, pos
    n -= 1
    return data[pos:pos + n].decode("utf-8", "replace"), pos + n


def skel_version(path: str) -> str | None:
    """Spine editor version stored in a binary .skel (3.x and 4.x headers)."""
    with open(path, "rb") as f:
        data = f.read(256)
    candidates = []
    try:  # 4.0+: 8-byte hash, then the version string
        candidates.append(_read_string(data, 8)[0])
    except (ValueError, IndexError):
        pass
    try:  # 3.x: hash string, then the version string
        _h, pos = _read_string(data, 0)
        candidates.append(_read_string(data, pos)[0])
    except (ValueError, IndexError):
        pass
    for c in candidates:
        if c and len(c) < 16 and c[:1].isdigit() and "." in c:
            return c
    return None


def source_version(source) -> str | None:
    """Spine version of a skeleton dict or a .json / .skel path."""
    if isinstance(source, dict):
        return str((source.get("skeleton") or {}).get("spine") or "") or None
    path = str(source)
    if path.lower().endswith(".skel"):
        return skel_version(path)
    with open(path, "r", encoding="utf-8") as f:
        return str((json.load(f).get("skeleton") or {}).get("spine") or "") or None


def supports(source) -> bool:
    try:
        key = version_key(source_version(source))
    except (OSError, ValueError):
        return False
    if key is None:
        return False
    if not isinstance(source, dict) and str(source).lower().endswith(".skel"):
        return key in BINARY_VERSIONS
    return True


# ---------------------------------------------------------------------------
# running the sampler
# ---------------------------------------------------------------------------

def run(mode: str, source, fps: float = 60, skins=None, animations=None,
        atlas: str | None = None, timeout: float | None = None):
    """Yield the sampler's records for ``source`` (a skeleton dict, or a path
    to a .json / .skel file).  Raises RuntimeUnavailable."""
    st = status()
    if not st["ok"]:
        raise RuntimeUnavailable(st["reason"])
    try:
        ver = source_version(source)
    except (OSError, ValueError) as e:
        raise RuntimeUnavailable("Cannot read the skeleton: %s" % e)
    key = version_key(ver)
    if key is None:
        raise RuntimeUnavailable("Spine %s has no runtime here (supported: %s)."
                                 % (ver or "?", ", ".join(SUPPORTED_VERSIONS)))
    if key not in st["versions"]:
        raise RuntimeUnavailable("The Spine %s runtime is not installed (run the runtime setup)." % key)
    binary = not isinstance(source, dict) and str(source).lower().endswith(".skel")
    if binary and key not in BINARY_VERSIONS:
        raise RuntimeUnavailable("The Spine %s runtime cannot read binary .skel files." % key)
    opts = {"fps": fps, "skins": list(skins) if skins else None,
            "anims": list(animations) if animations else None,
            "input": None if isinstance(source, dict) else str(source),
            "binary": binary, "atlas": atlas}
    cmd = [st["node"], str(_resource_dir() / "sampler.mjs"), st["runtime_dir"], key,
           mode, json.dumps(opts)]
    kwargs = {}
    if os.name == "nt":
        kwargs["creationflags"] = 0x08000000  # CREATE_NO_WINDOW
    proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE, text=True, encoding="utf-8",
                            bufsize=1 << 16, **kwargs)
    try:
        payload = json.dumps(source) if isinstance(source, dict) else ""

        def feed():
            try:
                proc.stdin.write(payload)
                proc.stdin.close()
            except (BrokenPipeError, OSError):
                pass

        threading.Thread(target=feed, daemon=True).start()
        error = None
        for line in proc.stdout:
            if not line.strip():
                continue
            rec = json.loads(line)
            if rec.get("t") == "error":
                error = rec.get("msg", "unknown error")
                continue
            yield rec
        proc.wait(timeout=timeout)
        if error or proc.returncode:
            err = error or proc.stderr.read()
            raise RuntimeUnavailable("Spine runtime: %s" % str(err).strip()[:2000])
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait()
        for stream in (proc.stdout, proc.stderr):
            try:
                stream.close()
            except OSError:
                pass


def iter_samples(spine_data, fps: float, skins=None, animations=None,
                 timeout: float | None = None):
    """Records of the ``size`` mode (kept for the Size Analyzer)."""
    return run("size", spine_data, fps=fps, skins=skins, animations=animations,
               timeout=timeout)


def info(source) -> dict:
    """Skeleton summary read by the runtime (works for .skel files too)."""
    for rec in run("info", source):
        if rec.get("t") == "info":
            return rec
    raise RuntimeUnavailable("The runtime returned no skeleton info.")


def load_check(source, atlas: str | None = None) -> dict:
    """Load the skeleton (and resolve every region in ``atlas``) exactly like a
    game would.  {"ok": bool, "error": str|None, "version": key}."""
    try:
        for rec in run("load", source, atlas=atlas):
            if rec.get("t") == "load":
                return {"ok": True, "error": None}
    except RuntimeUnavailable as e:
        msg = str(e)
        if msg.startswith("Spine runtime: "):
            return {"ok": False, "error": msg[len("Spine runtime: "):]}
        raise
    return {"ok": False, "error": "no answer from the runtime"}


def animation_bounds(source, fps: float = 30, skins=None, animations=None) -> list:
    """[{skin, animation (None = setup pose), x, y, w, h}] over all sampled frames."""
    return [{"skin": r["s"], "animation": r["a"], "x": r["x"], "y": r["y"],
             "w": r["w"], "h": r["h"]}
            for r in run("bounds", source, fps=fps, skins=skins, animations=animations)
            if r.get("t") == "bounds"]

