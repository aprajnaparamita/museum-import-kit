#!/usr/bin/env python3
"""layout.py -- keep each run's base positions out of the repo.

A manifest entry mixes two kinds of data:

  catalog  what the base is: name, source paths, source origin, chunk
           bounds, footprint, warp point. The same for every run.
           Committed, under catalog/.
  layout   where this run puts it: dest_anchor_x, dest_anchor_z,
           dest_y_offset, dest_bbox. Different for every seed, and secret:
           it says where every base is. Never committed; manifest/ is
           ignored by git.

Commands:

  split <manifest.json> <catalog_out.json> <layout_out.json>
      Separate an existing manifest into the two halves.

  merge <catalog.json> <layout.json> <manifest_out.json>
      Rebuild the manifest the import tools read. Fails if a catalog base
      has no position in the layout.

  patches-to-source <manifest.json> <world_patches.json> <out.json>
      Convert base patches recorded in world coordinates (a hand-fix made
      in a running world) to the capture's own coordinates, so they apply
      to any layout. spawnimport maps them back at import time.
"""
import json
import sys

LAYOUT_KEYS = ("dest_anchor_x", "dest_anchor_z", "dest_y_offset", "dest_bbox")
# spawnimport places End captures this far above the band (setting
# spawnimport_end_island_lift, default 14).
END_LIFT = 14


def load(path):
    with open(path) as f:
        return json.load(f)


def save(path, data):
    with open(path, "w") as f:
        json.dump(data, f, indent=2, ensure_ascii=False)
        f.write("\n")


def is_layout_key(k):
    return k in LAYOUT_KEYS or k.startswith("dest_")


def split(manifest_path, catalog_path, layout_path):
    manifest = load(manifest_path)
    names = [e["display_name"] for e in manifest]
    dupes = sorted({n for n in names if names.count(n) > 1})
    if dupes:
        sys.exit("duplicate display_name in %s: %s" % (manifest_path, dupes))
    catalog = [{k: v for k, v in e.items() if not is_layout_key(k)} for e in manifest]
    layout = {"bases": {e["display_name"]: {k: v for k, v in e.items() if is_layout_key(k)}
                        for e in manifest}}
    save(catalog_path, catalog)
    save(layout_path, layout)
    print("%s: %d bases -> %s + %s" % (manifest_path, len(manifest), catalog_path, layout_path))


def merge(catalog_path, layout_path, manifest_path):
    catalog = load(catalog_path)
    bases = load(layout_path)["bases"]
    missing = [e["display_name"] for e in catalog if e["display_name"] not in bases]
    if missing:
        sys.exit("layout %s has no position for %d base(s): %s"
                 % (layout_path, len(missing), ", ".join(missing[:5])))
    out = []
    for e in catalog:
        pos = bases[e["display_name"]]
        merged = {}
        for k, v in e.items():
            merged[k] = v
            if k == "origin_z":
                merged.update(pos)
        merged.update({k: v for k, v in pos.items() if k not in merged})
        out.append(merged)
    save(manifest_path, out)
    print("%s + %s -> %s (%d bases)" % (catalog_path, layout_path, manifest_path, len(out)))


def patches_to_source(manifest_path, patches_path, out_path):
    by_name = {e["display_name"]: e for e in load(manifest_path)}
    patches = load(patches_path)
    if patches.get("_space") == "source":
        sys.exit("%s is already in source space" % patches_path)
    out = {"_space": "source"}
    for name, plist in patches.items():
        if name.startswith("_"):
            continue
        e = by_name.get(name)
        if e is None:
            sys.exit("base %r is not in %s" % (name, manifest_path))
        dy = e.get("dest_y_offset", 0) + (END_LIFT if e.get("dimension_type") == "end" else 0)

        def src(x, y, z):
            return [x - e["dest_anchor_x"] + e["origin_x"], y - dy, z - e["dest_anchor_z"] + e["origin_z"]]

        conv = []
        for pt in plist:
            pt = dict(pt)
            if "nodes" in pt:
                pt["nodes"] = [dict(n, pos=src(*n["pos"])) for n in pt["nodes"]]
            if "box" in pt:
                b = pt["box"]
                pt["box"] = src(*b[:3]) + src(*b[3:])
            conv.append(pt)
        out[name] = conv
    save(out_path, out)
    print("%s -> %s (%d bases, source space)" % (patches_path, out_path, len(out) - 1))


def main(argv):
    cmds = {"split": (split, 3), "merge": (merge, 3), "patches-to-source": (patches_to_source, 3)}
    if len(argv) < 2 or argv[1] not in cmds or len(argv) - 2 != cmds[argv[1]][1]:
        sys.exit(__doc__)
    fn, _ = cmds[argv[1]]
    fn(*argv[2:])


if __name__ == "__main__":
    main(sys.argv)
