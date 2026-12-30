#!/usr/bin/env python
"""
Build or update an ATL06T database (altimetryData.atl06t; docs/atl06t_format.md) from pointCollection ATL06 tiles.

    python scripts/build_ATL06T.py --region Arctic --tiles /Volumes/ice1/ben/ATL06/tiles/Arctic/007 \\
        --root /Volumes/ice1/ben/ATL06T/007/Arctic --work /Volumes/ice1/ben/ATL06T/work/007/Arctic

The first run builds every cycle.  A later run finds the cycles whose tiles changed (name, size, or mtime to the
minute of any tile) or that --cycles names, and builds a new version that starts as hard links to the current one:

  1. each changed cycle's tiles are read into partitions (one file per tile, UTC year, and level-7 cell), dropping
     rows whose h_li is NaN;
  2. year by year, as soon as the changed cycles that can reach the year are read: a closed year (every cycle that
     overlaps it present and complete) gets one file per cell, from the partitions and the previous version's
     files; an open year gets one file per changed cycle and cell; the year's partitions are then deleted;
  3. the version is checked (rows per cycle against the tiles and the previous version, duplicate segments,
     years, cycles, dates) and written up (version.json, README.md), and root/current is switched to it.

A cycle is complete when a later cycle has tiles, when it is <= --complete_through, or when the previous version
marked it complete.  The run is resumable: rerun the same command after an interruption.

--accept_current takes the current version as built from these tiles for every cycle whose tile names and sizes
match the ones it recorded, whatever their mtimes (e.g. tiles copied without their mtimes): those cycles are not
rebuilt, and the new version records their fingerprints.  With nothing else to build, the new version is the
current one's files (hard links) with a new version.json.
"""

import argparse
import datetime
import glob
import json
import os
import shutil
import sys
import time
from concurrent.futures import FIRST_COMPLETED, ProcessPoolExecutor, ThreadPoolExecutor, wait

import numpy as np
import pyarrow.parquet as pq

from altimetryData import atl06t, provenance

DOC = os.path.join(provenance.REPO_DIR, "docs", "atl06t_format.md")


def _init_worker():
    import pyarrow as pa
    atl06t.disable_huge_pages()
    pa.set_cpu_count(1)
    pa.set_io_thread_count(1)


class Scheduler:
    """a process pool that starts a task only while the memory estimates of the running tasks fit a budget"""

    def __init__(self, workers, mem_bytes):
        self.pool = ProcessPoolExecutor(workers, initializer=_init_worker)
        self.workers, self.budget = workers, mem_bytes
        self.running = {}
        self.used = 0

    def can_start(self, mem):
        return len(self.running) < self.workers and (self.used + mem <= self.budget or not self.running)

    def submit(self, fn, args, mem, tag):
        self.running[self.pool.submit(fn, *args)] = (tag, mem)
        self.used += mem

    def wait(self):
        done, _ = wait(list(self.running), return_when=FIRST_COMPLETED)
        out = []
        for f in done:
            tag, mem = self.running.pop(f)
            self.used -= mem
            out.append((tag, f.result()))
        return out


def log(msg):
    print(f"{datetime.datetime.now():%Y-%m-%d %H:%M:%S} {msg}", flush=True)


def plan(args):
    cycles = atl06t.tile_cycles(args.tiles)
    if not cycles:
        sys.exit(f"no cycle_NN directories in {args.tiles}")
    with ThreadPoolExecutor(16) as pool:
        fps = dict(zip(cycles, pool.map(atl06t.cycle_fingerprint, cycles.values())))
    base = None
    base_info = None
    if os.path.lexists(os.path.join(args.root, "current")):
        base = os.path.basename(atl06t.resolve(args.root))
        base_info = atl06t.read_version(args.root)
        if base_info["region"] != args.region or base_info["release"] != args.release:
            sys.exit(f"{args.root} holds {base_info['region']} release {base_info['release']}")
    forced = set(args.cycles or [])
    gone = sorted(int(c) for c in (base_info or {}).get("cycles", {}) if int(c) not in cycles)
    if gone:
        sys.exit(f"cycles {gone} are in version {base} but have no tiles in {args.tiles}")
    # compare in the scheme the base version recorded its fingerprints in
    recorded = (base_info or {}).get("cycles", {})
    scheme = (base_info or {}).get("fingerprint_scheme", atl06t.LEGACY_FINGERPRINT_SCHEME)
    if base_info is not None and scheme not in atl06t._FINGERPRINT_LINES:
        sys.exit(f"version {base} has fingerprints in an unknown scheme ({scheme!r}); update the code")
    changed = [c for c in cycles if str(c) in recorded
               and recorded[str(c)].get("fingerprint") != fps[c]["by_scheme"][scheme]]
    # --accept_current: a changed cycle whose tile names and sizes are the recorded ones (or, for versions that did
    # not record them, whose tile count and bytes are) is taken as built from these tiles
    accepted, refused = [], []
    if args.accept_current:
        if base_info is None:
            sys.exit(f"--accept_current: {args.root} has no current version")
        for c in changed:
            if c in forced:
                continue                    # rebuilt anyway
            r = recorded[str(c)]
            if "fingerprint_names_sizes" in r:
                same = r["fingerprint_names_sizes"] == fps[c]["by_scheme"][atl06t.NAMES_SIZES_SCHEME]
            else:
                same = (r.get("tiles"), r.get("tile_bytes")) == (fps[c]["tiles"], fps[c]["bytes"])
            (accepted if same else refused).append(c)
    dirty = [c for c in cycles if base_info is None or c in forced or str(c) not in recorded
             or (c in changed and c not in accepted)]
    now = time.time_ns()
    busy = [c for c in dirty + accepted if now - fps[c]["newest_mtime_ns"] < args.quiet_minutes * 60e9]
    if busy and not args.force:
        sys.exit(f"tiles of cycles {busy} changed in the last {args.quiet_minutes} minutes (a delivery still being "
                 "copied?); rerun later or pass --force")
    last = max(cycles)
    complete = {c: bool(c < last or (args.complete_through and c <= args.complete_through) or
                        (base_info or {}).get("cycles", {}).get(str(c), {}).get("complete", False))
                for c in cycles}
    data_years = sorted({y for c in cycles for y in atl06t.years_overlapping(c)})
    closed = [y for y in data_years
              if all(c in cycles and complete[c] for c in atl06t.cycles_overlapping(y))]
    base_closed = [int(y) for y, v in (base_info or {}).get("years", {}).items() if v == "closed"]
    if set(base_closed) - set(closed):
        sys.exit(f"years {sorted(set(base_closed) - set(closed))} are closed in {base} but would not be now")
    # cycles whose tiles did not change but whose completeness did: their open-year files are rewritten from the
    # previous version's files, so the metadata in every file stays right
    base_complete = {int(c): v["complete"] for c, v in (base_info or {}).get("cycles", {}).items()}
    refresh = [c for c in cycles if c not in dirty and c in base_complete and base_complete[c] != complete[c]]
    units = []          # (year, kind): kind 'year' or a cycle number
    for y in data_years:
        overl = atl06t.cycles_overlapping(y)
        d = [c for c in dirty if c in overl]
        if y in closed:
            if base_info is None or y not in base_closed or d:
                units.append((y, "year"))
        else:
            units.extend((y, c) for c in d)
            base_year = (base_info or {}).get("years", {}).get(str(y))
            units.extend((y, c) for c in refresh if c in overl and isinstance(base_year, list) and c in base_year)
    return {"cycles": {c: cycles[c] for c in cycles}, "fingerprints": fps, "base": base, "base_info": base_info,
            "dirty": dirty, "refresh": refresh, "complete": complete, "closed": closed, "units": units,
            "accepted": accepted, "refused": refused}


def base_index(root, base):
    """{(year, cycle or None, cell): path} of the data files of the base version"""
    out = {}
    if base is None:
        return out
    bdir = os.path.join(root, base)
    for name in os.listdir(bdir):
        key = atl06t.parse_name(name)
        if key is not None:
            out[key] = os.path.join(bdir, name)
    return out


def partition_cells(work, year, cycle=None):
    """{cell: [partition files]} of a year (and cycle)"""
    out = {}
    for d in glob.glob(os.path.join(work, "partitions", f"{year:04d}", "S*")):
        pat = "*.parquet" if cycle is None else f"C{cycle:02d}_*.parquet"
        files = sorted(glob.glob(os.path.join(d, pat)))
        if files:
            out[int(os.path.basename(d)[1:], 16)] = files
    return out


def year_jobs(unit, P, args, vdir, version, bidx, code):
    """the build jobs of a unit (year, 'year') or (year, cycle)"""
    year, kind = unit
    overl = atl06t.cycles_overlapping(year)
    clean = [c for c in overl if c in P["cycles"] and c not in P["dirty"]]
    if kind == "year":
        parts = partition_cells(args.work, year)
        base = {}
        for (y, c, cell), path in bidx.items():
            if y != year:
                continue
            if c is None:
                keep = [k for k in clean]
            elif c in clean:
                keep = [c]
            else:
                continue
            if keep:
                base.setdefault(cell, []).append((path, keep))
        cells = sorted(set(parts) | set(base))
        cycle = None
    elif kind in P["dirty"]:
        parts = partition_cells(args.work, year, kind)
        base = {}
        cells = sorted(parts)
        cycle = kind
    else:               # a refresh: the previous version's files of the cycle, with new metadata
        parts = {}
        base = {cell: [(path, [kind])] for (y, c, cell), path in bidx.items() if y == year and c == kind}
        cells = sorted(base)
        cycle = kind
    jobs = []
    for cell in cells:
        name = atl06t.data_name(year, cycle, cell)
        rec = os.path.join(args.work, "built", version, name + ".json")
        p = parts.get(cell, [])
        b = base.get(cell, [])
        size = sum(os.path.getsize(f) for f in p) + sum(os.path.getsize(f) for f, _ in b)
        jobs.append({"version_dir": vdir, "year": year, "cycle": cycle, "cell": cell, "region": args.region,
                     "release": args.release, "partitions": p, "base": b, "record": rec, "code": code,
                     "complete": {int(c): v for c, v in P["complete"].items()}, "mem": 14 * size + 300 * 2 ** 20})
    return jobs


def finish_unit(unit, jobs, P, args, vdir, bidx):
    """remove the files a unit makes obsolete in the new version"""
    year, kind = unit
    removed = 0
    if kind == "year":
        for f in glob.glob(os.path.join(vdir, f"{atl06t.PRODUCT}_{year:04d}_C*_S*.parquet")) + \
                glob.glob(os.path.join(vdir, f"{atl06t.STATS_PRODUCT}_{year:04d}_C*_S*.parquet")):
            os.remove(f)
            removed += 1
    else:
        built = {j["cell"] for j in jobs}
        for (y, c, cell), path in bidx.items():
            if y == year and c == kind and cell not in built:
                for f in (os.path.join(vdir, os.path.basename(path)),
                          os.path.join(vdir, atl06t.stats_name(path))):
                    if os.path.exists(f):
                        os.remove(f)
                        removed += 1
    return removed


def census(vdir, threads=32):
    """rows per cycle and per year over every data file of a version, and the problems of its layout"""
    names = sorted(n for n in os.listdir(vdir) if atl06t.parse_name(n))
    stats = set(n for n in os.listdir(vdir) if n.startswith(atl06t.STATS_PRODUCT + "_"))

    def meta(n):
        md = pq.read_metadata(os.path.join(vdir, n))
        m = json.loads(md.metadata[b"altimetry_data"])
        return n, m["cycles"], md.num_rows, os.path.getsize(os.path.join(vdir, n))

    with ThreadPoolExecutor(threads) as pool:
        res = list(pool.map(meta, names))
    rows, years, problems = {}, {}, []
    nbytes = 0
    for n, cyc, nrows, size in res:
        year, cycle, _ = atl06t.parse_name(n)
        nbytes += size
        if sum(v["rows"] for v in cyc.values()) != nrows:
            problems.append(f"{n}: cycle rows do not add up to the file's rows")
        for c, v in cyc.items():
            rows[int(c)] = rows.get(int(c), 0) + v["rows"]
        years.setdefault(year, set()).add(cycle)
        if atl06t.stats_name(n) not in stats:
            problems.append(f"{n}: no statistics file")
    for y, kinds in years.items():
        if None in kinds and len(kinds) > 1:
            problems.append(f"{y}: both year files and cycle files")
    sbytes = sum(os.path.getsize(os.path.join(vdir, n)) for n in stats)
    if len(stats) != len(names):
        problems.append(f"{len(stats)} statistics files for {len(names)} data files")
    return {"rows": rows, "years": {y: ("closed" if None in k else sorted(k)) for y, k in years.items()},
            "files": len(names), "data_bytes": nbytes, "stats_bytes": sbytes, "problems": problems}


def write_readme(vdir, info):
    lines = [f"# {atl06t.PRODUCT} {info['region']} release {info['release']}, version {info['version']}", "",
             "ICESat-2 ATL06 land-ice segments in sliderule's S2 tile format: one GeoParquet file per S2 level-7 "
             "cell and closed year (`ATL06T_{YYYY}_S{cell}.parquet`) or per cell, year, and cycle for years not "
             "yet closed (`ATL06T_{YYYY}_C{NN}_S{cell}.parquet`), each with a statistics file (`ATL06S_...`).  "
             "atl06t_format.md describes the format; version.json lists the cycles, their completeness and row "
             "counts, and the code that wrote this version.", "",
             f"* CRS: {info['crs']}",
             f"* rows: {info['rows']:,} in {info['files']['data']:,} data files "
             f"({info['bytes']['data'] / 1e9:.1f} GB; statistics {info['bytes']['stats'] / 1e9:.2f} GB)",
             f"* closed years: {', '.join(str(y) for y, v in info['years'].items() if v == 'closed') or 'none'}",
             "* open years: " + ("; ".join(f"{y} (cycles {', '.join(str(c) for c in v)})"
                                           for y, v in info["years"].items() if v != "closed") or "none"),
             "* incomplete cycles: " + (", ".join(c for c, v in info["cycles"].items() if not v["complete"])
                                        or "none"),
             f"* code: {info['code'].get('commit_url')}" + (" (uncommitted changes)" if info["code"].get("dirty")
                                                            else ""),
             "", "Read with `altimetryData.atl06t.read_box(root, bbox=..., time_range=...)`.", ""]
    with open(os.path.join(vdir, "README.md"), "w") as fh:
        fh.write("\n".join(lines))
    if os.path.exists(DOC):
        shutil.copy(DOC, os.path.join(vdir, "atl06t_format.md"))


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--region", required=True, choices=sorted(atl06t.REGIONS))
    p.add_argument("--tiles", required=True, help="tile tree holding cycle_NN directories")
    p.add_argument("--root", required=True, help="database root (version directories and current)")
    p.add_argument("--work", required=True, help="work directory (partitions, status records)")
    p.add_argument("--release", help="ATL06 release (default: the name of the tile directory)")
    p.add_argument("--cycles", type=lambda s: [int(v) for v in s.split(",")], help="rebuild these cycles too")
    p.add_argument("--complete_through", type=int, help="treat cycles up to this one as complete")
    p.add_argument("--workers", type=int, default=32)
    p.add_argument("--mem_gb", type=float, default=100.0, help="memory budget for the running tasks")
    p.add_argument("--quiet_minutes", type=float, default=60.0)
    p.add_argument("--force", action="store_true", help="build even if tiles changed in the last quiet_minutes")
    p.add_argument("--accept_current", action="store_true", help="take the current version as built from these "
                   "tiles for every cycle whose tile names and sizes match the recorded ones, whatever the mtimes; "
                   "those cycles are not rebuilt, and the new version records their fingerprints")
    p.add_argument("--no_publish", action="store_true", help="build and check the version, but leave current")
    p.add_argument("--keep_partitions", action="store_true")
    p.add_argument("--keep_versions", type=int, default=3, help="delete older versions (except pinned) after "
                   "publishing; 0 keeps all")
    p.add_argument("--allow_dirty", action="store_true", help="run from uncommitted or unpushed code")
    p.add_argument("--dry_run", action="store_true", help="print the plan and stop")
    args = p.parse_args()
    args.release = args.release or os.path.basename(os.path.normpath(args.tiles))
    atl06t.disable_huge_pages()
    code = provenance.require_committed(args.allow_dirty)
    t_start = time.time()
    P = plan(args)
    log(f"{args.region}: cycles {min(P['cycles'])}-{max(P['cycles'])}, base version {P['base']}; to build: cycles "
        f"{P['dirty']}; completeness changed: {P['refresh']}; closed years {P['closed']}; incomplete cycles "
        f"{[c for c, v in P['complete'].items() if not v]}")
    if args.accept_current:
        log(f"accepted as built from these tiles: cycles {P['accepted']}; changed tile names or sizes (rebuilt): "
            f"cycles {P['refused']}")
    log("units: " + ", ".join(f"{y}:{k}" for y, k in P["units"]))
    if args.dry_run or not (P["units"] or P["accepted"]):
        return
    os.makedirs(args.root, exist_ok=True)
    os.makedirs(args.work, exist_ok=True)
    run_file = os.path.join(args.work, "run.json")
    key = {"base": P["base"], "dirty": P["dirty"], "fingerprints": {str(c): P["fingerprints"][c]["sha1"]
                                                                     for c in P["dirty"] + P["accepted"]},
           "units": [list(u) for u in P["units"]], "accepted": P["accepted"]}
    run = None
    if os.path.exists(run_file):
        with open(run_file) as fh:
            run = json.load(fh)
        if {k: run.get(k) for k in key} != json.loads(json.dumps(key)):
            sys.exit(f"{run_file} is from a different run (base {run['base']}, cycles {run['dirty']}); remove the "
                     f"work directory's partitions, status, built, and run.json, and the unpublished version "
                     f"{run['version']}, to start again")
        version = run["version"]
        log(f"resuming version {version}")
    else:
        for d in ("partitions", "status"):
            shutil.rmtree(os.path.join(args.work, d), ignore_errors=True)
        version = atl06t.new_version_name(args.root)
        t0 = time.time()
        atl06t.make_version(args.root, version, P["base"])
        log(f"made version {version} from {P['base']} in {time.time() - t0:.1f} s")
        run = {**key, "version": version, "started": datetime.datetime.now().isoformat(timespec="seconds")}
        atl06t._write_json(run_file, run)
    vdir = os.path.join(args.root, version)
    bidx = base_index(args.root, P["base"])

    # extraction tasks, in cycle order, largest tiles first; tiles already extracted are skipped
    extract = {}
    statuses = {c: {} for c in P["dirty"]}
    for c in P["dirty"]:
        tiles = sorted(atl06t.tile_files(P["cycles"][c]), key=os.path.getsize, reverse=True)
        todo = []
        for t in tiles:
            sp = atl06t.status_path(args.work, c, os.path.basename(t)[:-3])
            if os.path.exists(sp):
                with open(sp) as fh:
                    st = json.load(fh)
                if {k: st[k] for k in ("size", "mtime_ns")} == atl06t.tile_fingerprint(t):
                    statuses[c][st["tile"]] = st
                    continue
            todo.append(t)
        extract[c] = todo
    remaining = {c: len(v) for c, v in extract.items()}
    # a year unit waits for every changed cycle that can reach the year; a cycle unit for its own cycle
    needs = {u: ([c for c in P["dirty"] if c in atl06t.cycles_overlapping(u[0])] if u[1] == "year" else
                 [u[1]] if u[1] in P["dirty"] else [])
             for u in P["units"]}
    state = {u: "waiting" for u in P["units"]}
    jobs_of, left = {}, {}
    build_q = []
    sched = Scheduler(args.workers, int(args.mem_gb * 2 ** 30))
    counts = {"tiles": 0, "rows_in": 0, "files": 0, "rows_out": 0}
    n_tiles = sum(remaining.values())
    log(f"{n_tiles} tiles to read ({sum(len(v) for v in statuses.values())} already read), "
        f"{len(P['units'])} units to build")
    last_report = time.time()
    try:
        while any(s != "done" for s in state.values()):
            for u in P["units"]:
                if state[u] == "waiting" and all(remaining[c] == 0 for c in needs[u]):
                    jobs = year_jobs(u, P, args, vdir, version, bidx, code)
                    jobs_of[u] = jobs
                    todo = [j for j in jobs if not os.path.exists(j["record"])]
                    left[u] = len(todo)
                    build_q.extend((u, j) for j in todo)
                    build_q.sort(key=lambda uj: -uj[1]["mem"])
                    state[u] = "building"
                    log(f"unit {u[0]}:{u[1]}: {len(jobs)} files ({len(jobs) - len(todo)} already built)")
            for u in P["units"]:
                if state[u] == "building" and left[u] == 0:
                    removed = finish_unit(u, jobs_of[u], P, args, vdir, bidx)
                    state[u] = "done"
                    if not any(s != "done" for v, s in state.items() if v[0] == u[0]) and not args.keep_partitions:
                        shutil.rmtree(os.path.join(args.work, "partitions", f"{u[0]:04d}"), ignore_errors=True)
                    log(f"unit {u[0]}:{u[1]} done ({removed} obsolete files removed)")
            # build tasks first (they free partition space), then extraction within two years of the earliest
            # unit not yet done
            pending = [u for u in P["units"] if state[u] != "done"]
            horizon = np.datetime64(f"{min(u[0] for u in pending) + 2}-01-01", "D") if pending else None
            i = 0
            while i < len(build_q):
                u, j = build_q[i]
                if sched.can_start(j["mem"]):
                    sched.submit(atl06t.build_file, (j,), j["mem"], ("build", u))
                    build_q.pop(i)
                else:
                    i += 1
            for c in P["dirty"]:
                if horizon is None or atl06t.cycle_span(c)[0] >= horizon:
                    break
                while extract[c]:
                    t = extract[c][0]
                    mem = 7 * os.path.getsize(t) + 200 * 2 ** 20
                    if not sched.can_start(mem):
                        break
                    sched.submit(atl06t.extract_tile, (t, c, args.work, args.region), mem, ("extract", c))
                    extract[c].pop(0)
            if not sched.running:
                if any(s == "waiting" for s in state.values()) or build_q:
                    raise RuntimeError("nothing running but work remains: " + str(state))
                continue
            for (kind, what), rec in sched.wait():
                if kind == "extract":
                    c = what
                    remaining[c] -= 1
                    statuses[c][rec["tile"]] = rec
                    counts["tiles"] += 1
                    counts["rows_in"] += rec["rows"]
                    bad = set(rec["years"]) - set(atl06t.years_overlapping(c))
                    if bad:
                        raise RuntimeError(f"cycle {c} tile {rec['tile']} has rows in years {sorted(bad)}, outside "
                                           "the cycle's calendar dates")
                    if remaining[c] == 0:
                        log(f"cycle {c} read: {len(statuses[c])} tiles, "
                            f"{sum(s['rows'] for s in statuses[c].values()):,} rows")
                else:
                    left[what] -= 1
                    counts["files"] += 1
                    counts["rows_out"] += rec["rows"]
            if time.time() - last_report > 300:
                last_report = time.time()
                el = time.time() - t_start
                log(f"progress: {counts['tiles']}/{n_tiles} tiles read ({counts['rows_in']:,} rows), "
                    f"{counts['files']} files written ({counts['rows_out']:,} rows), {len(sched.running)} running, "
                    f"{sched.used / 2 ** 30:.0f} GB reserved, {el / 3600:.2f} h")
    finally:
        sched.pool.shutdown(wait=True, cancel_futures=True)

    # check
    log("checking the version")
    records = []
    for f in glob.glob(os.path.join(args.work, "built", version, "*.json")):
        with open(f) as fh:
            records.append(json.load(fh))
    cen = census(vdir)
    problems = list(cen["problems"])
    for r in records:
        if r.get("problems"):
            problems.append(f"{r['file']}: {r['problems']}")
    base_cycles = (P["base_info"] or {}).get("cycles", {})
    cycles_info = {}
    for c in P["cycles"]:
        fp = P["fingerprints"][c]
        if c in P["dirty"]:
            st = statuses[c].values()
            expected = sum(s["rows"] for s in st)
            wrong = sum(s["wrong_cycle"] for s in st)
            if wrong:
                problems.append(f"cycle {c}: {wrong} rows in its tiles have another cycle_number")
            tmin = min((s["time_ns_min"] for s in st if s["rows"]), default=None)
            tmax = max((s["time_ns_max"] for s in st if s["rows"]), default=None)
            ci = {"rows": expected, "rows_nan_h_li": sum(s["rows_nan_h_li"] for s in st),
                  "rows_tiles": sum(s["rows_tile"] for s in st), "tiles": fp["tiles"], "tile_bytes": fp["bytes"],
                  "fingerprint": fp["sha1"], "fingerprint_names_sizes": fp["by_scheme"][atl06t.NAMES_SIZES_SCHEME],
                  "built_in": version,
                  "time_min": str(np.datetime64(tmin, "ns"))[:19] if tmin is not None else None,
                  "time_max": str(np.datetime64(tmax, "ns"))[:19] if tmax is not None else None}
        else:
            ci = dict(base_cycles[str(c)])
            expected = ci["rows"]
            # the same tiles (or, accepted, taken as the same): their fingerprints in this version's scheme
            ci.update(fingerprint=fp["sha1"], fingerprint_names_sizes=fp["by_scheme"][atl06t.NAMES_SIZES_SCHEME])
            if c in P["accepted"]:
                ci["fingerprint_accepted_in"] = version
                ci["tiles"], ci["tile_bytes"] = fp["tiles"], fp["bytes"]
        ci["complete"] = P["complete"][c]
        if cen["rows"].get(c, 0) != expected:
            problems.append(f"cycle {c}: {cen['rows'].get(c, 0):,} rows in the version, {expected:,} expected")
        cycles_info[str(c)] = ci
    _, epsg = atl06t.REGIONS[args.region]
    info = {"product": atl06t.PRODUCT, "format_version": atl06t.FORMAT_VERSION, "release": args.release,
            "region": args.region, "crs": f"EPSG:{epsg}", "version": version, "base_version": P["base"],
            "fingerprint_scheme": atl06t.FINGERPRINT_SCHEME, "accepted_cycles": P["accepted"],
            "created": datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds"),
            "tiles": os.path.abspath(args.tiles), "code": code, "rows": int(sum(cen["rows"].values())),
            "files": {"data": cen["files"], "stats": cen["files"]},
            "bytes": {"data": cen["data_bytes"], "stats": cen["stats_bytes"]},
            "years": {str(y): v for y, v in sorted(cen["years"].items())}, "cycles": cycles_info,
            "build_hours": round((time.time() - t_start) / 3600, 2)}
    if problems:
        atl06t._write_json(os.path.join(args.work, f"problems_{version}.json"), problems)
        log(f"{len(problems)} problems (see {args.work}/problems_{version}.json); not publishing.  First: "
            f"{problems[:5]}")
        sys.exit(1)
    atl06t._write_json(os.path.join(vdir, "version.json"), info)
    write_readme(vdir, info)
    log(f"version {version}: {info['rows']:,} rows, {cen['files']} data files, "
        f"{cen['data_bytes'] / 1e9:.1f} GB + {cen['stats_bytes'] / 1e9:.2f} GB statistics")
    # keep the per-tile and per-file records, then clear the work directory
    logs = os.path.join(args.work, "logs")
    os.makedirs(logs, exist_ok=True)
    with open(os.path.join(logs, f"{version}_tiles.json"), "w") as fh:
        json.dump([{k: v for k, v in s.items() if k != "partitions"} for c in statuses for s in statuses[c].values()],
                  fh)
    with open(os.path.join(logs, f"{version}_files.json"), "w") as fh:
        json.dump(records, fh)
    if args.no_publish:
        log(f"not published (--no_publish); publish with atl06t.publish({args.root!r}, {version!r})")
    else:
        atl06t.publish(args.root, version)
        log(f"current -> {version}")
        if args.keep_versions:
            removed = atl06t.cleanup(args.root, keep=args.keep_versions)
            if removed:
                log(f"deleted versions {removed}")
    for d in ("status", os.path.join("built", version)):
        shutil.rmtree(os.path.join(args.work, d), ignore_errors=True)
    os.remove(run_file)


if __name__ == "__main__":
    main()
