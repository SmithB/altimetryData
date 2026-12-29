"""
ATL06T: ICESat-2 ATL06 land-ice segments in sliderule's S2 tile format, built from pointCollection ATL06 tiles.

docs/atl06t_format.md describes the files and docs/icesat2_database_strategy.md the design.  One tree per release
and region:

    {root}/current -> v2026-12-16                     the newest published version (a relative symlink)
    {root}/v2026-12-16/
        ATL06T_{YYYY}_S{cell:016X}.parquet            closed year YYYY: every segment in an S2 level-7 cell
        ATL06T_{YYYY}_C{NN}_S{cell:016X}.parquet      cycle NN's part of year YYYY (years not yet closed)
        ATL06S_...                                    per-cell statistics of the data file of the same name
        version.json                                  cycles, completeness, row counts, inputs, code
    {root}/pins/{name}                                a version a production run uses (holds the version name)

Each version is a whole database.  A new version starts as hard links to every file of the one before; only the
files of changed cycles (and of years being closed) are rewritten, each under a temporary name and then renamed
over its link, so earlier versions keep their own files.

Building goes through work files that are deleted as the build proceeds (scripts/build_ATL06T.py):
    {work}/partitions/{YYYY}/S{cell:016X}/C{NN}_{tile}.parquet   one tile's rows of one year and cell (unsorted)
    {work}/status/C{NN}/{tile}.json                               what extracting a tile produced
    {work}/built/{version}/{data file}.json                       what building a data file produced
"""

import datetime
import glob
import hashlib
import json
import os
import re
import time

import numpy as np
import pyarrow as pa
import pyarrow.compute as pc
import pyarrow.parquet as pq

from . import s2, timeref

PRODUCT = "ATL06T"
STATS_PRODUCT = "ATL06S"
FORMAT_VERSION = "1"
TILE_LEVEL = 7                  # one file per S2 level-7 cell
DATA_LEVEL = 18                 # cell_id, the sort key
STAT_LEVELS = tuple(range(7, 13))
YEAR_RG_BYTES = 8 * 2 ** 20     # row-group targets: a cycle file holds ~1/4 of a year file's rows, so its row
CYCLE_RG_BYTES = 2 * 2 ** 20    # groups are smaller to cover about the same area
ROW_BYTES_ESTIMATE = 50
COMPRESSION_LEVEL = 9
FOOTER_STATISTICS = ["cell_id", "time_ns", "geometry.x", "geometry.y"]
# tile directory name -> (altimetryData region code, EPSG)
REGIONS = {"Arctic": ("Arctic", 3413), "Antarctic": ("AA", 3031)}
XY_QUANTUM = 2.0 ** -10

# (name, arrow type, rounding quantum, description, units), in file column order: the columns altimetryFit reads
# come first so range requests for them merge, then the rest alphabetically.  Integers hold INTEGER_FILL where
# the tile had NaN.
COLUMNS = [
    ("cell_id", pa.uint64(), None,
     "S2 cell id at level 18 of the point, from the inverse projection of the stored x, y; the sort key, and the "
     "index when read with pandas", None),
    ("time_ns", pa.int64(), None,
     "UTC time, ns since 1970-01-01T00:00:00Z, from delta_time (exact to its float64 value)", "ns"),
    ("geometry", None, XY_QUANTUM,
     "GeoParquet native point: x, y in EPSG:3413 (Arctic) or EPSG:3031 (Antarctic), rounded to 2^-10 m", "m"),
    ("h_li", pa.float32(), 2.0 ** -10, "ATL06 land_ice_segments/h_li: segment height above the WGS84 ellipsoid",
     "m"),
    ("h_li_sigma", pa.float32(), 2.0 ** -12, "ATL06 h_li_sigma: expected precision of h_li", "m"),
    ("atl06_quality_summary", pa.uint8(), None,
     "ATL06 atl06_quality_summary: 0 no data-quality problem detected, 1 possible problems", None),
    ("segment_id", pa.uint32(), None, "ATL06 segment_id: along-track segment number (20 m segments)", None),
    ("delta_time", pa.float64(), None,
     "ATL06 delta_time: GPS seconds since 2018-01-01T00:00:00 UTC (not rounded)", "s"),
    ("rgt", pa.uint16(), None, "reference ground track", None),
    ("cycle_number", pa.uint8(), None, "91-day repeat cycle", None),
    ("spot", pa.uint8(), None, "ATLAS spot number (1-6; 1, 3, and 5 are the strong beams)", None),
    ("BP", pa.uint8(), None, "beam pair, 1-3 (pointCollection)", None),
    ("LR", pa.uint8(), None, "beam of the pair: 0 left, 1 right (pointCollection)", None),
    ("dh_fit_dx", pa.float32(), 2.0 ** -17, "ATL06 fit_statistics/dh_fit_dx: along-track slope", "m/m"),
    ("dh_fit_dy", pa.float32(), 2.0 ** -17,
     "ATL06 fit_statistics/dh_fit_dy: across-track slope, from the beam pair", "m/m"),
    ("h_rms_misfit", pa.float32(), 2.0 ** -12,
     "ATL06 fit_statistics/h_rms_misfit: RMS of the photon residuals from the segment fit", "m"),
    ("h_robust_sprd", pa.float32(), 2.0 ** -12,
     "ATL06 fit_statistics/h_robust_sprd: robust spread of the photon residuals", "m"),
    ("n_fit_photons", pa.int32(), None, "ATL06 fit_statistics/n_fit_photons: photons in the final fit", None),
    ("x_atc", pa.float64(), 2.0 ** -10,
     "ATL06 ground_track/x_atc: along-track distance from the equator crossing of the reference track", "m"),
    ("y_atc", pa.float32(), 2.0 ** -10, "ATL06 ground_track/y_atc: across-track distance from the reference track",
     "m"),
    ("sigma_geo_h", pa.float32(), 2.0 ** -12,
     "ATL06 sigma_geo_h: height error from geolocation and orbit uncertainty", "m"),
    ("bsnow_conf", pa.int8(), None, "ATL06 geophysical/bsnow_conf: blowing-snow confidence", None),
    ("bsnow_h", pa.float32(), 2.0 ** -6, "ATL06 geophysical/bsnow_h: height of the blowing-snow layer top", "m"),
    ("cloud_flg_asr", pa.int8(), None, "ATL06 geophysical/cloud_flg_asr: cloud flag from surface reflectance", None),
    ("cloud_flg_atm", pa.int8(), None, "ATL06 geophysical/cloud_flg_atm: cloud flag from atmospheric backscatter",
     None),
    ("dac", pa.float32(), 2.0 ** -10, "ATL06 geophysical/dac: dynamic atmosphere correction", "m"),
    ("dh_fit_dx_sigma", pa.float32(), 2.0 ** -17, "ATL06 fit_statistics/dh_fit_dx_sigma: precision of dh_fit_dx",
     "m/m"),
    ("h_mean", pa.float32(), 2.0 ** -10, "ATL06 fit_statistics/h_mean: mean height of the fit photons", "m"),
    ("min_along_track_dh", pa.float32(), 2.0 ** -10,
     "smallest height difference from the neighboring segments of the beam after removing the along-track slope "
     "(pointCollection)", "m"),
    ("n_pixels", pa.int16(), None, "active detector pixels of the beam: 16 strong, 4 weak (pointCollection)", None),
    ("r_eff", pa.float32(), 2.0 ** -10, "ATL06 geophysical/r_eff: effective surface reflectance", None),
    ("ref_azimuth", pa.float32(), 2.0 ** -12, "ATL06 ground_track/ref_azimuth: azimuth of the pointing vector",
     "degrees"),
    ("ref_coelv", pa.float32(), 2.0 ** -12, "ATL06 ground_track/ref_coelv: coelevation of the pointing vector",
     "degrees"),
    ("seg_azimuth", pa.float32(), 2.0 ** -12, "ATL06 ground_track/seg_azimuth: azimuth of the track", "degrees"),
    ("sigma_geo_at", pa.float32(), 2.0 ** -12, "ATL06 ground_track/sigma_geo_at: along-track geolocation error",
     "m"),
    ("sigma_geo_r", pa.float32(), 2.0 ** -12,
     "radial orbit error: the constant 0.03 m placeholder that pointCollection writes, not an ATL06 value", "m"),
    ("sigma_geo_xt", pa.float32(), 2.0 ** -12, "ATL06 ground_track/sigma_geo_xt: across-track geolocation error",
     "m"),
    ("signal_selection_source", pa.int8(), None,
     "ATL06 fit_statistics/signal_selection_source: signal-selection method of the segment", None),
    ("snr_significance", pa.float32(), 2.0 ** -16,
     "ATL06 fit_statistics/snr_significance: probability that the signal-to-noise ratio arises from noise", None),
    ("tide_ocean", pa.float32(), 2.0 ** -10, "ATL06 geophysical/tide_ocean: ocean tide", "m"),
    ("valid", pa.bool_(), None, "pointCollection's valid flag", None),
    ("w_surface_window_final", pa.float32(), 2.0 ** -8,
     "ATL06 fit_statistics/w_surface_window_final: width of the final surface window", "m"),
]
COLUMN_NAMES = [c[0] for c in COLUMNS]
QUANTA = {"geometry.x": XY_QUANTUM, "geometry.y": XY_QUANTUM,
          **{c[0]: c[2] for c in COLUMNS if c[2] is not None and c[0] != "geometry"}}
# tile fields read (latitude and longitude are not: cell_id comes from the rounded x, y)
TILE_FIELDS = [c[0] for c in COLUMNS if c[0] not in ("cell_id", "time_ns", "geometry")] + ["x", "y",
                                                                                           "source_file_num"]
INTEGER_FILL = {str(t): (int(np.iinfo(t.to_pandas_dtype()).min) if pa.types.is_signed_integer(t)
                         else int(np.iinfo(t.to_pandas_dtype()).max))
                for _, t, _, _, _ in COLUMNS if t is not None and pa.types.is_integer(t)}

# start dates of the 91-day cycles (altimetryFit's IS2_calendar.json, 2026-11-08); later cycles are extrapolated
CYCLE_STARTS = {
    1: "2018-10-13", 2: "2018-12-28", 3: "2019-03-29", 4: "2019-07-09", 5: "2019-09-26", 6: "2019-12-26",
    7: "2020-03-26", 8: "2020-06-25", 9: "2020-09-24", 10: "2020-12-24", 11: "2021-03-24", 12: "2021-06-23",
    13: "2021-09-22", 14: "2021-12-22", 15: "2022-03-23", 16: "2022-06-21", 17: "2022-09-20", 18: "2022-12-20",
    19: "2023-03-21", 20: "2023-06-20", 21: "2023-09-19", 22: "2023-12-18", 23: "2024-03-18", 24: "2024-06-17",
    25: "2024-09-16", 26: "2024-12-16", 27: "2025-03-16", 28: "2025-06-15", 29: "2025-09-14", 30: "2025-12-14",
    31: "2026-03-15", 32: "2026-06-14", 33: "2026-09-12", 34: "2026-12-12"}
CALENDAR_MARGIN = np.timedelta64(3, "D")   # the calendar gives dates, not times
UNIX_2018_S = 1514764800

_TILE_RE = re.compile(r"^E-?\d+_N-?\d+\.h5$")    # pointCollection tiles (not GeoIndex.h5)
_DATA_RE = re.compile(r"^ATL06T_(?P<year>\d{4})(?:_C(?P<cycle>\d{2}))?_S(?P<cell>[0-9A-F]{16})\.parquet$")


# ---------------------------------------------------------------------------------------------------------------
# names, calendar, time
# ---------------------------------------------------------------------------------------------------------------

def data_name(year, cycle, cell):
    """ATL06T_{YYYY}_S{cell}.parquet (cycle None: a year file) or ATL06T_{YYYY}_C{NN}_S{cell}.parquet"""
    cyc = "" if cycle is None else f"_C{int(cycle):02d}"
    return f"{PRODUCT}_{int(year):04d}{cyc}_S{int(cell):016X}.parquet"


def stats_name(name):
    return STATS_PRODUCT + os.path.basename(name)[len(PRODUCT):]


def parse_name(name):
    """(year, cycle or None, cell) of a data-file name, or None if it is not one"""
    m = _DATA_RE.match(os.path.basename(name))
    if m is None:
        return None
    return int(m["year"]), (int(m["cycle"]) if m["cycle"] else None), int(m["cell"], 16)


def cycle_span(cycle):
    """(start, end) of a cycle, datetime64[D], from the calendar (end = the next cycle's start)"""
    last = max(CYCLE_STARTS)

    def start(c):
        if c <= last:
            return np.datetime64(CYCLE_STARTS[c], "D")
        return np.datetime64(CYCLE_STARTS[last], "D") + np.timedelta64(91 * (c - last), "D")

    return start(int(cycle)), start(int(cycle) + 1)


def cycles_overlapping(year, margin=CALENDAR_MARGIN, last=None):
    """cycles whose calendar span (widened by margin) overlaps a UTC calendar year"""
    y0, y1 = np.datetime64(f"{int(year)}-01-01", "D"), np.datetime64(f"{int(year) + 1}-01-01", "D")
    out = []
    for c in range(1, (last or max(CYCLE_STARTS) + 4) + 1):
        a, b = cycle_span(c)
        if a - margin < y1 and b + margin > y0:
            out.append(c)
    return out


def years_overlapping(cycle, margin=CALENDAR_MARGIN):
    a, b = cycle_span(cycle)
    y0 = int(str((a - margin).astype("datetime64[Y]")))
    y1 = int(str((b + margin).astype("datetime64[Y]")))
    return list(range(y0, y1 + 1))


def time_ns_from_delta_time(delta_time):
    """
    UTC ns since 1970 from delta_time (GPS seconds since 2018-01-01T00:00:00 UTC).  Whole and fractional seconds
    are converted separately, so the result is exact to the float64 value; leap seconds after 2018 (none so far)
    are taken from timeref's table
    """
    dt = np.asarray(delta_time, dtype=np.float64)
    leap = timeref.gps_minus_utc_at_gps(dt + timeref.ATLAS_SDP_EPOCH_GPS) - 18
    s = np.floor(dt)
    return ((s - leap + UNIX_2018_S).astype(np.int64) * 10 ** 9
            + np.round((dt - s) * 1e9).astype(np.int64))


def ns_from_decimal_year(t):
    """UTC ns since 1970 of altimetryFit's decimal year (timeref.decimal_year_utc)"""
    t = np.asarray(t, dtype=np.float64)
    return np.round((946684800.0 + (t - 2000.0) * timeref.SECONDS_PER_YEAR) * 1e9).astype(np.int64)


def year_of_ns(time_ns):
    return np.asarray(time_ns).astype("datetime64[ns]").astype("datetime64[Y]").astype(np.int64) + 1970


def granule_cycle(name):
    """cycle of an ATL06 granule name (ATL06_{datetime}_{rgt:04d}{cycle:02d}{region:02d}_{release}_{version}.h5)"""
    return int(name.split("_")[2][4:6])


# ---------------------------------------------------------------------------------------------------------------
# schema
# ---------------------------------------------------------------------------------------------------------------

def _field_meta(description, units):
    return {"description": description, **({"units": units} if units else {})}


def arrow_schema():
    fields = []
    for name, typ, _, description, units in COLUMNS:
        if name == "geometry":
            typ = pa.struct([pa.field(c, pa.float64(), metadata=_field_meta(f"{c} of the point", "m"))
                             for c in ("x", "y")])
        fields.append(pa.field(name, typ, metadata=_field_meta(description, units)))
    return pa.schema(fields)


SCHEMA = arrow_schema()


def _region(region):
    if region not in REGIONS:
        raise ValueError(f"region must be one of {sorted(REGIONS)}, not {region!r}")
    return REGIONS[region]


# ---------------------------------------------------------------------------------------------------------------
# tiles -> partitions
# ---------------------------------------------------------------------------------------------------------------

def read_tile(path):
    """{field: numpy array} of TILE_FIELDS over every bin of a pointCollection tile, and {source_file_num: granule}"""
    import h5py
    with h5py.File(path, "r") as h:
        names = {}
        if "source_files" in h:
            for k, v in h["source_files"].attrs.items():
                v = v.decode() if isinstance(v, bytes) else str(v)
                names[int(k.split("_")[-1])] = os.path.basename(v)
        cols = {f: [] for f in TILE_FIELDS}
        for k in h:
            if k == "source_files":
                continue
            g = h[k]
            for f in TILE_FIELDS:
                cols[f].append(g[f][:])
    return {f: (np.concatenate(v) if v else np.zeros(0)) for f, v in cols.items()}, names


def _to_type(v, typ):
    if pa.types.is_boolean(typ):
        return v.astype(bool)
    dtype = np.dtype(typ.to_pandas_dtype())
    if pa.types.is_integer(typ):
        bad = ~np.isfinite(v)
        if bad.any():
            v = np.where(bad, INTEGER_FILL[str(typ)], v)
        return v.astype(dtype)
    return v.astype(dtype)


def quantize(v, q):
    return np.round(np.asarray(v, dtype=np.float64) / q) * q


def table_from_tile(cols, region):
    """the database columns (arrow table in SCHEMA) of a tile's fields; rows whose h_li is NaN must be gone"""
    from .database import unproject
    code, _ = _region(region)
    x, y = quantize(cols["x"], XY_QUANTUM), quantize(cols["y"], XY_QUANTUM)
    lon, lat = unproject(x, y, code, threads=1)
    derived = {"cell_id": s2.cell_ids(lon, lat, DATA_LEVEL), "time_ns": time_ns_from_delta_time(cols["delta_time"])}
    arrays = []
    for name, typ, q, _, _ in COLUMNS:
        if name == "geometry":
            arrays.append(pa.StructArray.from_arrays([pa.array(x), pa.array(y)], fields=list(SCHEMA.field(name).type)))
            continue
        v = derived[name] if name in derived else cols[name]
        if q is not None:
            v = quantize(v, q)
        arrays.append(pa.array(_to_type(np.asarray(v), typ), type=typ))
    return pa.Table.from_arrays(arrays, schema=SCHEMA)


def tile_fingerprint(path):
    st = os.stat(path)
    return {"size": st.st_size, "mtime_ns": st.st_mtime_ns}


def partition_path(work, year, cell, cycle, tile):
    return os.path.join(work, "partitions", f"{int(year):04d}", f"S{int(cell):016X}", f"C{int(cycle):02d}_{tile}.parquet")


def status_path(work, cycle, tile):
    return os.path.join(work, "status", f"C{int(cycle):02d}", f"{tile}.json")


def disable_huge_pages():
    """
    turn off transparent huge pages for this process and its children (Linux).  numpy asks for huge pages on large
    arrays; with THP defrag set to madvise, each page fault on a fragmented machine can stall in memory compaction,
    which made the build's large allocations ten times slower
    """
    try:
        import ctypes
        ctypes.CDLL(None, use_errno=True).prctl(41, 1, 0, 0, 0)          # PR_SET_THP_DISABLE
    except (OSError, AttributeError):
        pass


def _write_json(path, obj):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path + ".tmp", "w") as fh:
        json.dump(obj, fh, indent=1)
    os.replace(path + ".tmp", path)


def extract_tile(path, cycle, work, region):
    """
    read one tile, drop rows whose h_li is NaN, convert the rest to the database columns, and write one partition
    per (UTC year, level-7 cell); returns the status record, which is also written to work/status
    """
    t0 = time.time()
    tile = os.path.basename(path)[:-3]
    fp = tile_fingerprint(path)
    cols, names = read_tile(path)
    n_tile = cols["h_li"].size
    keep = np.isfinite(cols["h_li"])
    if not keep.all():
        cols = {k: v[keep] for k, v in cols.items()}
    n = int(keep.sum())
    rec = {"tile": tile, "cycle": int(cycle), **fp, "rows_tile": int(n_tile), "rows_nan_h_li": int(n_tile - n),
           "rows": n, "partitions": {}, "years": [], "wrong_cycle": 0}
    if n:
        rec["wrong_cycle"] = int(np.sum(cols["cycle_number"] != cycle))
        table = table_from_tile(cols, region)
        tns = table.column("time_ns").to_numpy()
        year = year_of_ns(tns)
        cell7 = s2.parent(table.column("cell_id").to_numpy(), TILE_LEVEL)
        gnum = cols["source_file_num"].astype(np.int64)
        # a tile touches a few (year, cell) groups: filter each one out (sequential copies, in tile order)
        key = year.astype(np.uint64) << np.uint64(48) | (cell7 >> np.uint64(44))
        for k in np.unique(key):
            sel = key == k
            y, c = int(year[sel][0]), int(cell7[sel][0])
            out = partition_path(work, y, c, cycle, tile)
            os.makedirs(os.path.dirname(out), exist_ok=True)
            granules = sorted(names.get(int(g), f"unknown_source_file_{int(g)}") for g in np.unique(gnum[sel]))
            sub = table.filter(pa.array(sel))
            sub = sub.replace_schema_metadata({"atl06t_partition": json.dumps(
                {"tile": tile, "cycle": int(cycle), "granules": granules})})
            # partitions are read once: fast compression, no dictionaries or statistics
            pq.write_table(sub, out + ".tmp", compression="zstd", compression_level=1, use_dictionary=False,
                           write_statistics=False)
            os.replace(out + ".tmp", out)
            rec["partitions"][os.path.relpath(out, work)] = int(sel.sum())
        rec["years"] = sorted(int(v) for v in np.unique(year))
        rec["time_ns_min"], rec["time_ns_max"] = int(tns.min()), int(tns.max())
        rec["granules"] = len(set(names.get(int(g)) for g in np.unique(gnum)))
    rec["seconds"] = round(time.time() - t0, 2)
    _write_json(status_path(work, cycle, tile), rec)
    return rec


# ---------------------------------------------------------------------------------------------------------------
# data and statistics files
# ---------------------------------------------------------------------------------------------------------------

def _geo_metadata(bbox, region):
    import pyproj
    crs = pyproj.CRS.from_epsg(_region(region)[1]).to_json_dict()
    return {"version": "1.1.0", "primary_column": "geometry",
            "columns": {"geometry": {"encoding": "point", "geometry_types": ["Point"], "crs": crs,
                                     "bbox": [float(b) for b in bbox], "edges": "planar"}}}


def _gdal_schema():
    cols = {}
    for name, _, _, description, units in COLUMNS:
        if name != "geometry":
            cols[name] = {"comment": description + (f" [{units}]" if units else "")}
    return {"columns": cols}


def _pandas_metadata():
    from .database import _pandas_metadata as pm
    return pm(SCHEMA)


def row_group_bounds(cell_id, target_bytes):
    """row-group boundaries of about target_bytes that never split a level-18 cell (cell_id sorted)"""
    n = cell_id.size
    rows = max(1, target_bytes // ROW_BYTES_ESTIMATE)
    bounds = [0]
    while bounds[-1] < n:
        e = min(bounds[-1] + rows, n)
        if e < n:
            e = int(np.searchsorted(cell_id, cell_id[e - 1], side="right"))
        bounds.append(e)
    return np.array(bounds, dtype=np.int64)


def _duplicates(t):
    """rows whose (cycle_number, rgt, spot, segment_id) repeats an earlier row"""
    key = ((t.column("cycle_number").to_numpy().astype(np.uint64) << np.uint64(56))
           | (t.column("rgt").to_numpy().astype(np.uint64) << np.uint64(40))
           | (t.column("spot").to_numpy().astype(np.uint64) << np.uint64(32))
           | t.column("segment_id").to_numpy().astype(np.uint64))
    key.sort()
    return int(np.sum(key[1:] == key[:-1]))


def build_file(job):
    """
    write one data file and its statistics file into job["version_dir"], from

        job["partitions"]  partition files (all their rows), and
        job["base"]        [(data file of the previous version, [cycles to keep])]

    for job["year"], job["cycle"] (None: a year file), and job["cell"].  The rows are sorted by cell_id and
    time_ns; the file's cycles, years, times, and (cycle_number, rgt, spot, segment_id) uniqueness are checked.
    An empty result removes the file from the version.  Returns the build record, also written to job["record"]
    """
    t0 = time.time()
    year, cycle, cell = job["year"], job["cycle"], job["cell"]
    region = job["region"]
    name = data_name(year, cycle, cell)
    out = os.path.join(job["version_dir"], name)
    sout = os.path.join(job["version_dir"], stats_name(name))
    tables, granules = [], set()
    for p in job["partitions"]:
        t = pq.read_table(p)
        granules.update(json.loads(t.schema.metadata[b"atl06t_partition"])["granules"])
        tables.append(t.replace_schema_metadata(None))
    for p, keep in job["base"]:
        t = pq.read_table(p)
        meta = json.loads(t.schema.metadata[b"altimetry_data"])
        granules.update(g for g in meta["source_granules"] if granule_cycle(g) in keep)
        t = t.filter(pc.is_in(t.column("cycle_number"), pa.array(keep, type=pa.uint8())))
        tables.append(t.select(COLUMN_NAMES).cast(SCHEMA))
    t = pa.concat_tables([x.cast(SCHEMA) for x in tables]).combine_chunks() if tables else SCHEMA.empty_table()
    del tables
    n = t.num_rows
    rec = {"file": name, "year": year, "cycle": cycle, "cell": f"{cell:016X}", "rows": n, "cycles": {},
           "inputs": {"partitions": len(job["partitions"]), "base": [os.path.basename(p) for p, _ in job["base"]]}}
    if n == 0:
        for f in (out, sout):
            if os.path.lexists(f):
                os.remove(f)
        rec["removed"] = True
        _write_json(job["record"], rec)
        return rec
    cid = t.column("cell_id").to_numpy()
    tns = t.column("time_ns").to_numpy()
    order = np.lexsort((tns, cid))
    t = t.take(pa.array(order))
    cid, tns = cid[order], tns[order]
    cyc = t.column("cycle_number").to_numpy()
    # checks (the build script refuses to publish a version with any problem)
    problems = {}
    dup = _duplicates(t)
    if dup:
        problems["duplicate_segments"] = dup
    if np.any(year_of_ns(tns) != year):
        problems["rows_outside_year"] = int(np.sum(year_of_ns(tns) != year))
    if np.any(s2.parent(cid, TILE_LEVEL) != np.uint64(cell)):
        problems["rows_outside_cell"] = int(np.sum(s2.parent(cid, TILE_LEVEL) != np.uint64(cell)))
    if cycle is not None and np.any(cyc != cycle):
        problems["rows_of_other_cycles"] = int(np.sum(cyc != cycle))
    for c in np.unique(cyc):
        sel = cyc == c
        a, b = cycle_span(int(c))
        lo, hi = ((a - CALENDAR_MARGIN).astype("datetime64[ns]").astype(np.int64),
                  (b + CALENDAR_MARGIN).astype("datetime64[ns]").astype(np.int64))
        bad = int(np.sum((tns[sel] < lo) | (tns[sel] > hi)))
        if bad:
            problems.setdefault("rows_outside_cycle_dates", {})[int(c)] = bad
        rec["cycles"][str(int(c))] = {"rows": int(sel.sum()), "complete": bool(job["complete"].get(int(c), False))}
    rec["problems"] = problems
    bounds = row_group_bounds(cid, YEAR_RG_BYTES if cycle is None else CYCLE_RG_BYTES)
    x = t.column("geometry").chunk(0).field("x").to_numpy()
    y = t.column("geometry").chunk(0).field("y").to_numpy()
    bbox = [float(x.min()), float(y.min()), float(x.max()), float(y.max())]
    code, epsg = _region(region)
    meta = {"product": PRODUCT, "format_version": FORMAT_VERSION, "release": job["release"], "region": region,
            "crs": f"EPSG:{epsg}", "cell": f"{cell:016X}", "cell_level": TILE_LEVEL, "year": int(year),
            "cycle": None if cycle is None else int(cycle), "rows": n, "cycles": rec["cycles"],
            "sort": "cell_id (S2 level 18), then time_ns",
            "row_group_target_bytes": YEAR_RG_BYTES if cycle is None else CYCLE_RG_BYTES,
            "footer_statistics": FOOTER_STATISTICS, "quanta": QUANTA, "integer_fill": INTEGER_FILL,
            "time": {"time_ns": "UTC ns since 1970-01-01T00:00:00Z",
                     "delta_time": "GPS seconds since 2018-01-01T00:00:00 UTC (ATLAS SDP epoch), not rounded",
                     "year": "each segment is in the file of its UTC calendar year"},
            "source_granules": sorted(granules), "code": job["code"],
            "created": datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds")}
    schema = SCHEMA.with_metadata({b"geo": json.dumps(_geo_metadata(bbox, region)).encode(),
                                   b"pandas": _pandas_metadata(), b"altimetry_data": json.dumps(meta).encode(),
                                   b"gdal:schema": json.dumps(_gdal_schema()).encode()})
    floats = [f.name for f in SCHEMA if f.type is not None and pa.types.is_floating(f.type)]
    enc = {**{c: "BYTE_STREAM_SPLIT" for c in floats + ["geometry.x", "geometry.y", "time_ns"]},
           "cell_id": "DELTA_BINARY_PACKED"}
    dict_cols = [c for c in COLUMN_NAMES if c not in enc and c != "geometry"]
    t = t.replace_schema_metadata(schema.metadata)
    with pq.ParquetWriter(out + ".tmp", schema, compression="zstd", compression_level=COMPRESSION_LEVEL,
                          use_dictionary=dict_cols, column_encoding=enc,
                          write_statistics=FOOTER_STATISTICS) as w:
        for a, b in zip(bounds[:-1], bounds[1:]):
            w.write_table(t.slice(a, b - a), row_group_size=int(b - a))
    os.replace(out + ".tmp", out)          # replaces only this version's hard link
    t1 = time.time()
    write_stats(t, bounds, region, sout, name, meta)
    rec.update({"row_groups": int(bounds.size - 1), "bytes": os.path.getsize(out), "stats_bytes": os.path.getsize(sout),
                "granules": len(granules), "time_ns_min": int(tns.min()), "time_ns_max": int(tns.max()),
                "seconds_data": round(t1 - t0, 2), "seconds_stats": round(time.time() - t1, 2)})
    _write_json(job["record"], rec)
    return rec


def _stat_values(t, region):
    """(name, float64 values with NaN for missing, output type) of each column summarized in the statistics, one at
    a time (so a large file does not hold every column in float64 at once)"""
    from .database import unproject
    x = t.column("geometry").chunk(0).field("x").to_numpy()
    y = t.column("geometry").chunk(0).field("y").to_numpy()
    lon, lat = unproject(x, y, _region(region)[0], threads=1)
    yield "lat", lat, pa.float64()
    del lat
    yield "lon", lon, pa.float64()
    del lon
    yield "x", x, pa.float64()
    yield "y", y, pa.float64()
    for name, typ, _, _, _ in COLUMNS:
        if name in ("cell_id", "segment_id", "geometry", "time_ns") or pa.types.is_boolean(typ):
            continue
        v = t.column(name).chunk(0).to_numpy()
        if pa.types.is_integer(typ):
            yield name, np.where(v == INTEGER_FILL[str(typ)], np.nan, v.astype(np.float64)), pa.float32()
        else:
            yield name, v.astype(np.float64), (pa.float64() if typ == pa.float64() else pa.float32())


def write_stats(t, bounds, region, out, data_file, meta, levels=STAT_LEVELS):
    """
    per-cell statistics of a sorted data table at S2 levels 7-12: row count, the data file's row-group range, and
    min, max, and mean of every numeric column (fill values and NaN excluded), of x and y, and of latitude and
    longitude.  The rows are sorted by cell, so every cell is a run of rows: the finest level is reduced over runs
    and each coarser level over runs of the finer one
    """
    cid = t.column("cell_id").chunk(0).to_numpy()
    n = cid.size
    finest = max(levels)
    c_f = s2.parent(cid, finest)
    starts = np.r_[0, np.flatnonzero(np.diff(c_f)) + 1]
    ends = np.r_[starts[1:], n]
    rg_start = (np.searchsorted(bounds, starts, side="right") - 1).astype(np.int32)
    rg_end = (np.searchsorted(bounds, ends - 1, side="right") - 1).astype(np.int32)
    tns = t.column("time_ns").chunk(0).to_numpy()
    t_ref = int(tns.min())
    agg = {"cell": c_f[starts], "rows": (ends - starts).astype(np.int64), "rg_start": rg_start, "rg_end": rg_end,
           "time_ns_min": np.minimum.reduceat(tns, starts), "time_ns_max": np.maximum.reduceat(tns, starts),
           "time_ns_sum": np.add.reduceat((tns - t_ref).astype(np.float64), starts)}
    types = {}
    for name, v, typ in _stat_values(t, region):
        types[name] = typ
        ok = ~np.isnan(v)
        agg[f"{name}_count"] = np.add.reduceat(ok.astype(np.int64), starts)
        agg[f"{name}_sum"] = np.add.reduceat(np.where(ok, v, 0.0), starts)
        agg[f"{name}_min"] = np.fmin.reduceat(v, starts)
        agg[f"{name}_max"] = np.fmax.reduceat(v, starts)
    tables = []
    for lv in sorted(levels, reverse=True):
        if lv != finest:
            parent = s2.parent(agg["cell"], lv)
            s = np.r_[0, np.flatnonzero(np.diff(parent)) + 1]
            new = {"cell": parent[s], "rg_start": agg["rg_start"][s],
                   "rg_end": np.maximum.reduceat(agg["rg_end"], s),
                   "time_ns_min": np.minimum.reduceat(agg["time_ns_min"], s),
                   "time_ns_max": np.maximum.reduceat(agg["time_ns_max"], s)}
            for k, v in agg.items():
                if k in new:
                    continue
                if k.endswith("_min"):
                    new[k] = np.fmin.reduceat(v, s)
                elif k.endswith("_max"):
                    new[k] = np.fmax.reduceat(v, s)
                else:            # rows, *_count, *_sum
                    new[k] = np.add.reduceat(v, s)
            agg = new
        cols = {"cell_id": pa.array(agg["cell"], pa.uint64()),
                "level": pa.array(np.full(agg["cell"].size, lv, dtype=np.uint8)),
                "row_count": pa.array(agg["rows"]),
                "row_group_start": pa.array(agg["rg_start"].astype(np.int32)),
                "row_group_end": pa.array(agg["rg_end"].astype(np.int32)),
                "time_ns_min": pa.array(agg["time_ns_min"]), "time_ns_max": pa.array(agg["time_ns_max"]),
                "time_ns_mean": pa.array((t_ref + np.round(agg["time_ns_sum"] / agg["rows"])).astype(np.int64))}
        for name, typ in types.items():
            with np.errstate(invalid="ignore", divide="ignore"):
                mean = agg[f"{name}_sum"] / np.where(agg[f"{name}_count"] > 0, agg[f"{name}_count"], np.nan)
            for k, v in (("min", agg[f"{name}_min"]), ("max", agg[f"{name}_max"]), ("mean", mean)):
                cols[f"{name}_{k}"] = pa.array(v.astype(typ.to_pandas_dtype()), type=typ)
        tables.append(pa.table(cols))
    tables = tables[::-1]                  # coarsest level first
    smeta = {"product": STATS_PRODUCT, "kind": "per-cell statistics", "data_file": data_file,
             "levels": sorted(levels), "row_group_of_level": {str(lv): i for i, lv in enumerate(sorted(levels))},
             "year": meta["year"], "cycle": meta["cycle"], "cell": meta["cell"], "region": region,
             "crs": meta["crs"], "code": meta["code"],
             "columns": "row_count; row_group_start..row_group_end (inclusive) of the data file; {column}_min, "
                        "_max, _mean over the cell's rows (integer fill values and NaN excluded); lat, lon from "
                        "the inverse projection of x, y"}
    schema = tables[0].schema.with_metadata({"altimetry_data": json.dumps(smeta)})
    with pq.ParquetWriter(out + ".tmp", schema, compression="zstd",
                          write_statistics=["level", "cell_id"]) as w:
        for tab in tables:
            w.write_table(tab.cast(schema), row_group_size=max(1, tab.num_rows))
    os.replace(out + ".tmp", out)


# ---------------------------------------------------------------------------------------------------------------
# versions
# ---------------------------------------------------------------------------------------------------------------

def versions(root):
    return sorted(d for d in os.listdir(root) if d.startswith("v") and os.path.isdir(os.path.join(root, d)))


def resolve(root, version="current"):
    """absolute path of a version directory ('current', a version name, or a pin name)"""
    if version != "current" and not os.path.isdir(os.path.join(root, version)):
        pin = os.path.join(root, "pins", version)
        if os.path.exists(pin):
            with open(pin) as fh:
                version = fh.read().strip()
    path = os.path.realpath(os.path.join(root, version))
    if not os.path.isdir(path):
        raise FileNotFoundError(f"no version {version!r} in {root}")
    return path


def read_version(root, version="current"):
    with open(os.path.join(resolve(root, version), "version.json")) as fh:
        return json.load(fh)


def new_version_name(root, today=None):
    base = "v" + (today or datetime.date.today()).isoformat()
    name, k = base, 0
    while os.path.exists(os.path.join(root, name)):
        k += 1
        name = base + chr(ord("a") + k)
    return name


def make_version(root, name, base=None):
    """a new version directory holding hard links to every file of version `base` (None: empty)"""
    path = os.path.join(root, name)
    os.makedirs(path)
    if base is not None:
        bdir = resolve(root, base)
        with os.scandir(bdir) as it:
            for e in it:
                if e.is_file(follow_symlinks=False) and e.name.endswith(".parquet"):
                    os.link(e.path, os.path.join(path, e.name))
    return path


def publish(root, name):
    """point root/current at version `name` (atomically)"""
    tmp = os.path.join(root, f".current.{os.getpid()}")
    if os.path.lexists(tmp):
        os.remove(tmp)
    os.symlink(name, tmp)
    os.replace(tmp, os.path.join(root, "current"))


def pin(root, pin_name, version="current"):
    """record the version a production run uses; cleanup() keeps pinned versions"""
    os.makedirs(os.path.join(root, "pins"), exist_ok=True)
    name = os.path.basename(resolve(root, version))
    with open(os.path.join(root, "pins", pin_name), "w") as fh:
        fh.write(name + "\n")
    return name


def cleanup(root, keep=3, dry_run=False):
    """delete version directories older than the newest `keep`, except current and pinned versions"""
    import shutil
    vs = versions(root)
    protected = set(vs[-keep:]) | {os.path.basename(resolve(root))}
    pdir = os.path.join(root, "pins")
    if os.path.isdir(pdir):
        for p in os.listdir(pdir):
            with open(os.path.join(pdir, p)) as fh:
                protected.add(fh.read().strip())
    removed = [v for v in vs if v not in protected]
    if not dry_run:
        for v in removed:
            shutil.rmtree(os.path.join(root, v))
    return removed


# ---------------------------------------------------------------------------------------------------------------
# inputs
# ---------------------------------------------------------------------------------------------------------------

def tile_cycles(tile_root):
    """{cycle: directory} of the cycle_NN directories of a pointCollection tile tree"""
    out = {}
    for d in glob.glob(os.path.join(tile_root, "cycle_*")):
        m = re.match(r"cycle_(\d+)$", os.path.basename(d))
        if m and os.path.isdir(d):
            out[int(m[1])] = d
    return dict(sorted(out.items()))


def tile_files(cycle_dir):
    """the tiles (E{x}_N{y}.h5) of a cycle directory, which may also hold GeoIndex.h5 and tilingSchema.json"""
    return sorted(os.path.join(cycle_dir, n) for n in os.listdir(cycle_dir) if _TILE_RE.match(n))


# A cycle's tiles are fingerprinted by the name, size, and mtime of every tile, the mtime to the minute: a copy that
# keeps mtimes to the second or better (rsync -a, cp -p) has the fingerprint of the tiles it copies.  Versions
# built before this scheme recorded mtimes to the nanosecond (no fingerprint_scheme in their version.json).
FINGERPRINT_SCHEME = "name size mtime_minute"
LEGACY_FINGERPRINT_SCHEME = "name size mtime_ns"
NAMES_SIZES_SCHEME = "name size"                   # without the mtime: what --accept_current compares
_FINGERPRINT_LINES = {
    FINGERPRINT_SCHEME: lambda n, s, m: f"{n} {s} {m // 60_000_000_000}",
    LEGACY_FINGERPRINT_SCHEME: lambda n, s, m: f"{n} {s} {m}",
    NAMES_SIZES_SCHEME: lambda n, s, m: f"{n} {s}",
}


def cycle_fingerprint(cycle_dir):
    """
    the fingerprint of a cycle's tiles: 'sha1', of the name, size, and mtime (floored to the minute) of every tile;
    'by_scheme', the sha1 in every scheme (FINGERPRINT_SCHEME, LEGACY_FINGERPRINT_SCHEME, NAMES_SIZES_SCHEME); the
    tile count and bytes; and the newest mtime (ns)
    """
    entries = []
    with os.scandir(cycle_dir) as it:
        for e in it:
            if _TILE_RE.match(e.name) and e.is_file():
                st = e.stat()
                entries.append((e.name, st.st_size, st.st_mtime_ns))
    entries.sort()
    by_scheme = {k: hashlib.sha1("\n".join(f(*e) for e in entries).encode()).hexdigest()
                 for k, f in _FINGERPRINT_LINES.items()}
    return {"sha1": by_scheme[FINGERPRINT_SCHEME], "by_scheme": by_scheme, "tiles": len(entries),
            "bytes": int(sum(e[1] for e in entries)), "newest_mtime_ns": int(max((e[2] for e in entries), default=0))}


# ---------------------------------------------------------------------------------------------------------------
# reading
# ---------------------------------------------------------------------------------------------------------------

def covering(bbox, epsg, level, margin=10.0, step=1000.0):
    """sorted S2 cell ids at `level` covering a projected box (grown by margin), from s2geometry's region coverer"""
    import pyproj
    import s2geometry as s2g
    x0, y0, x1, y1 = bbox[0] - margin, bbox[1] - margin, bbox[2] + margin, bbox[3] + margin

    def edge(a, b, length):
        k = max(2, int(np.ceil(length / step)) + 1)
        return np.linspace(a, b, k)[:-1]

    xs = np.r_[edge(x0, x1, x1 - x0), np.full(edge(y0, y1, y1 - y0).size, x1), edge(x1, x0, x1 - x0),
               np.full(edge(y1, y0, y1 - y0).size, x0)]
    ys = np.r_[np.full(edge(x0, x1, x1 - x0).size, y0), edge(y0, y1, y1 - y0), np.full(edge(x1, x0, x1 - x0).size, y1),
               edge(y1, y0, y1 - y0)]
    lon, lat = pyproj.Transformer.from_crs(epsg, 4326, always_xy=True).transform(xs, ys)
    loop = s2g.S2Loop([s2g.S2LatLng.FromDegrees(float(a), float(o)).ToPoint() for a, o in zip(lat, lon)])
    loop.Normalize()
    coverer = s2g.S2RegionCoverer()
    coverer.set_min_level(level)
    coverer.set_max_level(level)
    coverer.set_max_cells(1 << 30)
    return np.array(sorted(c.id() for c in coverer.GetCovering(s2g.S2Polygon(loop))), dtype=np.uint64)


def cells_for_points(x, y, epsg, level=max(STAT_LEVELS), neighbors=True):
    """
    sorted S2 cell ids at `level` of the cells holding projected points (x, y in EPSG `epsg`), with all their
    neighbours if `neighbors`.  For points that sample an area at spacings smaller than the cells (level-12 cells
    are about 2 km across), the cells and their neighbours include every cell that meets the area: a footprint
    for read_box(cells=...).
    """
    import pyproj
    x, y = np.ravel(np.asarray(x, dtype=np.float64)), np.ravel(np.asarray(y, dtype=np.float64))
    if x.size == 0:
        return np.zeros(0, dtype=np.uint64)
    lon, lat = pyproj.Transformer.from_crs(epsg, 4326, always_xy=True).transform(x, y)
    ids = np.unique(s2.cell_ids(lon, lat, level))
    if not neighbors:
        return ids
    import s2geometry as s2g
    nbr = [n.id() for c in ids.tolist() for n in s2g.S2CellId(c).GetAllNeighbors(level)]
    return np.unique(np.r_[ids, np.array(nbr, dtype=np.uint64)])


def _merged_ranges(cells):
    """sorted, disjoint [lo, hi] leaf-id ranges covering S2 cells (of any levels)"""
    lo, hi = s2.cell_range(np.unique(np.asarray(cells, dtype=np.uint64)))
    order = np.argsort(lo, kind="stable")
    lo, hi = lo[order], hi[order]
    if lo.size == 0:
        return lo, hi
    hmax = np.maximum.accumulate(hi)
    start = np.flatnonzero(np.r_[True, lo[1:] > hmax[:-1]])
    return lo[start], np.maximum.reduceat(hi, start)


def _overlaps(a, b, ranges):
    """whether each interval [a, b] of leaf ids (uint64 arrays) meets any of the ranges (from _merged_ranges)"""
    lo, hi = ranges
    a, b = np.asarray(a, dtype=np.uint64), np.asarray(b, dtype=np.uint64)
    k = np.searchsorted(hi, a)
    out = np.zeros(a.shape, dtype=bool)
    ok = k < lo.size
    out[ok] = lo[k[ok]] <= b[ok]
    return out


def data_files(vdir, cells, years, info):
    """the data files of a version for level-7 cells and years: the year file, or the year's cycle files"""
    out = []
    for year in years:
        entry = info["years"].get(str(year))
        if entry is None:
            continue
        cyc = [None] if entry == "closed" else entry
        for cell in cells:
            for c in cyc:
                f = os.path.join(vdir, data_name(year, c, cell))
                if os.path.exists(f):
                    out.append(f)
    return out


def _footer_row_groups(path, bbox, t_ns, ranges):
    md = pq.ParquetFile(path).metadata
    names = [md.row_group(0).column(j).path_in_schema for j in range(md.num_columns)] if md.num_row_groups else []
    if not names:
        return []
    jx, jy, jt, jc = (names.index(n) for n in ("geometry.x", "geometry.y", "time_ns", "cell_id"))
    out = []
    for i in range(md.num_row_groups):
        rg = md.row_group(i)
        sx, sy, st, sc = (rg.column(j).statistics for j in (jx, jy, jt, jc))
        if sx.max < bbox[0] or sx.min > bbox[2] or sy.max < bbox[1] or sy.min > bbox[3]:
            continue
        if t_ns is not None and (st.max < t_ns[0] or st.min > t_ns[1]):
            continue
        k = np.searchsorted(ranges[1], np.uint64(sc.min))
        if k >= ranges[0].size or ranges[0][k] > np.uint64(sc.max):
            continue
        out.append(i)
    return out


def _stats_row_groups(path, bbox, t_ns, level=max(STAT_LEVELS), cell_ranges=None):
    sf = os.path.join(os.path.dirname(path), stats_name(path))
    pf = pq.ParquetFile(sf)
    meta = json.loads(pf.metadata.metadata[b"altimetry_data"])
    use = max(v for v in meta["levels"] if v <= level)
    t = pf.read_row_group(meta["row_group_of_level"][str(use)],
                          columns=["cell_id", "x_min", "x_max", "y_min", "y_max", "time_ns_min", "time_ns_max",
                                   "row_group_start", "row_group_end"])
    keep = ((t["x_max"].to_numpy() >= bbox[0]) & (t["x_min"].to_numpy() <= bbox[2]) &
            (t["y_max"].to_numpy() >= bbox[1]) & (t["y_min"].to_numpy() <= bbox[3]))
    if t_ns is not None:
        keep &= (t["time_ns_max"].to_numpy() >= t_ns[0]) & (t["time_ns_min"].to_numpy() <= t_ns[1])
    if cell_ranges is not None:
        keep &= _overlaps(*s2.cell_range(t["cell_id"].to_numpy()), cell_ranges)
    rgs = set()
    for a, b in zip(t["row_group_start"].to_numpy()[keep], t["row_group_end"].to_numpy()[keep]):
        rgs.update(range(int(a), int(b) + 1))
    return sorted(rgs)


def _read_chunk(path, rgs, bbox, t_ns, columns, cycles, cell_ranges=None):
    pf = pq.ParquetFile(path)
    extra = ["cell_id"] if cell_ranges is not None and "cell_id" not in columns else []
    t = pf.read_row_groups(rgs, columns=["geometry", "time_ns", *extra, *[c for c in columns if c != "time_ns"]],
                           use_threads=False)
    g = t.column("geometry").combine_chunks()
    x, y = g.field("x").to_numpy(), g.field("y").to_numpy()
    keep = (x >= bbox[0]) & (x <= bbox[2]) & (y >= bbox[1]) & (y <= bbox[3])
    if cell_ranges is not None:
        cid = t.column("cell_id").to_numpy()
        keep &= _overlaps(cid, cid, cell_ranges)
    if t_ns is not None:
        tn = t.column("time_ns").to_numpy()
        keep &= (tn >= t_ns[0]) & (tn <= t_ns[1])
    if cycles is not None:
        keep &= np.isin(t.column("cycle_number").to_numpy(), cycles)
    idx = np.flatnonzero(keep)
    out = {"x": x[idx], "y": y[idx]}
    for c in columns:
        out[c] = t.column(c).to_numpy()[idx]
    return out, t.num_rows


def box_from_bds(bds):
    return (float(bds[0][0]), float(bds[1][0]), float(bds[0][1]), float(bds[1][1]))


def read_box(root, *, bbox=None, bds=None, time_range=None, columns=None, version="current", strategy="stats",
             threads=4, exclude_incomplete=False, as_pointCollection=True, return_info=False, chunk=2, cells=None):
    """
    every segment within a box (projected m: EPSG:3413 Arctic, EPSG:3031 Antarctic) and time range, as a
    pointCollection.data with x, y, and the columns (default: all but geometry); or a dict of numpy arrays.

    bbox = (xmin, ymin, xmax, ymax) or bds = [[xmin, xmax], [ymin, ymax]].  time_range: (start, end) as decimal
    years (altimetryFit's time, timeref.decimal_year_utc) or numpy datetime64; inclusive.  version: 'current', a
    version name, or a pin name (resolved once, so a concurrent update does not change what is read).
    strategy: 'stats' takes row groups from the level-12 statistics, 'footer' from the footer statistics.
    exclude_incomplete drops cycles marked incomplete.
    cells: S2 cell ids (any levels up to 18), for a footprint within the box (e.g. from cells_for_points): only the
    files, row groups, and rows that meet these cells are read.
    """
    from concurrent.futures import ThreadPoolExecutor
    if (bbox is None) == (bds is None):
        raise TypeError("read_box: give exactly one of bbox or bds")
    bbox = box_from_bds(bds) if bds is not None else tuple(float(v) for v in bbox)
    vdir = resolve(root, version)
    with open(os.path.join(vdir, "version.json")) as fh:
        info = json.load(fh)
    epsg = int(info["crs"].split(":")[1])
    t_ns = None
    if time_range is not None:
        t0, t1 = time_range
        if np.issubdtype(np.asarray(t0).dtype, np.datetime64):
            t_ns = (int(np.datetime64(t0, "ns").astype(np.int64)), int(np.datetime64(t1, "ns").astype(np.int64)))
        else:
            t_ns = (int(ns_from_decimal_year(t0)), int(ns_from_decimal_year(t1)))
    years = sorted(int(y) for y in info["years"])
    if t_ns is not None:
        years = [y for y in years if year_of_ns(t_ns[0]) <= y <= year_of_ns(t_ns[1])]
    if columns is None:
        columns = [c for c in COLUMN_NAMES if c != "geometry"]
    columns = list(columns)
    cycles = None
    if exclude_incomplete:
        cycles = [int(c) for c, v in info["cycles"].items() if v["complete"]]
        if "cycle_number" not in columns:
            columns.append("cycle_number")
    cell_ranges = None if cells is None else _merged_ranges(cells)
    tile_cells = covering(bbox, epsg, TILE_LEVEL)
    if cell_ranges is not None:
        tile_cells = tile_cells[_overlaps(*s2.cell_range(tile_cells), cell_ranges)]
    files = data_files(vdir, tile_cells, years, info)
    ranges = None
    if strategy == "footer":
        if cell_ranges is not None:
            ranges = cell_ranges
        else:
            ids = covering(bbox, epsg, max(STAT_LEVELS))
            lsb = np.uint64(s2.lsb_for_level(max(STAT_LEVELS)))
            ranges = (ids - (lsb - np.uint64(1)), ids + (lsb - np.uint64(1)))
    elif strategy != "stats":
        raise ValueError(f"strategy must be 'stats' or 'footer', not {strategy!r}")
    with ThreadPoolExecutor(max(1, threads)) as pool:
        sel = list(pool.map(lambda f: _footer_row_groups(f, bbox, t_ns, ranges) if strategy == "footer"
                            else _stats_row_groups(f, bbox, t_ns, cell_ranges=cell_ranges), files))
        tasks = [(f, rgs[i:i + chunk]) for f, rgs in zip(files, sel) for i in range(0, len(rgs), chunk)]
        res = list(pool.map(lambda job: _read_chunk(job[0], job[1], bbox, t_ns, columns, cycles, cell_ranges),
                            tasks))
    if res:
        dd = {k: np.concatenate([r[0][k] for r in res]) for k in res[0][0]}
    else:
        dd = {"x": np.zeros(0), "y": np.zeros(0)}
        dd.update({c: np.zeros(0, dtype=SCHEMA.field(c).type.to_pandas_dtype()) for c in columns})
    stats = {"version": os.path.basename(vdir), "files": len(files), "row_groups": sum(len(s) for s in sel),
             "rows_decoded": sum(r[1] for r in res), "rows": int(dd["x"].size)}
    if as_pointCollection:
        import pointCollection as pc_
        dd = pc_.data(EPSG=epsg).from_dict(dd)
    return (dd, stats) if return_info else dd
