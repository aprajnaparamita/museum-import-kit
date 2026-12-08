#!/usr/bin/env python3
"""gatereport.py -- judge gate G4 from two gatediff.py --json outputs.

  gatereport.py PAR_VS_SERIAL.json PAR_VS_PAR.json

The second file is the noise baseline: two identical parallel builds.
Mineclonia's ore placement and tree/water spill differ run to run, so node
differences are split into
  natural  both names are natural terrain (stone variants, ores, deepslate,
           tuff, dirt/sand/gravel, vegetation, liquids, air, snow/ice)
  other    anything else: imported blocks, structures, merge materials
and each class is compared against the baseline. The gate passes when the
parallel-vs-serial "other" differences, metadata and object counts are within
TOLERANCE x the baseline (plus a small absolute floor).
"""

import json
import re
import sys

NATURAL = re.compile(
    r"^(air|ignore"
    r"|mcl_core:(stone|stone_with_\w+|granite|diorite|andesite|dirt|coarse_dirt|dirt_with_grass\w*|podzol|mycelium"
    r"|gravel|sand|redsand|sandstone|redsandstone|clay|water_\w+|lava_\w+|snow\w*|ice|packed_ice|vine|cobweb"
    r"|deadbush|cactus|reeds|bedrock)"
    r"|mcl_copper:stone_with_copper|mcl_deepslate:\w+|mcl_amethyst:\w+|mcl_dripstone:\w+"
    r"|mcl_trees:(leaves|tree|wood|bark|sapling)_\w+|mcl_flowers:\w+|mcl_mushrooms:\w+|mcl_lush_caves:\w+"
    r"|mcl_ocean:(kelp|seagrass|sea_pickle|\w*coral)\w*|mcl_mud:\w+|mcl_moss:\w+|mcl_farming:\w+"
    r"|mcl_sculk:\w+|mcl_powder_snow:\w+|mcl_cherry_blossom:\w+|mcl_bamboo:\w+|mcl_mangrove:\w+"
    r"|mcl_nether:\w+|mcl_blackstone:\w+|mcl_crimson:\w+|mcl_end:end_stone|mcl_end:chorus_\w+)$")

TOLERANCE = 1.5
FLOOR = {"other": 2000, "meta": 20, "objects": 20}


def classify(d):
    nat = oth = 0
    other_pairs = []
    for a, b, n in d["pairs"]:
        if NATURAL.match(a) and NATURAL.match(b):
            nat += n
        else:
            oth += n
            other_pairs.append((n, a, b))
    other_pairs.sort(reverse=True)
    t = d["total"]
    return {"natural": nat, "other": oth, "meta": t["meta"], "objects": t["objects"],
            "param2": t["param2"], "differ_blocks": t["differ"], "blocks": t["blocks"],
            "a_only": t["a_only"], "b_only": t["b_only"], "ungenerated": t.get("ungenerated", 0)}, other_pairs


def main():
    ser = json.load(open(sys.argv[1]))
    par = json.load(open(sys.argv[2]))
    cs, ps = classify(ser)
    cp, pp = classify(par)
    print("%-14s %14s %14s" % ("", "par vs serial", "par vs par"))
    for k in ("blocks", "differ_blocks", "ungenerated", "a_only", "b_only", "natural", "other", "param2", "meta",
              "objects"):
        print("%-14s %14d %14d" % (k, cs[k], cp[k]))
    ok = True
    for k in ("other", "meta", "objects"):
        limit = TOLERANCE * cp[k] + FLOOR[k]
        verdict = "ok" if cs[k] <= limit else "OVER"
        ok &= verdict == "ok"
        print("check %-8s %d <= %.0f: %s" % (k, cs[k], limit, verdict))
    if cs["a_only"] or cs["b_only"]:
        ok = False
        print("check presence: blocks missing on one side: FAIL")
    print("\ntop non-natural differences, par vs serial:")
    for n, a, b in ps[:25]:
        print("  %8d  %s -> %s" % (n, a, b))
    print("\ntop non-natural differences, par vs par (noise):")
    for n, a, b in pp[:25]:
        print("  %8d  %s -> %s" % (n, a, b))
    print("\nper base (par vs serial / par vs par): differ blocks, meta, objects")
    pb = {r["base"]: r for r in par["per_base"]}
    for r in ser["per_base"]:
        q = pb.get(r["base"], {})
        print("  %-40s %7d/%-7d %4d/%-4d %4d/%-4d" % (r["base"][:40], r["differ"], q.get("differ", 0), r["meta"],
                                                    q.get("meta", 0), r["objects"], q.get("objects", 0)))
    print("\nGATE G4: %s" % ("PASS" if ok else "FAIL"))
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
