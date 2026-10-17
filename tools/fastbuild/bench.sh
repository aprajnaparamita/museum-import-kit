#!/bin/bash
# bench.sh -- one-command rebuild + profile of the BENCH set (PLAN-fast-build.md 0.6).
#
# Builds a fresh world from a one-run manifest, runs pass 1 (import +
# gap-fill + loot), and writes a JSON summary of the [prof] lines. Used to
# measure every Stage A change before/after, and each candidate box in
# Phase E.
#
# Usage:
#   tools/fastbuild/bench.sh <luantiserver> <conf> <manifest> [staging-dir]
#
#   <luantiserver>  path to the Luanti 5.17.0 server binary (built with the
#                   museum engine patch)
#   <conf>          run conf template (museum_target_bases and
#                   museum_manifest_path are rewritten per the manifest)
#   <manifest>      e.g. manifest/museum_manifest_bench.json
#   [staging-dir]   world dir to wipe and rebuild (default: mktemp -d)
#
# Outputs:
#   <staging-dir>/bench_summary.json   logphases.py --json of pass 1
#   stdout                             per-base [prof] table

set -euo pipefail

BIN="$1"
CONF="$2"
MANIFEST="$3"
STAGING="${4:-$(mktemp -d /tmp/benchworld.XXXXXX)}"
HERE="$(cd "$(dirname "$0")/../.." && pwd)"
KIT="$HERE"
LOGDIR="$(mktemp -d /tmp/benchlog.XXXXXX)"

for f in "$BIN" "$CONF" "$MANIFEST"; do
    [ -e "$f" ] || { echo "ERROR: missing $f" >&2; exit 1; }
done

log() { echo "[bench] $*"; }

N_BASES=$(python3 -c 'import json,sys; print(len(json.load(open(sys.argv[1]))))' "$MANIFEST")
RUN_CONF="$LOGDIR/run.conf"
mkdir -p "$STAGING/worldmods"
for mod in spawnimport museumloot museumwarp museumportals; do
    rm -rf "$STAGING/worldmods/$mod"
    cp -R "$KIT/mods/$mod" "$STAGING/worldmods/"
done
cp "$MANIFEST" "$STAGING/museum_manifest.json"
cp "$KIT/manifest/base_patches.json" "$STAGING/base_patches.json"
sed -e "s/^museum_target_bases *=.*/museum_target_bases = $N_BASES/" \
    -e "s|^museum_manifest_path *=.*|museum_manifest_path = $STAGING/museum_manifest.json|" \
    "$CONF" > "$RUN_CONF"

log "wiping world data in $STAGING"
rm -f "$STAGING/map.sqlite" "$STAGING/mod_storage.sqlite" "$STAGING/map_meta.txt" \
      "$STAGING/env_meta.txt" "$STAGING/force_loaded.txt"
rm -rf "$STAGING/mod_storage" "$STAGING/mcl_maps" "$STAGING/museum_gateways.json"

: > "$LOGDIR/pass1.log"
log "pass 1: import + gap-fill + loot ($N_BASES bases)"
"$BIN" --server --config "$RUN_CONF" --world "$STAGING" --gameid mineclonia \
    --logfile "$LOGDIR/pass1.log" > "$LOGDIR/pass1.stdout" 2>&1
if grep -qi "ServerError" "$LOGDIR/pass1.log"; then
    echo "ERROR: pass 1 hit a ServerError, see $LOGDIR/pass1.log" >&2
    exit 1
fi

python3 "$KIT/tools/fastbuild/logphases.py" --json "$LOGDIR/pass1.log" \
    > "$STAGING/bench_summary.json"
log "summary -> $STAGING/bench_summary.json"
python3 "$KIT/tools/fastbuild/logphases.py" --per-base --prof "$LOGDIR/pass1.log"
