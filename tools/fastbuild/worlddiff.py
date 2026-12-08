#!/usr/bin/env python3
"""worlddiff.py -- compare two Luanti worlds block-for-block (PLAN-fast-build.md 0.7).

Reports mismatches separately, the way the gates need them:

    names    node name differs (content id through the block's name map)
    param2   param2 differs (rotation/colour/etc.)
    light    param1 differs (daylight and artificial light, packed 4+4 bits)
    meta     node metadata differs (string vars + inventory text)
    objects  static-object count differs

Usage:
  worlddiff.py A B [--region x0,z0,x1,z1] [--manifest M.json] [--shift dx,dz]
               [--json]

  --region     compare one node-space rectangle (x0 <= x <= x1, z0 <= z <= z1)
  --manifest   compare every base's dest_bbox from a museum manifest, and
               report per base
  --shift dx,dz  compare A node (x,y,z) against B node (x+dx, y, z+dz);
               node offsets, used for gate G2's alignment check (A5)
  --json       machine-readable output

Missing blocks count too: A-only blocks have every node counted under
`a_only_nodes`, B-only blocks under `b_only_nodes`.
"""

import argparse
import json
import math
import sys

from blockfmt import parse_block

SHIFT_DX = 0
SHIFT_DZ = 0


def block_range(x0, x1):
    return math.floor(x0 / 16.0), math.floor(x1 / 16.0)


def query_blocks(db_path, bx0, bx1, bz0, bz1):
    import sqlite3
    con = sqlite3.connect(db_path)
    try:
        cur = con.execute(
            "SELECT x, y, z, data FROM blocks WHERE x >= ? AND x <= ? AND z >= ? AND z <= ?",
            (bx0, bx1, bz0, bz1))
        return {(r[0], r[1], r[2]): bytes(r[3]) for r in cur}
    finally:
        con.close()


def node_at(nodes, lx, ly, lz):
    # Luanti block data order: z * 256 + y * 16 + x
    return nodes[lz * 256 + ly * 16 + lx]


def compare_block(name_a, nodes_a, meta_a, objs_a, name_b, nodes_b, meta_b, objs_b, shift):
    """Compare two decoded blocks node by node. Returns a mismatch dict."""
    m = {"names": 0, "param2": 0, "light": 0, "meta": 0, "objects": 0, "nodes": 0}
    # B block that covers A's shifted nodes: shift is < 16, so B is this
    # block or a direct x/z neighbour. Here both blocks are already the
    # right pair for the (dx,dz) = (0,0) case; shifted callers pre-map.
    for lz in range(16):
        for ly in range(16):
            for lx in range(16):
                a = node_at(nodes_a, lx, ly, lz)
                b = node_at(nodes_b, lx, ly, lz)
                m["nodes"] += 1
                if a[0] != b[0]:
                    m["names"] += 1
                if a[2] != b[2]:
                    m["param2"] += 1
                if a[1] != b[1]:
                    m["light"] += 1
    if meta_a != meta_b:
        m["meta"] = 1
    if len(objs_a) != len(objs_b):
        m["objects"] = 1
    return m


def diff_region(a_db, b_db, x0, z0, x1, z1, shift=(0, 0)):
    dx, dz = shift
    bx0, bx1 = block_range(x0, x1)
    bz0, bz1 = block_range(z0, z1)
    # B region is the shifted rectangle, plus one block of slack
    bb0, bb1 = block_range(x0 + dx, x1 + dx)
    bzb0, bzb1 = block_range(z0 + dz, z1 + dz)

    a_blocks = query_blocks(a_db, bx0, bx1, bz0, bz1)
    b_blocks = query_blocks(b_db, bb0 - 1, bb1 + 1, bzb0 - 1, bzb1 + 1)

    b_cache = {}
    res = {"names": 0, "param2": 0, "light": 0, "meta": 0, "objects": 0,
           "nodes": 0, "a_only_nodes": 0, "b_only_nodes": 0,
           "a_blocks": len(a_blocks), "b_blocks": len(b_blocks)}

    for (bx, by, bz), blob in sorted(a_blocks.items()):
        a = parse_block(blob)
        # For each of the 16*16 columns, the shifted B block index may be
        # bx or bx +/- 1 (same for z), since |dx|,|dz| < 16.
        b_used = set()
        for lz in range(16):
            for lx in range(16):
                nx = bx * 16 + lx + dx
                nz = bz * 16 + lz + dz
                nbx, nbz = math.floor(nx / 16.0), math.floor(nz / 16.0)
                b_used.add((nbx, by, nbz))

        per_col = {key: None for key in b_used}
        for key in b_used:
            if key not in b_cache:
                b_cache[key] = parse_block(b_blocks[key]) if key in b_blocks else None
            per_col[key] = b_cache[key]

        for lz in range(16):
            for ly in range(16):
                for lx in range(16):
                    a_node = node_at(a["nodes"], lx, ly, lz)
                    nx = bx * 16 + lx + dx
                    nz = bz * 16 + lz + dz
                    nbx, nbz = math.floor(nx / 16.0), math.floor(nz / 16.0)
                    b = per_col[(nbx, by, nbz)]
                    res["nodes"] += 1
                    if b is None:
                        res["a_only_nodes"] += 1
                        continue
                    nb_lx = nx - nbx * 16
                    nb_lz = nz - nbz * 16
                    b_node = node_at(b["nodes"], nb_lx, ly, nb_lz)
                    if a_node[0] != b_node[0]:
                        res["names"] += 1
                    if a_node[2] != b_node[2]:
                        res["param2"] += 1
                    if a_node[1] != b_node[1]:
                        res["light"] += 1
        # metadata + objects are block-scoped: compare A block against the
        # B block at the same block index (shift is sub-block for these)
        nbx, nbz = math.floor((bx * 16 + dx) / 16.0), math.floor((bz * 16 + dz) / 16.0)
        b0 = b_cache.get((nbx, by, nbz))
        b0 = b0 if b0 is not None else (b_cache[(nbx, by, nbz)] if (nbx, by, nbz) in b_cache else None)
        # (redundant lookups are cheap; the dict above already holds the
        # decoded block for that column)
        if b0 is None:
            b0 = parse_block(b_blocks[(nbx, by, nbz)]) if (nbx, by, nbz) in b_blocks else None
            b_cache[(nbx, by, nbz)] = b0
        if b0 is not None:
            if a["meta"] != b0["meta"]:
                res["meta"] += 1
            if len(a["objects"]) != len(b0["objects"]):
                res["objects"] += 1
        b_cache.clear()

    # B-only blocks (in B region, not matched by any A block)
    b_region_keys = set()
    for (bx, by, bz) in b_blocks:
        # an A node maps here iff its world x/z lies in the A region and
        # the shifted coordinate lands in this block's span
        b_region_keys.add((bx, by, bz))
    matched = set()
    for (bx, by, bz) in a_blocks:
        for lz in (0, 15):
            for lx in (0, 15):
                nx = bx * 16 + lx + dx
                nz = bz * 16 + lz + dz
                matched.add((math.floor(nx / 16.0), by, math.floor(nz / 16.0)))
    for key in b_region_keys - matched:
        b = parse_block(b_blocks[key])
        res["b_only_nodes"] += len(b["nodes"])
    return res


def manifest_bases(mpath):
    d = json.load(open(mpath))
    out = []
    for e in d:
        bb = e.get("dest_bbox")
        if bb:
            out.append((e.get("display_name"), bb["x_min"], bb["z_min"],
                        bb["x_max"], bb["z_max"]))
    return out


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("a")
    ap.add_argument("b")
    ap.add_argument("--region", help="x0,z0,x1,z1")
    ap.add_argument("--manifest")
    ap.add_argument("--shift", default="0,0", help="dx,dz node offsets")
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args()

    dx, dz = (int(v) for v in args.shift.split(","))
    regions = []
    if args.region:
        x0, z0, x1, z1 = (int(v) for v in args.region.split(","))
        regions.append(("region", x0, z0, x1, z1))
    if args.manifest:
        regions.extend(manifest_bases(args.manifest))

    if not regions:
        print("give --region or --manifest", file=sys.stderr)
        sys.exit(2)

    grand = None
    per = []
    for name, x0, z0, x1, z1 in regions:
        r = diff_region(args.a, args.b, x0, z0, x1, z1, (dx, dz))
        per.append({"name": name, **r})
        if grand is None:
            grand = dict(r)
        else:
            for k in grand:
                grand[k] += r[k]

    if args.json:
        print(json.dumps({"total": grand, "per_base": per}, indent=2))
    else:
        print("total: " + " ".join("%s=%d" % (k, v) for k, v in grand.items()))
        for p in per:
            print("  %-40s names=%d param2=%d light=%d meta=%d objects=%d nodes=%d" % (
                p["name"], p["names"], p["param2"], p["light"], p["meta"],
                p["objects"], p["nodes"]))


if __name__ == "__main__":
    main()
