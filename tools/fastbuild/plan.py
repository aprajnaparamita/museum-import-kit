#!/usr/bin/env python3
"""plan.py -- job plan for the parallel build (PLAN-fast-build.md §3, Phase B).

Reads a manifest (and each base's footprint) and writes plan.json:

  * one FULL job per base (stage C tiles are not implemented yet);
  * each job's block set S: every mapblock of the 80-node mapchunks that its
    pre-generation box touches, plus a one-mapblock shell (§3.2). Stored as a
    list of block-coordinate boxes [x0,y0,z0,x1,y1,z1] (inclusive);
  * the conflict graph (two jobs conflict when their S boxes intersect), a
    greedy colouring biggest-first, and the order: colour by colour, biggest
    first within a colour (§3.3, owner decision §9.2). `--order manifest`
    keeps the manifest order instead;
  * dependency edges: job j waits for every earlier job i it conflicts with;
  * a cost estimate (Appendix A unit costs) and a RAM class per job.

`--dry-run` prints the critical path and the list-schedule makespan for a few
worker counts and writes nothing.

The pre-generation box mirrors spawnimport's new_job (init.lua):
    x/z: dest_bbox +- (gap_fill.RING + gap_fill.MAX_EXTRA_RINGS) * 16
         (only when the entry has footprint_path and chunk_bounds)
    y:   PREGEN_Y_MIN..PREGEN_Y_MAX + dest_y_offset (+ the End island lift)
Mapchunks: chunksize 5 with Luanti's centring offset of -2 blocks, so the
mapchunk of block b is floor((b + 2) / 5).
"""

import argparse
import heapq
import json
import os
import sys

RING = 2              # gap_fill.RING
MAX_EXTRA_RINGS = 6   # gap_fill.MAX_EXTRA_RINGS
PREGEN_Y_MIN = -130   # min(-64, mcl_vars.mg_overworld_min); v7 gives -128/-130
PREGEN_Y_MAX = 319
END_ISLAND_LIFT = 14  # spawnimport_end_island_lift default
CHUNKSIZE = 5
CHUNK_OFFSET = -(CHUNKSIZE // 2)

# End main-island area touched by gateway_link.lua (slots at radius 96
# around 0,0, y = mg_end_min + 75, schematic +-3). Rounded out to mapchunks
# below like any other box.
END_MAIN_ISLAND = (-104, 104)
END_MIN_Y = -27073
KIT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

# Appendix A unit costs, seconds (reference server, small heap).
COST_PREGEN_MAPCHUNK = 0.43
COST_PLACE_CHUNK = 0.15
COST_PLAN_ENTRY = 0.20
COST_WRITE_ENTRY = 1.0
COST_AUDIT_ENTRY = 0.02
COST_LOOT_CHUNK = 0.01
ENTRIES_PER_RING_CHUNK = 3.1
MEASURED_TOTAL_S = {  # End bases: measured whole-job times from the log
    "Space Valkyria III": 38986,
    "Endhaven": 8124,
}


def floordiv(a, b):
    return a // b


def node_to_block(n):
    return floordiv(n, 16)


def block_to_mapchunk(b):
    return floordiv(b - CHUNK_OFFSET, CHUNKSIZE)


def mapchunk_block_range(mc0, mc1):
    return mc0 * CHUNKSIZE + CHUNK_OFFSET, mc1 * CHUNKSIZE + CHUNK_OFFSET + CHUNKSIZE - 1


def node_box_to_S(x0, y0, z0, x1, y1, z1):
    """Node box -> block box covering every touched mapchunk, plus a shell."""
    out = []
    for lo, hi in ((x0, x1), (y0, y1), (z0, z1)):
        b0, b1 = node_to_block(lo), node_to_block(hi)
        m0, m1 = block_to_mapchunk(b0), block_to_mapchunk(b1)
        r0, r1 = mapchunk_block_range(m0, m1)
        out.append((r0 - 1, r1 + 1))
    (bx0, bx1), (by0, by1), (bz0, bz1) = out
    return [bx0, by0, bz0, bx1, by1, bz1]


def pregen_box(entry):
    bb = entry["dest_bbox"]
    margin = (RING + MAX_EXTRA_RINGS) * 16 if (entry.get("footprint_path") and entry.get("chunk_bounds")) else 0
    yoff = entry.get("dest_y_offset") or 0
    if entry.get("dimension_type") == "end":
        yoff += END_ISLAND_LIFT
    return (bb["x_min"] - margin, PREGEN_Y_MIN + yoff, bb["z_min"] - margin,
            bb["x_max"] + margin, PREGEN_Y_MAX + yoff, bb["z_max"] + margin)


def boxes_intersect(a, b):
    return all(a[i] <= b[i + 3] and b[i] <= a[i + 3] for i in range(3))


def sets_intersect(sa, sb):
    return any(boxes_intersect(a, b) for a in sa for b in sb)


def box_blocks(b):
    return (b[3] - b[0] + 1) * (b[4] - b[1] + 1) * (b[5] - b[2] + 1)


def footprint_stats(entry, cache_dir=None):
    """(captured chunk count, ring chunk count) from the footprint, within chunk_bounds."""
    fp = entry.get("footprint_path")
    cb = entry.get("chunk_bounds")
    if fp and not os.path.exists(fp):
        # manifests carry the Mac's paths; fall back to this kit's copy
        alt = os.path.join(KIT, "import_tools/placement_fit/footprints", os.path.basename(fp))
        fp = alt if os.path.exists(alt) else fp
    if not fp or not cb or not os.path.exists(fp):
        return None
    key = None
    if cache_dir:
        st = os.stat(fp)
        key = os.path.join(cache_dir, "%s.%d.%d.json" % (os.path.basename(fp), st.st_size, int(st.st_mtime)))
        if os.path.exists(key):
            with open(key) as f:
                return tuple(json.load(f))
    with open(fp) as f:
        data = json.load(f)
    cap = set()
    for c in data.get("chunks", []):
        cx, cz = c["cx"], c["cz"]
        if cb["x_min"] <= cx <= cb["x_max"] and cb["z_min"] <= cz <= cb["z_max"]:
            cap.add((cx, cz))
    ring = set()
    for cx, cz in cap:
        for dx in range(-RING, RING + 1):
            for dz in range(-RING, RING + 1):
                p = (cx + dx, cz + dz)
                if p not in cap:
                    ring.add(p)
    res = (len(cap), len(ring))
    if key:
        os.makedirs(cache_dir, exist_ok=True)
        with open(key, "w") as f:
            json.dump(res, f)
    return res


def estimate(entry, S, stats):
    name = entry["display_name"]
    for k, v in MEASURED_TOTAL_S.items():
        if name.startswith(k):
            return float(v), {"measured": v}
    # pre-generation: every mapchunk of the pregen box (S minus the shell)
    mapchunks = 0
    for b in S:
        mapchunks += box_blocks([b[0] + 1, b[1] + 1, b[2] + 1, b[3] - 1, b[4] - 1, b[5] - 1]) / CHUNKSIZE ** 3
    if stats:
        cap, ring = stats
    else:
        cb = entry.get("chunk_bounds") or {}
        cap = (cb.get("x_max", 0) - cb.get("x_min", 0) + 1) * (cb.get("z_max", 0) - cb.get("z_min", 0) + 1)
        ring = 0
    entries = ENTRIES_PER_RING_CHUNK * ring
    parts = {
        "pregen": mapchunks * COST_PREGEN_MAPCHUNK,
        "place": cap * COST_PLACE_CHUNK,
        "plan": entries * COST_PLAN_ENTRY,
        "write": entries * COST_WRITE_ENTRY,
        "audit": entries * COST_AUDIT_ENTRY,
        "loot": cap * COST_LOOT_CHUNK,
    }
    parts = {k: round(v, 1) for k, v in parts.items()}
    parts["captured_chunks"] = cap
    parts["ring_chunks"] = ring
    parts["mapchunks"] = int(mapchunks)
    return sum(v for k, v in parts.items() if k in ("pregen", "place", "plan", "write", "audit", "loot")), parts


def ram_class_gb(parts):
    # Heap grows with the merge domain (§2.5: SquidBase 2.3 GB in one solve).
    # Conservative until measured peaks replace it (run.py --ram-from).
    ring = parts.get("ring_chunks", 0)
    if "measured" in parts:
        return 12
    if ring > 6000:
        return 16
    if ring > 2500:
        return 10
    if ring > 800:
        return 6
    return 3  # gate G4: small bases peaked at 1.7-2.4 GB RSS


def build(manifest, order_mode="colour", fp_cache=None, only=None):
    jobs = []
    for idx, e in enumerate(manifest):
        if only and e["display_name"] not in only:
            continue
        S = [node_box_to_S(*pregen_box(e))]
        if e.get("dimension_type") == "end":
            lo, hi = END_MAIN_ISLAND
            S.append(node_box_to_S(lo, END_MIN_Y + 75 - 8, lo, hi, END_MIN_Y + 75 + 8, hi))
        stats = footprint_stats(e, fp_cache)
        cost, parts = estimate(e, S, stats)
        jobs.append({
            "id": "j%03d" % idx,
            "type": "FULL",
            "base": e["display_name"],
            "manifest_index": idx,
            "dimension": e.get("dimension_type", "overworld"),
            "S": S,
            "S_blocks": sum(box_blocks(b) for b in S),
            "est_s": round(cost, 1),
            "est_parts": parts,
            "ram_gb": ram_class_gb(parts),
        })

    n = len(jobs)
    adj = [set() for _ in range(n)]
    for i in range(n):
        for j in range(i + 1, n):
            if sets_intersect(jobs[i]["S"], jobs[j]["S"]):
                adj[i].add(j)
                adj[j].add(i)

    # greedy colouring, biggest (estimated) job first
    by_size = sorted(range(n), key=lambda i: (-jobs[i]["est_s"], jobs[i]["manifest_index"]))
    colour = {}
    for i in by_size:
        used = {colour[k] for k in adj[i] if k in colour}
        c = 0
        while c in used:
            c += 1
        colour[i] = c
    for i in range(n):
        jobs[i]["colour"] = colour[i]

    if order_mode == "manifest":
        order = sorted(range(n), key=lambda i: jobs[i]["manifest_index"])
    else:
        order = sorted(range(n), key=lambda i: (colour[i], -jobs[i]["est_s"], jobs[i]["manifest_index"]))
    pos = {i: k for k, i in enumerate(order)}
    for i in range(n):
        jobs[i]["order"] = pos[i]
        jobs[i]["deps"] = sorted((jobs[k]["id"] for k in adj[i] if pos[k] < pos[i]),
                                 key=lambda jid: int(jid[1:]))
        jobs[i]["conflicts"] = len(adj[i])
    jobs.sort(key=lambda j: j["order"])
    return jobs


def critical_path(jobs):
    byid = {j["id"]: j for j in jobs}
    finish = {}
    for j in jobs:  # jobs are in order, deps always earlier
        start = max((finish[d] for d in j["deps"]), default=0.0)
        finish[j["id"]] = start + j["est_s"]
    end_id = max(finish, key=finish.get)
    chain = [end_id]
    while True:
        j = byid[chain[-1]]
        if not j["deps"]:
            break
        chain.append(max(j["deps"], key=lambda d: finish[d]))
    return finish[end_id], list(reversed(chain))


def simulate(jobs, workers):
    """List schedule: ready jobs by longest remaining path first."""
    byid = {j["id"]: j for j in jobs}
    rest = {}
    children = {j["id"]: [] for j in jobs}
    for j in jobs:
        for d in j["deps"]:
            children[d].append(j["id"])
    for j in reversed(jobs):
        rest[j["id"]] = j["est_s"] + max((rest[c] for c in children[j["id"]]), default=0.0)
    waiting = {j["id"]: len(j["deps"]) for j in jobs}
    ready = [(-rest[j["id"]], j["id"]) for j in jobs if not j["deps"]]
    heapq.heapify(ready)
    running = []
    t = 0.0
    free = workers
    done = 0
    while done < len(jobs):
        while free and ready:
            _, jid = heapq.heappop(ready)
            heapq.heappush(running, (t + byid[jid]["est_s"], jid))
            free -= 1
        t, jid = heapq.heappop(running)
        free += 1
        done += 1
        for c in children[jid]:
            waiting[c] -= 1
            if waiting[c] == 0:
                heapq.heappush(ready, (-rest[c], c))
    return t


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("manifest")
    ap.add_argument("-o", "--out", default="plan.json")
    ap.add_argument("--order", choices=("colour", "manifest"), default="colour")
    ap.add_argument("--fp-cache", default=os.path.expanduser("~/.cache/museum-fastbuild/fp"),
                    help="cache of per-footprint chunk counts")
    ap.add_argument("--only", nargs="*", help="plan only these display names")
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()

    with open(args.manifest) as f:
        manifest = json.load(f)
    jobs = build(manifest, args.order, args.fp_cache, set(args.only) if args.only else None)
    cp, chain = critical_path(jobs)
    total = sum(j["est_s"] for j in jobs)
    byid = {j["id"]: j for j in jobs}
    print("jobs %d, colours %d, total %.1f h, critical path %.1f h (%d jobs)" % (
        len(jobs), 1 + max(j["colour"] for j in jobs), total / 3600, cp / 3600, len(chain)), file=sys.stderr)
    for w in (1, 4, 8, 16, 32, 48):
        print("  %2d workers: %.1f h" % (w, simulate(jobs, w) / 3600), file=sys.stderr)
    print("  critical path: " + " -> ".join("%s (%.1fh)" % (byid[c]["base"], byid[c]["est_s"] / 3600) for c in chain),
          file=sys.stderr)
    if args.dry_run:
        return
    out = {
        "version": 1,
        "manifest": os.path.abspath(args.manifest),
        "order_mode": args.order,
        "est_total_s": round(total, 1),
        "est_critical_path_s": round(cp, 1),
        "jobs": jobs,
    }
    with open(args.out, "w") as f:
        json.dump(out, f, indent=1)
    print("wrote " + args.out, file=sys.stderr)


if __name__ == "__main__":
    main()
