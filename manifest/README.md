# manifest/: this run's data (not in git)

Everything in this folder except this README is ignored by git. It belongs
to one run (one world, one seed) and is secret:

- `SEED`: this run's world seed, one line. `tools/prepare_world.sh` reads it
  (or `MUSEUM_SEED`) and writes it to `fixed_map_seed` and `map_meta.txt`.
- `layout_<set>.json`: where this run puts each base (`dest_anchor_x`,
  `dest_anchor_z`, `dest_y_offset`, `dest_bbox`), keyed by `display_name`.
- `museum_manifest_<set>.json`: what the import tools read: the catalog
  entry plus its layout. Rebuild one with

      tools/layout.py merge catalog/<set>.json manifest/layout_<set>.json \
          manifest/museum_manifest_<set>.json

A new seed needs a new layout: the old positions would land in different
terrain, and players of an earlier run would already know them.

The base catalog (no positions) is in `catalog/`, which is committed.
