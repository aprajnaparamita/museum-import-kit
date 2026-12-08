#!/usr/bin/env python3
"""run.py -- the parallel build scheduler (PLAN-fast-build.md §3, Phase B).

One job = one short-lived luantiserver on its own small world. The world is
seeded with master's blocks in the job's block set S and master's
spawnimport registry, runs pass 1 (import + merge + loot) and pass 2
(convergence check), is checked, and then its blocks in S are harvested back
into master in one transaction. A job starts only after every earlier job it
conflicts with (plan.py `deps`) has been harvested, so master ends up equal
to a one-at-a-time build in plan order.

Build directory layout (everything this tool owns):

  BUILD/build.json         config (see `init`)
  BUILD/plan.json          plan.py output
  BUILD/state.json         per-job state, rewritten atomically; resumable
  BUILD/mods/              frozen copy of the kit's four worldmods
  BUILD/master/            the master world (map.sqlite in WAL mode)
  BUILD/jobs/<id>.a<n>/    job worlds (deleted after a successful harvest
                           unless keep_job_worlds)
  BUILD/harvest/<id>/      what assemble.py needs from each job: mod
                           storage, mcl_maps/, museum_gateways.json,
                           env_meta.txt, logs, [prof] line
  BUILD/run.log            scheduler log; a progress line every 60 s

Usage:
  run.py init  BUILD --plan plan.json --template-world DIR --luanti BIN --kit KIT
               [--rewrite OLD=NEW ...] [--workers N] [--ram-gb R]
  run.py run   BUILD [--workers N] [--ram-gb R] [--only ID ...]
  run.py status BUILD

`kill -USR1 <pid>` = stop after the current jobs (no new starts). A restart
of `run` resumes: done jobs stay done, interrupted jobs start again from a
fresh seed.
"""

import argparse
import datetime
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
import traceback

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import mapdb  # noqa: E402

MODS = ("spawnimport", "museumloot", "museumwarp", "museumportals")
REGMERGE = os.path.join(HERE, "regmerge.lua")

# Blocks a job may write outside its S without failing: the static spawn
# point is (0,150,0) (world.mt), whose block the engine may load at boot.
GLOBAL_WHITELIST_BOXES = [
    [-2, 8, -2, 1, 10, 1],
]

# How far (in mapblocks) mapgen spill outside S may reach before it counts
# as an unexpected write: three mapchunks.
SPILL_BLOCKS = 15

DEFAULTS = {
    "workers": max(1, (os.cpu_count() or 2) - 2),
    "ram_gb": 16,
    "port_base": 30100,
    "retries": 2,
    "job_timeout_min_s": 3 * 3600,
    "job_timeout_factor": 4.0,
    "pass2_timeout_s": 3600,
    "unload_timeout_s": 5,
    "keep_job_worlds": False,
    "extra_conf": {},
    "rewrites": [],
}

STATES = ("pending", "running", "checked", "done", "failed")


def now():
    return datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")


class Interrupted(Exception):
    pass


class Build:
    def __init__(self, root):
        self.root = os.path.abspath(root)
        with open(self.p("build.json")) as f:
            self.cfg = dict(DEFAULTS, **json.load(f))
        with open(self.p("plan.json")) as f:
            self.plan = json.load(f)
        self.jobs = {j["id"]: j for j in self.plan["jobs"]}
        self.order = [j["id"] for j in self.plan["jobs"]]
        with open(self.plan["manifest"]) as f:
            self.manifest = json.load(f)
        self.lock = threading.RLock()
        self.harvest_lock = threading.Lock()
        self.state = self._load_state()
        self.logf = open(self.p("run.log"), "a", buffering=1)
        self.stop_after_current = False
        self.terminating = False
        self.overrides_mtime = None
        self.overrides = {}

    def p(self, *parts):
        return os.path.join(self.root, *parts)

    @property
    def master(self):
        return self.p("master")

    # --- state ---------------------------------------------------------
    def _load_state(self):
        try:
            with open(self.p("state.json")) as f:
                st = json.load(f)
        except FileNotFoundError:
            st = {}
        for jid in self.jobs:
            st.setdefault(jid, {"state": "pending", "attempts": 0})
        return st

    def save_state(self):
        with self.lock:
            tmp = self.p("state.json.tmp")
            with open(tmp, "w") as f:
                json.dump(self.state, f, indent=1)
            os.replace(tmp, self.p("state.json"))

    def log(self, msg):
        line = "%s %s" % (now(), msg)
        with self.lock:
            self.logf.write(line + "\n")
        print(line, flush=True)

    # --- job worlds ----------------------------------------------------
    def rewrite(self, s):
        for old, new in self.cfg["rewrites"]:
            if s.startswith(old):
                return new + s[len(old):]
        return s

    def master_registry(self):
        v = mapdb.mod_get(self.p("master", "mod_storage.sqlite"), "spawnimport", "placed_bases")
        return v.decode() if v else ""

    def make_job_world(self, job, attempt, slot):
        jid = job["id"]
        wd = self.p("jobs", "%s.a%d" % (jid, attempt))
        if os.path.exists(wd):
            shutil.rmtree(wd)
        os.makedirs(os.path.join(wd, "worldmods"))
        for m in MODS:
            os.symlink(self.p("mods", m), os.path.join(wd, "worldmods", m))
        for f in ("world.mt", "map_meta.txt"):
            shutil.copy(self.p("master", f), os.path.join(wd, f))
        shutil.copy(os.path.join(self.cfg["kit"], "manifest", "base_patches.json"),
                    os.path.join(wd, "base_patches.json"))
        gw = self.p("master", "museum_gateways.json")
        if job["dimension"] == "end" and os.path.exists(gw):
            shutil.copy(gw, os.path.join(wd, "museum_gateways.json"))

        entry = dict(self.manifest[job["manifest_index"]])
        assert entry["display_name"] == job["base"], (entry["display_name"], job["base"])
        for k in ("source_region_dir", "source_base_folder", "footprint_path"):
            if entry.get(k):
                entry[k] = self.rewrite(entry[k])
        for k in ("source_region_dir", "footprint_path"):
            if entry.get(k) and not os.path.exists(entry[k]):
                raise RuntimeError("%s: %s does not exist: %s" % (job["base"], k, entry[k]))
        with open(os.path.join(wd, "museum_manifest.json"), "w") as f:
            json.dump([entry], f, indent=1)

        # seed: blocks in S and the registry of every base already in master
        with self.harvest_lock:
            # the lock only guards against reading a half-written registry
            # value; block reads are WAL snapshots
            reg = self.master_registry()
        nblocks = mapdb.seed(self.p("master", "map.sqlite"), os.path.join(wd, "map.sqlite"), job["S"])
        mapdb.create_mod_storage(os.path.join(wd, "mod_storage.sqlite"))
        nseeded = 0
        if reg:
            mapdb.mod_set(os.path.join(wd, "mod_storage.sqlite"), "spawnimport", "placed_bases", reg)
            names = subprocess.run(["luajit", REGMERGE, "names", "/dev/stdin"], input=reg.encode(),
                                   capture_output=True, check=True).stdout.decode().splitlines()
            nseeded = len(names)
            if job["base"] in names:
                raise RuntimeError("master registry already holds %s" % job["base"])

        conf = self._conf(wd, slot, nseeded + 1)
        with open(os.path.join(wd, "job.conf"), "w") as f:
            f.write(conf)
        return wd, nblocks, nseeded

    def _conf(self, wd, slot, target):
        lines = []
        with open(os.path.join(self.cfg["kit"], "tools", "import.conf")) as f:
            for ln in f:
                key = ln.split("=", 1)[0].strip()
                if key in ("port", "museum_manifest_path", "museum_target_bases",
                           "spawnimport_lua_import_path", "server_unload_unused_data_timeout"):
                    continue
                lines.append(ln.rstrip("\n"))
        extra = {
            "port": str(self.cfg["port_base"] + slot),
            "bind_address": "127.0.0.1",
            "museum_manifest_path": os.path.join(wd, "museum_manifest.json"),
            "museum_target_bases": str(target),
            "spawnimport_lua_import_path": os.path.join(self.cfg["kit"], "lua_import") + "/",
            "server_unload_unused_data_timeout": str(self.cfg["unload_timeout_s"]),
            "sqlite_synchronous": "0",
            "spawnimport_profile": "true",
        }
        extra.update({k: str(v) for k, v in self.cfg["extra_conf"].items()})
        lines.append("# --- fastbuild job settings ---")
        lines += ["%s = %s" % kv for kv in extra.items()]
        return "\n".join(lines) + "\n"

    # --- remote helpers --------------------------------------------------
    # build.json "remotes": [{"name": "helper1", "ssh": ["ssh", "-i", KEY,
    # "build@IP"], "workers": 8, "ram_gb": 28}]. A remote box has the same
    # paths as this one (kit, luanti, source worlds, BUILD/mods). Job worlds
    # are seeded here, pushed, run there, pulled back, then checked and
    # harvested here, so master and the state never leave this box.
    def ssh(self, k, cmd, check=True, timeout=600):
        r = self.cfg["remotes"][k]
        p = subprocess.run(r["ssh"] + ["-o", "BatchMode=yes", "-o", "ServerAliveInterval=30", cmd],
                           capture_output=True, text=True, timeout=timeout)
        if check and p.returncode != 0:
            raise RuntimeError("ssh %s: %s: %s" % (r["name"], cmd[:80], p.stderr.strip()[-300:]))
        return p.stdout

    def rsync(self, k, src, dst, extra=()):
        r = self.cfg["remotes"][k]
        e = " ".join(r["ssh"][:-1]) + " -o BatchMode=yes"
        host = r["ssh"][-1]
        src = src.replace("@R:", host + ":")
        dst = dst.replace("@R:", host + ":")
        for i in range(3):
            p = subprocess.run(["rsync", "-a", "-e", e] + list(extra) + [src, dst],
                               capture_output=True, text=True)
            if p.returncode == 0:
                return
            time.sleep(10 * (i + 1))
        raise RuntimeError("rsync %s -> %s: %s" % (src, dst, p.stderr.strip()[-300:]))

    def remote_mem_gb(self, k):
        c = self.remote_mem.get(k)
        if c and time.time() - c[0] < 20:
            return c[1]
        try:
            out = self.ssh(k, "awk '/MemAvailable/{print $2}' /proc/meminfo", timeout=30)
            v = int(out.strip()) / 1048576.0
        except Exception:  # noqa: BLE001
            v = 0.0  # unreachable: start nothing there
        self.remote_mem[k] = (time.time(), v)
        return v

    def run_server_remote(self, k, wd, logname, timeout):
        if self.terminating:
            raise Interrupted("scheduler terminated")
        lp = os.path.join(wd, logname)
        # The ( ... &) matters: `a && b && c &` would background the whole
        # list in a subshell that keeps ssh's stdout open, so ssh would wait
        # for the server to exit.
        with self.lock:
            self.remote_procs[wd] = k
        fails = 0
        try:
            self.ssh(k, "cd %s && rm -f %s.rc && : > %s.log && (setsid nohup sh -c "
                        "'timeout -k 60 %d %s --config %s/job.conf --world %s --gameid mineclonia --logfile %s.log "
                        "> %s.stdout 2>&1 < /dev/null; echo $? > %s.rc' > /dev/null 2>&1 < /dev/null &)"
                     % (wd, lp, lp, int(timeout) + 120, self.cfg["luanti"], wd, wd, lp, lp, lp), timeout=120)
            while True:
                time.sleep(20)
                try:
                    out = self.ssh(k, "cat %s.rc 2>/dev/null || echo RUNNING" % lp, timeout=60).strip()
                    fails = 0
                except Exception:  # noqa: BLE001
                    fails += 1
                    if fails > 90:   # ~30 min unreachable
                        raise
                    continue
                if out != "RUNNING" and out:
                    rc = int(out)
                    break
        except BaseException:
            # never leave a server behind holding this slot's port
            self.remote_kill(k, wd + " ")
            raise
        finally:
            with self.lock:
                self.remote_procs.pop(wd, None)
        if rc == 124:
            return "timeout", lp + ".log"
        if rc > 128:
            rc = -(rc - 128)   # same as a local signal death
        return rc, lp + ".log"

    def remote_kill(self, k, pattern_dir):
        # [-]-world: the pattern must not match the remote shell running pkill
        self.ssh(k, "pkill -TERM -f -- '[-]-world %s' || true" % pattern_dir, check=False, timeout=60)

    # --- adopting jobs a previous scheduler left running -----------------
    @staticmethod
    def find_local_servers(build_root):
        """{wd: (pid, logname)} for luantiservers whose world is under BUILD/jobs."""
        out = {}
        for d in os.listdir("/proc"):
            if not d.isdigit():
                continue
            try:
                with open("/proc/%s/cmdline" % d, "rb") as f:
                    argv = f.read().split(b"\0")
            except OSError:
                continue
            argv = [a.decode(errors="replace") for a in argv if a]
            if not argv or not argv[0].endswith("luantiserver") or "--world" not in argv:
                continue
            wd = argv[argv.index("--world") + 1]
            if os.path.dirname(wd) != os.path.join(build_root, "jobs"):
                continue
            log = argv[argv.index("--logfile") + 1] if "--logfile" in argv else ""
            out[wd] = (int(d), os.path.basename(log)[:-4] if log.endswith(".log") else "pass1")
        return out

    @staticmethod
    def wait_adopted(pid, log):
        """Not our child, so no exit code: a clean exit logs 'Server: Shutting down'
        (an OOM kill or crash never does)."""
        while os.path.exists("/proc/%d" % pid):
            time.sleep(10)
        try:
            with open(log, "rb") as f:
                f.seek(max(0, os.path.getsize(log) - 20000))
                tail = f.read().decode(errors="replace")
        except OSError:
            return "adopted, no log"
        return 0 if "Server: Shutting down" in tail else "adopted, unclean exit"

    # --- running -------------------------------------------------------
    def run_server(self, wd, logname, timeout, host=None):
        if host is not None:
            return self.run_server_remote(host, wd, logname, timeout)
        if self.terminating:
            raise Interrupted("scheduler terminated")
        log = os.path.join(wd, logname + ".log")
        open(log, "w").close()
        with open(os.path.join(wd, logname + ".stdout"), "w") as out:
            proc = subprocess.Popen(
                [self.cfg["luanti"], "--config", os.path.join(wd, "job.conf"), "--world", wd,
                 "--gameid", "mineclonia", "--logfile", log],
                stdin=subprocess.DEVNULL, stdout=out, stderr=subprocess.STDOUT, cwd=wd,
                start_new_session=True)
            with self.lock:
                self.procs[wd] = proc
            try:
                rc = proc.wait(timeout=timeout)
            except subprocess.TimeoutExpired:
                os.killpg(proc.pid, signal.SIGTERM)
                try:
                    proc.wait(60)
                except subprocess.TimeoutExpired:
                    os.killpg(proc.pid, signal.SIGKILL)
                    proc.wait()
                rc = "timeout"
            finally:
                with self.lock:
                    self.procs.pop(wd, None)
        return rc, log

    def check_job(self, job, wd, logs):
        problems, notes = [], {}
        base = job["base"]
        text = ""
        for lg in logs:
            with open(lg, errors="replace") as f:
                text += f.read()
        if re.search(r"ServerError|Segmentation fault|AsyncErr", text):
            problems.append("ServerError/crash in log")
        if ("[spawnimport] %s: done." % base) not in text:
            problems.append("no spawnimport done line")
        if "[museumloot] ALL DONE" not in text:
            problems.append("no museumloot ALL DONE")
        # overworld audit: one summary line, plus "audit FAILED for <base>"
        # on failure (gap_fill.lua:1473); the 3-D blend line ends in PASS/FAIL
        if ("[gap-fill] audit FAILED for %s" % base) in text or re.search(
                r"\[gap-fill\] audit .*-- FAIL$", text, re.M):
            notes["audit"] = "FAIL"
        elif ("[gap-fill] audit %s:" % base) in text:
            notes["audit"] = "PASS"
        else:
            notes["audit"] = None
        notes["prof"] = [ln for ln in text.splitlines() if "[prof]" in ln][-1:] or None
        reg = mapdb.mod_get(os.path.join(wd, "mod_storage.sqlite"), "spawnimport", "placed_bases")
        if not reg:
            problems.append("no registry in job world")
        else:
            r = subprocess.run(["luajit", REGMERGE, "get", "/dev/stdin", base], input=reg,
                               capture_output=True)
            if r.returncode != 0:
                problems.append("base missing from job registry")
            elif b"looted=true" not in r.stdout:
                problems.append("base not looted")
        # Blocks outside S are never harvested. Mineclonia's dungeons and
        # geodes emerge their own neighbourhood (mcl_dungeons/init.lua:381,
        # mcl_structures/geode.lua:21), so mapgen spreads a mapchunk or two
        # past the pre-generation box at depth -- pure, seed-determined
        # terrain that the play server regenerates identically. Those are
        # dropped. Anything farther than SPILL_BLOCKS from S is a real
        # unexpected write and fails the job.
        S = job["S"]
        db = os.path.join(wd, "map.sqlite")
        near = mapdb.outside(db, S + GLOBAL_WHITELIST_BOXES, limit=10 ** 7)
        grown = [[b[0] - SPILL_BLOCKS, b[1] - SPILL_BLOCKS, b[2] - SPILL_BLOCKS,
                  b[3] + SPILL_BLOCKS, b[4] + SPILL_BLOCKS, b[5] + SPILL_BLOCKS] for b in S]
        # overrides.json "spill_ok": {job id: [[x0,y0,z0,x1,y1,z1], ...]}
        # (mapblock boxes) accepts known writes outside S, e.g. the Nether
        # side of a portal the base contains. They are still not harvested.
        extra = [list(b) for b in self.overrides.get("spill_ok", {}).get(job["id"], [])]
        far = mapdb.outside(db, grown + GLOBAL_WHITELIST_BOXES + extra, limit=1000)
        if far:
            problems.append("%d+ blocks far outside S, e.g. %s" % (len(far), far[:5]))
        notes["outside_S_dropped"] = len(near)
        return problems, notes

    def collect_artifacts(self, job, wd):
        hd = self.p("harvest", job["id"])
        if os.path.exists(hd):
            shutil.rmtree(hd)
        os.makedirs(hd)
        shutil.copy(os.path.join(wd, "mod_storage.sqlite"), hd)
        for f in ("env_meta.txt", "museum_gateways.json", "pass1.log", "pass2.log", "job.conf"):
            if os.path.exists(os.path.join(wd, f)):
                shutil.copy(os.path.join(wd, f), hd)
        if os.path.isdir(os.path.join(wd, "mcl_maps")):
            shutil.copytree(os.path.join(wd, "mcl_maps"), os.path.join(hd, "mcl_maps"))
        return hd

    def harvest(self, job, wd):
        with self.harvest_lock:
            t0 = time.time()
            n = mapdb.harvest(os.path.join(wd, "map.sqlite"), self.p("master", "map.sqlite"), job["S"])
            jreg = mapdb.mod_get(os.path.join(wd, "mod_storage.sqlite"), "spawnimport", "placed_bases")
            mreg = self.master_registry()
            tmp = self.p("tmp")
            os.makedirs(tmp, exist_ok=True)
            mpath, jpath, opath = (os.path.join(tmp, "%s.%s" % (job["id"], s)) for s in ("m", "j", "o"))
            with open(mpath, "w") as f:
                f.write(mreg)
            with open(jpath, "wb") as f:
                f.write(jreg)
            subprocess.run(["luajit", REGMERGE, "take", mpath, jpath, job["base"], opath],
                           check=True, capture_output=True)
            with open(opath) as f:
                mapdb.mod_set(self.p("master", "mod_storage.sqlite"), "spawnimport", "placed_bases", f.read())
            gw = os.path.join(wd, "museum_gateways.json")
            if job["dimension"] == "end" and os.path.exists(gw):
                shutil.copy(gw, self.p("master", "museum_gateways.json"))
            for p_ in (mpath, jpath, opath):
                os.remove(p_)
            return n, time.time() - t0

    def job_thread(self, jid, slot, adopt=None):
        job = self.jobs[jid]
        st = self.state[jid]
        attempt = st["attempts"]
        host = self.slot_host.get(slot)
        wd = None
        pushed = False
        try:
            t0 = time.time()
            timeout = max(self.cfg["job_timeout_min_s"], self.cfg["job_timeout_factor"] * job["est_s"])
            # overrides.json "timeout_min_h": N and "timeout_h": {job id: N}
            # raise pass-1 limits: big gap-fill domains write far slower
            # than est_s predicts (Eastmarch: 8062 chunks, 27.5 h)
            o = self.overrides
            timeout = max(timeout, 3600 * float(o.get("timeout_min_h", 0)),
                          3600 * float(o.get("timeout_h", {}).get(job["id"], 0)))
            rc1 = rc2 = None
            if adopt:
                wd, pid, logname = adopt
                try:
                    t0 = time.mktime(time.strptime(st["started"], "%Y-%m-%d %H:%M:%S"))
                except (KeyError, ValueError):
                    pass
                with self.lock:
                    st["phase"] = logname
                rc = self.wait_adopted(pid, os.path.join(wd, logname + ".log"))
                if self.terminating:
                    raise Interrupted("scheduler terminated during adopted %s" % logname)
                if logname == "pass1":
                    rc1, log1 = rc, os.path.join(wd, "pass1.log")
                else:
                    rc1, log1 = 0, os.path.join(wd, "pass1.log")
                    rc2, log2 = rc, os.path.join(wd, "pass2.log")
            else:
                wd, nblocks, nseeded = self.make_job_world(job, attempt, slot)
                self.log("%s %s: seeded %d blocks, %d registry entries (attempt %d, slot %d%s)" % (
                    jid, job["base"], nblocks, nseeded, attempt, slot,
                    ", on " + self.cfg["remotes"][host]["name"] if host is not None else ""))
                if host is not None:
                    self.ssh(host, "rm -rf %s && mkdir -p %s" % (wd, os.path.dirname(wd)))
                    self.rsync(host, wd, "@R:" + os.path.dirname(wd) + "/")
                    pushed = True
            if rc1 is None:
                with self.lock:
                    st["phase"] = "pass1"
                rc1, log1 = self.run_server(wd, "pass1", timeout, host)
            if self.terminating:
                raise Interrupted("scheduler terminated during pass 1")
            if rc1 != 0:
                raise RuntimeError("pass 1 exit %s" % rc1)
            if rc2 is None:
                with self.lock:
                    st["phase"] = "pass2"
                rc2, log2 = self.run_server(wd, "pass2", self.cfg["pass2_timeout_s"], host)
            if self.terminating:
                raise Interrupted("scheduler terminated during pass 2")
            if rc2 != 0:
                raise RuntimeError("pass 2 exit %s" % rc2)
            if pushed:
                with self.lock:
                    st["phase"] = "pulling"
                self.rsync(host, "@R:" + wd + "/", wd + "/", ["--delete"])
            with self.lock:
                st["phase"] = "checking"
            problems, notes = self.check_job(job, wd, [log1, log2])
            st.update(notes)
            if problems:
                raise RuntimeError("check failed: " + "; ".join(problems))
            self.collect_artifacts(job, wd)
            with self.lock:
                st["phase"] = "harvesting"
            n, dt = self.harvest(job, wd)
            with self.lock:
                st.update(state="done", phase=None, harvested_blocks=n,
                          wall_s=round(time.time() - t0), finished=now(), error=None)
            self.log("%s %s: DONE in %.1f h, harvested %d blocks in %.0f s, audit %s, dropped %d spill blocks" % (
                jid, job["base"], (time.time() - t0) / 3600, n, dt, notes.get("audit"),
                notes.get("outside_S_dropped", 0)))
            if not self.cfg["keep_job_worlds"]:
                shutil.rmtree(wd, ignore_errors=True)
        except Interrupted as e:
            with self.lock:
                st["state"] = "pending"
                st["phase"] = None
            self.log("%s %s: interrupted (%s); restarts on the next run" % (jid, job["base"], e))
        except Exception as e:  # noqa: BLE001
            with self.lock:
                st["attempts"] = attempt + 1
                st["error"] = "%s: %s" % (type(e).__name__, e)
                st["phase"] = None
                st["state"] = "failed" if st["attempts"] > self.cfg["retries"] else "pending"
            self.log("%s %s: FAILED attempt %d: %s%s" % (
                jid, job["base"], attempt, e, "" if st["state"] == "pending" else " -- giving up"))
            with open(self.p("run.log"), "a") as f:
                traceback.print_exc(file=f)
            if pushed:   # keep the remote logs next to the local job world
                try:
                    self.rsync(host, "@R:" + wd + "/", wd + "/", ["--include=*.log", "--include=*.stdout",
                                                                  "--exclude=*"])
                except Exception:  # noqa: BLE001
                    pass
        finally:
            if pushed:
                try:
                    self.ssh(host, "rm -rf %s" % wd, check=False)
                except Exception:  # noqa: BLE001
                    pass
            with self.lock:
                self.running.pop(jid, None)
                self.free_slots.append(slot)
            self.save_state()

    def load_overrides(self):
        """BUILD/overrides.json, re-read whenever it changes:
        {"ram_gb": N, "workers": N, "job_ram": {"j037": 8, ...}}"""
        p = self.p("overrides.json")
        try:
            m = os.path.getmtime(p)
        except OSError:
            return
        if m == self.overrides_mtime:
            return
        self.overrides_mtime = m
        try:
            with open(p) as f:
                o = json.load(f)
        except (OSError, ValueError) as e:
            self.log("overrides.json unreadable: %s" % e)
            return
        self.overrides = o
        for jid in o.get("reset", []):
            # give a failed (or retried) job fresh attempts, live
            st = self.state.get(jid)
            if st and st["state"] in ("failed", "pending") and (st["attempts"] or st["state"] == "failed"):
                with self.lock:
                    st.update(state="pending", attempts=0, error=None, phase=None)
                self.log("%s %s: reset to pending with fresh attempts (overrides)" % (jid, self.jobs[jid]["base"]))
        if "ram_gb" in o:
            self.ram_budget = int(o["ram_gb"])
        if "workers" in o:
            want = int(o["workers"])
            have = self.workers
            if want > have:
                self.free_slots.extend(range(have, want))
            elif want < have:
                self.free_slots = [x for x in self.free_slots if x < want or x >= 100]
            self.workers = want
        for jid, gb in o.get("job_ram", {}).items():
            if jid in self.jobs:
                self.jobs[jid]["ram_gb"] = gb
        self.log("overrides: workers %d, RAM budget %d GB, %d job RAM overrides" % (
            self.workers, self.ram_budget, len(o.get("job_ram", {}))))

    @staticmethod
    def mem_available_gb():
        try:
            with open("/proc/meminfo") as f:
                for ln in f:
                    if ln.startswith("MemAvailable:"):
                        return int(ln.split()[1]) / 1048576.0
        except OSError:
            pass
        return 1e9

    def ready(self, jid):
        st = self.state[jid]
        if st["state"] != "pending":
            return False
        return all(self.state[d]["state"] == "done" for d in self.jobs[jid]["deps"])

    def blocked(self):
        """Pending jobs that can never start because a dependency failed."""
        failed = {j for j, s in self.state.items() if s["state"] == "failed"}
        out = set()
        for jid in self.order:
            if self.state[jid]["state"] == "pending" and any(d in failed or d in out for d in self.jobs[jid]["deps"]):
                out.add(jid)
        return out

    def progress(self):
        c = {s: 0 for s in STATES}
        for s in self.state.values():
            c[s["state"]] = c.get(s["state"], 0) + 1
        run = ", ".join("%s(%s %s)" % (self.jobs[j]["base"][:24], self.state[j].get("phase"),
                                       time.strftime("%H:%M", time.localtime(t)))
                        for j, (t, *_) in sorted(self.running.items()))
        left = sum(self.jobs[j]["est_s"] for j, s in self.state.items() if s["state"] in ("pending", "running"))
        return "progress: done %d/%d, running %d, pending %d, failed %d, blocked %d; est work left %.1f h | %s" % (
            c["done"], len(self.jobs), len(self.running), c["pending"], c["failed"], len(self.blocked()),
            left / 3600, run)

    def run(self, workers, ram_gb, only=None):
        self.procs = {}
        self.remote_procs = {}
        self.remote_mem = {}
        self.running = {}
        self.free_slots = list(range(workers))
        self.slot_host = {}
        remotes = self.cfg.get("remotes", [])
        for k, r in enumerate(remotes):
            for i in range(r["workers"]):
                s = 100 * (k + 1) + i
                self.slot_host[s] = k
                self.free_slots.append(s)
        self.workers = workers
        self.ram_budget = ram_gb
        jobs_dir = self.p("jobs")
        os.makedirs(jobs_dir, exist_ok=True)
        for k, r in enumerate(remotes):
            # nothing of ours may still run there; then the same mods as here
            self.remote_kill(k, jobs_dir + "/")
            self.ssh(k, "mkdir -p %s" % jobs_dir)
            self.rsync(k, self.p("mods") + "/", "@R:" + self.p("mods") + "/", ["--delete"])
            self.log("remote %s: %d workers, %d GB RAM budget, %.1f GB free" % (
                r["name"], r["workers"], r["ram_gb"], self.remote_mem_gb(k)))
        live = self.find_local_servers(self.root)
        adopt = {}
        for jid, st in self.state.items():
            if st["state"] != "running":
                continue
            wd = self.p("jobs", "%s.a%d" % (jid, st["attempts"]))
            if wd in live and self.free_slots and self.free_slots[0] < workers:
                adopt[jid] = (wd,) + live[wd]
            else:
                st["state"] = "pending"
        self.save_state()

        def usr1(*_):
            self.stop_after_current = True
            self.log("SIGUSR1: stopping after the current jobs")
        signal.signal(signal.SIGUSR1, usr1)

        def term(*_):
            self.log("SIGTERM/INT: killing running jobs; they restart on the next run")
            self.terminating = True
            with self.lock:
                for proc in self.procs.values():
                    try:
                        os.killpg(proc.pid, signal.SIGTERM)
                    except ProcessLookupError:
                        pass
                for wd, (pid, _) in self.find_local_servers(self.root).items():
                    try:   # adopted jobs: not in procs
                        os.kill(pid, signal.SIGTERM)
                    except ProcessLookupError:
                        pass
                for wd, k in list(self.remote_procs.items()):
                    threading.Thread(target=self.remote_kill, args=(k, wd + " "), daemon=True).start()
            self.stop_after_current = True
        signal.signal(signal.SIGTERM, term)
        signal.signal(signal.SIGINT, term)

        with open(self.p("run.pid"), "w") as f:
            f.write(str(os.getpid()))
        self.log("run: %d workers, %d GB RAM budget, %d jobs" % (workers, ram_gb, len(self.jobs)))
        self.load_overrides()
        for jid, a in adopt.items():
            # keep the slot the job really runs on: its port is base + slot
            slot = None
            try:
                with open(os.path.join(a[0], "job.conf")) as f:
                    m = re.search(r"^port = (\d+)$", f.read(), re.M)
                slot = int(m.group(1)) - self.cfg["port_base"]
            except (OSError, AttributeError, ValueError):
                pass
            if slot in self.free_slots:
                self.free_slots.remove(slot)
            else:
                slot = self.free_slots.pop(0)
                self.log("%s: adopted without a known port; slot %d may clash" % (jid, slot))
            need = self.jobs[jid]["ram_gb"]
            try:
                t = time.mktime(time.strptime(self.state[jid]["started"], "%Y-%m-%d %H:%M:%S"))
            except (KeyError, ValueError):
                t = time.time()
            self.running[jid] = (t, need, None)
            threading.Thread(target=self.job_thread, args=(jid, slot, a), daemon=True).start()
            self.log("%s %s: adopted running %s (pid %d, slot %d)" % (jid, self.jobs[jid]["base"], a[2], a[1], slot))
        last_progress = 0
        while True:
            self.load_overrides()
            with self.lock:
                # per host: (used, budget, real free GB, any running there)
                hosts = {None: [0, self.ram_budget, self.mem_available_gb(), False]}
                for k, r in enumerate(remotes):
                    budget = int(self.overrides.get("remote_ram", {}).get(r["name"], r["ram_gb"]))
                    hosts[k] = [0, budget, None, False]
                for _, r, h in self.running.values():
                    hosts[h][0] += r
                    hosts[h][3] = True
                if not self.stop_after_current:
                    for jid in self.order:
                        if only and jid not in only:
                            continue
                        if not self.free_slots:
                            break
                        if jid in self.running or not self.ready(jid):
                            continue
                        need = self.jobs[jid]["ram_gb"]
                        slot = None
                        for s in sorted(self.free_slots, key=lambda s: (s >= 100, s)):
                            h = self.slot_host.get(s)
                            H = hosts[h]
                            if H[3] and H[0] + need > H[1]:
                                continue
                            if H[2] is None:
                                H[2] = self.remote_mem_gb(h)
                            # real headroom too: running jobs grow; keep 2 GB spare
                            if H[3] and H[2] < need + 2:
                                continue
                            if h is not None and H[2] < need:
                                continue
                            slot = s
                            break
                        if slot is None:
                            continue
                        h = self.slot_host.get(slot)
                        self.free_slots.remove(slot)
                        self.state[jid]["state"] = "running"
                        self.state[jid]["started"] = now()
                        self.state[jid]["host"] = remotes[h]["name"] if h is not None else "local"
                        self.running[jid] = (time.time(), need, h)
                        hosts[h][0] += need
                        hosts[h][2] -= need
                        hosts[h][3] = True
                        threading.Thread(target=self.job_thread, args=(jid, slot), daemon=True).start()
                        self.log("%s %s: start (order %d, est %.1f h, %d GB, %s)" % (
                            jid, self.jobs[jid]["base"], self.jobs[jid]["order"], self.jobs[jid]["est_s"] / 3600,
                            need, self.state[jid]["host"]))
                active = len(self.running)
            self.save_state()
            if time.time() - last_progress > 60:
                self.log(self.progress())
                last_progress = time.time()
            if not active:
                pend = [j for j in self.order if self.state[j]["state"] == "pending" and (not only or j in only)]
                if self.stop_after_current or not pend or all(j in self.blocked() for j in pend):
                    break
            time.sleep(2)
        self.log(self.progress())
        self.log("run: finished")
        bad = [j for j, s in self.state.items() if s["state"] != "done" and (not only or j in only)]
        return 0 if not bad else 1


def cmd_serial(b, out, only=None):
    """Gate reference: one world, one process, every planned base in plan
    order, the same job conf (except the target). PLAN-fast-build.md G4."""
    wd = os.path.abspath(out)
    if os.path.exists(os.path.join(wd, "map.sqlite")):
        sys.exit("serial: %s already has a world" % wd)
    os.makedirs(os.path.join(wd, "worldmods"), exist_ok=True)
    for m in MODS:
        os.symlink(b.p("mods", m), os.path.join(wd, "worldmods", m))
    for f in ("world.mt", "map_meta.txt"):
        shutil.copy(b.p("master", f), os.path.join(wd, f))
    shutil.copy(os.path.join(b.cfg["kit"], "manifest", "base_patches.json"), os.path.join(wd, "base_patches.json"))
    entries = []
    for jid in b.order:
        if only and jid not in only:
            continue
        e = dict(b.manifest[b.jobs[jid]["manifest_index"]])
        for k in ("source_region_dir", "source_base_folder", "footprint_path"):
            if e.get(k):
                e[k] = b.rewrite(e[k])
        entries.append(e)
    with open(os.path.join(wd, "museum_manifest.json"), "w") as f:
        json.dump(entries, f, indent=1)
    with open(os.path.join(wd, "job.conf"), "w") as f:
        f.write(b._conf(wd, 99, len(entries)))
    b.procs = {}
    b.log("serial: %d bases in plan order -> %s" % (len(entries), wd))
    for i in (1, 2):
        t0 = time.time()
        rc, _ = b.run_server(wd, "pass%d" % i, 10 * 24 * 3600)
        b.log("serial: pass %d exit %s after %.2f h" % (i, rc, (time.time() - t0) / 3600))
        if rc != 0:
            return 1
    return 0


def pid_alive(path):
    try:
        with open(path) as f:
            pid = int(f.read().strip())
        os.kill(pid, 0)
        return pid
    except (OSError, ValueError):
        return None


def cmd_partition(b, weights, out):
    """Split the pending jobs that don't wait on a running or failed job into
    len(weights) groups, keeping every dependency component in one group,
    so each group can run as its own sub-build (`split`) on any box."""
    st = b.state
    memo = {}

    def free(j):
        # pending, and every transitive dependency is done or itself free
        if j not in memo:
            memo[j] = False
            memo[j] = st[j]["state"] == "pending" and all(
                st[d]["state"] == "done" or free(d) for d in b.jobs[j]["deps"])
        return memo[j]
    cand = [j for j in b.order if free(j)]
    cset = set(cand)
    adj = {j: set() for j in cand}
    for j in cand:
        for d in b.jobs[j]["deps"]:
            if d in cset:
                adj[j].add(d)
                adj[d].add(j)
    seen, comps = set(), []
    for j in cand:
        if j in seen:
            continue
        comp, todo = [], [j]
        seen.add(j)
        while todo:
            x = todo.pop()
            comp.append(x)
            for y in adj[x]:
                if y not in seen:
                    seen.add(y)
                    todo.append(y)
        comps.append(comp)
    comps.sort(key=lambda c: -sum(b.jobs[x]["est_s"] for x in c))
    load = [0.0] * len(weights)
    parts = [[] for _ in weights]
    for c in comps:
        i = min(range(len(weights)), key=lambda k: load[k] / weights[k])
        parts[i].extend(c)
        load[i] += sum(b.jobs[x]["est_s"] for x in c)
    parts = [sorted(p, key=b.order.index) for p in parts]
    with open(out, "w") as f:
        json.dump(parts, f, indent=1)
    left = [j for j in b.order if st[j]["state"] == "pending" and j not in cset]
    print("%d free jobs in %d components -> %s; %d pending jobs left for later: %s" % (
        len(cand), len(comps), ", ".join("%d jobs %.1f h" % (len(p), l / 3600) for p, l in zip(parts, load)),
        len(left), " ".join(left)))


def _sqlite_copy(src, dst):
    import sqlite3
    s = sqlite3.connect(src)
    d = sqlite3.connect(dst)
    s.backup(d)
    d.close()
    s.close()


def cmd_split(b, out, only, port_base, workers, ram_gb):
    """A sub-build: a snapshot of this build (master, state, plan, mods) that
    runs only `only`. Merge it back with `merge`."""
    root = os.path.abspath(out)
    if os.path.exists(root):
        sys.exit("split: %s exists" % root)
    bad = [j for j in only if b.state[j]["state"] != "pending"
           or any(b.state[d]["state"] != "done" and d not in only for d in b.jobs[j]["deps"])]
    if bad:
        sys.exit("split: not pending or waiting on a job outside the set: %s" % bad)
    os.makedirs(os.path.join(root, "master"))
    for f in os.listdir(b.p("master")):
        if f.endswith(".sqlite"):
            _sqlite_copy(b.p("master", f), os.path.join(root, "master", f))
        elif os.path.isfile(b.p("master", f)) and not f.endswith(("-wal", "-shm")):
            shutil.copy(b.p("master", f), os.path.join(root, "master", f))
    shutil.copytree(b.p("mods"), os.path.join(root, "mods"), symlinks=True)
    shutil.copy(b.p("plan.json"), os.path.join(root, "plan.json"))
    st = {j: dict(s) for j, s in b.state.items()}
    for j, s in st.items():
        if s["state"] == "running":
            s["state"] = "pending"   # someone else's job; never in `only`
    with open(os.path.join(root, "state.json"), "w") as f:
        json.dump(st, f, indent=1)
    cfg = {k: v for k, v in b.cfg.items() if k not in DEFAULTS or v != DEFAULTS[k]}
    cfg.update({"only": sorted(only, key=b.order.index), "port_base": port_base,
                "parent": b.root, "split_at": now()})
    if workers:
        cfg["workers"] = workers
    if ram_gb:
        cfg["ram_gb"] = ram_gb
    with open(os.path.join(root, "build.json"), "w") as f:
        json.dump(cfg, f, indent=1)
    print("split %d jobs -> %s (port base %d)" % (len(only), root, port_base))


def cmd_merge(b, subs):
    """Bring a finished (or stopped) sub-build's done jobs into this build:
    blocks in each job's S, the registry entry, the harvest dir, the state."""
    if pid_alive(b.p("run.pid")):
        sys.exit("merge: this build's scheduler is running; stop it first")
    for sub in subs:
        s = Build(sub)
        if pid_alive(s.p("run.pid")):
            sys.exit("merge: %s is still running" % sub)
        assert s.plan["jobs"] == b.plan["jobs"], "different plans"
        took = 0
        for jid in s.cfg.get("only", []):
            if s.state[jid]["state"] != "done" or b.state[jid]["state"] == "done":
                continue
            job = b.jobs[jid]
            n = mapdb.harvest(s.p("master", "map.sqlite"), b.p("master", "map.sqlite"), job["S"])
            jreg = mapdb.mod_get(s.p("master", "mod_storage.sqlite"), "spawnimport", "placed_bases")
            tmp = b.p("tmp")
            os.makedirs(tmp, exist_ok=True)
            mpath, jpath, opath = (os.path.join(tmp, "merge.%s" % x) for x in ("m", "j", "o"))
            with open(mpath, "w") as f:
                f.write(b.master_registry())
            with open(jpath, "wb") as f:
                f.write(jreg)
            subprocess.run(["luajit", REGMERGE, "take", mpath, jpath, job["base"], opath],
                           check=True, capture_output=True)
            with open(opath) as f:
                mapdb.mod_set(b.p("master", "mod_storage.sqlite"), "spawnimport", "placed_bases", f.read())
            hd = b.p("harvest", jid)
            if os.path.exists(hd):
                shutil.rmtree(hd)
            shutil.copytree(s.p("harvest", jid), hd)
            b.state[jid] = dict(s.state[jid], merged_from=s.root)
            b.save_state()
            b.log("%s %s: merged from %s, %d blocks" % (jid, job["base"], s.root, n))
            took += 1
        left = [j for j in s.cfg.get("only", []) if s.state[j]["state"] != "done"]
        b.log("merge %s: %d jobs merged; not done there: %s" % (s.root, took, " ".join(left) or "none"))


def cmd_init(a):
    root = os.path.abspath(a.build)
    os.makedirs(root, exist_ok=True)
    master = os.path.join(root, "master")
    if os.path.exists(os.path.join(master, "map.sqlite")):
        sys.exit("init: %s already has a master world" % root)
    os.makedirs(master, exist_ok=True)
    for f in ("world.mt", "map_meta.txt"):
        shutil.copy(os.path.join(a.template_world, f), os.path.join(master, f))
    meta = open(os.path.join(master, "map_meta.txt")).read()
    for want in ("mg_name = v7", "chunksize = 5"):
        if want not in meta:
            sys.exit("init: template map_meta.txt lacks '%s'" % want)
    mapdb.create_map(os.path.join(master, "map.sqlite"), wal=True)
    mapdb.create_mod_storage(os.path.join(master, "mod_storage.sqlite"))
    shutil.copy(a.plan, os.path.join(root, "plan.json"))
    mods = os.path.join(root, "mods")
    if os.path.exists(mods):
        shutil.rmtree(mods)
    os.makedirs(mods)
    for m in MODS:
        shutil.copytree(os.path.join(a.kit, "mods", m), os.path.join(mods, m), symlinks=True)
    commit = subprocess.run(["git", "-C", a.kit, "rev-parse", "HEAD"], capture_output=True, text=True).stdout.strip()
    cfg = {
        "luanti": os.path.abspath(a.luanti),
        "kit": os.path.abspath(a.kit),
        "kit_commit": commit,
        "rewrites": [r.split("=", 1) for r in a.rewrite],
    }
    if a.workers:
        cfg["workers"] = a.workers
    if a.ram_gb:
        cfg["ram_gb"] = a.ram_gb
    with open(os.path.join(root, "build.json"), "w") as f:
        json.dump(cfg, f, indent=1)
    print("initialised %s (kit %s)" % (root, commit[:9]))


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sp = ap.add_subparsers(dest="cmd", required=True)
    i = sp.add_parser("init")
    i.add_argument("build")
    i.add_argument("--plan", required=True)
    i.add_argument("--template-world", required=True)
    i.add_argument("--luanti", required=True)
    i.add_argument("--kit", required=True)
    i.add_argument("--rewrite", action="append", default=[], help="OLD=NEW path prefix rewrite for the manifest")
    i.add_argument("--workers", type=int)
    i.add_argument("--ram-gb", type=int)
    r = sp.add_parser("run")
    r.add_argument("build")
    r.add_argument("--workers", type=int)
    r.add_argument("--ram-gb", type=int)
    r.add_argument("--only", nargs="*")
    se = sp.add_parser("serial")
    se.add_argument("build")
    se.add_argument("--out", required=True)
    se.add_argument("--only", nargs="*")
    s = sp.add_parser("status")
    s.add_argument("build")
    s.add_argument("--json", action="store_true")
    pa = sp.add_parser("partition")
    pa.add_argument("build")
    pa.add_argument("--weights", required=True, help="e.g. 2,3: relative capacity of each group's box")
    pa.add_argument("-o", "--out", required=True)
    spl = sp.add_parser("split")
    spl.add_argument("build")
    spl.add_argument("--out", required=True)
    spl.add_argument("--parts", required=True, help="partition output")
    spl.add_argument("--part", type=int, required=True)
    spl.add_argument("--port-base", type=int, required=True)
    spl.add_argument("--workers", type=int)
    spl.add_argument("--ram-gb", type=int)
    mg = sp.add_parser("merge")
    mg.add_argument("build")
    mg.add_argument("subs", nargs="+")
    a = ap.parse_args()

    if a.cmd == "init":
        return cmd_init(a)
    b = Build(a.build)
    if a.cmd == "partition":
        return cmd_partition(b, [float(w) for w in a.weights.split(",")], a.out)
    if a.cmd == "split":
        with open(a.parts) as f:
            only = json.load(f)[a.part]
        return cmd_split(b, a.out, only, a.port_base, a.workers, a.ram_gb)
    if a.cmd == "merge":
        return cmd_merge(b, a.subs)
    if a.cmd == "serial":
        return cmd_serial(b, a.out, set(a.only) if a.only else None)
    if a.cmd == "status":
        b.running = {j: (0, 0, None) for j, s in b.state.items() if s["state"] == "running"}
        if a.json:
            print(json.dumps(b.state, indent=1))
        else:
            print(b.progress())
            for jid in b.order:
                s = b.state[jid]
                if s["state"] in ("failed", "running") or s.get("error"):
                    print("  %s %-40s %-8s attempts=%d %s" % (jid, b.jobs[jid]["base"][:40], s["state"],
                                                             s["attempts"], s.get("error") or ""))
        return 0
    only = set(a.only) if a.only else (set(b.cfg["only"]) if b.cfg.get("only") else None)
    sys.exit(b.run(a.workers or b.cfg["workers"], a.ram_gb or b.cfg["ram_gb"], only))


if __name__ == "__main__":
    sys.exit(main() or 0)
