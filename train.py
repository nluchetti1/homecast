#!/usr/bin/env python3
"""
Train the local ML correction for the home location (run monthly by .github/workflows/train.yml).

Target:   hourly KCOI observations (Iowa Environmental Mesonet ASOS/AWOS archive), last TRAIN_DAYS days.
Inputs:   each model's day-1/2/3 forecast for that hour from Open-Meteo's previous-runs archive
          (archive depth checked 2026-12-18: GFS > 3 yr; ECMWF IFS 0.25, ICON, GEM, HRRR day-1 ~mid-2024;
          NBM Nov 2024; AIFS Jun 2025; RRFS Oct 2026 — missing history is simply NaN), plus cross-model
          mean/spread, wind direction, cloud, and hour/day-of-year terms (ml_features.py).
Model:    one HistGradientBoostingRegressor per target variable x lead day, fit to (obs − model mean),
          so the output is mean + learned correction.
Output:   models/<var>_d<lead>.joblib and data/ml_report.json (holdout skill vs the raw mean and best single model).

Later, when the Tempest is up, the hourly job adds a rolling KCOI→backyard offset on top of this.
"""
import json, os, sys, time
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo
import numpy as np
import joblib
from sklearn.ensemble import HistGradientBoostingRegressor

import fetch
from ml_features import ML_MODELS, ML_TARGETS, RAW_VARS, feature_names, build

HERE = os.path.dirname(os.path.abspath(__file__))
MODEL_DIR = os.path.join(HERE, "models")
LOC = dict(lat=28.4501, lon=-80.6893, tz="America/New_York")   # home
STATION = "KCOI"
TRAIN_DAYS = int(os.environ.get("TRAIN_DAYS", 730))
HOLDOUT_DAYS = 90
LEADS = [1, 2, 3]
HIST_IDS = {  # model key -> Open-Meteo ids, newest first; later ids fill gaps where earlier ones have no history
    "hrrr": ["ncep_hrrr_conus"], "rrfs": ["ncep_rrfs_conus"], "nbm": ["ncep_nbm_conus"], "gfs": ["gfs_global"],
    "ecmwf": ["ecmwf_ifs", "ecmwf_ifs025"], "aifs": ["ecmwf_aifs025_single"], "icon": ["icon_global"], "gem": ["gem_global"],
}
TZ = ZoneInfo(LOC["tz"])
log = fetch.log


def utc_axis(start, end):
    t, out = start, []
    while t <= end:
        out.append(t.strftime("%Y-%m-%dT%H:00")); t += timedelta(hours=1)
    return out


def pull_history(mid, start, end):
    """{(var, lead): {utc_key: value}} from the previous-runs API, in 180-day chunks."""
    out = {(v, d): {} for v in RAW_VARS for d in LEADS}
    hv = ",".join(f"{v}_previous_day{d}" for v in RAW_VARS for d in LEADS)
    t = start
    while t <= end:
        t2 = min(t + timedelta(days=179), end)
        try:
            j = fetch.get_json("https://previous-runs-api.open-meteo.com/v1/forecast",
                               dict(latitude=LOC["lat"], longitude=LOC["lon"], hourly=hv, models=mid,
                                    start_date=t.strftime("%Y-%m-%d"), end_date=t2.strftime("%Y-%m-%d"),
                                    temperature_unit="fahrenheit", wind_speed_unit="mph", timezone="GMT"))
            h = j["hourly"]
            for v in RAW_VARS:
                for d in LEADS:
                    for tk, x in zip(h["time"], h.get(f"{v}_previous_day{d}") or []):
                        if x is not None:
                            out[(v, d)][tk] = x
        except Exception as e:
            log("history chunk failed", mid, t.date(), e)
        t = t2 + timedelta(days=1)
        time.sleep(0.5)
    return out


def main():
    os.makedirs(MODEL_DIR, exist_ok=True)
    end = datetime.now(timezone.utc).replace(minute=0, second=0, microsecond=0) - timedelta(hours=1)
    start = (end - timedelta(days=TRAIN_DAYS)).replace(hour=0)
    axis = utc_axis(start, end)
    local = [datetime.strptime(k, "%Y-%m-%dT%H:00").replace(tzinfo=timezone.utc).astimezone(TZ).strftime("%Y-%m-%dT%H:00") for k in axis]

    # observations, binned to the top of the hour (UTC keys)
    class U:  # tiny shim so fetch's obs code bins in UTC
        def key(self, dt): return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:00")
    obs = fetch.obs_iem(U(), STATION, days=TRAIN_DAYS + 2)
    log("obs hours:", len(obs))
    if len(obs) < 24 * 60:
        log("not enough observations to train"); sys.exit(1)

    # model history
    hist = {}
    for key in ML_MODELS:
        merged = {(v, d): {} for v in RAW_VARS for d in LEADS}
        for mid in HIST_IDS[key]:
            h = pull_history(mid, start, end)
            for k, series in h.items():
                for tk, x in series.items():
                    merged[k].setdefault(tk, x)
        hist[key] = merged
        log(key, "history hours (T, day-1):", len(merged[("temperature_2m", 1)]))

    names = feature_names()
    hold_from = (end - timedelta(days=HOLDOUT_DAYS)).strftime("%Y-%m-%dT%H:00")
    report = dict(trained=datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%MZ"), station=STATION,
                  train_days=TRAIN_DAYS, holdout_days=HOLDOUT_DAYS, models={}, scores={})
    for d in LEADS:
        frame = {m: {v: [hist[m][(v, d)].get(k) for k in axis] for v in RAW_VARS} for m in ML_MODELS}
        X = build(frame, local)
        for v in ML_TARGETS:
            y = np.array([obs[k][v] if k in obs and obs[k][v] is not None else np.nan for k in axis])
            mean = X[:, names.index(f"mean:{v}")]
            nmod = np.column_stack([~np.isnan(X[:, names.index(f"{m}:{v}")]) for m in ML_MODELS]).sum(axis=1)
            ok = ~np.isnan(y) & ~np.isnan(mean) & (nmod >= 3)
            used = [i for i in range(X.shape[1]) if (~np.isnan(X[ok, i])).mean() > 0.05]   # drop features with no history
            span_days = (ok.nonzero()[0][-1] - ok.nonzero()[0][0]) / 24 if ok.any() else 0
            if span_days < 330:   # under a year, day-of-year terms just memorize last season; leave them out
                used = [i for i in used if not names[i].startswith("doy_")]
            Xu = X[:, used]
            tr = ok & (np.array(axis) < hold_from); te = ok & (np.array(axis) >= hold_from)
            if tr.sum() < 24 * 45 or te.sum() < 24 * 14:
                log("skip", v, d, "train/test hours", tr.sum(), te.sum()); continue

            def fit(mask):
                m = HistGradientBoostingRegressor(loss="absolute_error", learning_rate=0.05, max_iter=600, max_leaf_nodes=31,
                                                  min_samples_leaf=40, l2_regularization=1.0, early_stopping=True,
                                                  validation_fraction=0.15, n_iter_no_change=30, random_state=0)
                m.fit(Xu[mask], y[mask] - mean[mask]); return m

            m_hold = fit(tr)
            pred = mean[te] + m_hold.predict(Xu[te])
            if v == "wind_speed_10m":
                pred = np.maximum(pred, 0)
            mae = lambda a: float(np.nanmean(np.abs(a - y[te])))
            singles = {}
            for mk in ML_MODELS:
                col = X[te, names.index(f"{mk}:{v}")]
                if (~np.isnan(col)).mean() > 0.8:
                    singles[mk] = round(mae(col), 2)
            best = min(singles, key=singles.get) if singles else None
            sc = dict(n_train=int(tr.sum()), n_holdout=int(te.sum()), ml=round(mae(pred), 2), raw_mean=round(mae(mean[te]), 2),
                      best_model=best, best_model_mae=singles.get(best), singles=singles,
                      ml_bias=round(float(np.mean(pred - y[te])), 2), raw_mean_bias=round(float(np.mean(mean[te] - y[te])), 2))
            # deploy only if it beats the plain model mean on unseen data by at least 2%
            sc["deployed"] = bool(sc["ml"] <= 0.98 * sc["raw_mean"])
            sc["seasonal_terms"] = bool(span_days >= 330)
            report["scores"].setdefault(v, {})[str(d)] = sc
            log(f"{v} d{d}: ML {sc['ml']}  raw mean {sc['raw_mean']}  best {best} {sc['best_model_mae']}  "
                f"(holdout {te.sum()} h) -> {'deployed' if sc['deployed'] else 'NOT deployed'}")
            path = os.path.join(MODEL_DIR, f"{v}_d{d}.joblib")
            if not sc["deployed"]:
                if os.path.exists(path):
                    os.remove(path)
                continue

            final = fit(ok)   # refit on everything for live use
            joblib.dump(dict(model=final, used=used, features=names, var=v, lead=d, trained_through=axis[-1]), path, compress=3)
            report["models"][f"{v}_d{d}"] = os.path.basename(path)
    os.makedirs(os.path.join(HERE, "data"), exist_ok=True)
    fetch.save(os.path.join(HERE, "data", "ml_report.json"), report)
    if not report["models"]:
        sys.exit(1)


if __name__ == "__main__":
    main()
