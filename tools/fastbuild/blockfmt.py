#!/usr/bin/env python3
"""blockfmt.py -- decode Luanti mapblock format 29 (map.sqlite).

PLAN-fast-build.md 0.7. Luanti 5.17 stores each mapblock as one zstd
stream in `blocks(x,y,z,data)` (primary key (x,z,y); see
database-sqlite3.cpp). This module decompresses and decodes that stream:

    version-29 layout (MapBlock::serialize, mapblock.cpp):
      u8   flags             bit0 is_underground, bit1 !is_air, bit3 !generated
      u16  lighting_complete
      u32  timestamp
      NameIdMapping: u8 ver(0), u16 count, count * (u16 id, str16 name)
      u8   content_width (2)   u8 params_width (2)
      bulk nodes: 4096 * u16 param0 (content id), 4096 * u8 param1,
                  4096 * u8 param2   (node i = z*256 + y*16 + x)
      NodeMetadataList: u8 ver (0 = none, else 2), u16 count,
        count * (u16 pos16, u32 nvars, nvars * (str16 key, str32 val, u8 priv),
        inventory text ending "EndInventory")
      StaticObjectList: u8 ver, u16 count, count * (u8 type, 3*i32 v3f1000, str16)
      NodeTimerList: u8 bytes_per_timer, u16 count, count * raw bytes

All integers are big-endian (Luanti writeU16/writeU32). param1 packs light:
low nibble = artificial/night light, high nibble = daylight (mapnode.h).

CLI:
  blockfmt.py DB --self-test          round-trip a synthetic block
  blockfmt.py DB --dump X Y Z         print one block as JSON
  blockfmt.py DB --count              block count + first pos
"""

import ctypes
import json
import sqlite3
import struct
import sys

MAP_BLOCKSIZE = 16
NODECOUNT = MAP_BLOCKSIZE ** 3

ZSTD_CONTENTSIZE_UNKNOWN = 0xFFFFFFFFFFFFFFFF  # zstd.h: (0ULL - 1)
ZSTD_CONTENTSIZE_ERROR = 0xFFFFFFFFFFFFFFFE  # zstd.h: (0ULL - 2)


class Zstd:
    def __init__(self):
        self.lib = ctypes.CDLL("libzstd.so.1")
        self.lib.ZSTD_getFrameContentSize.restype = ctypes.c_ulonglong
        self.lib.ZSTD_getFrameContentSize.argtypes = [ctypes.c_void_p, ctypes.c_size_t]
        self.lib.ZSTD_decompress.restype = ctypes.c_size_t
        self.lib.ZSTD_decompress.argtypes = [
            ctypes.c_void_p, ctypes.c_size_t, ctypes.c_void_p, ctypes.c_size_t]
        self.lib.ZSTD_compress.restype = ctypes.c_size_t
        self.lib.ZSTD_compress.argtypes = [
            ctypes.c_void_p, ctypes.c_size_t, ctypes.c_void_p, ctypes.c_size_t, ctypes.c_int]
        self.lib.ZSTD_isError.restype = ctypes.c_uint
        self.lib.ZSTD_isError.argtypes = [ctypes.c_size_t]
        self.lib.ZSTD_compressBound.restype = ctypes.c_size_t
        self.lib.ZSTD_compressBound.argtypes = [ctypes.c_size_t]

    def decompress(self, data):
        """Decode one map.sqlite blob. Luanti 5.17 stores u8 version (29)
        followed by a zstd stream (MapBlock::serialize -> compressZstd); the
        stream is written without a content size, so decode into a growing
        buffer. A bare zstd frame (no version byte) is accepted too."""
        if not data:
            return b""
        if data[:1] == b"\x1d" and data[1:5] == b"\x28\xb5\x2f\xfd":
            data = data[1:]
        n = len(data)
        src = ctypes.create_string_buffer(data, n)
        size = self.lib.ZSTD_getFrameContentSize(src, n)
        if size == ZSTD_CONTENTSIZE_ERROR:
            raise ValueError("bad zstd frame")
        cap = size if size != ZSTD_CONTENTSIZE_UNKNOWN else max(1 << 16, n * 16)
        while True:
            dst = ctypes.create_string_buffer(cap)
            r = self.lib.ZSTD_decompress(dst, cap, src, n)
            if not self.lib.ZSTD_isError(r):
                return dst.raw[:r]
            if cap >= (1 << 30):
                raise ValueError("zstd decompress error %d" % r)
            cap *= 4

    def compress(self, data, level=3):
        n = len(data)
        src = ctypes.create_string_buffer(data, n)
        bound = self.lib.ZSTD_compressBound(n)
        dst = ctypes.create_string_buffer(bound)
        r = self.lib.ZSTD_compress(dst, bound, src, n, level)
        if self.lib.ZSTD_isError(r):
            raise ValueError("zstd compress error %d" % r)
        return dst.raw[:r]


class Reader:
    __slots__ = ("data", "pos")

    def __init__(self, data):
        self.data = data
        self.pos = 0

    def u8(self):
        v = self.data[self.pos]
        self.pos += 1
        return v

    def u16(self):
        v = struct.unpack_from(">H", self.data, self.pos)[0]
        self.pos += 2
        return v

    def u32(self):
        v = struct.unpack_from(">I", self.data, self.pos)[0]
        self.pos += 4
        return v

    def i32(self):
        v = struct.unpack_from(">i", self.data, self.pos)[0]
        self.pos += 4
        return v

    def f32(self):
        v = struct.unpack_from(">f", self.data, self.pos)[0]
        self.pos += 4
        return v

    def raw(self, n):
        v = self.data[self.pos:self.pos + n]
        self.pos += n
        return v

    def str16(self):
        n = self.u16()
        return self.raw(n).decode("utf-8", "replace")

    def str32(self):
        n = self.u32()
        return self.raw(n).decode("utf-8", "replace")

    def line(self):
        i = self.data.find(b"\n", self.pos)
        if i < 0:
            raise ValueError("unterminated inventory text")
        v = self.data[self.pos:i].decode("utf-8", "replace")
        self.pos = i + 1
        return v

    def done(self):
        return self.pos >= len(self.data)


def local_index(p16):
    return p16 & 15, (p16 >> 4) & 15, (p16 >> 8) & 15


def parse_block(data, decompress=True):
    """Decode one `data` blob into a dict. `decompress=False` for raw v29."""
    if decompress:
        data = Zstd().decompress(data)
    r = Reader(data)

    flags = r.u8()
    lighting_complete = r.u16()
    timestamp = r.u32()

    nimap_ver = r.u8()
    if nimap_ver != 0:
        raise ValueError("unsupported NameIdMapping version %d" % nimap_ver)
    n = r.u16()
    name_map = {}
    for _ in range(n):
        cid = r.u16()
        name_map[cid] = r.str16()

    content_width = r.u8()
    params_width = r.u8()
    if content_width != 2 or params_width != 2:
        raise ValueError("unexpected node widths %d/%d" % (content_width, params_width))

    contents = [r.u16() for _ in range(NODECOUNT)]
    param1s = [r.u8() for _ in range(NODECOUNT)]
    param2s = [r.u8() for _ in range(NODECOUNT)]
    nodes = [(name_map.get(c, "unknown_%d" % c), p1, p2)
             for c, p1, p2 in zip(contents, param1s, param2s)]

    meta = {}
    mver = r.u8()
    if mver == 0:
        pass
    elif mver == 2:
        mcount = r.u16()
        for _ in range(mcount):
            p16 = r.u16()
            nvars = r.u32()
            vars_ = {}
            for _ in range(nvars):
                key = r.str16()
                val = r.str32()
                priv = r.u8()
                vars_[key] = val
            inv_lines = []
            while True:
                line = r.line()
                if line == "EndInventory":
                    break
                inv_lines.append(line)
            meta[p16] = {"vars": vars_, "inv": "\n".join(inv_lines)}
    else:
        raise ValueError("unsupported node metadata version %d" % mver)

    obj_ver = r.u8()
    obj_count = r.u16()
    objects = []
    for _ in range(obj_count):
        otype = r.u8()
        ox, oy, oz = r.i32(), r.i32(), r.i32()
        odata = r.str16()
        objects.append({"type": otype, "pos": (ox / 1000.0, oy / 1000.0, oz / 1000.0),
                        "data": odata})

    # format 29 (mapblock.cpp MapBlock::serialize): static objects come
    # BEFORE node timers
    timer_len = r.u8()
    timer_count = r.u16()
    r.raw(timer_len * timer_count)

    return {
        "flags": flags,
        "lighting_complete": lighting_complete,
        "timestamp": timestamp,
        "name_map": name_map,
        "nodes": nodes,
        "meta": meta,
        "objects": objects,
    }


def world_blocks(db_path, where="", params=()):
    """Yield (x, y, z, data) for blocks, optionally filtered by `where`."""
    con = sqlite3.connect(db_path)
    con.row_factory = sqlite3.Row
    try:
        cur = con.execute(
            "SELECT x, y, z, data FROM blocks" + (" WHERE " + where if where else ""),
            params)
        for row in cur:
            yield row["x"], row["y"], row["z"], bytes(row["data"])
    finally:
        con.close()


def _synthetic_block():
    z = Zstd()
    out = bytearray()
    out += struct.pack(">B", 0x00)          # flags
    out += struct.pack(">H", 0xFFFF)        # lighting_complete
    out += struct.pack(">I", 1)             # timestamp
    out += struct.pack(">B", 0)             # nimap version
    out += struct.pack(">H", 2)             # 2 ids
    out += struct.pack(">H", 0) + struct.pack(">H", 3) + b"air"
    out += struct.pack(">H", 1) + struct.pack(">H", 14) + b"mcl_core:stone"
    out += struct.pack(">BB", 2, 2)         # content/params width
    for _ in range(NODECOUNT):
        out += struct.pack(">H", 0)         # all air
    for _ in range(NODECOUNT):
        out += struct.pack(">B", 0x40)      # param1: daylight 4
    for _ in range(NODECOUNT):
        out += struct.pack(">B", 0)         # param2
    out += struct.pack(">B", 0)             # node metadata: none
    out += struct.pack(">B", 10)            # node timers: none
    out += struct.pack(">H", 0)
    out += struct.pack(">B", 0)             # static objects: none
    out += struct.pack(">H", 0)
    return z.compress(bytes(out))


def self_test():
    blob = _synthetic_block()
    b = parse_block(blob)
    assert b["name_map"] == {0: "air", 1: "mcl_core:stone"}, b["name_map"]
    assert len(b["nodes"]) == NODECOUNT
    assert all(n[0] == "air" for n in b["nodes"])
    assert all(n[1] == 0x40 for n in b["nodes"])
    assert b["objects"] == [] and b["meta"] == {}
    print("blockfmt self-test OK (%d nodes)" % len(b["nodes"]))


def main():
    if len(sys.argv) >= 2 and sys.argv[1] == "--self-test":
        self_test()
        return
    if len(sys.argv) < 2:
        print(__doc__)
        sys.exit(1)
    db = sys.argv[1]
    if len(sys.argv) >= 5 and sys.argv[2] == "--dump":
        x, y, z = int(sys.argv[3]), int(sys.argv[4]), int(sys.argv[5])
        for bx, by, bz, data in world_blocks(db, "x=? AND y=? AND z=?", (x, y, z)):
            print(json.dumps(parse_block(data), indent=2))
        return
    if "--count" in sys.argv:
        con = sqlite3.connect(db)
        n = con.execute("SELECT COUNT(*) FROM blocks").fetchone()[0]
        first = con.execute("SELECT x,y,z FROM blocks ORDER BY x,z,y LIMIT 1").fetchone()
        con.close()
        print("blocks: %d, first: %s" % (n, first))
        return
    print(__doc__)


if __name__ == "__main__":
    main()
