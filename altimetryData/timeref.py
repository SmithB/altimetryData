"""
Time reference for the database.

delta_time is defined as in ICESat-2 products: GPS seconds since the ATLAS SDP epoch, 2018-01-01T00:00:00 UTC
(GPS second 1198800018).  Because it counts GPS seconds, the difference between two delta_time values is the
true elapsed time, including any leap seconds between them.  GPS - UTC has been 18 s since 2017-01-01, so for
a later measurement delta_time equals the UTC seconds since 2018-01-01; for an earlier one, delta_time is more
negative than the UTC difference from 2018-01-01 by the number of leap seconds inserted in between (10 for the
first half of 1993).

Conversions:
    utc_datetime_from_delta_time: UTC datetime64
    decimal_year_utc: 2000 + UTC seconds since 2000-01-01 (leap seconds not counted) / (365.25 days), the
        decimal year of altimetryFit's 'time' (for 2017 on, 2018 + 0.5/365.25 + delta_time / (365.25 days))
    year_from_delta_time: 2018 + delta_time / (365.25 days), an approximate year used as the epoch of the
        reference-frame conversion; it is 12 h (plus the leap seconds) earlier than decimal_year_utc

time_metadata(sensor) describes all of this (and the source of the sensor's times, SOURCE_TIME) for the
metadata of the data files, manifest.json, and the database README.
"""

import numpy as np

GPS_EPOCH = np.datetime64("1980-01-06T00:00:00", "ns")
ATLAS_SDP_EPOCH_GPS = 1198800018.0
SECONDS_PER_YEAR = 24 * 3600 * 365.25
# 2000-01-01T00:00:00 UTC as UTC seconds since the GPS epoch (leap seconds not counted)
UTC_SECONDS_2000 = 630720000.0
# stored delta_time values are rounded to this binary grid (s); see database.QUANTUM
DELTA_TIME_QUANTUM = 2.0 ** -14

# GPS seconds at which each leap second took effect (1981-07-01 ... 2017-01-01); GPS - UTC = 18 s since 2017
LEAPS_GPS = np.array([46828800, 78364801, 109900802, 173059203, 252028804, 315187205, 346723206, 393984007,
                      425520008, 457056009, 504489610, 551750411, 599184012, 820108813, 914803214, 1025136015,
                      1119744016, 1167264017], dtype=np.float64)
# the same instants as UTC seconds since the GPS epoch (k leap seconds had been inserted before leap k)
LEAPS_UTC = LEAPS_GPS - np.arange(LEAPS_GPS.size)

# where each sensor's delta_time comes from (sensors processed elsewhere, e.g. CS2_proc, add theirs)
SOURCE_TIME = {
    "ATM_wide": "time_hhmmss of each shot (qi and HDF5 files): GPS time of day on the date in the file name",
    "ATM_narrow": "time_hhmmss of each shot (qi and HDF5 files): GPS time of day on the date in the file name",
    "ICESat": ("Data_40HZ/Time/d_UTCTime_40: UTC seconds since 2000-01-01T12:00:00, treated as UTC without leap "
               "seconds (a +/-1 s ambiguity after the 2005 and 2008 leap seconds)"),
    "LVIS": "TIME: UTC seconds of day on the date in the file name (times past midnight continue the day)",
    "LVIS_GH": "TIME: UTC seconds of day on the date in the file name (times past midnight continue the day)",
}


def gps_minus_utc_at_gps(gps_seconds):
    return np.searchsorted(LEAPS_GPS, np.asarray(gps_seconds, dtype=np.float64), side="right").astype(np.float64)


def gps_minus_utc_at_utc(utc_seconds):
    return np.searchsorted(LEAPS_UTC, np.asarray(utc_seconds, dtype=np.float64), side="right").astype(np.float64)


def utc_seconds_since_gps_epoch(t):
    """UTC seconds (no leap seconds counted) since 1980-01-06 for datetime64 values"""
    return (np.asarray(t, dtype="datetime64[ns]") - GPS_EPOCH) / np.timedelta64(1, "s")


def utc_to_gps(utc_seconds):
    """GPS seconds from UTC seconds since 1980-01-06 (leap seconds not counted)"""
    utc_seconds = np.asarray(utc_seconds, dtype=np.float64)
    return utc_seconds + gps_minus_utc_at_utc(utc_seconds)


def gps_to_utc_datetime(gps_seconds):
    gps_seconds = np.asarray(gps_seconds, dtype=np.float64)
    utc = gps_seconds - gps_minus_utc_at_gps(gps_seconds)
    return GPS_EPOCH + np.round(utc * 1e9).astype("timedelta64[ns]")


def delta_time_from_gps(gps_seconds):
    return np.asarray(gps_seconds, dtype=np.float64) - ATLAS_SDP_EPOCH_GPS


def delta_time_from_utc_datetime(t):
    return delta_time_from_gps(utc_to_gps(utc_seconds_since_gps_epoch(t)))


def utc_datetime_from_delta_time(delta_time):
    """UTC datetime64[ns] of delta_time values"""
    return gps_to_utc_datetime(np.asarray(delta_time, dtype=np.float64) + ATLAS_SDP_EPOCH_GPS)


def decimal_year_utc(delta_time):
    """
    2000 + UTC seconds since 2000-01-01T00:00:00 (leap seconds not counted) / (365.25 days): the decimal year of
    altimetryFit's 'time' (read_ICESat2, read_CS2_data), which pyTMD takes as UTC.  For 2017 on this is
    2018 + 0.5/365.25 + delta_time / (365.25 days)
    """
    gps = np.asarray(delta_time, dtype=np.float64) + ATLAS_SDP_EPOCH_GPS
    return 2000.0 + (gps - gps_minus_utc_at_gps(gps) - UTC_SECONDS_2000) / SECONDS_PER_YEAR


def year_from_delta_time(delta_time):
    """
    2018 + delta_time / (365.25 days): an approximate year, used as the epoch of the reference-frame
    conversion.  It is 12 h (plus the leap seconds since the measurement) earlier than decimal_year_utc; the
    year of each data file is the UTC calendar year instead (database.calendar_year)
    """
    return 2018.0 + np.asarray(delta_time, dtype=np.float64) / SECONDS_PER_YEAR


def time_metadata(sensor=None):
    """
    the time conventions of a database, for the 'time' entry of the data-file metadata, manifest.json, and the
    README; with the source of the sensor's times if SOURCE_TIME has it
    """
    meta = {
        "column": "delta_time",
        "definition": ("GPS seconds since 2018-01-01T00:00:00 UTC (the ATLAS SDP epoch, GPS second 1198800018), "
                       "as ICESat-2 delta_time"),
        "units": "s",
        "time_scale": "GPS",
        "epoch_utc": "2018-01-01T00:00:00Z",
        "epoch_gps_seconds": ATLAS_SDP_EPOCH_GPS,
        "leap_seconds": ("counted: differences of delta_time are elapsed seconds.  GPS - UTC has been 18 s since "
                         "2017-01-01, so from then on delta_time equals the UTC seconds since 2018-01-01; before, "
                         "delta_time is more negative than the UTC difference from 2018-01-01 by the leap seconds "
                         "inserted in between (2 s in 2014, 5 s in 2005, 10 s in the first half of 1993)"),
        "quantum_s": DELTA_TIME_QUANTUM,
        "year_files": "each point is in the file of its UTC calendar year",
        "conversions": {
            "utc": ("altimetryData.timeref.utc_datetime_from_delta_time(delta_time); by hand, "
                    "UTC = 1980-01-06T00:00:00 + (delta_time + 1198800018 - (GPS - UTC)) s"),
            "decimal_year": ("altimetryData.timeref.decimal_year_utc(delta_time) = 2000 + UTC seconds since "
                             "2000-01-01 (leap seconds not counted) / (365.25 x 86400 s), the 'time' of "
                             "altimetryFit; from 2017 on, 2018 + 0.5/365.25 + delta_time / (365.25 x 86400 s)"),
        },
    }
    if sensor in SOURCE_TIME:
        meta["source_time"] = SOURCE_TIME[sensor]
    return meta
