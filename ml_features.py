"""
Feature builder shared by train.py (history) and fetch.py (live), so both see exactly the same inputs.

A "frame" is a dict: model_key -> {var -> list of floats/None}, all on one hourly time axis,
plus `local_times` (list of 'YYYY-MM-DDTHH:00' in the location's local time zone).
"""
import math
import numpy as np

ML_MODELS = ["hrrr", "rrfs", "nbm", "gfs", "ecmwf", "aifs", "icon", "gem"]
ML_TARGETS = ["temperature_2m", "dew_point_2m", "wind_speed_10m"]
RAW_VARS = ["temperature_2m", "dew_point_2m", "wind_speed_10m", "wind_direction_10m", "cloud_cover"]


def feature_names():
    names = []
    for m in ML_MODELS:
        for v in ["temperature_2m", "dew_point_2m", "wind_speed_10m", "cloud_cover"]:
            names.append(f"{m}:{v}")
    for v in ML_TARGETS:
        names += [f"mean:{v}", f"sd:{v}"]
    names += ["mean:cloud_cover", "wdir_sin", "wdir_cos", "hour_sin", "hour_cos", "doy_sin", "doy_cos"]
    return names


def _nan(x):
    return np.nan if x is None else float(x)


def build(frame, local_times):
    """Return an (n_hours, n_features) float array; NaN where a model or value is missing."""
    names = feature_names()
    n = len(local_times)
    X = np.full((n, len(names)), np.nan)
    col = {name: i for i, name in enumerate(names)}
    for m in ML_MODELS:
        f = frame.get(m)
        if not f:
            continue
        for v in ["temperature_2m", "dew_point_2m", "wind_speed_10m", "cloud_cover"]:
            arr = f.get(v)
            if arr is not None:
                X[:, col[f"{m}:{v}"]] = [_nan(x) for x in arr]
    for v in ML_TARGETS + ["cloud_cover"]:
        block = np.column_stack([X[:, col[f"{m}:{v}"]] for m in ML_MODELS])
        X[:, col[f"mean:{v}"]] = _nanmean_rows(block)
        if v in ML_TARGETS:
            X[:, col[f"sd:{v}"]] = _nanstd_rows(block)
    # speed-weighted vector-mean wind direction across models
    u = np.zeros(n); w = np.zeros(n); k = np.zeros(n)
    for m in ML_MODELS:
        f = frame.get(m) or {}
        s, d = f.get("wind_speed_10m"), f.get("wind_direction_10m")
        if s is None or d is None:
            continue
        s = np.array([_nan(x) for x in s]); d = np.array([_nan(x) for x in d])
        ok = ~np.isnan(s) & ~np.isnan(d)
        u[ok] += s[ok] * np.sin(np.radians(d[ok])); w[ok] += s[ok] * np.cos(np.radians(d[ok])); k[ok] += 1
    ang = np.arctan2(u, w)
    has = k > 0
    X[has, col["wdir_sin"]] = np.sin(ang[has]); X[has, col["wdir_cos"]] = np.cos(ang[has])
    for i, t in enumerate(local_times):
        h = int(t[11:13]); mo = int(t[5:7]); dd = int(t[8:10])
        doy = (_cum_days[mo - 1] + dd)
        X[i, col["hour_sin"]] = math.sin(2 * math.pi * h / 24); X[i, col["hour_cos"]] = math.cos(2 * math.pi * h / 24)
        X[i, col["doy_sin"]] = math.sin(2 * math.pi * doy / 365.25); X[i, col["doy_cos"]] = math.cos(2 * math.pi * doy / 365.25)
    return X


_cum_days = [0, 31, 59, 90, 120, 151, 181, 212, 243, 273, 304, 334]


def _nanmean_rows(block):
    cnt = (~np.isnan(block)).sum(axis=1)
    s = np.nansum(block, axis=1)
    out = np.full(block.shape[0], np.nan)
    out[cnt > 0] = s[cnt > 0] / cnt[cnt > 0]
    return out


def _nanstd_rows(block):
    m = _nanmean_rows(block)
    cnt = (~np.isnan(block)).sum(axis=1)
    out = np.full(block.shape[0], np.nan)
    ok = cnt > 1
    dev = np.where(np.isnan(block), 0, (block - m[:, None]) ** 2)
    out[ok] = np.sqrt(dev[ok].sum(axis=1) / cnt[ok])
    return out
