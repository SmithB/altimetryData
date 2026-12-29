# ICESat-2 ATL06 GeoParquet database: design and update strategy

Draft 4, 2026-12-17: implemented in `altimetryData/atl06t.py` and `scripts/build_ATL06T.py`; the file format is
in `docs/atl06t_format.md`.  This turns the ATL06 pointCollection tiles
(`/Volumes/ice1/ben/ATL06/tiles/{Arctic,Antarctic}/007/cycle_NN/E*_N*.h5`) into a GeoParquet database.  The file
layout is SlideRule's proposed S2 tile format (`sliderule/targets/atl06t/README.md`), with projected x and y in
the footer statistics.  The data-file conventions follow the OIB/ICESat database (`docs/database_format.md`).
The numbers come from a test build of 9 tiles (300 x 300 km around Jakobshavn), all 29 Arctic cycles, 80 M rows.
See [Measured on a test build](#measured-on-a-test-build).

## Decisions

| | Decision |
|:--|:--|
| Files | One file per S2 level-7 cell (about 80 km) and time set, with names computed from the cell and the time set. There is no catalog. |
| Time sets | Each closed year has one file per cell.  The current year, and any year not yet closed, has one file per cycle per cell.  A cycle that runs past 31 December puts its January part in a truncated set of the next year. |
| Rows | Sorted by `cell_id` (the S2 level-18 cell), then `time_ns`.  Row groups have a target size and never split a level-18 cell. |
| Footer statistics | `cell_id`, `time_ns`, `geometry.x`, `geometry.y`. |
| Geometry | As in the OIB database: a GeoParquet native point in EPSG:3413 (Arctic) or EPSG:3031 (Antarctic), x and y on a 2^-10 m grid, and no latitude or longitude columns. |
| Columns | The fields of the tiles, and nothing else.  `source_file_num` is dropped and there is no `granule_id`.  `time_ns` is added.  Rows whose `h_li` is NaN are dropped. |
| Rounding | Float columns, `x_atc` included, are rounded to power-of-2 grids.  Time columns are not rounded. |
| Updates | Each delivery gets its own version directory.  Unchanged files are hard links to the previous version's files, and a `current` symlink points to the newest version. |
| Statistics | One statistics file beside each data file, at S2 levels 7-12. |
| Granules | Each data file lists the ATL06 granules of its rows in its metadata. |
| S2 coverings | s2geometry 0.14 (Google's Python bindings, installed in `devel`); its cell ids match `altimetryData.s2`. |
| Where to build | The initial build runs here, from the tiles on ice1; later deliveries are built on discover. |

## Layout

```
/Volumes/ice1/ben/ATL06T/007/{Arctic,Antarctic}/      one tree per release and hemisphere
  current -> v2027-02-10                              the newest version (switched atomically)
  v2027-02-10/
    ATL06T_2024_S{cell:016X}.parquet                  closed year 2024: every segment in the level-7 cell
    ATL06S_2024_S{cell:016X}.parquet                  its statistics
    ATL06T_2026_C30_S{cell:016X}.parquet              January-March part of cycle 30 (truncated set)
    ATL06T_2026_C31_S{cell:016X}.parquet              cycle 31 (2026 not yet closed)
    ATL06S_2026_C31_S{cell:016X}.parquet
    ...
    version.json, README.md, database_format.md       what this version holds (not needed to read it)
  v2026-12-16/ ...                                    earlier versions, kept while retained or pinned
  pins/{run name}                                     a production run's version (protects it from deletion)
```

* **Names are computed.**  `cell` is the level-7 S2 cell id in 16 upper-case hex digits, as in atl06t.  `YYYY`
  is the UTC calendar year of the segments, and `C{NN}` the cycle.  A statistics file has the name of its data
  file with `ATL06S_` in place of `ATL06T_`.
* **A year file replaces its cycle files.**  Inside a published version, a year has either year files or cycle
  files, never both.
* **A year closes** when every cycle that overlaps it is complete, including the one that runs into the next
  year.  The update that closes it writes the year files and removes that year's cycle files from the new
  version.
* **Size.**  Level-7 cells average about 6,500 km².  The tiles cover up to about 4,000 cells in the Arctic and
  2,700 in the Antarctic (estimated from tile area).  So a closed year is up to about 6,700 data files with as
  many statistics files, and a version holds roughly 170 k files today.

## Data files

* **Rows.**  Sorted by `cell_id`, then `time_ns`.  `cell_id` is the S2 level-18 cell of the point, computed from
  latitude and longitude, and is the pandas index.
* **Row groups** never split a level-18 cell.
  * Year files target 8 MB.  The test build got 130 k rows and about 6 MB per group.
  * Cycle files target 2 MB (test build: 33 k rows, about 1.4 MB).  A cycle file holds about a quarter of a year's
    rows, so an 8 MB group would cover four times the area.  An 18 km read would then decode most of the cell.
* **Footer statistics** only on `cell_id`, `time_ns`, `geometry.x`, and `geometry.y`, to keep footers small.
* **Column order.**  The commonly read columns come first, so that range requests merge:
  `cell_id, time_ns, geometry, h_li, h_li_sigma, atl06_quality_summary, segment_id, delta_time, rgt,
  cycle_number, spot, BP, LR, dh_fit_dx, dh_fit_dy, h_rms_misfit, h_robust_sprd, n_fit_photons, x_atc, y_atc,
  sigma_geo_h`.  The rest follow alphabetically.
* **Columns** are the tile fields under their tile names, with ATL06 types instead of the tiles' float64:
  * float32: `h_li`, `h_li_sigma`, `h_mean`, `h_rms_misfit`, `h_robust_sprd`, `dh_fit_dx`, `dh_fit_dx_sigma`,
    `dh_fit_dy`, `w_surface_window_final`, `snr_significance`, `tide_ocean`, `dac`, `sigma_geo_at`,
    `sigma_geo_xt`, `sigma_geo_r`, `sigma_geo_h`, `seg_azimuth`, `ref_azimuth`, `ref_coelv`, `y_atc`, `r_eff`,
    `bsnow_h`, `min_along_track_dh`;
  * float64: `delta_time`, `x_atc`;
  * integers: `segment_id`, `rgt`, `cycle_number`, `spot`, `BP`, `LR`, `atl06_quality_summary`,
    `signal_selection_source`, `bsnow_conf`, `cloud_flg_asr`, `cloud_flg_atm`, `n_fit_photons`, `n_pixels`;
  * `valid` (bool);
  * added: `cell_id` (uint64) and `time_ns` (int64).
  * Dropped: `latitude`, `longitude` (recomputable from the geometry), and `source_file_num`.
* **Time.**
  * `time_ns` is UTC nanoseconds since 1970-01-01.  It is computed from `delta_time` (GPS seconds since
    2018-01-01T00:00:00 UTC), converting whole and fractional seconds separately, so it is exact to the float64
    value.
  * GPS - UTC has been 18 s for the whole mission, so no leap second enters.  The conversion has to use the
    leap-second table (`altimetryData.timeref`) if one is ever added.
  * `delta_time` is stored unrounded.
* **Rounding.**  Each float32 column is put on a power-of-2 grid; the largest change is half the step.

  | Columns | Step | Largest change |
  |:--|:--|:--|
  | `h_li`, `h_mean`, `dac`, `tide_ocean`, `min_along_track_dh`, `r_eff`, `x_atc`, `y_atc` | 2^-10 | 0.5 mm |
  | `h_li_sigma`, `h_rms_misfit`, `h_robust_sprd`, `sigma_geo_*` | 2^-12 | 0.12 mm |
  | `dh_fit_dx`, `dh_fit_dy`, `dh_fit_dx_sigma` | 2^-17 | 3.8e-6 |
  | `w_surface_window_final` | 2^-8 | 2 mm |
  | `snr_significance` | 2^-16 | |
  | `seg_azimuth`, `ref_azimuth`, `ref_coelv` | 2^-12 | 1.2e-4 degrees |
  | `bsnow_h` | 2^-6 | 8 mm |

  x and y use 2^-10 m (0.5 mm), as in the OIB database.
* **Encoding.**  zstd level 9.  Floats and `time_ns` are byte-stream-split; `cell_id` is delta-encoded; the
  other integers are dictionary-encoded.
* **Metadata.**  The `altimetry_data` key records:
  * product, release, region, CRS, cell, year, and cycle (for a cycle file);
  * for each cycle present, its row count and `complete` flag;
  * the sort order, rounding steps, time conventions, and column descriptions and units;
  * the ATL06 granule names the rows came from;
  * the fingerprint of the input tiles and the code commit.

  The `geo` key holds the GeoParquet metadata.

## Statistics files

* **One per data file**, written with it, at S2 levels 7-12, one row group per level, with footer statistics on
  `level` and `cell_id`.
* **Each row** is a cell.  It holds `row_count`, the data file's `row_group_start`..`row_group_end` for that
  cell, and the min, max, and mean of every numeric column, of x and y, and of latitude and longitude from the
  inverse projection.
* **The cap at level 12** keeps them at about 3.3% of the data size (1.5 B/row).  Levels 13-14 would have made
  them about 16%.
* **Cost.**  The rows are sorted by cell, so each level-12 cell is a run of rows: the statistics are reductions
  over runs (`numpy.ufunc.reduceat`), one column at a time, and each coarser level reduces the runs of the
  finer one.
* **Uses.**  Coverage, counts, and time spans at 0.5-80 km scales without reading the data.  They also give a
  second way to choose row groups for a box (below).

## The full build (2026-12-16)

Release 007, built on this machine from `/Volumes/ice1/ben/ATL06/tiles/{region}/007` by
`scripts/build_ATL06T.py` at commit 5f46cb0, into `/Volumes/ice1/ben/ATL06T/007/{region}/v2026-12-16`.
`current` points to it in both regions.

| | Arctic | Antarctic |
|:--|--:|--:|
| cycles (incomplete) | 1-29 (29) | 1-30 (30) |
| closed years | 2018-2024 | 2018-2024 |
| cycle files | 2025 (cycles 26-29) | 2025 (26-30), 2026 (30) |
| rows | 18,400,406,381 | 40,265,222,642 |
| data files | 46,731 | 39,115 |
| data | 831 GB | 1,795 GB |
| statistics | 25.5 GB | 22.4 GB |
| HDF5 tiles | 2.68 TB (146 B/row) | 4.51 TB (112 B/row) |
| build | 12.2 h, 24 workers | 14.4 h, 48 workers |

* **Checks.**
  * Every cycle's rows equal its tiles' rows.
  * No tile row had NaN `h_li`, so the filter removed nothing.
  * The build found no duplicate segments, and no rows outside their year, cell, or cycle dates.
* **Bytes per row** (data):
  * Arctic: 45.4 in year files (144 k rows, 6.6 MB per row group), 43.4 in cycle files (36 k rows, 1.6 MB).
  * Antarctic: 45.1 in year files (159 k rows, 7.2 MB per row group), 42.1 in cycle files (40 k rows,
    1.7 MB).
* **File sizes.**
  * Arctic: median 11.5 MB, largest 142 MB.
  * Antarctic: median 20 MB, 99th percentile 361 MB, largest 1.2 GB (the year files around the pole hole).
* **Build cost.**
  * 57 (Arctic) and 62 (Antarctic) worker-µs per row, with both builds running together: 72 workers on 48
    cores, and ice1 serving both.
  * Reading the tiles was the larger part: they were not cached.
  * Extraction stalled on transparent-huge-page compaction until the workers disabled THP
    (`atl06t.disable_huge_pages`).

### Box reads from ice1

The reads went through altimetryFit's reader (`read_ICESat2.read_ATL06T`).
* **Fields:** the 22 fields `read_ICESat2` uses, plus x and y, all returned as float64.
* **Threads:** arrow ran on one thread (`OMP_NUM_THREADS=1`), as in a fit.
* **Caching:** every data and statistics file of the box's level-7 cells was evicted from the page cache
  (`posix_fadvise`) before the cold read.
* **Load:** the machine was nearly idle.

| Box | rows | cold | warm |
|:--|--:|--:|--:|
| Greenland, 18 km, 2021.0-2023.0 | 51-186 k | 0.24-0.31 s | 0.10-0.14 s |
| Greenland, 18 km, whole mission | 0.20-0.68 M | 0.54-0.69 s | 0.31-0.40 s |
| Greenland, 60 km, whole mission | 2.4-8.0 M | 1.6-3.4 s | 1.1-2.5 s |
| Antarctica, 18 km, 2021.0-2023.0 | 80-273 k | 0.27-0.35 s | 0.12-0.23 s |
| Antarctica, 18 km, whole mission | 0.34-1.02 M | 0.69-0.88 s | 0.42-0.44 s |
| Antarctica, 60 km, whole mission | 3.8-11.4 M | 1.5-9.8 s | 1.3-14 s |
| Pole hole (87.9 S), 18 km, 2021.0-2023.0 | 5.2 M | 2.8 s | 1.6 s |
| Pole hole, 18 km, whole mission | 18.8 M | 18 s | 11 s |
| Pole hole, 60 km, whole mission | 130 M | 76 s | 50 s |

* **Sites.**
  * Greenland: Jakobshavn, Summit, Helheim, and 79N.
  * Antarctica: Pine Island, Dome C, and Recovery (the pole hole is listed on its own).
* **Read time** is about proportional to the rows returned: roughly 0.3-1.2 µs per row, plus 0.1-0.3 s per box.
* **Pole hole.**
  * A 60 km whole-mission box returns 130 M rows (about 25 GB as float64).
  * It does not fit altimetryFit's default `--max_mem` of 15 GB.
  * Fits there need a shorter time range or smaller boxes.
* **Under load.**  The same reads, taken while the Antarctic build was running, took up to 30 s for an 18 km box
  and 94 s for a 60 km box, even warm.  A few minutes later they took 0.3 and 4 s.  The likely cause is
  huge-page compaction stalls in the reading process, not the disk.

## Measured on a test build

`scripts/build_ATL06T.py` built the 9 tiles around Jakobshavn (300 x 300 km, x -350 to -50 km, y -2450 to
-2150 km), all 29 Arctic cycles: 79.9 M rows, the same rows as the tiles, in 297 data files (189 year files for
2018-2024 and 108 cycle files for 2025).  The prototype numbers that led to the design were a little different:
its `cell_id` held level-30 (leaf) ids, and it did not round `x_atc`.

### Size

| | B/row |
|:--|--:|
| HDF5 tiles (float64, gzip per 10 km bin) | 110-170 |
| data, year files | 46.3 |
| data, cycle files | 43.4 |
| statistics (levels 7-12) | 1.5 |

* **Where the bytes go** (B/row): `time_ns` 4.5, `delta_time` 4.0, `geometry.y` 2.6, `geometry.x` 2.4, `x_atc`
  2.1, `dh_fit_dx` 2.1, `y_atc` 2.1, `h_mean` 2.0, `h_li` 2.0, `ref_azimuth` 1.9.  `cell_id` is under 1.6.
  * The unrounded time columns cost about 8.5 B/row together.
* **Whole database** (projected from this test): 2.8 TB, against 6.6 TB of HDF5.  The full build came to 2.67
  TB, against 7.2 TB of HDF5 (above).
* **Growth:** about 100 GB a year in the Arctic and 280 GB in the Antarctic.

### Box reads

`atl06t.read_box` read the 23 columns `read_ICESat2` uses plus `time_ns`, on 4 threads.  Files were on local
NVMe and evicted from the page cache before the cold read; the machine was nearly idle.  Every count matched a
direct scan of the source rows, with both ways of choosing row groups.

| Box at Jakobshavn | files | row groups | rows decoded / returned | cold | warm | HDF5 tiles (quiet) |
|:--|--:|--:|:--|--:|--:|--:|
| 18 km, 2021.0-2023.0 | 3 | 6 | 1.01 M / 0.070 M | 0.15-0.26 s | 0.13-0.15 s | 6.4 s |
| 18 km, 2024.5-2026.0 (year file + cycle files) | 5 | 17 | 1.09 M / 0.058 M | 0.13-0.16 s | 0.11-0.12 s | |
| 18 km, whole mission | 11 | 35 | 3.99 M / 0.271 M | 0.36 s | 0.33 s | 9.2 s |
| 60 km, 2021.0-2023.0 | 9 | 15 | 2.35 M / 0.791 M | 0.30 s | 0.30 s | 14.4 s |
| 60 km, 2024.5-2026.0 | 15 | 35 | 2.26 M / 0.708 M | 0.26-0.31 s | 0.28 s | |
| 60 km, whole mission | 33 | 77 | 8.82 M / 3.187 M | 0.89-0.96 s | 0.90 s | 38.1 s |

* **Choosing row groups.**  The statistics files (level 12) and the footer statistics (x/y, time, and `cell_id`
  against an exact level-12 S2 covering of the box) choose the same row groups, give or take one.  Readers
  that ignore the statistics files (duckdb, GDAL, pyarrow filters) lose nothing measurable.
* **HDF5 timings.**  Earlier the same day, under load, the HDF5 reads took 30-144 s cold.
* **Cold reads from ice1:** see the full build (above).

### Updates through version directories

A second test tree checked the update path with the real script (`--allow_dirty`), on the same 9 tiles:

1. Cycles 1-22 only: 2018-2022 closed, 2023 as cycle files of cycles 18-22, cycle 22 marked incomplete.
2. Cycle 23 added.  The update read only cycle 23's tiles, closed 2023 by merging the previous version's cycle
   files (removing 258 cycle and statistics files from the new version), rewrote cycle 22's 2024 files with
   `complete: true`, and wrote cycle 23's 2024 files.  Every other file is a hard link shared with version 1.
3. `--cycles 20` (a revised cycle in a closed year) rebuilt only the 2023 year files, from the previous version's
   year files without cycle 20 plus cycle 20's new partitions.

Each version kept its own data: the same box read 206,910 rows from version 1 (197,591 without the incomplete
cycle 22) and 212,399 from versions 2 and 3.  Row counts per cycle matched the tiles in every version.

### Build cost

* **The test build** (80 M rows) took 79 s on 24 workers, about 1 M rows/s, or 24 µs per row per worker for
  reading the tiles, partitioning, sorting, and writing the data and statistics files.  The tiles had been read
  before, so some were in the page cache.
* **Reading a tile** reads about 5,400 small gzip datasets at about 0.24 ms each: about 140 k rows/s per process
  when cached on a quiet machine (50-65 k under heavy load).
* **Initial build** (projected): about 60 G rows, so roughly 400 core-hours at the test's rate: about 5 h on 80
  workers, if ice1 keeps up with reading 6.6 TB.  The full build took about 1,000 worker-hours (above),
  because the uncached tiles were slower to read and the workers shared the cores.
* **A typical delivery** rebuilds two cycles per region (about 4 G rows): about 27 core-hours, and adds about
  200 GB of new files to the new version.
* **Closing a year** rebuilds the year from its cycle files (parquet, fast to read) and adds the year's size
  (about 100 + 280 GB) until older versions are deleted.

## How to update the database

An update turns a delivery of ATL06 tiles into a new version of each region's database.  One command does it:
`scripts/build_ATL06T.py`, which also made the first build.  The next section says what the command does
inside.

### Before an update

* **A delivery** is new or reprocessed `cycle_NN` directories in the release's tile tree
  (`/Volumes/ice1/ben/ATL06/tiles/{Arctic,Antarctic}/007`).  Start once every cycle of the delivery has been
  tiled.
  * The script refuses to start while the tiles of a cycle it would build changed in the last hour.
    `--quiet_minutes` changes the hour, and `--force` skips the check.
* **Re-tiling a cycle**: clear its directory first.  Tiling into a directory that still holds tiles appends
  rows, and the checks then refuse the version (duplicate segments).
* **Every cycle of the current version must still have tiles.**  The script stops if a cycle has gone.
* **Code.**  altimetryData at a commit that is pushed, run from the repository root in the `devel` environment
  (numpy, pyarrow, pyproj, h5py, s2geometry).  The script refuses uncommitted or unpushed code; `--allow_dirty`
  is for tests only, and the files then record `dirty: true`.
* **Space** (`df -h /Volumes/ice1`).
  * A typical delivery adds about 0.2 TB of new files for both regions.
  * The update that closes a year rewrites that year (2025: about 2.5 G rows in the Arctic and 6.7 G in the
    Antarctic, roughly 0.4 TB).
  * The space comes back when the cleanup deletes versions older than the last three.
* **New release** (e.g. 008): a new tree, `/Volumes/ice1/ben/ATL06T/008/{region}`, built from scratch with the
  same command.  With no `current`, the script builds every cycle: 12-15 h per region here (see [The full
  build](#the-full-build-2026-12-16)).

### Updating on this machine

```bash
source ~/miniforge3/etc/profile.d/conda.sh && conda activate devel
cd ~/git_repos/altimetryData
R=Arctic                    # then Antarctic
ARGS="--region $R --tiles /Volumes/ice1/ben/ATL06/tiles/$R/007 --root /Volumes/ice1/ben/ATL06T/007/$R
      --work /Volumes/ice1/ben/ATL06T/work/007/$R"

# 1. plan only (about 10 s; writes nothing)
python scripts/build_ATL06T.py $ARGS --dry_run

# 2. build, check, and publish
nohup nice -n 10 python scripts/build_ATL06T.py $ARGS --workers 24 --mem_gb 50 \
    >> /Volumes/ice1/ben/ATL06T/logs/build_${R}_$(date +%F).log 2>&1 < /dev/null &
```

1. **Read the plan.**  The dry run prints one line, e.g. `Arctic: cycles 1-30, base version v2026-12-16; to
   build: cycles [29, 30]; completeness changed: []; closed years [2018, ..., 2024]; incomplete cycles [30]`.
   * `to build` should list only the delivered cycles.  If it lists cycles whose tiles were not delivered, their
     tile mtimes differ from the recorded ones (e.g. tiles copied without their mtimes).  Do not build: a full
     rebuild takes about 1,000 worker-hours.  See `--accept_current` below.
   * Today it reports nothing to build for either region.
2. **Build.**
   * The full build used 24 workers and 50 GB for the Arctic, and 48 workers and 110 GB for the Antarctic.
     `--mem_gb` is a budget for the running tasks; each tile read reserves about 7 times the tile's size.
   * Estimated from the full build's rate (16-17 worker-hours per G rows), a delivery of two cycles (about
     1.2 G rows Arctic, 2.7 G Antarctic) takes about an hour per region with those workers.  An update that
     closes a year takes longer.
   * The log reports progress every 5 minutes.
3. **Done.**  The log ends with `version v...: N rows, ... data files` and `current -> v...`, and with
   `deleted versions [...]` when the cleanup removed any.
   * The new version's `version.json` lists every cycle with its rows, completeness, tile fingerprint, and the
     version that built it (`built_in`), plus the code commit and the base version.
   * `{work}/logs/` keeps the per-tile and per-file records.

**If something goes wrong:**

* **Interrupted** (crash, reboot, killed): rerun the same command.  It resumes from `{work}/run.json`, skipping
  the tiles already read and the files already written.
* **The inputs changed before the resumed run** (other tiles, another base version): the script refuses, and
  says what to remove to start again: `partitions/`, `status/`, `built/`, and `run.json` in the work directory,
  and the unpublished version directory.  Deleting that directory removes only its links to the base
  version's files, and the files it wrote.
* **A check failed**: the version is not published, `current` is unchanged, and
  `{work}/problems_{version}.json` lists the problems.  Fix the tiles, remove the work files and the
  unpublished version as above, and rerun.

**Options:**

* `--no_publish`: build and check, but leave `current` alone.  After looking at the version, publish it with
  `python -c "from altimetryData import atl06t; atl06t.publish('/Volumes/ice1/ben/ATL06T/007/Arctic', 'v2027-02-10')"`.
* `--cycles 20,21`: rebuild these cycles even though their tiles did not change (e.g. after a code fix).
* `--accept_current`: take the current version as built from the tiles now on disk, for every cycle whose
  tile names and sizes match the ones the version recorded, whatever their mtimes.
  * The version built before this option existed (v2026-12-16) recorded only each cycle's tile count and total
    bytes, so for it those are compared instead.
  * Those cycles are not rebuilt.  The new version records their fingerprints (`fingerprint_accepted_in` in
    `version.json`, and `accepted_cycles`).
  * Cycles whose tile names or sizes differ are rebuilt in the same run, and the log lists them.
  * With nothing else to build, the new version is the current one's files (hard links) with a new
    `version.json`.
  * Run it with `--dry_run` first.  It trusts that tiles of the same names and sizes hold the same data, so
    use it only when the tiles' mtimes changed without their contents.
* `--complete_through N`: mark cycles up to N complete.  Otherwise the newest cycle stays incomplete until a
  later cycle has tiles (use this, e.g., for the last cycle of a release).
  * A cycle marked complete stays complete.
  * A year closes once every cycle that overlaps it is complete, and stays closed.
* `--keep_versions K`: keep the K newest versions (3 by default; 0 keeps all).  Pinned versions and `current`
  are always kept.

### Readers, pins, and rolling back

* **Reads during an update are safe.**  Readers resolve `current` once and read inside that version's
  directory, and an update never modifies a file in place.  altimetryFit's `fit_altimetry` pins the version
  when it parses its arguments.
* **Pins.**  The cleanup after an update deletes versions older than the last three.  A production run that
  must keep reading one version for longer, or that must be reproducible later, pins it:
  `atl06t.pin(root, 'GL_fit_2027', 'current')` writes `pins/GL_fit_2027`.  Reading with
  `version='GL_fit_2027'` (or `"version": "GL_fit_2027"` in the geoIndex json) then reads that version.
  Delete the pin file when the run is done.
* **Rolling back**: `atl06t.publish(root, 'v2026-12-16')` points `current` back at a version still kept.  The
  next update then builds from that version.
* **Cleaning up by hand**: `atl06t.cleanup(root, keep=3, dry_run=True)` lists what would be deleted.

### Updating from discover

Later deliveries are to be built on discover and copied to ice1.  Below, `discover:` stands for however files
move between discover and ice1's host, and `$DB` for the database's directory on discover.

1. **Once: copy the current version to discover**, keeping mtimes, and make its `current` link:
   ```bash
   rsync -a /Volumes/ice1/ben/ATL06T/007/Arctic/v2026-12-16 discover:$DB/007/Arctic/
   ssh discover "ln -s v2026-12-16 $DB/007/Arctic/current"
   ```
   * That is 0.86 TB for the Arctic and 1.8 TB for the Antarctic.
   * Only the version that `current` points to is needed.  From then on, discover's copy is the one that
     updates build from.
2. **Check the tiles against the fingerprints in `version.json`**, which are the tile names, sizes, and
   mtimes.
   * The current versions (v2026-12-16) recorded mtimes to the nanosecond.  Versions built since record them
     to the minute, so a copy that keeps mtimes to the second (`rsync -a`, `cp -p`) matches.
   * The dry run shows it: `to build` should list only the delivered cycles.
   * If it lists others, their mtimes differ.  Rerun the dry run with `--accept_current`, which should accept
     every cycle that was not delivered, then build with `--accept_current`.
     * The first update on discover will probably need this, because the tiles there and on ice1 are
       different copies.
     * The version it writes records fingerprints to the minute, and tile names and sizes, so later updates
       will not need it.
   * The tile directory must be named `007`, or pass `--release 007`.
3. **Build on discover** with the same command, with `--root` and `--work` on discover, on one node per region.
   Set `--workers` to the node's cores and `--mem_gb` to its memory less a margin.
4. **Copy the new version to ice1**, so that unchanged files become hard links to ice1's copy of the base
   version:
   ```bash
   # on ice1's host; --link-dest is relative to the destination directory
   rsync -a --link-dest=../v2026-12-16 discover:$DB/007/Arctic/v2027-02-10/ \
       /Volumes/ice1/ben/ATL06T/007/Arctic/v2027-02-10/
   ```
   * Only the new files cross the network.  Unchanged files match the base version's in size and mtime and
     are linked.  This was tested with rsync 3.2.8 on a small mock version: the linked files kept their
     nanosecond mtimes, and a second pass sent nothing.
   * `--link-dest` must name the version's `base_version` (in its `version.json`).  That must also be ice1's
     `current`, or the copies have diverged.
5. **Check the copy on ice1** (about a minute for the Arctic): every data file has its statistics file, no
   year has both kinds of file, and the rows of every cycle and the years agree with `version.json`.
   ```python
   import sys; sys.path.insert(0, 'scripts')          # from the altimetryData repository root
   from altimetryData import atl06t
   from build_ATL06T import census
   root, v = '/Volumes/ice1/ben/ATL06T/007/Arctic', 'v2027-02-10'
   info, cen = atl06t.read_version(root, v), census(atl06t.resolve(root, v))
   assert not cen['problems'], cen['problems'][:5]
   assert all(cen['rows'].get(int(c), 0) == x['rows'] for c, x in info['cycles'].items())
   assert {str(y): k for y, k in cen['years'].items()} == info['years']
   ```
6. **Publish and clean up on ice1**: `atl06t.publish(root, v)`, then `atl06t.cleanup(root, keep=3)`.

## What an update does

One command per region builds the first version and every update (`scripts/build_ATL06T.py --region Arctic
--tiles .../Arctic/007 --root ... --work ...`):

1. **Scan.**  For each cycle directory, fingerprint the tiles: the name, size, and mtime of every tile, with the
   mtime floored to the minute.  A cycle is dirty if it is new, its fingerprint differs from the one recorded
   in the current version, or `--cycles` names it.
   * A version without `fingerprint_scheme` in its `version.json` recorded mtimes to the nanosecond, and is
     compared that way.
   * `--accept_current` instead takes a changed cycle as clean when its tile names and sizes match.
   * Refuse to start while a dirty cycle's tiles were modified in the last hour, which means a delivery is
     still being copied (`--force` overrides).
2. **Make the new version.**  Create `v{date}` with a hard link to every file of `current`.  Files are never
   modified in place: each new file is written under a temporary name in the new version and renamed over the
   link.  The old version keeps its own files.
3. **Read the dirty cycles' tiles** in parallel, largest first, and drop rows with NaN `h_li`.  The tiles should
   have none, because `pointCollection.tile.write` drops non-finite `h_li`; the test build's 79.9 M rows had
   none.  The number dropped is recorded anyway.  Type and round the fields; compute `cell_id`, `time_ns`, and
   the UTC year; write one partition per tile, year, and level-7 cell.
4. **Build year by year**, each year as soon as the dirty cycles that can reach it are read; reading runs at
   most two years ahead of building, which bounds the partitions on disk.
   * An open year gets `ATL06T_{YYYY}_C{NN}_S{cell}` and its statistics file for each dirty cycle and cell.  A
     cycle that crosses 31 December writes into both years.  That cycle's files for cells that no longer have
     data are removed.
   * A closed year that is new, or that a dirty cycle reaches (a revised cycle), gets `ATL06T_{YYYY}_S{cell}`
     from the dirty cycles' partitions and the previous version's files of the clean cycles; the year's cycle
     files are removed from the new version.
   * A cycle whose completeness changed without new tiles has its open-year files rewritten from the previous
     version's files, so file metadata and `version.json` agree.
   * The year's partitions are then deleted.
5. **Validate** the new version.  If any check fails, the version is not published.
   * Rows per cycle equal the tile rows minus the dropped NaN rows.
   * `(cycle_number, rgt, spot, segment_id)` is unique within each cycle.  Re-tiling a cycle into a directory
     that wasn't cleared appends rows, so this catches doubled data.
   * Every time falls inside its cycle's dates (the calendar, plus 3 days) and its file's year, and every row
     is in its file's level-7 cell.
   * No year has both a year file and cycle files.
6. **Publish.**  Write `version.json` (cycles present, `complete` flags, rows per cycle, input fingerprints, code
   commit) and the README, then switch `current` (make a symlink and rename it over `current`).
7. **Clean up.**  Delete version directories older than the last three, except those named in `pins/`.  Space is
   freed only for files no remaining version links to.

* **Complete cycles.**  A cycle is complete once a later cycle has tiles, or once `--complete_through` says
  so; a cycle stays complete once a version marks it complete.
* **A new release** gets a new tree (`.../ATL06T/008/`), built from scratch.
* **Resuming.**  The run records its version and inputs in `{work}/run.json`, each read tile in
  `{work}/status`, and each written file in `{work}/built`; rerunning the same command after an interruption
  continues where it stopped.
* **Requirements.**  Every version must be on the same filesystem.  Copies and backups need `rsync -H`, or every
  version is copied in full.

## Reading

`atl06t.read_box(root, bbox=..., time_range=..., columns=...)` (`docs/atl06t_format.md`):

1. **Resolve** `current` (or a version or pin) once, then work only inside that directory.
2. **Cover the box** with level-7 S2 cells (s2geometry's region coverer, on the box edges densified to 1 km),
   and the time range with UTC years.
3. **Name the files.**  For each year and cell, the year file for a closed year, otherwise the year's cycle
   files (`version.json` lists which).
4. **Choose row groups** from the statistics files (level 12) or from the footer statistics, by x/y box, time
   range, and S2 cell ranges.
5. **Read** in chunks of 2 row groups across the threads, so one large file does not serialize the read.  Keep
   the rows inside the box and time range, and return a `pointCollection.data`.
   * `exclude_incomplete=True` drops cycles marked incomplete.
   * `cells=` (S2 cell ids, e.g. from `cells_for_points`) limits the files, row groups, and rows to a
     footprint within the box.

### altimetryFit

`read_ICESat2` reads from a database instead of the ATL06 tiles (altimetryFit `read_ICESat2.read_ATL06T`).
In a fit's geoIndex json, replace the `"ICESat2"` entry with

```json
"ICESat2_ATL06T": {"root": "/Volumes/ice1/ben/ATL06T/007/Arctic"}
```

* Optional keys are `"version"` (`"current"` by default, a version, or a pin name) and `"exclude_incomplete"`
  (false by default).  A bare root path also works, and so does an ATL06T root among the `gI_files` (as for
  `DEM_block_stats --IS2_GI_files`).  Tiles and a database in one read are refused, because they hold the
  same segments.
* `fit_altimetry` resolves `current` once, when it parses its arguments, and writes the version into the
  geoIndex dict.  Every read of the run then uses that one version, and the fit records it in
  `/meta/input_args`.  Each read also prints the root, version, and row count.  A queue that should read
  one version throughout, even if an update is published while it runs, should name that version or a pin.
* The reader asks for the tile reader's fields, less latitude and longitude, and returns them as float64.
  Integer fill values become NaN, as in the tiles.  Everything after the read (time, track
  reconstruction, editing, blockmedian, `sigma_corr`) is unchanged.
* **Check against the tiles** (40 km box near Jakobshavn, x = -180 km, y = -2280 km, 2018–2026.5, 100 m
  blockmedian, on the 9-tile test build):
  * Both sources give 1,085 tracks and 240,755 values.
  * 240,342 values match on (cycle, rgt, beam pair, beam, delta_time), with x, y, and z within the rounding
    step (0.0005 m) and the same time.
  * The other 413 on each side are the blockmedian picking the neighbouring pair of segments (one segment, or
    2.8 ms, apart; z within 1 mm), because rounding h_li breaks some ties the other way.  The tracks
    involved have a slightly different median slope, so their `sigma_corr` differs by up to 0.005.
  * With the blockmedian off, nothing differs beyond the rounding.
  * `read_ICESat2` took 251 s from the tiles and 68 s from the database (one thread, while the full build
    loaded the machine).  Most of the 68 s is the processing after the read.
* **`fit_DEM_bias`** (DEM jitter, stripe, and plane biases against ICESat-2).
  * **Choosing the database.**  `--ATL06T` names a release directory (`/Volumes/ice1/ben/ATL06T/007`), from
    which `-H` picks the Arctic or Antarctic database, or one region's root.  It replaces the ICESat-2
    entries of `-g`, which is now optional.  `--ATL06T_version` reads a version or pin; by default the fit
    pins the version current when it starts.
  * **Records.**  A database whose CRS does not match `-H` is refused.  The summary json records the root and
    version (`ICESat2_source`).
  * **Footprint.**  By default (`--footprint_res 1000`) the fit reads only the 1 km blocks that hold valid DEM
    data, plus one block around them, within the DEM's box.  `--footprint_res 0` reads the whole box as
    before.
    * Strips fill a small part of their projected box: in 150 random 2021 strips per archive, valid pixels
      cover a median 41% (ArcticDEM) and 29% (REMA) of it.
    * The footprint goes to `read_ICESat2(footprint=...)`.  The tile reader then reads only the 10 km bins
      that meet it, and the database only the level-12 cells that meet it (`read_box(cells=...)`).  Both
      keep only the points inside it.
    * The fits do not change: N differs by at most 9 points, and the planes agree to 0.4 mm.

    | Strip | read, whole box | read, footprint |
    |:--|--:|--:|
    | Greenland, 18 x 16 km | 0.6 s | 0.5 s |
    | Greenland, 32 x 105 km, 21% valid | 4.8 s | 2.8 s |
    | Antarctica, 26 x 73 km | 4.6 s | 4.4 s |
    | Antarctica, 103 x 73 km, 24% valid | 32.5 s | 10.9 s |
    | the same strip from the HDF5 tiles (warm) | 62 s | 19 s |

    The reads include `read_ICESat2`'s editing and blockmedian, which dominate: for the large Antarctic strip,
    2.34 M values against 0.73 M.
  * **DEM time.**  The fit used to take the DEM's time before `get_ATC_xform` fetched the strip's PGC metadata,
    so a strip's first fit used the filename date and later fits used the acquisition time, up to a day
    apart.  The metadata are now fetched first.
* altimetryFit's `--max_mem` (15 GB by default) limits the address space.  Fits set the BLAS/OpenMP thread
  counts to `--THREADS` (1 by default), and arrow sizes its thread pool from them, so a read stays well
  inside the limit (3.3 GB for a 60 km whole-mission box).  A process with a thread per CPU (96 here) and
  the same limit cannot start arrow's threads and aborts.

## Still open

1. **Space.**
   * ice1 is 95% full (11 TB free) with the database in place (2.67 TB).
   * Each retained delivery adds about 0.2 TB, plus the churn when a year closes.
   * Retiring the release-007 HDF5 tiles after validation frees 7.2 TB.
2. **Not yet tried**: an update with real new tiles, and the copy back from discover.
   * The update path was tested on the 9-tile test build
     ([Updates through version directories](#updates-through-version-directories)).
   * Fingerprints to the minute and `--accept_current` were tested end to end on synthetic tiles
     (`tests/test_atl06t.py`), and dry-run on the full databases.
   * The rsync step was tried only on a mock version.

## Code

* `altimetryData/atl06t.py`: the format (columns, rounding, names, calendar), tile extraction, file and
  statistics writing, versions, and `read_box`.
* `scripts/build_ATL06T.py`: initial builds and updates (planning, a memory-aware process pool, year-by-year
  building with partition cleanup, checks, `version.json`, publishing).
* `tests/test_atl06t.py`: synthetic tiles through extraction, building, statistics, versions, and reading.
* The prototype scripts and the earlier layout comparison (per cycle, per year, mission) were in scratch space
  and are not kept.
