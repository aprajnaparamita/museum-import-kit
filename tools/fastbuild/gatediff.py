#!/usr/bin/env python3
"""gatediff.py -- fast block-set comparison of two worlds for gate G4.

For every job in a plan, compares world A and world B over the job's block
set S. A block pair counts as equal when the decompressed blocks are
byte-identical except the 4-byte save timestamp (flags u8, lighting u16,
timestamp u32 at offset 3). Only blocks that differ are fully decoded
(blockfmt.parse_block), and their differences are counted the way
worlddiff.py counts them: node names, param2, light, metadata, object
counts. Blocks present on one side only are counted per side.

Each block is counted once, under the first job (plan order) whose S holds
it, so overlapping S sets aren't double counted.

usage: gatediff.py A_world B_world plan.json [--json] [--examples N]
"""

import argparse
import json
import os
import sqlite3
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from blockfmt import Zstd, parse_block  # noqa: E402


def blocks_in(con, b):
    q = ("SELECT x, y, z, data FROM blocks WHERE x BETWEEN ? AND ? AND z BETWEEN ? AND ? AND y BETWEEN ? AND ?")
    return {(x, y, z): bytes(d) for x, y, z, d in con.execute(q, (b[0], b[3], b[2], b[5], b[1], b[4]))}


def masked(raw):
    return raw[:3] + raw[7:]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("a")
    ap.add_argument("b")
    ap.add_argument("plan")
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--examples", type=int, default=5)
    ap.add_argument("--pairs", type=int, default=40, help="print the N most common (A name, B name) differences")
    args = ap.parse_args()
    z = Zstd()
    ca = sqlite3.connect("file:%s?mode=ro" % os.path.join(args.a, "map.sqlite"), uri=True)
    cb = sqlite3.connect("file:%s?mode=ro" % os.path.join(args.b, "map.sqlite"), uri=True)
    plan = json.load(open(args.plan))
    seen = set()
    pair_count = {}
    per = []
    total = {}
    for job in plan["jobs"]:
        r = {"base": job["base"], "blocks": 0, "equal": 0, "differ": 0, "a_only": 0, "b_only": 0,
             "names": 0, "param2": 0, "light": 0, "meta": 0, "objects": 0, "light_only_blocks": 0,
             "ungenerated": 0,
             "examples": []}
        for box in job["S"]:
            A = blocks_in(ca, box)
            B = blocks_in(cb, box)
            for key in set(A) | set(B):
                if key in seen:
                    continue
                seen.add(key)
                r["blocks"] += 1
                if key not in B:
                    r["a_only"] += 1
                    continue
                if key not in A:
                    r["b_only"] += 1
                    continue
                ra, rb = z.decompress(A[key]), z.decompress(B[key])
                if masked(ra) == masked(rb):
                    r["equal"] += 1
                    continue
                pa, pb = parse_block(ra, decompress=False), parse_block(rb, decompress=False)
                # A block not yet generated on either side (flags bit 3) is
                # mapgen state, not content: the shell around a generated
                # area, filled in when its own mapchunk is generated. Count
                # it separately; it carries no node differences.
                if (pa["flags"] & 8) or (pb["flags"] & 8):
                    r["ungenerated"] += 1
                    continue
                nn = 0
                for x, y in zip(pa["nodes"], pb["nodes"]):
                    if x[0] != y[0]:
                        nn += 1
                        pk = (x[0], y[0])
                        pair_count[pk] = pair_count.get(pk, 0) + 1
                n2 = sum(1 for x, y in zip(pa["nodes"], pb["nodes"]) if x[2] != y[2])
                nl = sum(1 for x, y in zip(pa["nodes"], pb["nodes"]) if x[1] != y[1])
                nm = int(pa["meta"] != pb["meta"])
                no = int(len(pa["objects"]) != len(pb["objects"]))
                if nn == n2 == nm == no == 0:
                    if nl:
                        r["light_only_blocks"] += 1
                    else:
                        r["equal"] += 1  # flags/lighting_complete/name-map order only
                        continue
                r["differ"] += 1
                r["names"] += nn
                r["param2"] += n2
                r["light"] += nl
                r["meta"] += nm
                r["objects"] += no
                if len(r["examples"]) < args.examples and (nn or n2 or nm or no):
                    r["examples"].append({"block": key, "names": nn, "param2": n2, "meta": nm, "objects": no})
        per.append(r)
        for k, v in r.items():
            if isinstance(v, int):
                total[k] = total.get(k, 0) + v
    top = sorted(pair_count.items(), key=lambda kv: -kv[1])
    if args.json:
        print(json.dumps({"total": total, "per_base": per,
                          "pairs": [[a, b, n] for (a, b), n in top[:args.pairs]],
                          "pairs_all": len(top)}, indent=1))
        return
    print("total: " + " ".join("%s=%d" % kv for kv in total.items()))
    for r in per:
        print("  %-42s blocks=%d equal=%d differ=%d a_only=%d b_only=%d names=%d param2=%d light=%d "
              "light_only=%d meta=%d objects=%d" % (
                  r["base"][:42], r["blocks"], r["equal"], r["differ"], r["a_only"], r["b_only"], r["names"],
                  r["param2"], r["light"], r["light_only_blocks"], r["meta"], r["objects"]))
        for e in r["examples"]:
            print("      e.g. block %s: %s" % (e["block"], e))
    print("most common name differences (A -> B), %d kinds:" % len(top))
    for (a, b), n in top[:args.pairs]:
        print("  %9d  %s -> %s" % (n, a, b))


if __name__ == "__main__":
    main()
