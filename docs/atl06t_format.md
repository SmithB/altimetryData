# ATL06T format

ICESat-2 ATL06 land-ice segments as GeoParquet, in sliderule's S2 tile format (`sliderule/targets/atl06t`), built
from the pointCollection ATL06 tiles by `scripts/build_ATL06T.py` (code: `altimetryData/atl06t.py`).  The design
and its measurements are in `docs/icesat2_database_strategy.md`.

## Layout

One tree per ATL06 release and region (Arctic: EPSG:3413; Antarctic: EPSG:3031):

```
{root}/current -> v2026-12-16                    the newest published version
{root}/v2026-12-16/
    ATL06T_{YYYY}_S{cell}.parquet                closed year YYYY: every segment in the S2 level-7 cell
    ATL06T_{YYYY}_C{NN}_S{cell}.parquet          cycle NN's part of year YYYY, for years not yet closed
    ATL06S_{...}.parquet                         statistics of the data file with the same {...}
    version.json, README.md, atl06t_format.md
{root}/pins/{name}                               the version a production run uses
```

* **Names are computed.**  `{cell}` is the level-7 S2 cell id in 16 upper-case hex digits; `YYYY` is the UTC
  calendar year of the segments; `NN` the cycle.  A reader finds its files from an S2 covering of its box and the
  years of its time range; it needs no catalog.  `version.json` says which years are closed and which cycles
  each open year has, and saves existence checks.
* **A year is closed** when every cycle that overlaps it (`IS2` calendar, `atl06t.CYCLE_STARTS`) is present and
  complete.  It then has one file per cell; its cycle files are gone.  An open year has one file per cycle and
  cell.  A cycle that runs past 31 December has files in both years.
* **A cycle is complete** when a later cycle has tiles, or when a build was told so (`--complete_through`).
  `version.json` and each file's metadata carry the `complete` flag of every cycle.
* **Versions.**  Each version directory is a whole database.  An update starts a new version as hard links to
  the files of the current one, rewrites only the files that change (replacing the link in the new version),
  checks it, and then switches `current`.  Readers resolve `current` once; production runs record or pin the
  version they read (`atl06t.pin`).  The last three versions and pinned versions are kept.  Copies need
  `rsync -H`, and every version must stay on one filesystem.  How to run an update, here or on discover, is in
  `docs/icesat2_database_strategy.md` ("How to update the database").

## Data files

* **Rows**: one per ATL06 segment whose `h_li` is finite (rows whose `h_li` is NaN are dropped), sorted by
  `cell_id` (level-18 S2 cell) and then `time_ns`.
* **Row groups** never split a level-18 cell: about 8 MB in year files and 2 MB in cycle files (a cycle file holds
  about a quarter of a year's rows, so its row groups cover a similar area).
* **Footer statistics** only on `cell_id`, `time_ns`, `geometry.x`, and `geometry.y`.
* **Encoding**: zstd level 9; floats, `geometry.x/y`, and `time_ns` byte-stream-split; `cell_id` delta-encoded;
  other integers dictionary-encoded.
* **Rounding**: float columns are rounded to the power-of-2 grids below (largest change: half the step).
  `delta_time` and `time_ns` are not rounded.
* **Integers** hold the type's fill value where the tile had NaN: -128 (int8), -32768 (int16), -2147483648
  (int32), 255 (uint8), 65535 (uint16), 4294967295 (uint32).
* **Columns** (in file order; descriptions and units are also in each field's metadata):

| Column | Type | Rounded to | Units | Description |
|:--|:--|:--|:--|:--|
| `cell_id` | uint64 |  |  | S2 cell id at level 18 of the point, from the inverse projection of the stored x, y; the sort key, and the index when read with pandas |
| `time_ns` | int64 |  | ns | UTC time, ns since 1970-01-01T00:00:00Z, from delta_time (exact to its float64 value) |
| `geometry` | struct<x: double, y: double> | 2^-10 | m | GeoParquet native point: x, y in EPSG:3413 (Arctic) or EPSG:3031 (Antarctic), rounded to 2^-10 m |
| `h_li` | float | 2^-10 | m | ATL06 land_ice_segments/h_li: segment height above the WGS84 ellipsoid |
| `h_li_sigma` | float | 2^-12 | m | ATL06 h_li_sigma: expected precision of h_li |
| `atl06_quality_summary` | uint8 |  |  | ATL06 atl06_quality_summary: 0 no data-quality problem detected, 1 possible problems |
| `segment_id` | uint32 |  |  | ATL06 segment_id: along-track segment number (20 m segments) |
| `delta_time` | double |  | s | ATL06 delta_time: GPS seconds since 2018-01-01T00:00:00 UTC (not rounded) |
| `rgt` | uint16 |  |  | reference ground track |
| `cycle_number` | uint8 |  |  | 91-day repeat cycle |
| `spot` | uint8 |  |  | ATLAS spot number (1-6; 1, 3, and 5 are the strong beams) |
| `BP` | uint8 |  |  | beam pair, 1-3 (pointCollection) |
| `LR` | uint8 |  |  | beam of the pair: 0 left, 1 right (pointCollection) |
| `dh_fit_dx` | float | 2^-17 | m/m | ATL06 fit_statistics/dh_fit_dx: along-track slope |
| `dh_fit_dy` | float | 2^-17 | m/m | ATL06 fit_statistics/dh_fit_dy: across-track slope, from the beam pair |
| `h_rms_misfit` | float | 2^-12 | m | ATL06 fit_statistics/h_rms_misfit: RMS of the photon residuals from the segment fit |
| `h_robust_sprd` | float | 2^-12 | m | ATL06 fit_statistics/h_robust_sprd: robust spread of the photon residuals |
| `n_fit_photons` | int32 |  |  | ATL06 fit_statistics/n_fit_photons: photons in the final fit |
| `x_atc` | double | 2^-10 | m | ATL06 ground_track/x_atc: along-track distance from the equator crossing of the reference track |
| `y_atc` | float | 2^-10 | m | ATL06 ground_track/y_atc: across-track distance from the reference track |
| `sigma_geo_h` | float | 2^-12 | m | ATL06 sigma_geo_h: height error from geolocation and orbit uncertainty |
| `bsnow_conf` | int8 |  |  | ATL06 geophysical/bsnow_conf: blowing-snow confidence |
| `bsnow_h` | float | 2^-6 | m | ATL06 geophysical/bsnow_h: height of the blowing-snow layer top |
| `cloud_flg_asr` | int8 |  |  | ATL06 geophysical/cloud_flg_asr: cloud flag from surface reflectance |
| `cloud_flg_atm` | int8 |  |  | ATL06 geophysical/cloud_flg_atm: cloud flag from atmospheric backscatter |
| `dac` | float | 2^-10 | m | ATL06 geophysical/dac: dynamic atmosphere correction |
| `dh_fit_dx_sigma` | float | 2^-17 | m/m | ATL06 fit_statistics/dh_fit_dx_sigma: precision of dh_fit_dx |
| `h_mean` | float | 2^-10 | m | ATL06 fit_statistics/h_mean: mean height of the fit photons |
| `min_along_track_dh` | float | 2^-10 | m | smallest height difference from the neighboring segments of the beam after removing the along-track slope (pointCollection) |
| `n_pixels` | int16 |  |  | active detector pixels of the beam: 16 strong, 4 weak (pointCollection) |
| `r_eff` | float | 2^-10 |  | ATL06 geophysical/r_eff: effective surface reflectance |
| `ref_azimuth` | float | 2^-12 | degrees | ATL06 ground_track/ref_azimuth: azimuth of the pointing vector |
| `ref_coelv` | float | 2^-12 | degrees | ATL06 ground_track/ref_coelv: coelevation of the pointing vector |
| `seg_azimuth` | float | 2^-12 | degrees | ATL06 ground_track/seg_azimuth: azimuth of the track |
| `sigma_geo_at` | float | 2^-12 | m | ATL06 ground_track/sigma_geo_at: along-track geolocation error |
| `sigma_geo_r` | float | 2^-12 | m | radial orbit error: the constant 0.03 m placeholder that pointCollection writes, not an ATL06 value |
| `sigma_geo_xt` | float | 2^-12 | m | ATL06 ground_track/sigma_geo_xt: across-track geolocation error |
| `signal_selection_source` | int8 |  |  | ATL06 fit_statistics/signal_selection_source: signal-selection method of the segment |
| `snr_significance` | float | 2^-16 |  | ATL06 fit_statistics/snr_significance: probability that the signal-to-noise ratio arises from noise |
| `tide_ocean` | float | 2^-10 | m | ATL06 geophysical/tide_ocean: ocean tide |
| `valid` | bool |  |  | pointCollection's valid flag |
| `w_surface_window_final` | float | 2^-8 | m | ATL06 fit_statistics/w_surface_window_final: width of the final surface window |

* **Metadata** (`altimetry_data` key, JSON): product, format version, release, region, CRS, cell, year, cycle
  (null in a year file), rows, `cycles` (`{cycle: {rows, complete}}`), sort order, row-group target, footer
  statistics, rounding steps, integer fills, time conventions, `source_granules` (the ATL06 granules whose
  segments are in the file), and the code (`repository`, `commit`, `dirty`) and time that wrote the file.  The
  `geo` key holds the GeoParquet 1.1 metadata (native point encoding, PROJJSON CRS, bbox); `pandas` makes
  `cell_id` the index; `gdal:schema` gives column comments to GDAL and QGIS.

## Statistics files

`ATL06S_{...}.parquet` summarizes the data file `ATL06T_{...}.parquet` by S2 cell at levels 7-12, one row group
per level (coarsest first; `row_group_of_level` in the metadata), with footer statistics on `level` and
`cell_id`.  Each row is a cell that holds data: `cell_id`, `level`, `row_count`, `row_group_start` and
`row_group_end` (inclusive) of the data file's row groups that hold the cell, `time_ns_min/max/mean`, and
`{column}_min/_max/_mean` of `lat`, `lon` (inverse projection of x, y), `x`, `y`, and every numeric column but
`cell_id` and `segment_id` (integer fills and NaN excluded).

## Reading

```python
from altimetryData import atl06t
D = atl06t.read_box('/Volumes/ice1/ben/ATL06T/007/Arctic', bbox=(xmin, ymin, xmax, ymax),
                    time_range=(2021.0, 2023.0), columns=['h_li', 'h_li_sigma', 'delta_time', ...])
```

returns a `pointCollection.data` (or a dict of arrays with `as_pointCollection=False`).  `time_range` is in
decimal years as altimetryFit's `time` (`timeref.decimal_year_utc`), or datetime64.  `version=` selects a
version or a pin; `exclude_incomplete=True` drops cycles not yet complete.  The reader covers the box with
level-7 cells (s2geometry's region coverer), opens the year or cycle files of the years in the time range,
picks row groups from the level-12 statistics (or, with `strategy='footer'`, from the footer statistics), and
reads them in parallel.

`cells=` limits a read to a footprint within the box, given as S2 cell ids of any levels up to 18: only the
files, row groups (by the statistics' level-12 cells, or by `cell_id` in the footer), and rows (by `cell_id`)
that meet the cells are read.  `atl06t.cells_for_points(x, y, epsg)` gives the level-12 cells holding a set of
projected points, with their neighbours: for points spaced less than a cell (about 2 km) apart over an area,
a superset of the cells that meet the area.

Without this package: list the files from the names, filter row groups on the footer statistics of
`geometry.x/y` and `time_ns`, and filter rows on the same columns (e.g. duckdb, or pyarrow's dataset filters).
