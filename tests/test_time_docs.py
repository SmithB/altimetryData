"""
Time conventions: the conversions in timeref, the 'time' metadata of data and stats files, and the README
written beside the databases (altimetryData.readme)
"""
import json
import os

import numpy as np
import pyarrow.parquet as pq
import pytest

from altimetryData import database as db, readme, timeref

Y = timeref.SECONDS_PER_YEAR


def _delta_time(utc):
    return timeref.delta_time_from_utc_datetime(np.array([utc], dtype="datetime64[ns]"))[0]


@pytest.mark.parametrize("utc, leaps", [("1993-03-01T00:00:00", 10), ("2005-06-01T00:00:00", 5),
                                        ("2014-06-01T00:00:00", 2), ("2018-01-01T00:00:00", 0),
                                        ("2019-06-01T12:34:56.5", 0)])
def test_conversions(utc, leaps):
    d = _delta_time(utc)
    utc_since_2018 = (np.datetime64(utc) - np.datetime64("2018-01-01T00:00:00")) / np.timedelta64(1, "us") / 1e6
    # the leap seconds between the measurement and 2018 (the numbers quoted in time_metadata)
    assert utc_since_2018 - d == pytest.approx(leaps, abs=1e-6)
    assert timeref.utc_datetime_from_delta_time(np.array([d]))[0] == np.datetime64(utc, "ns")
    year = 2000 + (np.datetime64(utc) - np.datetime64("2000-01-01T00:00:00")) / np.timedelta64(1, "us") / 1e6 / Y
    assert timeref.decimal_year_utc(d)[()] == pytest.approx(year, abs=1e-11)
    if utc >= "2017":
        # read_ICESat2's formula in altimetryFit
        assert timeref.decimal_year_utc(d)[()] == pytest.approx(d / Y + 2018 + 0.5 / 365.25, abs=1e-11)
        # year_from_delta_time is 12 h earlier
        assert (timeref.decimal_year_utc(d) - timeref.year_from_delta_time(d)) * Y == pytest.approx(43200, abs=1e-3)


def test_time_metadata():
    meta = timeref.time_metadata("ATM_wide")
    json.dumps(meta)
    assert meta["column"] == "delta_time" and meta["epoch_gps_seconds"] == timeref.ATLAS_SDP_EPOCH_GPS
    assert meta["quantum_s"] == db.QUANTUM["delta_time"]
    assert "time_hhmmss" in meta["source_time"]
    assert "source_time" not in timeref.time_metadata("unknown")


def _granule(n=5000):
    rng = np.random.default_rng(0)
    lat, lon = 69.0 + 0.1 * rng.uniform(0, 1, n), -49.5 + 0.1 * rng.uniform(0, 1, n)
    data = {"longitude": lon, "latitude": lat, "h": np.full(n, 1000.0), "dh_frame": np.zeros(n),
            "delta_time": _delta_time("2011-04-12T13:00:00") + np.arange(n) * 0.01,
            "source_index": np.arange(n, dtype=np.uint32), "granule_id": np.zeros(n, np.uint32),
            "rcv_sigstr": np.zeros(n, dtype=np.int64)}
    data["x"], data["y"] = db.project(lon, lat, "Arctic")
    return data


def test_file_metadata_and_readme(tmp_path):
    root = str(tmp_path)
    db.write_partitions(db.make_table(_granule(), "ATM_wide", "native", "Arctic"), root, "ATM_wide", "native",
                        "Arctic", 0)
    out = db.build_database_file(root, "ATM_wide", "native", "Arctic", 2011)
    pf = pq.ParquetFile(out)
    meta = json.loads(pf.metadata.metadata[b"altimetry_data"])
    assert meta["time"] == json.loads(json.dumps(timeref.time_metadata("ATM_wide")))
    assert b"Leap seconds are counted" in pf.schema_arrow.field("delta_time").metadata[b"description"]
    stats = db.stats_path(root, "ATM_wide", "native", "Arctic", 2011)
    db.build_stats(out, stats)
    assert json.loads(pq.read_schema(stats).metadata[b"altimetry_data"])["time"]["column"] == "delta_time"

    # a manifest as scripts/build_database.py writes it (the README reads only these keys)
    base = os.path.join(root, "ATM_wide", "native")
    with open(os.path.join(base, "manifest.json"), "w") as fh:
        json.dump({"sensor": "ATM_wide", "resolution": "native", "format_version": db.FORMAT_VERSION,
                   "files": [os.path.relpath(out, base)], "time": timeref.time_metadata("ATM_wide")}, fh)
    text = open(readme.write_readme(root, title="test databases")).read()
    assert "| [ATM_wide/native](ATM_wide/native/manifest.json) |" in text and "Arctic: 2011-2011 (1)" in text
    assert "GPS seconds since 2018-01-01T00:00:00 UTC" in text and "time_hhmmss" in text
    assert "decimal_year_utc" in text
    if os.path.isfile(readme.FORMAT_DOC):
        assert os.path.isfile(os.path.join(root, "database_format.md"))
        assert "[database_format.md](database_format.md)" in text
