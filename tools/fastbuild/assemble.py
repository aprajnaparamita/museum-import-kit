#!/usr/bin/env python3
"""assemble.py -- finish the master world after run.py (PLAN-fast-build.md §3.4).

Map blocks, the spawnimport registry and museum_gateways.json are already in
master (run.py harvests them per job). This adds the rest from
BUILD/harvest/<id>/:

  registry        sorted by manifest order (regmerge.lua sort)
  mcl_maps/*.tga  union; a name present twice must be byte-identical
  village POIs    mcl_villages `village_pois` AreaStores: union, deduplicated
                  by (min, max, data), ids renumbered; `village_poi_heatmap`
                  tables unioned
  other mod storage  copied when master lacks the key; equal values are
                  fine; different values are kept from the first job in
                  plan order and listed under `storage_conflicts`
  env_meta.txt    game_time = max over jobs; other keys from the first job,
                  and lbm_introduction_times must agree
  worldmods       spawnimport, museumwarp, museumportals (no museumloot);
                  world.mt load_mod_museumloot = false

Then SQLite integrity checks and BUILD/assemble_report.json. The gallery
fill is a separate step (--gallery CMD runs it after everything else), since
it needs the museum-maparts pools.

usage: assemble.py BUILD [--partial] [--gallery]
"""

import argparse
import base64
import filecmp
import json
import os
import shutil
import struct
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import mapdb  # noqa: E402
from blockfmt import Zstd  # noqa: E402

REGMERGE = os.path.join(HERE, "regmerge.lua")
RUNTIME_MODS = ("spawnimport", "museumwarp", "museumportals")


def areastore_parse(raw):
    """Luanti AreaStore::serialize (util/areastore.cpp) -> [(min, max, data)]."""
    if not raw:
        return []
    ver = raw[0]
    if ver >= 5:
        raise ValueError("AreaStore version %d" % ver)
    n = struct.unpack(">H", raw[1:3])[0]
    off = 3
    out = []
    for _ in range(n):
        mn = struct.unpack(">hhh", raw[off:off + 6])
        mx = struct.unpack(">hhh", raw[off + 6:off + 12])
        dl = struct.unpack(">H", raw[off + 12:off + 14])[0]
        data = raw[off + 14:off + 14 + dl]
        off += 14 + dl
        out.append((mn, mx, data))
    return out  # ids follow; renumbered on write


def areastore_write(areas):
    if len(areas) > 0xFFFF:
        raise ValueError("%d POIs: more than an AreaStore can serialize (65535)" % len(areas))
    b = bytearray([0]) + struct.pack(">H", len(areas))
    for mn, mx, data in areas:
        b += struct.pack(">hhh", *mn) + struct.pack(">hhh", *mx) + struct.pack(">H", len(data)) + data
    for i in range(len(areas)):
        b += struct.pack(">I", i)
    return bytes(b)


def b64dec(v):
    """core.encode_base64 omits '=' padding (util/base64.cpp); Python needs it."""
    v = v.strip()
    return base64.b64decode(v + b"=" * (-len(v) % 4))


def b64enc(raw):
    return base64.b64encode(raw).rstrip(b"=")


def read_env_meta(p):
    d = {}
    if not os.path.exists(p):
        return d
    for ln in open(p):
        ln = ln.rstrip("\n")
        if "=" in ln and not ln.startswith("EnvArgsEnd"):
            k, v = ln.split("=", 1)
            d[k.strip()] = v.strip()
    return d


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("build")
    ap.add_argument("--partial", action="store_true", help="assemble even if some jobs are not done")
    args = ap.parse_args()
    root = os.path.abspath(args.build)
    master = os.path.join(root, "master")
    plan = json.load(open(os.path.join(root, "plan.json")))
    state = json.load(open(os.path.join(root, "state.json")))
    manifest = json.load(open(plan["manifest"]))
    rep = {"jobs": len(plan["jobs"]), "problems": [], "storage_conflicts": []}

    done = [j for j in plan["jobs"] if state.get(j["id"], {}).get("state") == "done"]
    rep["done"] = len(done)
    if len(done) != len(plan["jobs"]):
        msg = "%d of %d jobs done" % (len(done), len(plan["jobs"]))
        if not args.partial:
            sys.exit("assemble: " + msg + " (use --partial)")
        rep["problems"].append(msg)

    # registry, sorted by manifest order
    ms = os.path.join(master, "mod_storage.sqlite")
    reg = mapdb.mod_get(ms, "spawnimport", "placed_bases") or b""
    tmp = os.path.join(root, "tmp")
    os.makedirs(tmp, exist_ok=True)
    with open(os.path.join(tmp, "reg.in"), "wb") as f:
        f.write(reg)
    with open(os.path.join(tmp, "order.json"), "w") as f:
        json.dump([e["display_name"] for e in manifest], f)
    subprocess.run(["luajit", REGMERGE, "sort", os.path.join(tmp, "reg.in"), os.path.join(tmp, "order.json"),
                    os.path.join(tmp, "reg.out")], check=True, capture_output=True)
    with open(os.path.join(tmp, "reg.out"), "rb") as f:
        mapdb.mod_set(ms, "spawnimport", "placed_bases", f.read())
    names = subprocess.run(["luajit", REGMERGE, "names", os.path.join(tmp, "reg.out")], check=True,
                           capture_output=True, text=True).stdout.splitlines()
    rep["registry_entries"] = len(names)
    missing = [j["base"] for j in done if j["base"] not in names]
    if missing:
        rep["problems"].append("done but not in registry: %s" % missing)

    # mcl_maps
    dst = os.path.join(master, "mcl_maps")
    os.makedirs(dst, exist_ok=True)
    nmaps = 0
    for j in done:
        src = os.path.join(root, "harvest", j["id"], "mcl_maps")
        if not os.path.isdir(src):
            continue
        for fn in os.listdir(src):
            s, d = os.path.join(src, fn), os.path.join(dst, fn)
            if os.path.exists(d):
                if not filecmp.cmp(s, d, shallow=False):
                    rep["problems"].append("mcl_maps conflict: %s (%s)" % (fn, j["base"]))
                continue
            shutil.copy(s, d)
            nmaps += 1
    rep["mcl_maps_files"] = nmaps

    # mod storage
    pois, poi_seen = [], set()
    for (m, k), v in mapdb.mod_all(ms).items():
        if m == "mcl_villages" and k == b"village_pois" and v:
            for a in areastore_parse(b64dec(v)):
                if a not in poi_seen:
                    poi_seen.add(a)
                    pois.append(a)
    heat_files = []
    # mcl_levelgen structure_extents_<i>: zstd(AreaStore) per 1024x1024 area
    # (mcl_levelgen/areastore.lua); jobs fill different parts of one area,
    # so union them like the POIs
    zs = Zstd()
    extents = {}

    def add_extents(key, v):
        if not v:
            return
        acc = extents.setdefault(key, ([], set()))
        for a in areastore_parse(zs.decompress(v)):
            if a not in acc[1]:
                acc[1].add(a)
                acc[0].append(a)

    master_all = mapdb.mod_all(ms)
    origin = {}
    for j in done:
        js = os.path.join(root, "harvest", j["id"], "mod_storage.sqlite")
        if not os.path.exists(js):
            rep["problems"].append("no mod storage for %s" % j["base"])
            continue
        for (m, k), v in mapdb.mod_all(js).items():
            if m == "spawnimport" and k == b"placed_bases":
                continue
            if m == "mcl_villages" and k == b"village_pois":
                if v:
                    for a in areastore_parse(b64dec(v)):
                        if a not in poi_seen:
                            poi_seen.add(a)
                            pois.append(a)
                continue
            if m == "mcl_levelgen" and k.startswith(b"structure_extents_"):
                add_extents(k, v)
                continue
            if m == "mcl_villages" and k == b"village_poi_heatmap":
                if v:
                    p = os.path.join(tmp, "heat.%s" % j["id"])
                    with open(p, "wb") as f:
                        f.write(v)
                    heat_files.append(p)
                continue
            if (m, k) not in master_all:
                master_all[(m, k)] = v
                origin[(m, k)] = j["id"]
                mapdb.mod_set(ms, m, k, v)
            elif master_all[(m, k)] != v:
                rep["storage_conflicts"].append({"mod": m, "key": k.decode(errors="replace"),
                                                 "kept_from": origin.get((m, k), "master"), "other": j["id"]})
    mapdb.mod_set(ms, "mcl_villages", "village_pois", b64enc(areastore_write(pois)))
    for k, (areas, _) in extents.items():
        mapdb.mod_set(ms, "mcl_levelgen", k, zs.compress(areastore_write(areas)))
    rep["structure_extent_areas"] = len(extents)
    rep["structure_pieces"] = sum(len(a) for a, _ in extents.values())
    rep["village_pois"] = len(pois)
    if heat_files:
        acc = os.path.join(tmp, "heat.acc")
        with open(acc, "wb") as f:
            f.write(mapdb.mod_get(ms, "mcl_villages", "village_poi_heatmap") or b"")
        for p in heat_files:
            subprocess.run(["luajit", REGMERGE, "union", acc, p, acc], check=True, capture_output=True)
        with open(acc, "rb") as f:
            mapdb.mod_set(ms, "mcl_villages", "village_poi_heatmap", f.read())

    # env_meta.txt
    metas = [(j["id"], read_env_meta(os.path.join(root, "harvest", j["id"], "env_meta.txt"))) for j in done]
    metas = [(i, m) for i, m in metas if m]
    if metas:
        first = dict(metas[0][1])
        lbm = {m.get("lbm_introduction_times") for _, m in metas}
        if len(lbm) > 1:
            rep["problems"].append("lbm_introduction_times differ across jobs: %d variants" % len(lbm))
        first["game_time"] = str(max(int(m.get("game_time", 0)) for _, m in metas))
        first["time_of_day"] = metas[0][1].get("time_of_day", "6000")
        with open(os.path.join(master, "env_meta.txt"), "w") as f:
            for k, v in first.items():
                f.write("%s = %s\n" % (k, v))
            f.write("EnvArgsEnd\n")

    # worldmods + world.mt
    wm = os.path.join(master, "worldmods")
    os.makedirs(wm, exist_ok=True)
    for m in RUNTIME_MODS:
        if os.path.exists(os.path.join(wm, m)):
            shutil.rmtree(os.path.join(wm, m))
        shutil.copytree(os.path.join(root, "mods", m), os.path.join(wm, m))
    if os.path.exists(os.path.join(wm, "museumloot")):
        shutil.rmtree(os.path.join(wm, "museumloot"))
    wmt = os.path.join(master, "world.mt")
    lines = [ln for ln in open(wmt).read().splitlines() if not ln.startswith("load_mod_museumloot")]
    lines.append("load_mod_museumloot = false")
    open(wmt, "w").write("\n".join(lines) + "\n")

    # checks
    for db in ("map.sqlite", "mod_storage.sqlite"):
        r = mapdb.integrity(os.path.join(master, db))
        rep["integrity_" + db] = r
        if r != "ok":
            rep["problems"].append("%s integrity: %s" % (db, r))
    rep["blocks"] = mapdb.count(os.path.join(master, "map.sqlite"))
    audits = {j["base"]: state[j["id"]].get("audit") for j in done}
    rep["audit_fail"] = sorted(b for b, a in audits.items() if a == "FAIL")
    rep["audit_none"] = sorted(b for b, a in audits.items() if a is None)

    with open(os.path.join(root, "assemble_report.json"), "w") as f:
        json.dump(rep, f, indent=1)
    print(json.dumps({k: v for k, v in rep.items() if k != "storage_conflicts"}, indent=1))
    print("storage conflicts: %d (see assemble_report.json)" % len(rep["storage_conflicts"]))
    return 1 if rep["problems"] else 0


if __name__ == "__main__":
    sys.exit(main())
