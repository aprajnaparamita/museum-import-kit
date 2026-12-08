#!/bin/bash
# gallery.sh -- run the mapart gallery fill on an assembled master world
# (PLAN-fast-build.md B, assemble.py's last step; same as micro_rebuild.sh's
# gallery pass).
#
# usage: tools/fastbuild/gallery.sh BUILD
# env:   MAPART_OUTPUT_DIR (default /srv/museum/museum-maparts/output)
#        GALLERY_RUN_TIMEOUT (default 7200 s per engine run)
set -euo pipefail
BUILD="$(cd "$1" && pwd)"
HERE="$(cd "$(dirname "$0")" && pwd)"
KIT="$(cd "$HERE/../.." && pwd)"
MASTER="$BUILD/master"
LUANTI="$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))["luanti"])' "$BUILD/build.json")"
export MAPART_OUTPUT_DIR="${MAPART_OUTPUT_DIR:-/srv/museum/museum-maparts/output}"
export GALLERY_RUN_TIMEOUT="${GALLERY_RUN_TIMEOUT:-7200}"
[ -d "$MAPART_OUTPUT_DIR/final" ] || { echo "gallery: no mapart pools at $MAPART_OUTPUT_DIR" >&2; exit 1; }
python3 -c 'import PIL' 2>/dev/null || { echo "gallery: python3-pil missing" >&2; exit 1; }

# full manifest of every done base, paths rewritten like the jobs'
python3 - "$BUILD" > "$BUILD/gallery_manifest.json" <<'PY'
import json, sys, os
b = sys.argv[1]
cfg = json.load(open(os.path.join(b, "build.json")))
plan = json.load(open(os.path.join(b, "plan.json")))
state = json.load(open(os.path.join(b, "state.json")))
man = json.load(open(plan["manifest"]))
def rw(s):
    for old, new in cfg.get("rewrites", []):
        if s.startswith(old):
            return new + s[len(old):]
    return s
done = {j["manifest_index"]: j for j in plan["jobs"] if state.get(j["id"], {}).get("state") == "done"}
out = []
for i, e in enumerate(man):
    if i in done:
        e = dict(e)
        # dest_bbox has no y range, and auto_gallery_fill then defaults to
        # overworld heights (-192..255) -- for an End or Nether base that
        # emerges (generates) overworld terrain across the whole footprint.
        # Take y from the job's harvested set S (mapblock boxes) that
        # overlap the footprint: it exists in master, so nothing is generated.
        b = dict(e["dest_bbox"])
        S = [s for s in done[i]["S"]
             if s[0] * 16 <= b["x_max"] and b["x_min"] <= s[3] * 16 + 15
             and s[2] * 16 <= b["z_max"] and b["z_min"] <= s[5] * 16 + 15]
        b["y_min"] = min(s[1] for s in S) * 16
        b["y_max"] = max(s[4] for s in S) * 16 + 15
        e["dest_bbox"] = b
        for k in ("source_region_dir", "source_base_folder", "footprint_path"):
            if e.get(k):
                e[k] = rw(e[k])
        out.append(e)
json.dump(out, sys.stdout, indent=1)
PY

# gallery engine conf: the job conf without a manifest path (museumloot is
# not loaded in an assembled world), long unload timeout so frames don't
# read as ignore (PLAN §1.3)
CONF="$BUILD/gallery.conf"
grep -vE '^(museum_manifest_path|server_unload_unused_data_timeout|port|museum_target_bases) ' \
  "$(ls -d "$BUILD"/harvest/*/job.conf | head -1)" > "$CONF"
printf 'server_unload_unused_data_timeout = 3600\nport = 30099\n' >> "$CONF"

echo '{}' > "$KIT/import_tools/mapart_gallery/used_pieces_registry.json"
GALLERY_LUANTI_BIN="$LUANTI" GALLERY_LUANTI_CONF="$CONF" \
  python3 "$KIT/import_tools/mapart_gallery/auto_gallery_fill.py" \
    --world "$MASTER" --manifest "$BUILD/gallery_manifest.json" 2>&1 | tee "$BUILD/gallery.log"
python3 "$HERE/mapdb.py" integrity "$MASTER/map.sqlite"
