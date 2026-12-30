import json
import os

import numpy as np
import pandas as pd
import pyarrow.parquet as pq
import pytest

from altimetryData import atl06t, s2, timeref
from altimetryData.database import unproject

h5py = pytest.importorskip("h5py")


def test_names_and_calendar():
    assert atl06t.data_name(2024, None, 0x4E8CC00000000000) == "ATL06T_2024_S4E8CC00000000000.parquet"
    assert atl06t.data_name(2025, 9, 1) == "ATL06T_2025_C09_S0000000000000001.parquet"
    assert atl06t.parse_name("ATL06T_2025_C29_S4E8CC00000000000.parquet") == (2025, 29, 0x4E8CC00000000000)
    assert atl06t.parse_name("ATL06S_2025_C29_S4E8CC00000000000.parquet") is None
    assert atl06t.stats_name("/a/ATL06T_2024_S4E8CC00000000000.parquet") == "ATL06S_2024_S4E8CC00000000000.parquet"
    assert atl06t.cycles_overlapping(2024) == [22, 23, 24, 25, 26]
    assert atl06t.years_overlapping(26) == [2024, 2025]
    assert atl06t.years_overlapping(20) == [2023]
    assert atl06t.granule_cycle("ATL06_20230911175614_12762004_007_01.h5") == 20


def test_time_ns():
    dt = np.array([0.0, 1.5, 2.0e8 + 0.123456789, 2.5e8 + 1e-7])
    t = atl06t.time_ns_from_delta_time(dt)
    assert t[0] == np.datetime64("2018-01-01T00:00:00", "ns").astype(np.int64)
    assert t[1] - t[0] == 1_500_000_000
    # agrees with timeref (which works in float64 seconds since 1980, so to ~0.3 us)
    ref = timeref.utc_datetime_from_delta_time(dt).astype(np.int64)
    assert np.all(np.abs(t - ref) < 1000)
    assert np.all(atl06t.year_of_ns(t) == [2018, 2018, 2024, 2025])
    # decimal years round trip through altimetryFit's convention
    yr = timeref.decimal_year_utc(dt[2:])
    assert np.all(np.abs(atl06t.ns_from_decimal_year(yr) - t[2:]) < 2000)


def _fake_tile(path, cycle, n, rng, x0=-200000.0, y0=-2300000.0, t0=None):
    """a pointCollection-like tile: bins (groups) of TILE_FIELDS, and source_files attributes"""
    t0 = t0 if t0 is not None else (np.datetime64(atl06t.CYCLE_STARTS[cycle]) + np.timedelta64(5, "D") -
                                    np.datetime64("2018-01-01")) / np.timedelta64(1, "s")
    cols = {f: rng.normal(size=n) for f in atl06t.TILE_FIELDS}
    cols["x"] = x0 + rng.uniform(-50e3, 50e3, n)
    cols["y"] = y0 + rng.uniform(-50e3, 50e3, n)
    cols["delta_time"] = t0 + rng.uniform(0, 80 * 86400, n)
    cols["h_li"] = rng.uniform(0, 3000, n)
    cols["h_li"][:3] = np.nan                       # dropped
    cols["segment_id"] = np.arange(n) + 1000.0
    cols["rgt"] = rng.integers(1, 1388, n).astype(float)
    cols["cycle_number"] = np.full(n, float(cycle))
    cols["spot"] = rng.integers(1, 7, n).astype(float)
    for c in ("BP", "LR", "atl06_quality_summary", "signal_selection_source", "cloud_flg_asr", "cloud_flg_atm",
              "n_fit_photons", "n_pixels"):
        cols[c] = rng.integers(0, 3, n).astype(float)
    cols["bsnow_conf"] = rng.integers(-1, 5, n).astype(float)
    cols["bsnow_conf"][5] = np.nan                  # becomes the int8 fill
    cols["valid"] = np.ones(n)
    cols["source_file_num"] = rng.integers(0, 2, n).astype(float)
    with h5py.File(path, "w") as h:
        g = h.create_group("source_files")
        g.attrs["file_0"] = f"/x/ATL06_20200101000000_0001{cycle:02d}03_007_01.h5"
        g.attrs["file_1"] = f"/x/ATL06_20200101000000_0002{cycle:02d}03_007_01.h5"
        half = n // 2
        for k, sl in (("bin_a", slice(0, half)), ("bin_b", slice(half, n))):
            grp = h.create_group(k)
            for f, v in cols.items():
                grp.create_dataset(f, data=v[sl], compression="gzip")
    return cols


def _build(tmp_path, cycles, rng, n=4000):
    tiles = tmp_path / "tiles"
    work = str(tmp_path / "work")
    vdir = str(tmp_path / "v1")
    os.makedirs(vdir)
    src = {}
    for c in cycles:
        d = tiles / f"cycle_{c:02d}"
        d.mkdir(parents=True)
        src[c] = _fake_tile(str(d / "E-200000_N-2300000.h5"), c, n, rng)
        rec = atl06t.extract_tile(str(d / "E-200000_N-2300000.h5"), c, work, "Arctic")
        assert rec["rows_tile"] == n and rec["rows_nan_h_li"] == 3 and rec["rows"] == n - 3
    return tiles, work, vdir, src


def _job(work, vdir, year, cycle, cell, parts, base=(), complete=None):
    return {"version_dir": vdir, "year": year, "cycle": cycle, "cell": cell, "region": "Arctic", "release": "007",
            "partitions": parts, "base": list(base), "record": os.path.join(work, "built", f"{year}_{cycle}_{cell}.json"),
            "code": {"commit": None}, "complete": complete or {}}


def test_extract_build_read(tmp_path):
    rng = np.random.default_rng(1)
    tiles, work, vdir, src = _build(tmp_path, [11], rng)
    year = 2021
    cells = {}
    for p in sorted((tmp_path / "work" / "partitions" / str(year)).glob("S*/*.parquet")):
        cells.setdefault(int(p.parent.name[1:], 16), []).append(str(p))
    assert cells
    total = 0
    for cell, parts in cells.items():
        rec = atl06t.build_file(_job(work, vdir, year, None, cell, parts, complete={11: True}))
        assert rec["problems"] == {}
        total += rec["rows"]
    assert total == 4000 - 3
    f = os.path.join(vdir, atl06t.data_name(year, None, next(iter(cells))))
    pf = pq.ParquetFile(f)
    meta = json.loads(pf.metadata.metadata[b"altimetry_data"])
    assert meta["cycles"] == {"11": {"rows": pf.metadata.num_rows, "complete": True}}
    assert all(g.endswith("_007_01.h5") for g in meta["source_granules"]) and meta["source_granules"]
    assert b"geo" in pf.metadata.metadata and pf.schema_arrow.names == atl06t.COLUMN_NAMES
    t = pf.read().to_pandas()
    assert t.index.name == "cell_id"                                  # pandas metadata
    cid = t.index.to_numpy()
    assert np.all(np.diff(cid.astype(np.float64)) >= 0)
    # values: rounded, cell_id from the stored x, y, time_ns exact
    x = np.array([g["x"] for g in t.geometry])
    y = np.array([g["y"] for g in t.geometry])
    assert np.all(x * 1024 == np.round(x * 1024)) and np.all(t.x_atc * 1024 == np.round(t.x_atc * 1024))
    assert np.all(t.h_li.astype(np.float64) * 1024 == np.round(t.h_li.astype(np.float64) * 1024))
    assert np.array_equal(s2.cell_ids(*unproject(x, y, "Arctic", threads=1), 18), cid)
    assert np.array_equal(t.time_ns.to_numpy(), atl06t.time_ns_from_delta_time(t.delta_time.to_numpy()))
    assert t.bsnow_conf.dtype == np.int8 and (t.bsnow_conf == -128).sum() <= 1
    assert t.valid.all()
    # row groups do not split a level-18 cell, and footer statistics are only on the four columns
    md = pf.metadata
    for i in range(md.num_row_groups):
        rg = md.row_group(i)
        with_stats = {rg.column(j).path_in_schema for j in range(rg.num_columns) if rg.column(j).is_stats_set}
        assert with_stats == set(atl06t.FOOTER_STATISTICS)
    # statistics agree with a direct computation
    st = pq.read_table(os.path.join(vdir, atl06t.stats_name(f))).to_pandas()
    l12 = st[st.level == 12].set_index("cell_id")
    g = pd.DataFrame({"h_li": t.h_li.to_numpy().astype(np.float64), "x": x,
                      "c": s2.parent(cid, 12)}).groupby("c")
    assert np.array_equal(l12.index.to_numpy(), g.size().index.to_numpy())
    assert np.array_equal(l12.row_count.to_numpy(), g.size().to_numpy())
    assert np.allclose(l12.h_li_mean.to_numpy(), g.h_li.mean().to_numpy(), rtol=1e-6)
    assert np.array_equal(l12.x_min.to_numpy(), g.x.min().to_numpy())
    l7 = st[st.level == 7]
    assert len(l7) == 1 and l7.row_count.iloc[0] == len(t) and l7.row_group_end.iloc[0] == md.num_row_groups - 1

    # a version of these files, read back by box and time
    info = {"crs": "EPSG:3413", "years": {str(year): "closed"}, "cycles": {"11": {"complete": True, "rows": total}}}
    with open(os.path.join(vdir, "version.json"), "w") as fh:
        json.dump(info, fh)
    atl06t.publish(str(tmp_path), "v1")
    assert os.readlink(tmp_path / "current") == "v1"
    bbox = (-230000.0, -2330000.0, -180000.0, -2280000.0)
    tr = (timeref.decimal_year_utc(np.array([src[11]["delta_time"].min() + 86400]))[0], 2022.0)
    ok = np.isfinite(src[11]["h_li"])
    xs, ys = atl06t.quantize(src[11]["x"][ok], 2 ** -10), atl06t.quantize(src[11]["y"][ok], 2 ** -10)
    tn = atl06t.time_ns_from_delta_time(src[11]["delta_time"][ok])
    truth = ((xs >= bbox[0]) & (xs <= bbox[2]) & (ys >= bbox[1]) & (ys <= bbox[3]) &
             (tn >= atl06t.ns_from_decimal_year(tr[0])) & (tn <= atl06t.ns_from_decimal_year(tr[1])))
    pytest.importorskip("s2geometry")
    for strategy in ("stats", "footer"):
        d = atl06t.read_box(str(tmp_path), bbox=bbox, time_range=tr, columns=["h_li", "time_ns"], strategy=strategy,
                            as_pointCollection=False)
        assert d["x"].size == truth.sum()
        assert np.allclose(np.sort(d["h_li"]), np.sort(atl06t.quantize(src[11]["h_li"][ok][truth], 2 ** -10)
                                                       .astype(np.float32)))
    # a footprint: the level-12 cells of the rows west of x = -205 km
    full = atl06t.read_box(str(tmp_path), bbox=bbox, time_range=tr, columns=["h_li"], as_pointCollection=False,
                           return_info=True)[1]
    c12 = s2.cell_ids(*unproject(xs, ys, "Arctic", threads=1), 12)
    cells = np.unique(c12[truth & (xs < -205000.0)])
    in_cells = np.isin(c12, cells)
    for strategy in ("stats", "footer"):
        d, info = atl06t.read_box(str(tmp_path), bbox=bbox, time_range=tr, columns=["h_li", "cell_id"],
                                  strategy=strategy, cells=cells, as_pointCollection=False, return_info=True)
        assert d["x"].size == (truth & in_cells).sum() > 0
        assert np.all(np.isin(s2.parent(d["cell_id"], 12), cells))
        assert info["rows_decoded"] <= full["rows_decoded"]
    # cells of other levels: their level-10 parents give a superset
    d = atl06t.read_box(str(tmp_path), bbox=bbox, time_range=tr, columns=["h_li"], cells=s2.parent(cells, 10),
                        as_pointCollection=False)
    assert d["x"].size == (truth & np.isin(s2.parent(c12, 10), s2.parent(cells, 10))).sum()
    # no cells: nothing
    d = atl06t.read_box(str(tmp_path), bbox=bbox, columns=["h_li"], cells=[], as_pointCollection=False)
    assert d["x"].size == 0


def test_year_file_from_previous_version(tmp_path):
    """a year file rebuilt from a previous version's file of the clean cycles plus partitions of a changed one"""
    rng = np.random.default_rng(2)
    tiles, work, vdir, src = _build(tmp_path, [11, 12], rng)
    parts = sorted((tmp_path / "work" / "partitions" / "2021").glob("S*/*.parquet"))
    cell = int(parts[0].parent.name[1:], 16)
    in_cell = [str(p) for p in parts if int(p.parent.name[1:], 16) == cell]
    first = atl06t.build_file(_job(work, vdir, 2021, None, cell, in_cell))
    v2 = str(tmp_path / "v2")
    os.makedirs(v2)
    old = os.path.join(vdir, atl06t.data_name(2021, None, cell))
    c12 = [p for p in in_cell if os.path.basename(p).startswith("C12_")]
    second = atl06t.build_file(_job(work, v2, 2021, None, cell, c12, base=[(old, [11])]))
    assert second["cycles"] == first["cycles"] and second["rows"] == first["rows"]
    a = pq.read_table(old).to_pandas()
    b = pq.read_table(os.path.join(v2, atl06t.data_name(2021, None, cell))).to_pandas()
    assert a.equals(b)
    # the same partition twice is caught as duplicate segments
    dup = atl06t.build_file(_job(work, str(tmp_path / "v2"), 2021, None, cell, c12 + c12))
    assert dup["problems"]["duplicate_segments"] == second["cycles"]["12"]["rows"]


def test_tile_files(tmp_path):
    for n in ("E-200000_N-2300000.h5", "E0_N100000.h5", "GeoIndex.h5", "tilingSchema.json", "E1_N2.h5.tmp"):
        (tmp_path / n).write_text("x")
    assert [os.path.basename(f) for f in atl06t.tile_files(str(tmp_path))] == ["E-200000_N-2300000.h5",
                                                                              "E0_N100000.h5"]
    assert atl06t.cycle_fingerprint(str(tmp_path))["tiles"] == 2


def test_versions(tmp_path):
    root = str(tmp_path)
    v1 = atl06t.make_version(root, "v2026-01-01")
    open(os.path.join(v1, "ATL06T_2024_S0000000000000001.parquet"), "w").write("a")
    atl06t.publish(root, "v2026-01-01")
    name = atl06t.new_version_name(root, today=__import__("datetime").date(2026, 1, 1))
    assert name == "v2026-01-01b"
    v2 = atl06t.make_version(root, name, "current")
    f1, f2 = (os.path.join(v, "ATL06T_2024_S0000000000000001.parquet") for v in (v1, v2))
    assert os.stat(f1).st_ino == os.stat(f2).st_ino
    with open(f2 + ".tmp", "w") as fh:
        fh.write("b")
    os.replace(f2 + ".tmp", f2)                                         # replaces only v2's link
    assert open(f1).read() == "a" and open(f2).read() == "b"
    atl06t.publish(root, name)
    assert atl06t.resolve(root) == os.path.realpath(v2)
    atl06t.pin(root, "fit_run", "v2026-01-01")
    assert atl06t.resolve(root, "fit_run") == os.path.realpath(v1)
    for k in range(3):
        atl06t.make_version(root, f"v2026-02-0{k + 1}")
    # keeps the newest two, current (v2026-01-01b), and the pinned v2026-01-01
    assert atl06t.cleanup(root, keep=2) == ["v2026-02-01"]
    os.remove(os.path.join(root, "pins", "fit_run"))
    assert atl06t.cleanup(root, keep=2) == ["v2026-01-01"]
    assert atl06t.versions(root) == ["v2026-01-01b", "v2026-02-02", "v2026-02-03"]


def test_covering_matches_points():
    pytest.importorskip("s2geometry")
    rng = np.random.default_rng(4)
    for epsg, region, center in ((3413, "Arctic", (-170000.0, -2280000.0)), (3031, "AA", (0.0, 0.0))):
        bbox = (center[0] - 30e3, center[1] - 30e3, center[0] + 30e3, center[1] + 30e3)
        cov = set(atl06t.covering(bbox, epsg, 12).tolist())
        x, y = rng.uniform(bbox[0], bbox[2], 20000), rng.uniform(bbox[1], bbox[3], 20000)
        ids = s2.cell_ids(*unproject(x, y, region, threads=1), 12)
        assert set(ids.tolist()) <= cov


def test_cells_for_points_cover_an_area():
    """cells_for_points on points every 500 m over a box includes every level-12 cell that meets the box"""
    pytest.importorskip("s2geometry")
    for epsg, center in ((3413, (-170000.0, -2280000.0)), (3031, (0.0, -1000000.0))):
        bbox = (center[0] - 10e3, center[1] - 7e3, center[0] + 10e3, center[1] + 7e3)
        x, y = np.meshgrid(np.arange(bbox[0], bbox[2] + 1, 500.0), np.arange(bbox[1], bbox[3] + 1, 500.0))
        cells = atl06t.cells_for_points(x, y, epsg)
        assert set(atl06t.covering(bbox, epsg, 12, margin=0.0).tolist()) <= set(cells.tolist())
        assert np.all(np.diff(cells.astype(np.float64)) > 0)
        assert set(atl06t.cells_for_points(x, y, epsg, neighbors=False).tolist()) < set(cells.tolist())
    assert atl06t.cells_for_points([], [], 3413).size == 0


SCRIPT = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "scripts", "build_ATL06T.py")


def _run_build(tiles, root, work, *extra):
    import subprocess
    import sys
    repo = os.path.dirname(os.path.dirname(SCRIPT))
    env = dict(os.environ, PYTHONPATH=repo + os.pathsep + os.environ.get("PYTHONPATH", ""))
    r = subprocess.run([sys.executable, SCRIPT, "--region", "Arctic", "--tiles", str(tiles), "--root", str(root),
                        "--work", str(work), "--release", "007", "--allow_dirty", "--workers", "2", "--mem_gb", "2",
                        "--keep_versions", "0", *extra], capture_output=True, text=True, env=env)
    assert r.returncode == 0, r.stdout + r.stderr
    return r.stdout


def _cycles_in(out, label):
    import re
    m = re.search(label + r": cycles \[([^\]]*)\]", out)
    return [int(v) for v in m[1].split(",") if v.strip()]


def _set_mtime(cycle_dir, t_s):
    for f in atl06t.tile_files(str(cycle_dir)):
        os.utime(f, ns=(int(t_s * 1e9),) * 2)


def test_update_fingerprints_and_accept_current(tmp_path):
    """build_ATL06T.py: tile mtimes compared to the minute, versions with nanosecond fingerprints, --accept_current"""
    import time
    rng = np.random.default_rng(5)
    tiles, root, work = tmp_path / "tiles", tmp_path / "db", tmp_path / "work"
    cdir = {c: tiles / f"cycle_{c:02d}" for c in (11, 12)}
    for c, d in cdir.items():
        d.mkdir(parents=True)
        _fake_tile(str(d / "E-200000_N-2300000.h5"), c, 2000, rng)
    t0 = (time.time() // 60) * 60 - 10 * 86400 + 5.25        # 5.25 s into a minute, ten days ago
    for d in cdir.values():
        _set_mtime(d, t0)
    run = lambda *extra: _run_build(tiles, root, work, *extra)            # noqa: E731
    run()
    v1 = atl06t.read_version(str(root))
    assert v1["fingerprint_scheme"] == atl06t.FINGERPRINT_SCHEME and v1["accepted_cycles"] == []
    assert {c: v1["cycles"][c]["rows"] for c in ("11", "12")} == {"11": 1997, "12": 1997}
    assert _cycles_in(run("--dry_run"), "to build") == []
    # a copy that keeps mtimes to the second, or a touch within the minute: unchanged
    _set_mtime(cdir[11], np.floor(t0))
    assert _cycles_in(run("--dry_run"), "to build") == []
    _set_mtime(cdir[11], t0 + 50)
    assert _cycles_in(run("--dry_run"), "to build") == []
    # another minute: changed
    _set_mtime(cdir[11], t0 + 3600)
    assert _cycles_in(run("--dry_run"), "to build") == [11]

    # --accept_current: nothing is rebuilt; the new version is the old files, with the new fingerprint recorded
    out = run("--accept_current")
    assert _cycles_in(out, "accepted as built from these tiles") == [11] and _cycles_in(out, "to build") == []
    v2 = atl06t.read_version(str(root))
    assert v2["base_version"] == v1["version"] and v2["accepted_cycles"] == [11]
    assert v2["cycles"]["11"]["fingerprint_accepted_in"] == v2["version"]
    assert v2["cycles"]["11"]["built_in"] == v1["version"] and v2["rows"] == v1["rows"]
    d1, d2 = atl06t.resolve(str(root), v1["version"]), atl06t.resolve(str(root))
    names = sorted(n for n in os.listdir(d1) if n.endswith(".parquet"))
    assert names and names == sorted(n for n in os.listdir(d2) if n.endswith(".parquet"))
    assert all(os.stat(os.path.join(d1, n)).st_ino == os.stat(os.path.join(d2, n)).st_ino for n in names)
    assert _cycles_in(run("--dry_run"), "to build") == []

    # a version with nanosecond fingerprints and no names-and-sizes fingerprint (as built before the minute scheme)
    vj = os.path.join(d2, "version.json")
    with open(vj) as fh:
        info = json.load(fh)
    del info["fingerprint_scheme"]
    for c, x in info["cycles"].items():
        x["fingerprint"] = atl06t.cycle_fingerprint(str(cdir[int(c)]))["by_scheme"][atl06t.LEGACY_FINGERPRINT_SCHEME]
        del x["fingerprint_names_sizes"]
    with open(vj, "w") as fh:
        json.dump(info, fh)
    assert _cycles_in(run("--dry_run"), "to build") == []
    _set_mtime(cdir[12], t0 + 30)                                     # changed to the nanosecond
    assert _cycles_in(run("--dry_run"), "to build") == [12]
    # accepted on tile count and bytes, for a version without names and sizes
    out = run("--dry_run", "--accept_current")
    assert _cycles_in(out, "accepted as built from these tiles") == [12] and _cycles_in(out, "to build") == []

    # a tile of another size is not accepted: its cycle is rebuilt, in the same run
    _fake_tile(str(cdir[12] / "E-200000_N-2300000.h5"), 12, 2100, rng)
    _set_mtime(cdir[12], t0 + 7200)
    out = run("--accept_current")
    assert _cycles_in(out, "accepted as built from these tiles") == []
    assert _cycles_in(out, "changed tile names or sizes \\(rebuilt\\)") == [12]
    assert _cycles_in(out, "to build") == [12]
    v3 = atl06t.read_version(str(root))
    assert v3["fingerprint_scheme"] == atl06t.FINGERPRINT_SCHEME and v3["base_version"] == v2["version"]
    assert v3["cycles"]["12"]["rows"] == 2097 and v3["cycles"]["12"]["built_in"] == v3["version"]
    assert v3["cycles"]["11"]["fingerprint"] == atl06t.cycle_fingerprint(str(cdir[11]))["sha1"]
    assert _cycles_in(run("--dry_run"), "to build") == []
