#!/usr/bin/env python3
"""logphases.py -- parse a full-import server log into per-base phases.

Feeds PLAN-fast-build.md 0.5: phases per base, attempts, heap and lag
peaks, and unlooted bases. Also the per-minute progress report during a
build (same parser, run repeatedly over the growing logfile).

Usage:
  tools/fastbuild/logphases.py [--json] [--per-base] [--prof] LOG [LOG...]

Input is the luantiserver log, e.g. /tmp/fullimport.log. The parser is
deliberately tolerant: lines it doesn't recognise are ignored, so it works
against both the 32-base log (old code) and the new [prof] lines.

Output (text):
  - summary: attempts, finished bases, useful work, lost time, unlooted
  - per base (--per-base): one line per finished base
  - [prof] phase table (--prof)
Output (--json): the whole bases structure as one JSON document.
"""

import argparse
import json
import re
import sys
from collections import OrderedDict

ISO_TS = re.compile(r"^(\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}:\d{2})")
PREGEN_START = re.compile(r"\[spawnimport\] (.+?): pre-generating destination volume")
PREGEN_DONE = re.compile(r"\[spawnimport\] (.+?): pre-generation done in ([0-9.]+)s")
JOB_DONE = re.compile(
    r"\[spawnimport\] (.+?): done\. Placed (\d+) blocks across (\d+) chunks "
    r"\((\d+) chunk\(s\) skipped(?:, (\d+) spawner\(s\) activated)?\) in (\d+)s\."
)
PLAN_SUMMARY = re.compile(
    r"\[gap-fill\] merge plan: (\d+) chunks \((\d+) solve round\(s\)\).*?, ([0-9.]+)s$"
)
WIDEN_HEAP = re.compile(r"\[gap-fill\] (.+?): widen round (\d+) solved, lua heap ([0-9.]+) MB")
AUDIT = re.compile(r"\[gap-fill\] audit (.+?): .*? -- (PASS|FAIL)$")
LOOT_STAGE3 = re.compile(r"\[museumloot\] (.+?): stage 3 done -- (\d+) containers filled")
ALL_DONE = re.compile(r"\[museumloot\] ALL DONE - looted (\d+) base\(s\), shutting down")
PROF = re.compile(r"\[prof\] (.+?): (.+)$")
LAG = re.compile(r"step took ([0-9.]+) ms")
HEAP_ANY = re.compile(r"heap ([0-9.]+) MB")
RESTART = re.compile(r"(?:__/\s*\| |Luanti [0-9]|World at|Server: initializing|Starting server)")


def ts(line):
    m = ISO_TS.search(line)
    return m.group(1) if m else None


def parse(paths):
    bases = OrderedDict()
    restarts = 0
    lag_peak = 0.0
    heap_peak = 0.0
    current = None  # base name of the in-flight job
    current_attempt = None

    def base(name):
        if name not in bases:
            bases[name] = {
                "name": name,
                "attempts": [],
                "last": None,
                "pregen_s": None,
                "total_s": None,
                "plan_s": None,
                "plan_chunks": None,
                "plan_rounds": None,
                "audit": None,
                "loot_containers": None,
                "looted": False,
                "heap_peak_mb": 0.0,
                "prof": {},
            }
        return bases[name]

    for path in paths:
        with open(path, "r", errors="replace") as f:
            for line in f:
                line = line.rstrip("\n")
                t = ts(line)
                if t is None:
                    continue

                if RESTART.search(line):
                    restarts += 1
                    current = None
                    current_attempt = None

                m = LAG.search(line)
                if m:
                    lag_peak = max(lag_peak, float(m.group(1)))
                m = HEAP_ANY.search(line)
                if m:
                    heap_peak = max(heap_peak, float(m.group(1)))

                m = PREGEN_START.search(line)
                if m:
                    name = m.group(1)
                    current = name
                    current_attempt = {"started": t}
                    base(name)["attempts"].append(current_attempt)
                    continue

                m = PREGEN_DONE.search(line)
                if m:
                    b = base(m.group(1))
                    b["pregen_s"] = float(m.group(2))
                    continue

                m = JOB_DONE.search(line)
                if m:
                    name = m.group(1)
                    b = base(name)
                    b["last"] = t
                    b["total_s"] = int(m.group(6))
                    if current_attempt is not None:
                        current_attempt["finished"] = t
                    current = None
                    current_attempt = None
                    continue

                m = PLAN_SUMMARY.search(line)
                if m:
                    # attributed to the in-flight base (the line carries no name)
                    if current is not None:
                        b = base(current)
                        b["plan_chunks"] = int(m.group(1))
                        b["plan_rounds"] = int(m.group(2))
                        b["plan_s"] = float(m.group(3))
                    continue

                m = WIDEN_HEAP.search(line)
                if m:
                    b = base(m.group(1))
                    b["heap_peak_mb"] = max(b["heap_peak_mb"], float(m.group(3)))
                    continue

                m = AUDIT.search(line)
                if m:
                    base(m.group(1))["audit"] = m.group(2)
                    continue

                m = LOOT_STAGE3.search(line)
                if m:
                    b = base(m.group(1))
                    b["loot_containers"] = int(m.group(2))
                    b["looted"] = True
                    continue

                if ALL_DONE.search(line):
                    continue

                m = PROF.search(line)
                if m:
                    name, rest = m.group(1), m.group(2)
                    b = base(name)
                    for kv in rest.split(" "):
                        if "=" in kv:
                            k, v = kv.split("=", 1)
                            try:
                                b["prof"][k] = float(v)
                            except ValueError:
                                b["prof"][k] = v
                    continue

    return {
        "bases": bases,
        "restarts": restarts,
        "lag_peak_ms": lag_peak,
        "heap_peak_mb": heap_peak,
    }


def report(data, per_base, prof):
    bases = data["bases"]
    finished = [b for b in bases.values() if b["total_s"] is not None]
    unlooted = [b["name"] for b in finished if not b["looted"]]

    useful = sum(b["total_s"] for b in finished)
    attempts = sum(len(b["attempts"]) for b in bases.values())
    lost = sum(
        (len(b["attempts"]) - 1) * b["total_s"]
        for b in finished
        if b["total_s"] is not None
    )

    out = []
    out.append("== summary ==")
    out.append("restarts detected: %d" % data["restarts"])
    out.append("bases: %d seen, %d finished" % (len(bases), len(finished)))
    out.append("attempts: %d (useful %d)" % (attempts, len(finished)))
    out.append("useful work (last attempts): %.1f h" % (useful / 3600.0))
    out.append("lost to repeated attempts: %.1f h" % (lost / 3600.0))
    out.append("heap peak: %.1f MB" % data["heap_peak_mb"])
    out.append("lag peak: %.1f ms" % data["lag_peak_ms"])
    out.append("unlooted (%d): %s" % (len(unlooted), ", ".join(unlooted) or "-"))

    if per_base:
        out.append("")
        out.append("== per base ==")
        for b in finished:
            bits = [
                "%s" % b["name"],
                "%ds" % b["total_s"],
                "pregen=%.1fs" % (b["pregen_s"] or 0),
                "plan=%.1fs" % (b["plan_s"] or 0),
                "chunks=%s" % (b["plan_chunks"] if b["plan_chunks"] is not None else "-"),
                "heap=%.0fMB" % b["heap_peak_mb"],
                "audit=%s" % (b["audit"] or "-"),
                "loot=%s" % ("Y" if b["looted"] else "N"),
                "attempts=%d" % len(b["attempts"]),
            ]
            out.append("  " + " ".join(bits))

    if prof:
        out.append("")
        out.append("== prof phases (ms) ==")
        keys = []
        for b in finished:
            for k in b["prof"]:
                if k not in keys:
                    keys.append(k)
        header = "  %-28s " % "base" + " ".join("%10s" % k for k in keys)
        out.append(header)
        for b in finished:
            row = "  %-28s " % b["name"] + " ".join(
                "%10s" % (("%.1f" % b["prof"].get(k)) if k in b["prof"] else "-")
                for k in keys
            )
            out.append(row)

    return "\n".join(out)


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--per-base", action="store_true")
    ap.add_argument("--prof", action="store_true")
    ap.add_argument("logs", nargs="+")
    args = ap.parse_args()

    data = parse(args.logs)
    if args.json:
        print(json.dumps(data, indent=2))
    else:
        print(report(data, args.per_base, args.prof))


if __name__ == "__main__":
    main()
