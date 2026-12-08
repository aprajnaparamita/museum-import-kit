#!/usr/bin/env python3
"""mapdb.py -- block copies between the master world and job worlds (Phase B).

Luanti 5.17 sqlite3 map schema (database-sqlite3.cpp:234):
    blocks(x INTEGER, y INTEGER, z INTEGER, data BLOB NOT NULL, PRIMARY KEY (x, z, y))

A block set S is a list of inclusive block boxes [x0, y0, z0, x1, y1, z1]
(plan.py). Every copy is one ATTACH plus range INSERT ... SELECT per box, so
sqlite does the work in C (no Python per row).

  seed(master, job, S)       master's blocks in S -> fresh job map.sqlite
  harvest(job, master, S)    job's blocks in S -> master (one transaction)
  outside(job, S)            job blocks outside S (the unexpected-write check)
  integrity(db)              PRAGMA integrity_check

Master runs in WAL mode; the orchestrator is its only writer and harvests
one job at a time. Readers (seeding) can run alongside a harvest.

CLI (for checks by hand):
  mapdb.py count DB [--S JSON]
  mapdb.py outside DB --S JSON
  mapdb.py integrity DB
"""

import argparse
import json
import sqlite3
import sys

SCHEMA = ("CREATE TABLE IF NOT EXISTS `blocks` (`x` INTEGER,`y` INTEGER,`z` INTEGER,"
          "`data` BLOB NOT NULL,PRIMARY KEY (`x`, `z`, `y`))")
MOD_SCHEMA = ("CREATE TABLE IF NOT EXISTS `entries` (`modname` TEXT NOT NULL, `key` BLOB NOT NULL, "
              "`value` BLOB NOT NULL, PRIMARY KEY (`modname`, `key`))")


def _box_where(prefix=""):
    p = prefix + "." if prefix else ""
    return "({p}x BETWEEN ? AND ? AND {p}z BETWEEN ? AND ? AND {p}y BETWEEN ? AND ?)".format(p=p)


def _box_params(b):
    return (b[0], b[3], b[2], b[5], b[1], b[4])


def connect(path, wal=False):
    con = sqlite3.connect(path, timeout=600, isolation_level=None)
    if wal:
        con.execute("PRAGMA journal_mode=WAL")
    con.execute("PRAGMA busy_timeout=600000")
    return con


def create_map(path, wal=False):
    con = connect(path, wal)
    con.execute(SCHEMA)
    con.close()


def create_mod_storage(path):
    con = connect(path)
    con.execute(MOD_SCHEMA)
    con.close()


def seed(master, job, S):
    """Copy master's blocks in S into job (creates job's table). Returns block count."""
    create_map(job)
    con = connect(job)
    con.execute("PRAGMA synchronous=OFF")
    con.execute("ATTACH DATABASE ? AS m", (master,))
    n = 0
    con.execute("BEGIN")
    for b in S:
        cur = con.execute("INSERT OR REPLACE INTO main.blocks (x, y, z, data) "
                          "SELECT x, y, z, data FROM m.blocks WHERE " + _box_where(), _box_params(b))
        n += cur.rowcount
    con.execute("COMMIT")
    con.execute("DETACH DATABASE m")
    con.close()
    return n


def harvest(job, master, S):
    """Copy every job block in S into master, in one transaction. Returns block count."""
    con = connect(master, wal=True)
    con.execute("ATTACH DATABASE ? AS j", (job,))
    n = 0
    con.execute("BEGIN IMMEDIATE")
    try:
        for b in S:
            cur = con.execute("INSERT OR REPLACE INTO main.blocks (x, y, z, data) "
                              "SELECT x, y, z, data FROM j.blocks WHERE " + _box_where(), _box_params(b))
            n += cur.rowcount
        con.execute("COMMIT")
    except BaseException:
        con.execute("ROLLBACK")
        raise
    finally:
        con.execute("DETACH DATABASE j")
        con.close()
    return n


def count(db, S=None):
    con = connect(db)
    if S is None:
        n = con.execute("SELECT COUNT(*) FROM blocks").fetchone()[0]
    else:
        n = sum(con.execute("SELECT COUNT(*) FROM blocks WHERE " + _box_where(), _box_params(b)).fetchone()[0]
                for b in S)
    con.close()
    return n


def outside(db, S, limit=100000):
    """[(x, y, z), ...] of blocks not inside any box of S."""
    con = connect(db)
    cond = " OR ".join([_box_where()] * len(S)) or "0"
    params = []
    for b in S:
        params.extend(_box_params(b))
    rows = con.execute("SELECT x, y, z FROM blocks WHERE NOT (" + cond + ") LIMIT ?",
                       params + [limit]).fetchall()
    con.close()
    return rows


def integrity(db):
    con = connect(db)
    r = con.execute("PRAGMA integrity_check").fetchall()
    con.close()
    return "ok" if r == [("ok",)] else "; ".join(str(x[0]) for x in r[:20])


def mod_get(db, modname, key):
    con = connect(db)
    try:
        row = con.execute("SELECT value FROM entries WHERE modname=? AND key=?",
                          (modname, key.encode() if isinstance(key, str) else key)).fetchone()
    except sqlite3.OperationalError:
        row = None
    con.close()
    if row is None:
        return None
    v = row[0]
    return bytes(v) if not isinstance(v, bytes) else v


def mod_set(db, modname, key, value):
    con = connect(db)
    con.execute(MOD_SCHEMA)
    con.execute("INSERT OR REPLACE INTO entries (modname, key, value) VALUES (?, ?, ?)",
                (modname, key.encode() if isinstance(key, str) else key,
                 value.encode() if isinstance(value, str) else value))
    con.close()


def mod_all(db):
    """{(modname, key_bytes): value_bytes}"""
    con = connect(db)
    try:
        rows = con.execute("SELECT modname, key, value FROM entries").fetchall()
    except sqlite3.OperationalError:
        rows = []
    con.close()
    out = {}
    for m, k, v in rows:
        k = k.encode() if isinstance(k, str) else bytes(k)
        v = v.encode() if isinstance(v, str) else bytes(v)
        out[(m, k)] = v
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("cmd", choices=("count", "outside", "integrity"))
    ap.add_argument("db")
    ap.add_argument("--S", help="JSON list of block boxes")
    a = ap.parse_args()
    S = json.loads(a.S) if a.S else None
    if a.cmd == "count":
        print(count(a.db, S))
    elif a.cmd == "outside":
        for r in outside(a.db, S):
            print(*r)
    else:
        r = integrity(a.db)
        print(r)
        sys.exit(0 if r == "ok" else 1)


if __name__ == "__main__":
    main()
