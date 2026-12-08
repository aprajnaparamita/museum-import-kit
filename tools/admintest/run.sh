#!/bin/bash
# run.sh -- throwaway Mineclonia world that checks museumadmin, museumaccess
# and museumwarp with stand-in players (no client needed). Run on the play
# server box as the Luanti owner (not root); prints PASS/FAIL lines and exits
# non-zero on any failure. Uses its own temp world and port; the live server
# is not touched.
#
#   tools/admintest/run.sh
#   env: LUANTI (default /srv/museum/luanti), PORT (default 30099)
set -euo pipefail
KIT="$(cd "$(dirname "$0")/../.." && pwd)"
LUANTI="${LUANTI:-/srv/museum/luanti}"
PORT="${PORT:-30099}"
T="$(mktemp -d)"
trap 'rm -rf "$T"' EXIT

W="$T/world"
mkdir -p "$W/worldmods/spawnimport"
cp -r "$KIT/mods/museumadmin" "$KIT/mods/museumaccess" "$KIT/mods/museumwarp" \
      "$KIT/tools/admintest/admintest" "$W/worldmods/"
# museumwarp needs spawnimport's registry; an empty one is enough here
echo "name = spawnimport" > "$W/worldmods/spawnimport/mod.conf"
echo '_G.__spawnimport_registry = { list = function() return {} end }' > "$W/worldmods/spawnimport/init.lua"
printf 'gameid = mineclonia\nbackend = sqlite3\nauth_backend = sqlite3\nplayer_backend = sqlite3\nmod_storage_backend = sqlite3\n' > "$W/world.mt"
# same player-facing settings as deploy/play-server/museum-server.conf
printf 'name = dara\nserver_announce = false\ndefault_privs = interact, shout\ncreative_mode = false\nenable_damage = true\nmg_name = singlenode\n' > "$T/test.conf"

timeout 120 nice -n 10 "$LUANTI/bin/luantiserver" --world "$W" --gameid mineclonia \
    --config "$T/test.conf" --port "$PORT" --logfile "$T/log.txt" >/dev/null 2>&1 || true
grep -E "\[admintest\]|ERROR" "$T/log.txt" || true
grep -q "\[admintest\] DONE fails=0" "$T/log.txt" && ! grep -q "ERROR" "$T/log.txt"
