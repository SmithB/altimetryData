# ICESat-2 ATL06 GeoParquet database: design and update strategy

Draft 3, 2026-12-16: implemented in `altimetryData/atl06t.py` and `scripts/build_ATL06T.py`; the file format is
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
* **Whole database:** Arctic 15.5 G rows x 47 B = 0.73 TB; Antarctic 44 G rows = 2.1 TB if its bytes per row
  are similar (the full build will tell).  That is about 2.8 TB, against 6.6 TB of HDF5.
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
* **Cold reads from ice1** will be slower than these cold reads from local NVMe; the full build will be
  measured there.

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
* **Initial build:** about 60 G rows, so roughly 400 core-hours at the test's rate: about 5 h on 80 workers,
  if ice1 keeps up with reading 6.6 TB.
* **A typical delivery** rebuilds two cycles per region (about 4 G rows): about 27 core-hours, and adds about
  200 GB of new files to the new version.
* **Closing a year** rebuilds the year from its cycle files (parquet, fast to read) and adds the year's size
  (about 100 + 280 GB) until older versions are deleted.

## Update procedure

One command per region builds the first version and every update (`scripts/build_ATL06T.py --region Arctic
--tiles .../Arctic/007 --root ... --work ...`):

1. **Scan.**  For each cycle directory, fingerprint the tiles: name, size, and mtime of every tile.  A cycle is
   dirty if it is new, its fingerprint differs from the one recorded in the current version, or `--cycles`
   names it.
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

**altimetryFit (not done yet).**  `read_ICESat2` gets an archive entry in the geoIndex json, e.g.
`"ICESat2_ATL06T": {"root": "/Volumes/ice1/ben/ATL06T/007/Arctic"}`.  Everything after the read (time, track
reconstruction, editing, blockmedian) is unchanged.  Queue-making scripts should resolve and pin the version,
and fits should record the version they read.

## Still open

1. **Antarctic bytes per row** are not yet measured.  Its rows are denser, especially near the pole hole.
2. **Space.**  ice1 is 95% full (11 TB free).  The database needs about 2.8 TB, plus the build's partitions
   (about two years of rows at a time, under 1 TB), plus about 0.2 TB per retained delivery and the
   year-closing churn.  Retiring the HDF5 tiles after validation frees 6.6 TB.
3. **Building on discover.**  The update script runs anywhere with the tiles, a copy of the current version,
   and committed code.  Fingerprints are of tile names, sizes, and mtimes, so the first delivery built from a
   different copy of the tiles has to name its changed cycles with `--cycles`.
4. **altimetryFit integration** (above).

## Code

* `altimetryData/atl06t.py`: the format (columns, rounding, names, calendar), tile extraction, file and
  statistics writing, versions, and `read_box`.
* `scripts/build_ATL06T.py`: initial builds and updates (planning, a memory-aware process pool, year-by-year
  building with partition cleanup, checks, `version.json`, publishing).
* `tests/test_atl06t.py`: synthetic tiles through extraction, building, statistics, versions, and reading.
* The prototype scripts and the earlier layout comparison (per cycle, per year, mission) were in scratch space
  and are not kept.
