#!/bin/bash
# bootstrap.sh -- prepare a fresh Ubuntu 24.04 build box (PLAN-fast-build.md E3).
#
# Run as root ON the box, after the control machine has rsynced the kit to
# $MUSEUM_ROOT/museum-import-kit (footprints included; they are not in git).
# Idempotent: re-running skips what's done.
#
#   1. user `build`, packages (luajit, jq, zstd, rclone), swap off
#   2. tools/setup_remote.sh: WDL archive (git, ~13 GB), Luanti 5.17.0 +
#      engine patch, Mineclonia at MINECLONIA_REF + mcl_maps patch
#   3. hard checks: LuaJIT build, engine patch symbol, Mineclonia commit,
#      mcl_maps patch
#   4. template world: first boot + v7 map_meta (tools/prepare_world.sh)
#
# env: MUSEUM_ROOT (/srv/museum), OWNER (build)
set -euo pipefail

MUSEUM_ROOT="${MUSEUM_ROOT:-/srv/museum}"
OWNER="${OWNER:-build}"
KIT="$MUSEUM_ROOT/museum-import-kit"
LUANTI="$MUSEUM_ROOT/luanti"
TEMPLATE="$MUSEUM_ROOT/template-world"

log() { echo "=== [bootstrap] $*"; }
die() { echo "=== [bootstrap] ERROR: $*" >&2; exit 1; }

[ "$(id -u)" = 0 ] || die "run as root"
[ -d "$KIT/mods/spawnimport" ] || die "kit not at $KIT (rsync it first)"
[ -d "$KIT/import_tools/placement_fit/footprints" ] || die "footprints missing under $KIT"

log "user $OWNER"
id "$OWNER" >/dev/null 2>&1 || useradd -m -s /bin/bash "$OWNER"

log "packages"
export DEBIAN_FRONTEND=noninteractive
apt-get update -qq
apt-get install -y -qq --no-install-recommends luajit jq zstd rclone tmux sqlite3 python3 rsync git >/dev/null

log "swap off (a job out of memory must fail fast and be retried, not thrash)"
swapoff -a || true
sed -i '/\sswap\s/s/^/#/' /etc/fstab || true

log "setup_remote.sh"
chown -R "$OWNER":"$OWNER" "$MUSEUM_ROOT"
OWNER="$OWNER" KIT="$KIT" MUSEUM_ROOT="$MUSEUM_ROOT" "$KIT/tools/setup_remote.sh" 2>&1 | tail -30

log "checks"
"$LUANTI/bin/luantiserver" --version | tee /tmp/luanti_version.txt
grep -q LuaJIT /tmp/luanti_version.txt || die "luantiserver is not built with LuaJIT"
grep -q generate_decorations_with_inputs "$LUANTI/src/script/lua_api/l_mapgen.cpp" \
  || die "engine patch not applied"
grep -q generate_decorations_with_inputs "$LUANTI/bin/luantiserver" \
  || die "engine patch not in the built binary"
MCL_REF="$(grep -oP 'MINECLONIA_REF:-\K[0-9a-f]+' "$KIT/tools/setup_remote.sh")"
case "$(sudo -u "$OWNER" git -C "$LUANTI/games/mineclonia" rev-parse HEAD)" in
  "$MCL_REF"*) echo "mineclonia at $MCL_REF" ;;
  *) die "mineclonia is not at $MCL_REF" ;;
esac
grep -q "no player exists to send it to" "$LUANTI/games/mineclonia/mods/ITEMS/mcl_maps/init.lua" \
  || die "mcl_maps headless patch not applied"

log "template world"
if [ -f "$TEMPLATE/map_meta.txt" ]; then
  echo "  already present"
else
  sudo -u "$OWNER" env MUSEUM_ROOT="$MUSEUM_ROOT" KIT="$KIT" LUANTI="$LUANTI" WORLD="$TEMPLATE" MUSEUM_SEED="${MUSEUM_SEED:-}" \
    "$KIT/tools/prepare_world.sh" | tail -15
fi
grep -q '^mg_name = v7' "$TEMPLATE/map_meta.txt" || die "template is not v7"
grep -q '^chunksize = 5' "$TEMPLATE/map_meta.txt" || die "template chunksize is not 5"

# prepare_world.sh rewrites tools/import.conf in place; keep the kit clean
sudo -u "$OWNER" git -C "$KIT" diff --stat || true

log "done: $(nproc) cpus, $(free -g | awk '/Mem:/{print $2}') GB RAM, $(df -h "$MUSEUM_ROOT" | awk 'NR==2{print $4}') free"
