"""
README.md for a database root: what the databases hold, their time and frame conventions, and how to read them,
next to a copy of docs/database_format.md (the full format description) from the code that wrote it.

write_readme(root) reads the manifest.json of every database under root, so it is called after the manifests
are written (scripts/build_database.py, and CS2_proc's scripts/build_CS2_archive.py).
"""

import datetime
import glob
import json
import os
import re
import shutil

from . import provenance, timeref
from .collections import REGIONS

FORMAT_DOC = os.path.join(provenance.REPO_DIR, "docs", "database_format.md")
_DATA_NAME = re.compile(r"_(?P<region>[A-Za-z]+)_(?P<year>\d{4})\.parquet$")


def _manifests(root):
    out = []
    for f in sorted(glob.glob(os.path.join(root, "*", "*", "manifest.json"))):
        with open(f) as fh:
            out.append((os.path.relpath(f, root), json.load(fh)))
    return out


def _years(files):
    """{region: (first year, last year, number of files)} from the data-file names of a manifest"""
    years = {}
    for f in files:
        m = _DATA_NAME.search(f)
        if m:
            years.setdefault(m["region"], []).append(int(m["year"]))
    return {r: (min(y), max(y), len(y)) for r, y in sorted(years.items())}


def readme_text(root, title, intro=None, notes=None, doc_name=None):
    code = provenance.code_info()
    manifests = _manifests(root)
    t = timeref.time_metadata()
    lines = [f"# {title}", ""]
    if intro:
        lines += [intro.strip(), ""]
    lines += [
        f"Written {datetime.datetime.now(datetime.timezone.utc):%Y-%m-%d %H:%M} UTC by altimetryData "
        f"({code['commit_url'] or 'not a git checkout'}).",
        "",
        "Each database is a directory `{sensor}/{resolution}` holding `data/` (one GeoParquet file per region and "
        "year), `stats/`, `index/`, `granule_index.parquet`, and `manifest.json`.  The manifest lists the files, "
        "every column (type, description, units), the frames, the time conventions, and the code that made and "
        "processed the data; each data file carries the same information in its `altimetry_data` metadata, and "
        "each column its description and units as Arrow field metadata.  `granules.parquet` lists the source "
        "granules (the `granule_id` of each point).",
        "",
    ]
    if doc_name:
        lines += [f"The full format description is [{doc_name}]({doc_name}), copied from the code above.", ""]
    lines += ["## Databases", "", "| Database | Format version | Regions: years (files) |", "|:--|:--|:--|"]
    for path, m in manifests:
        years = "; ".join(f"{r}: {y0}-{y1} ({n})" for r, (y0, y1, n) in _years(m.get("files", [])).items())
        lines.append(f"| [{m['sensor']}/{m['resolution']}]({path}) | {m.get('format_version', '')} | {years} |")
    lines += [
        "",
        "## Time",
        "",
        f"* `{t['column']}`: {t['definition']}, float64, in {t['units']}.",
        f"* Leap seconds are {t['leap_seconds']}.",
        f"* Values are rounded to multiples of 2^-14 s ({t['quantum_s'] * 1e6:.0f} us).",
        f"* Year files: {t['year_files']}.",
        f"* To UTC: {t['conversions']['utc']}.",
        f"* To a decimal year: {t['conversions']['decimal_year']}.",
        "",
        "Where each sensor's times come from:",
        "",
    ]
    for _, m in manifests:
        source = (m.get("time") or {}).get("source_time") or timeref.SOURCE_TIME.get(m["sensor"])
        lines.append(f"* {m['sensor']}/{m['resolution']}: {source or 'not recorded'}")
    crs = ", ".join(f"EPSG:{r['epsg']} ({code})" for code, r in REGIONS.items())
    lines += [
        "",
        "## Positions and heights",
        "",
        f"* `geometry` (x, y, m) is the projection ({crs}) of ITRF2020 latitude and longitude; there are no "
        "latitude or longitude columns.",
        "* `h` is the height above the WGS84 ellipsoid in ITRF2020 at the epoch of the measurement; `dh_frame` is "
        "the correction from the source frame and ellipsoid that was applied (`h` minus the source height).",
        "",
        "## Reading",
        "",
        "```python",
        "from altimetryData import read, timeref",
        "D = read.read_box(root, [sensor], resolution, region, bds=[[xmin, xmax], [ymin, ymax]])",
        "utc = timeref.utc_datetime_from_delta_time(D.delta_time)    # datetime64[ns], UTC",
        "year = timeref.decimal_year_utc(D.delta_time)                # altimetryFit's decimal year",
        "```",
        "",
        "Any Parquet reader works too (pyarrow, pandas, duckdb, GDAL/QGIS); duckdb's `parquet_kv_metadata()` shows "
        "the `altimetry_data` metadata.",
    ]
    if notes:
        lines += ["", "## Notes", ""] + [notes.strip()]
    return "\n".join(lines) + "\n"


def write_readme(root, title="Altimetry GeoParquet databases", intro=None, notes=None):
    """
    write {root}/README.md and, if the code is a checkout with docs/, {root}/database_format.md; returns the
    README path
    """
    doc_name = None
    if os.path.isfile(FORMAT_DOC):
        doc_name = "database_format.md"
        shutil.copyfile(FORMAT_DOC, os.path.join(root, doc_name + ".tmp"))
        os.replace(os.path.join(root, doc_name + ".tmp"), os.path.join(root, doc_name))
    out = os.path.join(root, "README.md")
    with open(out + ".tmp", "w") as fh:
        fh.write(readme_text(root, title, intro=intro, notes=notes, doc_name=doc_name))
    os.replace(out + ".tmp", out)
    return out
