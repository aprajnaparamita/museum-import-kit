# catalog/: the bases, without positions

What each base is, the same for every run: name, source paths, source
origin, chunk bounds, footprint, warp point. No world positions: those
belong to a run's layout in `manifest/` (ignored by git). See
`manifest/README.md` and `tools/layout.py`.

- `full.json`: the 208-base museum. `master.json`: the older 205-entry master.
- `sample20.json`, `micro.json`, `two.json`, `3bases.json`, `bench.json`:
  test sets.
- `base_patches.json`: owner hand-fixes per base, in the capture's own
  coordinates (`"_space": "source"`). spawnimport maps them into the world
  at import time. To add a fix recorded in a running world, convert it with
  `tools/layout.py patches-to-source`.
