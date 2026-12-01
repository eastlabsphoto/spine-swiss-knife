// Spine Swiss Knife — sampler on the official Spine Runtimes (spine-ts 3.6 – 4.2).
//
// Usage: node sampler.mjs <runtime_dir> <version> <mode> '<options json>'
//   version: 3.6 | 3.7 | 3.8 | 4.0 | 4.1 | 4.2
//   mode:    size | frames | bounds | info | load
//   options: {fps, skins: [..]|null, anims: [..]|null, input: path|null,
//             binary: bool, atlas: path|null}
// Without options.input the skeleton JSON is read from stdin.
//
// Output: one JSON record per line (see spine_runtime.py for the consumers):
//   {"t":"info", ...}                         skeleton summary + every attachment
//   {"t":"att","id","kind","slot","name","uvs","tris","seq"}   attachment definition
//   {"t":"f","s","a","tm","i":[[id,key,alpha,verts],..]}       mode size
//   {"t":"f","s","a","tm","i":[[id,key,[r,g,b,a],blend,verts,clipEnd],..]}  mode frames
//   {"t":"setup","s","i":[[id,key,slot,verts],..]}             mode size
//   {"t":"bounds","s","a","x","y","w","h"}                      mode bounds
//   {"t":"load","ok":true}                                      mode load
//   {"t":"p","done","total"} / {"t":"error","msg"} / {"t":"done","frames"}
//
// Images are not needed: every attachment gets a 1x1 region spanning UV 0..1,
// so world vertices match the skeleton and mesh UVs are the skeleton's own.

import { pathToFileURL } from "node:url";
import { join } from "node:path";
import { readFileSync, existsSync } from "node:fs";
import vm from "node:vm";

const [runtimeDir, version, mode, optsArg = "{}"] = process.argv.slice(2);
const opts = JSON.parse(optsArg);
const out = (rec) => process.stdout.write(JSON.stringify(rec) + "\n");
const r3 = (v) => Math.round(v * 1000) / 1000;

function runScript(file) {
  const code = readFileSync(file, "utf8");
  const sandbox = { console, setTimeout, clearTimeout };
  vm.createContext(sandbox);
  vm.runInContext(code + "\n;this.spine = spine;", sandbox, { filename: file });
  return sandbox.spine;
}

async function loadSpine() {
  if (version.startsWith("3.")) return runScript(join(runtimeDir, "legacy", version, "spine-core.js"));
  const dist = join(runtimeDir, "node_modules", "spine-core-" + version.replace(".", ""), "dist");
  if (existsSync(join(dist, "iife", "spine-core.js"))) return runScript(join(dist, "iife", "spine-core.js"));
  return import(pathToFileURL(join(dist, "index.js")).href);
}

function readStdin() {
  return new Promise((resolve, reject) => {
    const chunks = [];
    process.stdin.on("data", (c) => chunks.push(c));
    process.stdin.on("end", () => resolve(Buffer.concat(chunks).toString("utf8")));
    process.stdin.on("error", reject);
  });
}

async function main() {
  const spine = await loadSpine();
  const {
    Skeleton, AnimationState, AnimationStateData, RegionAttachment, MeshAttachment,
    ClippingAttachment, BoundingBoxAttachment, PathAttachment, PointAttachment,
    TextureRegion, Vector2,
  } = spine;
  const Physics = spine.Physics;
  const uwt = (skeleton, how) => (Physics ? skeleton.updateWorldTransform(Physics[how])
                                          : skeleton.updateWorldTransform());
  const regionUsesSlot = /computeWorldVertices\s*\(\s*slot|function\s*\(\s*slot/.test(
    RegionAttachment.prototype.computeWorldVertices.toString());

  const fakeTexture = {
    setFilters() {}, setWraps() {}, dispose() {},
    getImage() { return { width: 1, height: 1 }; },
  };
  const fakeRegion = () => {
    const r = new TextureRegion();
    r.u = 0; r.v = 0; r.u2 = 1; r.v2 = 1;
    r.width = r.height = r.originalWidth = r.originalHeight = 1;
    r.offsetX = r.offsetY = 0; r.rotate = false; r.degrees = 0;
    r.texture = fakeTexture; r.renderObject = r;
    return r;
  };
  const fillSequence = (sequence) => {
    for (let i = 0; i < sequence.regions.length; i++) sequence.regions[i] = fakeRegion();
  };
  const fakeLoader = {
    newRegionAttachment(skin, name, path, sequence) {
      const a = new RegionAttachment(name, path);
      if (sequence) fillSequence(sequence);
      else if (typeof a.setRegion === "function") a.setRegion(fakeRegion());
      else a.region = fakeRegion();
      return a;
    },
    newMeshAttachment(skin, name, path, sequence) {
      const a = new MeshAttachment(name, path);
      if (sequence) fillSequence(sequence); else a.region = fakeRegion();
      return a;
    },
    newBoundingBoxAttachment: (skin, name) => new BoundingBoxAttachment(name),
    newPathAttachment: (skin, name) => new PathAttachment(name),
    newPointAttachment: (skin, name) => new PointAttachment(name),
    newClippingAttachment: (skin, name) => new ClippingAttachment(name),
  };

  // ── load skeleton data ──
  const readData = (loader) => {
    if (opts.binary) {
      if (!spine.SkeletonBinary) throw new Error("Spine " + version + " runtime cannot read binary .skel files");
      const bytes = new Uint8Array(readFileSync(opts.input));
      return new spine.SkeletonBinary(loader).readSkeletonData(bytes);
    }
    return new spine.SkeletonJson(loader).readSkeletonData(skeletonText);
  };
  const skeletonText = opts.binary ? null : (opts.input ? readFileSync(opts.input, "utf8") : await readStdin());

  if (mode === "load") {
    readData(fakeLoader);
    if (opts.atlas) {
      const text = readFileSync(opts.atlas, "utf8");
      const atlas = spine.TextureAtlas.length >= 2
        ? new spine.TextureAtlas(text, () => fakeTexture)
        : new spine.TextureAtlas(text);
      readData(new spine.AtlasAttachmentLoader(atlas));
    }
    out({ t: "load", ok: true });
    return;
  }

  const data = readData(fakeLoader);
  const skeleton = new Skeleton(data);
  const state = new AnimationState(new AnimationStateData(data));
  const fps = Math.max(1, Number(opts.fps) || 60);
  const dt = 1 / fps;
  const textured = (a) => a instanceof RegionAttachment || a instanceof MeshAttachment;
  const active = (slot) => slot.bone.active !== false;

  const seqKeys = (a) => {
    const seq = a.sequence;
    if (!seq) return null;
    const keys = [];
    for (let i = 0; i < seq.regions.length; i++) keys.push(seq.getPath(a.path, i));
    return keys;
  };
  const skinEntries = (skin) => {
    if (typeof skin.getAttachments === "function") return skin.getAttachments();
    const entries = [];
    (skin.attachments || []).forEach((map, slotIndex) => {
      if (!map) return;
      for (const name in map) if (map[name]) entries.push({ slotIndex, name, attachment: map[name] });
    });
    return entries;
  };

  // ── info: summary + every attachment ──
  {
    const atts = [];
    for (const skin of data.skins) {
      for (const e of skinEntries(skin)) {
        const a = e.attachment;
        if (!textured(a)) continue;
        atts.push({ skin: skin.name, slot: data.slots[e.slotIndex].name, name: e.name,
                    kind: a instanceof MeshAttachment ? "mesh" : "region",
                    keys: seqKeys(a) || [a.path || e.name], w: r3(a.width || 0), h: r3(a.height || 0) });
      }
    }
    out({
      t: "info", version: data.version, hash: data.hash,
      bones: data.bones.length, slots: data.slots.length,
      skins: data.skins.map((s) => s.name),
      animations: data.animations.map((a) => ({ name: a.name, duration: r3(a.duration) })),
      events: data.events.map((e) => e.name),
      ik: (data.ikConstraints || []).length, transform: (data.transformConstraints || []).length,
      path: (data.pathConstraints || []).length, physics: (data.physicsConstraints || []).length,
      width: r3(data.width || 0), height: r3(data.height || 0), fps: data.fps || 0,
      attachments: atts,
    });
  }
  if (mode === "info") { out({ t: "done", frames: 0 }); return; }

  const wantSkins = opts.skins ? new Set(opts.skins) : null;
  const wantAnims = opts.anims ? new Set(opts.anims) : null;
  let skins = data.skins.filter((s) => !wantSkins || wantSkins.has(s.name));
  if (!wantSkins) {
    const others = skins.filter((s) => s.name !== "default");
    if (others.length) skins = others;
  }
  const anims = data.animations.filter((a) => !wantAnims || wantAnims.has(a.name));

  const ids = new Map();
  const attId = (slot, name, a) => {
    let id = ids.get(a);
    if (id !== undefined) return id;
    id = ids.size;
    ids.set(a, id);
    const rec = { t: "att", id, slot: slot.data.name, name };
    if (a instanceof MeshAttachment) {
      rec.kind = "mesh";
      rec.uvs = Array.from(a.regionUVs, r3);
      rec.tris = Array.from(a.triangles);
    } else if (a instanceof ClippingAttachment) {
      rec.kind = "clip";
    } else {
      rec.kind = "region";
    }
    const sk = seqKeys(a);
    if (sk) rec.seq = sk;
    out(rec);
    return id;
  };
  const imageKey = (slot, a) => {
    const seq = a.sequence;
    if (!seq) return a.path || a.name;
    let index = slot.sequenceIndex === -1 || slot.sequenceIndex === undefined ? seq.setupIndex : slot.sequenceIndex;
    index = Math.max(0, Math.min(index, seq.regions.length - 1));
    return seq.getPath(a.path, index);
  };

  let buf = new Float32Array(8192);
  const worldVerts = (slot, a) => {
    let n;
    if (a instanceof RegionAttachment) {
      a.computeWorldVertices(regionUsesSlot ? slot : slot.bone, buf, 0, 2);
      n = 8;
    } else {
      n = a.worldVerticesLength;
      if (n > buf.length) buf = new Float32Array(n * 2);
      a.computeWorldVertices(slot, 0, n, buf, 0, 2);
    }
    const v = new Array(n);
    for (let i = 0; i < n; i++) v[i] = r3(buf[i]);
    return v;
  };

  let frames = 0;
  const offset = new Vector2(), size = new Vector2(), temp = [];
  let bounds = null;

  const snapshot = (skinName, animName, time) => {
    frames++;
    if (mode === "bounds") {
      skeleton.getBounds(offset, size, temp);
      if (!Number.isFinite(offset.x) || !Number.isFinite(size.x) || size.x < 0) return;
      const x2 = offset.x + size.x, y2 = offset.y + size.y;
      if (!bounds) bounds = [offset.x, offset.y, x2, y2];
      else bounds = [Math.min(bounds[0], offset.x), Math.min(bounds[1], offset.y),
                     Math.max(bounds[2], x2), Math.max(bounds[3], y2)];
      return;
    }
    const items = [];
    for (const slot of skeleton.drawOrder) {
      if (!active(slot)) continue;
      const a = slot.getAttachment();
      if (!a) continue;
      if (mode === "frames") {
        if (a instanceof ClippingAttachment) {
          items.push([attId(slot, a.name, a), null, null, 0, worldVerts(slot, a),
                      a.endSlot ? a.endSlot.name : null]);
          continue;
        }
        if (!textured(a)) continue;
        const c = slot.color, ac = a.color || { r: 1, g: 1, b: 1, a: 1 };
        items.push([attId(slot, a.name, a), imageKey(slot, a),
                    [r3(c.r * ac.r), r3(c.g * ac.g), r3(c.b * ac.b), r3(c.a * ac.a)],
                    slot.data.blendMode | 0, worldVerts(slot, a), null]);
      } else {
        if (!textured(a)) continue;
        let alpha = slot.color.a;
        if (a.color) alpha *= a.color.a;
        items.push([attId(slot, a.name, a), imageKey(slot, a), r3(alpha), worldVerts(slot, a)]);
      }
    }
    out({ t: "f", s: skinName, a: animName, tm: r3(time), i: items });
  };
  const flushBounds = (skinName, animName) => {
    if (mode !== "bounds") return;
    if (bounds) out({ t: "bounds", s: skinName, a: animName, x: r3(bounds[0]), y: r3(bounds[1]),
                      w: r3(bounds[2] - bounds[0]), h: r3(bounds[3] - bounds[1]) });
    bounds = null;
  };

  const total = skins.length * (anims.length + 1);
  let done = 0;
  for (const skin of skins) {
    skeleton.setSkin(skin);
    skeleton.setToSetupPose();
    state.clearTracks();
    skeleton.time = 0;
    uwt(skeleton, "reset");
    snapshot(skin.name, null, 0);
    flushBounds(skin.name, null);

    if (mode === "size") {
      const setupItems = [];
      const seen = new Set();
      const entries = skinEntries(skin);
      if (data.defaultSkin && data.defaultSkin !== skin) entries.push(...skinEntries(data.defaultSkin));
      for (const e of entries) {
        const slot = skeleton.slots[e.slotIndex];
        const a = e.attachment;
        if (!slot || !textured(a) || seen.has(a) || !active(slot)) continue;
        seen.add(a);
        const prevAtt = slot.getAttachment();
        const prevSeq = slot.sequenceIndex;
        slot.setAttachment(a);
        setupItems.push([attId(slot, e.name, a), imageKey(slot, a), slot.data.name, worldVerts(slot, a)]);
        slot.setAttachment(prevAtt);
        if (prevSeq !== undefined) slot.sequenceIndex = prevSeq;
      }
      out({ t: "setup", s: skin.name, i: setupItems });
    }
    out({ t: "p", done: ++done, total });

    for (const anim of anims) {
      skeleton.setToSetupPose();
      state.clearTracks();
      skeleton.time = 0;
      state.setAnimation(0, anim.name, false);
      state.apply(skeleton);
      uwt(skeleton, "reset");
      snapshot(skin.name, anim.name, 0);
      const duration = anim.duration;
      if (duration > 0) {
        for (let t = 0; t < duration - 1e-9; t += dt) {
          const step = Math.min(dt, duration - t);
          state.update(step);
          state.apply(skeleton);
          if (typeof skeleton.update === "function") skeleton.update(step);
          uwt(skeleton, "update");
          snapshot(skin.name, anim.name, t + step);
        }
      }
      flushBounds(skin.name, anim.name);
      out({ t: "p", done: ++done, total });
    }
  }
  out({ t: "done", frames });
}

main().catch((err) => {
  out({ t: "error", msg: err && err.message ? String(err.message) : String(err),
        stack: err && err.stack ? String(err.stack) : null });
  process.exitCode = 1;
});
