#!/usr/bin/env python3
"""
Ambrosia Wx data builder. Run hourly by GitHub Actions; writes data/latest.json for index.html.

Sources (all endpoints and IDs probed live 2026-12-17):
  * Deterministic models ......... Open-Meteo forecast API
  * Run init times ................ Open-Meteo /data/<model>/static/meta.json
  * Time-lagged HRRR / RRFS ....... Open-Meteo single-runs API (run=YYYY-MM-DDTHH:00)
  * GEFS 0.25 (31) / ECMWF ENS (51) Open-Meteo ensemble API -> mean, p10, p90
  * REFS weighted mean ............ NOMADS refs.YYYYMMDD/HH/ensprod/refs.tHHz.mean.fNN.conus.grib2,
                                    GRIB messages pulled by byte range from the .idx, point via eccodes
  * Verification .................. Open-Meteo previous-runs API (deterministic models) and a rolling
                                    archive this script keeps (ensemble means, REFS, time-lagged means),
                                    scored against KCOI obs from the Iowa Environmental Mesonet ASOS/AWOS archive (KXMR fallback,
                                    api.weather.gov as a 7-day last resort), over both 7- and 30-day windows
"""
import json, math, os, sys, time, statistics
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo
import requests

LAT, LON = 28.4501, -80.6893          # 5120 Ambrosia Ln (Esri geocode, score 100)
TZ = ZoneInfo("America/New_York")
TZ_NAME = "America/New_York"
OUT_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data")
UA = {"User-Agent": "AmbrosiaWx/1.0 (personal forecast page; github.com/nluchetti1)"}
UNITS = dict(temperature_unit="fahrenheit", wind_speed_unit="mph", precipitation_unit="inch", timezone=TZ_NAME)

VARS = ["temperature_2m", "dew_point_2m", "relative_humidity_2m", "precipitation", "precipitation_probability",
        "cloud_cover", "wind_speed_10m", "wind_direction_10m", "wind_gusts_10m", "cape"]
VERIF_VARS = ["temperature_2m", "dew_point_2m", "wind_speed_10m"]
LEADS = [1, 2, 3]
WINDOWS = [7, 30]          # verification windows, days

DET = [  # key, name, Open-Meteo model id, meta folder
    ("hrrr",  "HRRR",       "ncep_hrrr_conus",      "ncep_hrrr_conus"),
    ("rrfs",  "RRFS",       "ncep_rrfs_conus",      "ncep_rrfs_conus"),
    ("nbm",   "NBM",        "ncep_nbm_conus",       "ncep_nbm_conus"),
    ("gfs",   "GFS",        "gfs_global",           "ncep_gfs013"),
    ("ecmwf", "ECMWF IFS",  "ecmwf_ifs",            "ecmwf_ifs"),
    ("aifs",  "ECMWF AIFS", "ecmwf_aifs025_single", "ecmwf_aifs025_single"),
    ("icon",  "ICON",       "icon_global",          "dwd_icon_global_native"),
    ("gem",   "GEM",        "gem_global",           "cmc_gem_gdps_15km"),
]
LAGGED = {  # parent key -> (model id, how many runs incl. latest, hours back to search)
    "hrrr": ("ncep_hrrr_conus", 4, 10),
    "rrfs": ("ncep_rrfs_conus", 3, 20),
}
ENS = [  # key, name, ensemble model id, meta folder, family colour parent
    ("gefs", "GEFS mean", "gfs025",       "ncep_gefs025",           "gfs"),
    ("eps",  "EPS mean",  "ecmwf_ifs025", "ecmwf_ifs025_ensemble",  "ecmwf"),
]
ENS_VARS = ["temperature_2m", "dew_point_2m", "precipitation", "cloud_cover", "wind_speed_10m",
            "wind_direction_10m", "wind_gusts_10m", "cape"]

NOMADS = "https://nomads.ncep.noaa.gov/pub/data/nccf/com/refs/prod"
REFS_FHRS = list(range(3, 61, 3))
REFS_FIELDS = {  # idx match (variable:level) -> (output var, converter)
    "TMP:2 m above ground":  ("temperature_2m", lambda k: (k - 273.15) * 9 / 5 + 32),
    "DPT:2 m above ground":  ("dew_point_2m",   lambda k: (k - 273.15) * 9 / 5 + 32),
    "WIND:10 m above ground": ("wind_speed_10m", lambda ms: ms * 2.236936),
    "TCDC:entire atmosphere (considered as a single layer)": ("cloud_cover", lambda p: p),
    "CAPE:surface":          ("cape",           lambda j: j),
    "APCP:surface":          ("precipitation",  lambda mm: mm / 25.4),
}

S = requests.Session(); S.headers.update(UA)


def log(*a): print(*a, file=sys.stderr, flush=True)


def get_json(url, params=None, tries=3):
    for i in range(tries):
        try:
            r = S.get(url, params=params, timeout=60)
            if r.status_code == 200:
                return r.json()
            try:
                reason = r.json().get("reason") or r.json().get("detail")
            except Exception:
                reason = r.text[:200]
            if r.status_code in (400, 404):
                raise ValueError(f"{r.status_code}: {reason}")
            log("retry", url, r.status_code, reason)
        except ValueError:
            raise
        except Exception as e:
            log("retry", url, e)
        time.sleep(2 * (i + 1))
    raise RuntimeError(f"failed after {tries} tries: {url}")


def load(path, default):
    try:
        with open(path) as f:
            return json.load(f)
    except Exception:
        return default


def local_key(dt_utc):
    return dt_utc.astimezone(TZ).strftime("%Y-%m-%dT%H:00")


def align(src_times, src_vals, times):
    idx = {t: i for i, t in enumerate(src_times)}
    return [src_vals[idx[t]] if t in idx else None for t in times]


def rnd(v, n=2):
    return None if v is None or (isinstance(v, float) and math.isnan(v)) else round(v, n)


def run_meta(folder, host="https://api.open-meteo.com"):
    try:
        j = get_json(f"{host}/data/{folder}/static/meta.json")
        return datetime.fromtimestamp(j["last_run_initialisation_time"], timezone.utc).strftime("%Y-%m-%dT%H:%MZ")
    except Exception as e:
        log("meta failed", folder, e)
        return None


# ---------------------------------------------------------------- deterministic
def fetch_det():
    out, times = {}, None
    for key, name, mid, meta in DET:
        try:
            j = get_json("https://api.open-meteo.com/v1/forecast",
                         dict(latitude=LAT, longitude=LON, hourly=",".join(VARS), models=mid, forecast_days=5, **UNITS))
            h = j["hourly"]
            if times is None:
                times = h["time"]
            series = {v: align(h["time"], h.get(v) or [None] * len(h["time"]), times) for v in VARS}
            if not any(x is not None for x in series["temperature_2m"]):
                raise ValueError("no data")
            out[key] = dict(name=name, kind="det", family=key, run=run_meta(meta), series=series)
        except Exception as e:
            log("det failed", key, e)
            out[key] = dict(name=name, kind="det", family=key, error=str(e))
    return out, times


# ---------------------------------------------------------------- time-lagged
def fetch_lagged(times, det):
    out = {}
    now = datetime.now(timezone.utc).replace(minute=0, second=0, microsecond=0)
    for parent, (mid, want, back) in LAGGED.items():
        runs = []
        for h in range(0, back + 1):
            if len(runs) >= want:
                break
            rt = now - timedelta(hours=h)
            try:
                j = get_json("https://single-runs-api.open-meteo.com/v1/forecast",
                             dict(latitude=LAT, longitude=LON, hourly=",".join(VARS), models=mid,
                                  run=rt.strftime("%Y-%m-%dT%H:00"), forecast_hours=84, **UNITS))
                hh = j["hourly"]
                ser = {v: align(hh["time"], hh.get(v) or [None] * len(hh["time"]), times) for v in VARS}
                if sum(x is not None for x in ser["temperature_2m"]) < 6:
                    continue
                runs.append(dict(run=rt.strftime("%Y-%m-%dT%H:%MZ"), series=ser))
            except ValueError:
                continue  # run not available
            except Exception as e:
                log("lagged error", mid, rt, e)
        if not runs:
            continue
        mean = {}
        for v in VARS:
            col = []
            for k in range(len(times)):
                xs = [r["series"][v][k] for r in runs if r["series"][v][k] is not None]
                if v == "wind_direction_10m":
                    col.append(None)  # filled below from vector mean
                else:
                    col.append(sum(xs) / len(xs) if xs else None)
            mean[v] = col
        # vector-mean direction weighted by speed
        for k in range(len(times)):
            u = w = 0.0; n = 0
            for r in runs:
                s, d = r["series"]["wind_speed_10m"][k], r["series"]["wind_direction_10m"][k]
                if s is not None and d is not None:
                    u += s * math.sin(math.radians(d)); w += s * math.cos(math.radians(d)); n += 1
            mean["wind_direction_10m"][k] = (math.degrees(math.atan2(u, w)) + 360) % 360 if n else None
        name = det[parent]["name"]
        out[parent + "_tl"] = dict(name=f"{name} TL mean", kind="tl", family=parent, run=runs[0]["run"],
                                   members=[dict(run=r["run"], temperature_2m=r["series"]["temperature_2m"],
                                                 precipitation=r["series"]["precipitation"]) for r in runs],
                                   n_members=len(runs), series=mean)
    return out


# ---------------------------------------------------------------- GEFS / EPS
def pct(xs, q):
    xs = sorted(xs); k = (len(xs) - 1) * q; f = math.floor(k); c = math.ceil(k)
    return xs[f] if f == c else xs[f] + (xs[c] - xs[f]) * (k - f)


def fetch_ens(times):
    out = {}
    for key, name, mid, meta, fam in ENS:
        try:
            j = get_json("https://ensemble-api.open-meteo.com/v1/ensemble",
                         dict(latitude=LAT, longitude=LON, hourly=",".join(ENS_VARS), models=mid, forecast_days=5, **UNITS))
            h = j["hourly"]
            series, p10, p90, nmem = {}, {}, {}, 0
            for v in ENS_VARS:
                cols = [h[k] for k in h if k == v or k.startswith(v + "_member")]
                nmem = max(nmem, len(cols))
                m, lo, hi = [], [], []
                for i in range(len(h["time"])):
                    xs = [c[i] for c in cols if c[i] is not None]
                    if v == "wind_direction_10m":
                        if xs:
                            u = sum(math.sin(math.radians(x)) for x in xs); w = sum(math.cos(math.radians(x)) for x in xs)
                            m.append((math.degrees(math.atan2(u, w)) + 360) % 360)
                        else:
                            m.append(None)
                        lo.append(None); hi.append(None); continue
                    m.append(sum(xs) / len(xs) if xs else None)
                    lo.append(pct(xs, .1) if len(xs) > 2 else None); hi.append(pct(xs, .9) if len(xs) > 2 else None)
                series[v] = align(h["time"], m, times)
                p10[v] = align(h["time"], lo, times); p90[v] = align(h["time"], hi, times)
            # probability of >=0.01" in each hour from the members
            cols = [h[k] for k in h if k == "precipitation" or k.startswith("precipitation_member")]
            pop = [round(100 * sum(1 for c in cols if c[i] is not None and c[i] >= 0.01) / max(1, sum(1 for c in cols if c[i] is not None)))
                   if any(c[i] is not None for c in cols) else None for i in range(len(h["time"]))]
            series["precipitation_probability"] = align(h["time"], pop, times)
            series["relative_humidity_2m"] = [None] * len(times)
            out[key] = dict(name=name, kind="ens", family=fam, run=run_meta(meta, "https://ensemble-api.open-meteo.com"),
                            n_members=nmem, series=series, p10=p10, p90=p90)
        except Exception as e:
            log("ens failed", key, e)
            out[key] = dict(name=name, kind="ens", family=fam, error=str(e))
    return out


# ---------------------------------------------------------------- REFS mean (NOMADS GRIB)
def refs_latest_cycle():
    now = datetime.now(timezone.utc)
    for back in range(0, 36, 6):
        t = now - timedelta(hours=back)
        cyc = t.replace(hour=(t.hour // 6) * 6, minute=0, second=0, microsecond=0)
        url = f"{NOMADS}/refs.{cyc:%Y%m%d}/{cyc:%H}/ensprod/refs.t{cyc:%H}z.mean.f60.conus.grib2.idx"
        r = S.head(url, timeout=30)
        if r.status_code == 200:
            return cyc
        time.sleep(0.3)
    return None


def parse_idx(text):
    lines = [l for l in text.strip().split("\n") if l]
    recs = []
    for i, l in enumerate(lines):
        p = l.split(":")
        start = int(p[1])
        end = int(lines[i + 1].split(":")[1]) - 1 if i + 1 < len(lines) else None
        recs.append(dict(var=p[3], level=p[4], fcst=p[5], start=start, end=end))
    return recs


def refs_point(msg_bytes):
    import eccodes
    gid = eccodes.codes_new_from_message(msg_bytes)
    try:
        near = eccodes.codes_grib_find_nearest(gid, LAT, LON)[0]
        return float(near["value"]), dict(lat=near["lat"], lon=near["lon"], km=near["distance"])
    finally:
        eccodes.codes_release(gid)


def fetch_refs(times, cache_path):
    cache = load(cache_path, {})
    cyc = refs_latest_cycle()
    if cyc is None:
        return cache.get("source"), "no REFS cycle found"
    cyc_s = cyc.strftime("%Y-%m-%dT%H:%MZ")
    if cache.get("cycle") == cyc_s and cache.get("source"):
        src = cache["source"]
        # re-align to the current time axis
        src["series"] = {v: align(cache["times"], s, times) for v, s in cache["raw"].items()}
        return src, None
    base = f"{NOMADS}/refs.{cyc:%Y%m%d}/{cyc:%H}/ensprod/refs.t{cyc:%H}z.mean"
    pts, gridpt = {}, None  # local time key -> {var: value}
    for f in REFS_FHRS:
        try:
            r = S.get(f"{base}.f{f:02d}.conus.grib2.idx", timeout=60); r.raise_for_status()
            recs = parse_idx(r.text)
            want = []
            for rec in recs:
                k = f"{rec['var']}:{rec['level']}"
                if k not in REFS_FIELDS:
                    continue
                if rec["var"] == "APCP":
                    if rec["fcst"] != f"{f - 3}-{f} hour acc fcst":
                        continue
                elif rec["fcst"] != f"{f} hour fcst":
                    continue
                want.append(rec)
            valid = local_key(cyc + timedelta(hours=f))
            row = pts.setdefault(valid, {})
            for rec in want:
                rng = f"bytes={rec['start']}-{rec['end'] if rec['end'] is not None else ''}"
                g = S.get(f"{base}.f{f:02d}.conus.grib2", headers={"Range": rng}, timeout=120); g.raise_for_status()
                val, gp = refs_point(g.content)
                gridpt = gridpt or gp
                var, conv = REFS_FIELDS[f"{rec['var']}:{rec['level']}"]
                row[var] = conv(val)
                time.sleep(0.25)
        except Exception as e:
            log("refs fhr failed", f, e)
    if not pts:
        return cache.get("source"), "REFS download failed"
    # interpolate 3-hourly points to hourly; spread 3-h precip evenly
    keys = sorted(pts)
    raw = {v: [None] * len(times) for v in VARS}
    tindex = {t: i for i, t in enumerate(times)}
    for a, b in zip(keys, keys[1:]):
        ia, ib = tindex.get(a), tindex.get(b)
        if ia is None or ib is None:
            continue
        for v in ["temperature_2m", "dew_point_2m", "wind_speed_10m", "cloud_cover", "cape"]:
            va, vb = pts[a].get(v), pts[b].get(v)
            if va is None or vb is None:
                continue
            for k in range(ia, ib + 1):
                raw[v][k] = va + (vb - va) * (k - ia) / (ib - ia)
        p = pts[b].get("precipitation")
        if p is not None:
            for k in range(ia + 1, ib + 1):
                raw["precipitation"][k] = p / (ib - ia)
    # first 3-h precip window (f00-f03)
    if keys and keys[0] in tindex and pts[keys[0]].get("precipitation") is not None:
        i0 = tindex[keys[0]]
        for k in range(max(0, i0 - 2), i0 + 1):
            raw["precipitation"][k] = pts[keys[0]]["precipitation"] / 3
    src = dict(name="REFS mean", kind="ens", family="rrfs", run=cyc_s, n_members=None,
               note=f"weighted ensemble mean, 3-hourly GRIB interpolated to hourly; grid point {gridpt}", series=raw)
    json.dump(dict(cycle=cyc_s, times=times, raw=raw, source=src), open(cache_path, "w"))
    return src, None


# ---------------------------------------------------------------- observations
def _bin(rows):
    """rows: iterable of (utc datetime, tempF, dewF, wind mph) -> {local hour key: rec} keeping the ob nearest the top of the hour."""
    best = {}
    for t, T, Td, W in rows:
        top = (t + timedelta(minutes=30)).replace(minute=0, second=0, microsecond=0)
        dt = abs((t - top).total_seconds())
        if dt > 1200 or (T is None and W is None):
            continue
        k = local_key(top)
        if k not in best or dt < best[k]["dt"]:
            best[k] = dict(dt=dt, temperature_2m=T, dew_point_2m=Td, wind_speed_10m=W)
    return best


def obs_iem(st, days=32):
    end = datetime.now(timezone.utc) + timedelta(days=1); beg = end - timedelta(days=days + 1)
    params = [("station", st), ("data", "tmpf"), ("data", "dwpf"), ("data", "sknt"), ("tz", "Etc/UTC"), ("format", "onlycomma"),
              ("latlon", "no"), ("missing", "M"), ("trace", "T"), ("report_type", "3"), ("report_type", "4"),
              ("year1", beg.year), ("month1", beg.month), ("day1", beg.day), ("year2", end.year), ("month2", end.month), ("day2", end.day)]
    r = S.get("https://mesonet.agron.iastate.edu/cgi-bin/request/asos.py", params=params, timeout=120); r.raise_for_status()
    f = lambda x: None if x in ("M", "", None) else float(x)
    rows = []
    for line in r.text.strip().split("\n")[1:]:
        p = line.split(",")
        if len(p) < 5:
            continue
        t = datetime.strptime(p[1], "%Y-%m-%d %H:%M").replace(tzinfo=timezone.utc)
        kt = f(p[4])
        rows.append((t, f(p[2]), f(p[3]), kt * 1.150779 if kt is not None else None))
    return _bin(rows)


def obs_nws(st):
    start = (datetime.now(timezone.utc) - timedelta(days=8)).strftime("%Y-%m-%dT%H:%M:%SZ")
    j = get_json(f"https://api.weather.gov/stations/{st}/observations", dict(start=start))
    c = lambda x, fn: fn(x["value"]) if x and x.get("value") is not None else None
    rows = [(datetime.fromisoformat(ft["properties"]["timestamp"]),
             c(ft["properties"].get("temperature"), lambda v: v * 9 / 5 + 32),
             c(ft["properties"].get("dewpoint"), lambda v: v * 9 / 5 + 32),
             c(ft["properties"].get("windSpeed"), lambda v: v / 1.609344)) for ft in j.get("features", [])]
    return _bin(rows)


def fetch_obs():
    ntemp = lambda o: sum(1 for x in o.values() if x["temperature_2m"] is not None)
    for st, iem in (("KCOI", "COI"), ("KXMR", "XMR")):
        try:
            o = obs_iem(iem)
            if ntemp(o) >= 300:
                return o, st + " (IEM archive)"
            log("IEM too sparse", st, ntemp(o))
        except Exception as e:
            log("IEM failed", st, e)
    for st in ("KCOI", "KXMR"):
        try:
            o = obs_nws(st)
            if ntemp(o) >= 72:
                return o, st + " (api.weather.gov, 7 days only)"
        except Exception as e:
            log("NWS obs failed", st, e)
    return {}, None


# ---------------------------------------------------------------- verification
def prev_runs(mid):
    hv = [f"{v}_previous_day{d}" for v in VERIF_VARS for d in LEADS]
    j = get_json("https://previous-runs-api.open-meteo.com/v1/forecast",
                 dict(latitude=LAT, longitude=LON, hourly=",".join(hv), models=mid, past_days=31, forecast_days=1, **UNITS))
    h = j["hourly"]
    return {(v, d): dict(zip(h["time"], h.get(f"{v}_previous_day{d}") or [])) for v in VERIF_VARS for d in LEADS}


def score(fc_by_time, obs, var, now_key, start_key):
    errs = [fc - obs[t][var] for t, fc in fc_by_time.items()
            if start_key <= t < now_key and fc is not None and t in obs and obs[t][var] is not None]
    if len(errs) < 24:
        return None
    return dict(mae=round(sum(abs(e) for e in errs) / len(errs), 2), bias=round(sum(errs) / len(errs), 2), n=len(errs))


def update_archive(archive, sources, times, now_key):
    """Keep, per source/var/lead, the forecast for the valid hour exactly 24/48/72 h after this run."""
    k0 = times.index(now_key) if now_key in times else None
    if k0 is None:
        return archive
    for key, s in sources.items():
        if "series" not in s or s["kind"] == "det":
            continue
        for v in VERIF_VARS:
            for d in LEADS:
                k = k0 + 24 * d
                if k < len(times) and s["series"].get(v) and s["series"][v][k] is not None:
                    archive.setdefault(key, {}).setdefault(v, {}).setdefault(str(d), {})[times[k]] = round(s["series"][v][k], 2)
    cutoff = local_key(datetime.now(timezone.utc) - timedelta(days=max(WINDOWS) + 1))
    for key in archive:
        for v in archive[key]:
            for d in archive[key][v]:
                archive[key][v][d] = {t: x for t, x in archive[key][v][d].items() if t >= cutoff}
    return archive


def verify(sources, obs, archive, now_key):
    """Returns {window: {source: {var: {lead: score}}}}."""
    starts = {w: local_key(datetime.now(timezone.utc) - timedelta(days=w)) for w in WINDOWS}
    V = {str(w): {} for w in WINDOWS}
    for key, name, mid, meta in DET:
        try:
            pr = prev_runs(mid)
        except Exception as e:
            log("prev runs failed", key, e); continue
        for w in WINDOWS:
            V[str(w)][key] = {v: {str(d): score(pr[(v, d)], obs, v, now_key, starts[w]) for d in LEADS} for v in VERIF_VARS}
    for key, s in sources.items():
        if s["kind"] == "det":
            continue
        a = archive.get(key, {})
        for w in WINDOWS:
            V[str(w)][key] = {v: {str(d): score(a.get(v, {}).get(str(d), {}), obs, v, now_key, starts[w]) for d in LEADS} for v in VERIF_VARS}
    return V


def weights(sources, V):
    """w ∝ 1/MAE²; missing lead borrows shorter-lead MAE ×1.25 per step; TL means fall back to parent;
    anything still unscored gets the median MAE ×1.25."""
    W = {}
    for v in VERIF_VARS:
        W[v] = {}
        for d in LEADS:
            mae = {}
            for key, s in sources.items():
                for cand in (key, s.get("family") if s["kind"] == "tl" else None):
                    if not cand or cand not in V:
                        continue
                    for k in range(d, 0, -1):
                        sc = V[cand].get(v, {}).get(str(k))
                        if sc:
                            mae[key] = sc["mae"] * 1.25 ** (d - k); break
                    if key in mae:
                        break
            if not mae:
                continue
            med = statistics.median(mae.values())
            W[v][str(d)] = {key: round(1 / max(mae.get(key, med * 1.25), 0.3) ** 2, 4) for key in sources}
    W["overall"] = {}
    for d in LEADS:
        W["overall"][str(d)] = {}
        for key in sources:
            parts = []
            for v in VERIF_VARS:
                w = W[v].get(str(d))
                if w:
                    parts.append(w[key] / sum(w.values()))
            W["overall"][str(d)][key] = round(sum(parts) / len(parts), 4) if parts else 1
    return W


# ---------------------------------------------------------------- main
def main():
    os.makedirs(OUT_DIR, exist_ok=True)
    det, times = fetch_det()
    if not times:
        log("no deterministic data at all; keeping previous latest.json"); sys.exit(1)
    sources = dict(det)
    sources.update(fetch_lagged(times, det))
    sources.update(fetch_ens(times))
    refs, refs_err = fetch_refs(times, os.path.join(OUT_DIR, "refs_cache.json"))
    if refs:
        sources["refs"] = refs
    else:
        sources["refs"] = dict(name="REFS mean", kind="ens", family="rrfs", error=refs_err)

    now_key = local_key(datetime.now(timezone.utc))
    good = {k: s for k, s in sources.items() if "series" in s}
    archive_path = os.path.join(OUT_DIR, "archive.json")
    archive = update_archive(load(archive_path, {}), good, times, now_key)
    json.dump(archive, open(archive_path, "w"), separators=(",", ":"))

    try:
        obs, station = fetch_obs()
    except Exception as e:
        log("obs failed", e); obs, station = {}, None
    V = verify(good, obs, archive, now_key) if obs else {}
    W = {w: weights(good, V[w]) for w in V} if V else None

    for s in sources.values():  # round for size
        for grp in ("series", "p10", "p90"):
            if grp in s:
                s[grp] = {v: [rnd(x, 3 if v == "precipitation" else 1) for x in arr] for v, arr in s[grp].items()}
        for m in s.get("members", []):
            m["temperature_2m"] = [rnd(x, 1) for x in m["temperature_2m"]]
            m["precipitation"] = [rnd(x, 3) for x in m["precipitation"]]

    out = dict(generated=datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"), lat=LAT, lon=LON, tz=TZ_NAME,
               times=times, sources=sources, verification=dict(station=station, windows=WINDOWS, scores=V,
                                 n_obs={str(w): sum(1 for t in obs if t >= local_key(datetime.now(timezone.utc) - timedelta(days=w))) for w in WINDOWS}),
               weights=W, lead_hours=dict(day1=[0, 36], day2=[36, 60], day3=[60, 999]))
    tmp = os.path.join(OUT_DIR, "latest.json.tmp")
    json.dump(out, open(tmp, "w"), separators=(",", ":"))
    os.replace(tmp, os.path.join(OUT_DIR, "latest.json"))
    log("ok:", {k: ("ok" if "series" in s else s.get("error")) for k, s in sources.items()})


if __name__ == "__main__":
    main()
