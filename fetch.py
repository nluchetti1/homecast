#!/usr/bin/env python3
"""
Ambrosia Wx data builder. Run hourly by GitHub Actions.
Reads locations.json and writes data/<id>.json for each saved location, plus data/locations.json (the menu).

Sources (endpoints and IDs probed live 2026-12-17):
  * Deterministic models ......... Open-Meteo forecast API
  * Run init times ................ Open-Meteo /data/<model>/static/meta.json
  * Time-lagged HRRR / RRFS ....... Open-Meteo single-runs API (run=YYYY-MM-DDTHH:00)
  * GEFS 0.25 (31) / ECMWF ENS (51) Open-Meteo ensemble API -> mean, p10, p90, member PoP
  * REFS weighted mean ............ NOMADS refs.YYYYMMDD/HH/ensprod/refs.tHHz.mean.fNN.conus.grib2; GRIB messages
                                    pulled by byte range from the .idx once per cycle, every location read via eccodes
  * Verification .................. Open-Meteo previous-runs API (deterministic) + a rolling per-location archive this
                                    script keeps (ensemble means, REFS, time-lagged means), scored against the
                                    location's ASOS/AWOS from the Iowa Environmental Mesonet (api.weather.gov fallback),
                                    over 7- and 30-day windows
"""
import json, math, os, re, sys, time, statistics
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo
import requests

HERE = os.path.dirname(os.path.abspath(__file__))
OUT_DIR = os.path.join(HERE, "data")
UA = {"User-Agent": "AmbrosiaWx/1.0 (personal forecast page; github.com/nluchetti1)"}

VARS = ["temperature_2m", "dew_point_2m", "relative_humidity_2m", "precipitation", "precipitation_probability",
        "cloud_cover", "wind_speed_10m", "wind_direction_10m", "wind_gusts_10m", "cape"]
VERIF_VARS = ["temperature_2m", "dew_point_2m", "wind_speed_10m"]
LEADS = [1, 2, 3]
WINDOWS = [7, 30]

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
LAGGED = {"hrrr": ("ncep_hrrr_conus", 4, 10), "rrfs": ("ncep_rrfs_conus", 3, 20)}  # parent -> (id, runs, hours back)
ENS = [  # key, name, ensemble model id, meta folder, family
    ("gefs", "GEFS mean", "gfs025",       "ncep_gefs025",          "gfs"),
    ("eps",  "EPS mean",  "ecmwf_ifs025", "ecmwf_ifs025_ensemble", "ecmwf"),
]
ENS_VARS = ["temperature_2m", "dew_point_2m", "precipitation", "cloud_cover", "wind_speed_10m",
            "wind_direction_10m", "wind_gusts_10m", "cape"]

NOMADS = "https://nomads.ncep.noaa.gov/pub/data/nccf/com/refs/prod"
REFS_FHRS = list(range(3, 61, 3))
REFS_FIELDS = {
    "TMP:2 m above ground":   ("temperature_2m", lambda k: (k - 273.15) * 9 / 5 + 32),
    "DPT:2 m above ground":   ("dew_point_2m",   lambda k: (k - 273.15) * 9 / 5 + 32),
    "WIND:10 m above ground": ("wind_speed_10m", lambda ms: ms * 2.236936),
    "TCDC:entire atmosphere (considered as a single layer)": ("cloud_cover", lambda p: p),
    "CAPE:surface":           ("cape",           lambda j: j),
    "APCP:surface":           ("precipitation",  lambda mm: mm / 25.4),
}

S = requests.Session(); S.headers.update(UA)
_META = {}


def log(*a): print(*a, file=sys.stderr, flush=True)


def get_json(url, params=None, tries=3, timeout=60):
    for i in range(tries):
        try:
            r = S.get(url, params=params, timeout=timeout)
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


def save(path, obj):
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        json.dump(obj, f, separators=(",", ":"))
    os.replace(tmp, path)


def align(src_times, src_vals, times):
    idx = {t: i for i, t in enumerate(src_times)}
    return [src_vals[idx[t]] if t in idx else None for t in times]


def rnd(v, n=2):
    return None if v is None or (isinstance(v, float) and math.isnan(v)) else round(v, n)


def run_meta(folder, host="https://api.open-meteo.com"):
    if folder not in _META:
        try:
            j = get_json(f"{host}/data/{folder}/static/meta.json")
            _META[folder] = datetime.fromtimestamp(j["last_run_initialisation_time"], timezone.utc).strftime("%Y-%m-%dT%H:%MZ")
        except Exception as e:
            log("meta failed", folder, e); _META[folder] = None
    return _META[folder]


def slug(s):
    return re.sub(r"[^a-z0-9]+", "-", s.lower()).strip("-") or "loc"


class Loc:
    def __init__(self, d):
        self.name = d["name"]; self.id = d.get("id") or slug(d["name"])
        self.lat = float(d["lat"]); self.lon = float(d["lon"])
        self.station = d.get("station")  # ICAO, optional
        self.tzname = d.get("tz") or "America/New_York"
        self.ml = bool(d.get("ml"))  # apply the KCOI-trained correction in models/ (home only)
        self.hidden = bool(d.get("hidden"))
        self.tempest = bool(d.get("tempest"))  # backyard Tempest station (needs the TEMPEST_TOKEN secret)  # built for another tab (e.g. inlet wind), not shown in the location menu
        self.tz = ZoneInfo(self.tzname)

    @property
    def units(self):
        return dict(temperature_unit="fahrenheit", wind_speed_unit="mph", precipitation_unit="inch", timezone=self.tzname)

    def key(self, dt_utc):
        return dt_utc.astimezone(self.tz).strftime("%Y-%m-%dT%H:00")


# ---------------------------------------------------------------- deterministic
def fetch_det(L):
    out, times = {}, None
    for key, name, mid, meta in DET:
        try:
            j = get_json("https://api.open-meteo.com/v1/forecast",
                         dict(latitude=L.lat, longitude=L.lon, hourly=",".join(VARS), models=mid, forecast_days=5, **L.units))
            h = j["hourly"]
            if times is None:
                times = h["time"]
            series = {v: align(h["time"], h.get(v) or [None] * len(h["time"]), times) for v in VARS}
            if not any(x is not None for x in series["temperature_2m"]):
                raise ValueError("no data at this location")
            out[key] = dict(name=name, kind="det", family=key, run=run_meta(meta), series=series)
        except Exception as e:
            log(L.id, "det failed", key, e)
            out[key] = dict(name=name, kind="det", family=key, error=str(e))
    return out, times


# ---------------------------------------------------------------- time-lagged
def fetch_lagged(L, times, det):
    out = {}
    now = datetime.now(timezone.utc).replace(minute=0, second=0, microsecond=0)
    for parent, (mid, want, back) in LAGGED.items():
        if "series" not in det.get(parent, {}):
            continue  # outside the model domain
        runs = []
        for h in range(0, back + 1):
            if len(runs) >= want:
                break
            rt = now - timedelta(hours=h)
            try:
                j = get_json("https://single-runs-api.open-meteo.com/v1/forecast",
                             dict(latitude=L.lat, longitude=L.lon, hourly=",".join(VARS), models=mid,
                                  run=rt.strftime("%Y-%m-%dT%H:00"), forecast_hours=84, **L.units))
                hh = j["hourly"]
                ser = {v: align(hh["time"], hh.get(v) or [None] * len(hh["time"]), times) for v in VARS}
                if sum(x is not None for x in ser["temperature_2m"]) < 6:
                    continue
                runs.append(dict(run=rt.strftime("%Y-%m-%dT%H:%MZ"), series=ser))
            except ValueError:
                continue
            except Exception as e:
                log(L.id, "lagged error", mid, rt, e)
        if not runs:
            continue
        mean = {}
        for v in VARS:
            if v == "wind_direction_10m":
                continue
            col = []
            for k in range(len(times)):
                xs = [r["series"][v][k] for r in runs if r["series"][v][k] is not None]
                col.append(sum(xs) / len(xs) if xs else None)
            mean[v] = col
        dirs = []
        for k in range(len(times)):
            u = w = 0.0; n = 0
            for r in runs:
                s, d = r["series"]["wind_speed_10m"][k], r["series"]["wind_direction_10m"][k]
                if s is not None and d is not None:
                    u += s * math.sin(math.radians(d)); w += s * math.cos(math.radians(d)); n += 1
            dirs.append((math.degrees(math.atan2(u, w)) + 360) % 360 if n else None)
        mean["wind_direction_10m"] = dirs
        out[parent + "_tl"] = dict(name=f"{det[parent]['name']} TL mean", kind="tl", family=parent, run=runs[0]["run"],
                                   members=[dict(run=r["run"], temperature_2m=r["series"]["temperature_2m"],
                                                 precipitation=r["series"]["precipitation"]) for r in runs],
                                   n_members=len(runs), series=mean)
    return out


# ---------------------------------------------------------------- GEFS / EPS
def pct(xs, q):
    xs = sorted(xs); k = (len(xs) - 1) * q; f = math.floor(k); c = math.ceil(k)
    return xs[f] if f == c else xs[f] + (xs[c] - xs[f]) * (k - f)


def fetch_ens(L, times):
    out = {}
    for key, name, mid, meta, fam in ENS:
        try:
            j = get_json("https://ensemble-api.open-meteo.com/v1/ensemble",
                         dict(latitude=L.lat, longitude=L.lon, hourly=",".join(ENS_VARS), models=mid, forecast_days=5, **L.units))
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
            cols = [h[k] for k in h if k == "precipitation" or k.startswith("precipitation_member")]
            pop = []
            for i in range(len(h["time"])):
                xs = [c[i] for c in cols if c[i] is not None]
                pop.append(round(100 * sum(1 for x in xs if x >= 0.01) / len(xs)) if xs else None)
            series["precipitation_probability"] = align(h["time"], pop, times)
            series["relative_humidity_2m"] = [None] * len(times)
            out[key] = dict(name=name, kind="ens", family=fam, run=run_meta(meta, "https://ensemble-api.open-meteo.com"),
                            n_members=nmem, series=series, p10=p10, p90=p90)
        except Exception as e:
            log(L.id, "ens failed", key, e)
            out[key] = dict(name=name, kind="ens", family=fam, error=str(e))
    return out


# ---------------------------------------------------------------- REFS mean (all locations at once)
def refs_latest_cycle():
    now = datetime.now(timezone.utc)
    for back in range(0, 36, 6):
        t = now - timedelta(hours=back)
        cyc = t.replace(hour=(t.hour // 6) * 6, minute=0, second=0, microsecond=0)
        url = f"{NOMADS}/refs.{cyc:%Y%m%d}/{cyc:%H}/ensprod/refs.t{cyc:%H}z.mean.f60.conus.grib2.idx"
        try:
            if S.head(url, timeout=30).status_code == 200:
                return cyc
        except Exception as e:
            log("refs head", e)
        time.sleep(0.3)
    return None


def parse_idx(text):
    lines = [l for l in text.strip().split("\n") if l]
    recs = []
    for i, l in enumerate(lines):
        p = l.split(":")
        end = int(lines[i + 1].split(":")[1]) - 1 if i + 1 < len(lines) else None
        recs.append(dict(var=p[3], level=p[4], fcst=p[5], start=int(p[1]), end=end))
    return recs


def refs_points(msg_bytes, locs):
    import eccodes
    gid = eccodes.codes_new_from_message(msg_bytes)
    try:
        out = {}
        for L in locs:
            try:
                near = eccodes.codes_grib_find_nearest(gid, L.lat, L.lon)[0]
            except Exception:
                continue  # point is off the REFS CONUS grid; other locations still get their values
            # near the grid edge the nearest point can be far away; refs_source only keeps points within 5 km
            out[L.id] = (float(near["value"]), dict(lat=round(near["lat"], 4), lon=round(near["lon"], 4), km=round(near["distance"], 2)))
        return out
    finally:
        eccodes.codes_release(gid)


def fetch_refs_all(locs):
    """Returns ({loc_id: {cycle, points: {utc_iso: {var: value}}, gridpt}}, error)."""
    cache_path = os.path.join(OUT_DIR, "refs_cache.json")
    cache = load(cache_path, {})
    cyc = refs_latest_cycle()
    if cyc is None:
        return cache.get("by_loc", {}), "no REFS cycle found on NOMADS"
    cyc_s = cyc.strftime("%Y-%m-%dT%H:%MZ")
    have = cache.get("by_loc", {}) if cache.get("cycle") == cyc_s else {}
    need = [L for L in locs if L.id not in have]
    if not need:
        return have, None
    base = f"{NOMADS}/refs.{cyc:%Y%m%d}/{cyc:%H}/ensprod/refs.t{cyc:%H}z.mean"
    pts = {L.id: {} for L in need}; grid = {}
    for f in REFS_FHRS:
        try:
            r = S.get(f"{base}.f{f:02d}.conus.grib2.idx", timeout=60); r.raise_for_status()
            valid = (cyc + timedelta(hours=f)).strftime("%Y-%m-%dT%H:%MZ")
            for rec in parse_idx(r.text):
                k = f"{rec['var']}:{rec['level']}"
                if k not in REFS_FIELDS:
                    continue
                if (rec["var"] == "APCP" and rec["fcst"] != f"{f - 3}-{f} hour acc fcst") or \
                   (rec["var"] != "APCP" and rec["fcst"] != f"{f} hour fcst"):
                    continue
                rng = f"bytes={rec['start']}-{rec['end'] if rec['end'] is not None else ''}"
                g = S.get(f"{base}.f{f:02d}.conus.grib2", headers={"Range": rng}, timeout=120); g.raise_for_status()
                var, conv = REFS_FIELDS[k]
                for lid, (val, gp) in refs_points(g.content, need).items():
                    grid[lid] = gp
                    if gp["km"] <= 5:
                        pts[lid].setdefault(valid, {})[var] = conv(val)
                time.sleep(0.25)
        except Exception as e:
            log("refs fhr failed", f, e)
    for L in need:
        have[L.id] = dict(cycle=cyc_s, points=pts[L.id], gridpt=grid.get(L.id))
    save(cache_path, dict(cycle=cyc_s, by_loc=have))
    return have, None


def refs_source(L, times, rec):
    """Turn 3-hourly REFS points (UTC keys) into an hourly series on this location's time axis."""
    if not rec or not rec.get("points"):
        return None
    tindex = {t: i for i, t in enumerate(times)}
    pts = {}
    for utc, row in rec["points"].items():
        k = L.key(datetime.strptime(utc, "%Y-%m-%dT%H:%MZ").replace(tzinfo=timezone.utc))
        if k in tindex:
            pts[tindex[k]] = row
    if not pts:
        return None
    raw = {v: [None] * len(times) for v in VARS}
    ks = sorted(pts)
    for a, b in zip(ks, ks[1:]):
        for v in ["temperature_2m", "dew_point_2m", "wind_speed_10m", "cloud_cover", "cape"]:
            va, vb = pts[a].get(v), pts[b].get(v)
            if va is None or vb is None:
                continue
            for k in range(a, b + 1):
                raw[v][k] = va + (vb - va) * (k - a) / (b - a)
        p = pts[b].get("precipitation")
        if p is not None:
            for k in range(a + 1, b + 1):
                raw["precipitation"][k] = p / (b - a)
    p0 = pts[ks[0]].get("precipitation")
    if p0 is not None:
        for k in range(max(0, ks[0] - 2), ks[0] + 1):
            raw["precipitation"][k] = p0 / 3
    gp = rec.get("gridpt") or {}
    return dict(name="REFS mean", kind="ens", family="rrfs", run=rec["cycle"], n_members=None, series=raw,
                note=f"weighted ensemble mean; 3-hourly, interpolated to hourly; grid point {gp.get('km')} km away")


# ---------------------------------------------------------------- observations
def _bin(L, rows):
    best = {}
    for t, T, Td, W in rows:
        top = (t + timedelta(minutes=30)).replace(minute=0, second=0, microsecond=0)
        dt = abs((t - top).total_seconds())
        if dt > 1200 or (T is None and W is None):
            continue
        k = L.key(top)
        if k not in best or dt < best[k]["dt"]:
            best[k] = dict(dt=dt, temperature_2m=T, dew_point_2m=Td, wind_speed_10m=W)
    return best


def obs_iem(L, icao, days=32):
    st = icao[1:] if len(icao) == 4 and icao.startswith("K") else icao
    end = datetime.now(timezone.utc) + timedelta(days=1); beg = end - timedelta(days=days + 1)
    params = [("station", st), ("data", "tmpf"), ("data", "dwpf"), ("data", "sknt"), ("tz", "Etc/UTC"), ("format", "onlycomma"),
              ("latlon", "no"), ("missing", "M"), ("trace", "T"), ("report_type", "3"), ("report_type", "4"),
              ("year1", beg.year), ("month1", beg.month), ("day1", beg.day), ("year2", end.year), ("month2", end.month), ("day2", end.day)]
    r = S.get("https://mesonet.agron.iastate.edu/cgi-bin/request/asos.py", params=params, timeout=(6, 30)); r.raise_for_status()
    f = lambda x: None if x in ("M", "", None) else float(x)
    rows = []
    for line in r.text.strip().split("\n")[1:]:
        p = line.split(",")
        if len(p) < 5:
            continue
        kt = f(p[4])
        rows.append((datetime.strptime(p[1], "%Y-%m-%d %H:%M").replace(tzinfo=timezone.utc), f(p[2]), f(p[3]),
                     kt * 1.150779 if kt is not None else None))
    return _bin(L, rows)


def obs_nws(L, icao):
    start = (datetime.now(timezone.utc) - timedelta(days=8)).strftime("%Y-%m-%dT%H:%M:%SZ")
    j = get_json(f"https://api.weather.gov/stations/{icao}/observations", dict(start=start))
    c = lambda x, fn: fn(x["value"]) if x and x.get("value") is not None else None
    rows = [(datetime.fromisoformat(ft["properties"]["timestamp"]),
             c(ft["properties"].get("temperature"), lambda v: v * 9 / 5 + 32),
             c(ft["properties"].get("dewpoint"), lambda v: v * 9 / 5 + 32),
             c(ft["properties"].get("windSpeed"), lambda v: v / 1.609344)) for ft in j.get("features", [])]
    return _bin(L, rows)


def candidate_stations(L):
    out = [L.station] if L.station else []
    try:
        pts = get_json(f"https://api.weather.gov/points/{L.lat:.4f},{L.lon:.4f}")
        st = get_json(pts["properties"]["observationStations"])
        for f in st.get("features", [])[:4]:
            sid = f["properties"]["stationIdentifier"]
            if sid not in out:
                out.append(sid)
    except Exception as e:
        log(L.id, "station lookup failed", e)
    return out


# All stations share one IEM host. Limit repeated network waits within this job.
_iem_failures = 0

def fetch_obs(L):
    global _iem_failures
    ntemp = lambda o: sum(1 for x in o.values() if x["temperature_2m"] is not None)
    cands = candidate_stations(L)
    for st in cands:
        if _iem_failures >= 2:
            break
        try:
            o = obs_iem(L, st)
            _iem_failures = 0
            if ntemp(o) >= 300:
                return o, st + " (IEM archive)"
            log(L.id, "IEM sparse", st, ntemp(o))
        except (requests.exceptions.ConnectionError, requests.exceptions.Timeout) as e:
            _iem_failures += 1
            log(L.id, "IEM network failure", st, type(e).__name__, str(e)[-180:])
        except Exception as e:
            _iem_failures = 0
            log(L.id, "IEM failed", st, e)
    if _iem_failures >= 2:
        log(L.id, "IEM unreachable twice, skipping IEM for rest of run")
    for st in cands:
        try:
            o = obs_nws(L, st)
            if ntemp(o) >= 72:
                log(L.id, "NWS fallback", st, ntemp(o), "temperature hours")
                return o, st + " (api.weather.gov, 7 days only)"
        except Exception as e:
            log(L.id, "NWS obs failed", st, e)
    return {}, None


# ---------------------------------------------------------------- verification
def prev_runs(L, mid):
    hv = [f"{v}_previous_day{d}" for v in VERIF_VARS for d in LEADS]
    j = get_json("https://previous-runs-api.open-meteo.com/v1/forecast",
                 dict(latitude=L.lat, longitude=L.lon, hourly=",".join(hv), models=mid, past_days=31, forecast_days=1, **L.units))
    h = j["hourly"]
    return {(v, d): dict(zip(h["time"], h.get(f"{v}_previous_day{d}") or [])) for v in VERIF_VARS for d in LEADS}


def score(fc_by_time, obs, var, now_key, start_key):
    errs = [fc - obs[t][var] for t, fc in fc_by_time.items()
            if start_key <= t < now_key and fc is not None and t in obs and obs[t][var] is not None]
    if len(errs) < 24:
        return None
    return dict(mae=round(sum(abs(e) for e in errs) / len(errs), 2), bias=round(sum(errs) / len(errs), 2), n=len(errs))


def update_archive(L, archive, sources, times, now_key):
    """Per source/var/lead, keep the forecast for the valid hour exactly 24/48/72 h after this run."""
    if now_key not in times:
        return archive
    k0 = times.index(now_key)
    for key, s in sources.items():
        # Keep actual Home model inputs for paired replays. Operational
        # deterministic scores still use the independent previous-runs feed.
        if s["kind"] == "det" and not L.tempest:
            continue
        for v in VERIF_VARS:
            for d in LEADS:
                k = k0 + 24 * d
                if k < len(times) and s["series"].get(v) and s["series"][v][k] is not None:
                    archive.setdefault(key, {}).setdefault(v, {}).setdefault(str(d), {})[times[k]] = round(s["series"][v][k], 2)
    cutoff = L.key(datetime.now(timezone.utc) - timedelta(days=max(WINDOWS) + 1))
    for key in archive:
        for v in archive[key]:
            for d in archive[key][v]:
                archive[key][v][d] = {t: x for t, x in archive[key][v][d].items() if t >= cutoff}
    return archive


def verify(L, sources, obs, archive, now_key):
    starts = {w: L.key(datetime.now(timezone.utc) - timedelta(days=w)) for w in WINDOWS}
    V = {str(w): {} for w in WINDOWS}
    for key, name, mid, meta in DET:
        if key not in sources:
            continue
        try:
            pr = prev_runs(L, mid)
        except Exception as e:
            log(L.id, "prev runs failed", key, e); continue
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
    """w ∝ 1/MAE²; a missing lead borrows the shorter-lead MAE ×1.25 per step; TL means fall back to the parent;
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
            raw = {key: 1 / max(mae.get(key, med * 1.25), 0.3) ** 2 for key in sources}
            # no single source may carry more than half the blend (guards against an optimistic score)
            for key in sorted(raw, key=raw.get, reverse=True):
                others = sum(x for k2, x in raw.items() if k2 != key)
                raw[key] = min(raw[key], others)
            W[v][str(d)] = {key: round(x, 4) for key, x in raw.items()}
    W["overall"] = {}
    for d in LEADS:
        W["overall"][str(d)] = {}
        for key in sources:
            parts = [W[v][str(d)][key] / sum(W[v][str(d)].values()) for v in VERIF_VARS if W[v].get(str(d))]
            W["overall"][str(d)][key] = round(sum(parts) / len(parts), 4) if parts else 1
    return W


# ---------------------------------------------------------------- local ML correction
MODEL_DIR = os.path.join(HERE, "models")


def ml_source(L, sources, times, now_key):
    """Apply models/<var>_d<lead>.joblib (trained by train.py) to the live model forecasts."""
    try:
        import joblib, numpy as np
        from ml_features import ML_MODELS, ML_TARGETS, RAW_VARS, feature_names, build as build_x
    except Exception as e:
        log("ML libs unavailable", e); return None
    if not os.path.isdir(MODEL_DIR):
        return None
    frame = {m: {v: sources[m]["series"].get(v) for v in RAW_VARS} for m in ML_MODELS if "series" in sources.get(m, {})}
    if len(frame) < 3:
        return None
    X = build_x(frame, times)
    names = feature_names()
    k0 = times.index(now_key) if now_key in times else 0
    lead = [1 if k - k0 < 36 else 2 if k - k0 < 60 else 3 for k in range(len(times))]
    series = {v: [None] * len(times) for v in VARS}
    trained = None
    for v in ML_TARGETS:
        mean = X[:, names.index(f"mean:{v}")]
        for d in (1, 2, 3):
            p = os.path.join(MODEL_DIR, f"{v}_d{d}.joblib")
            if not os.path.exists(p):
                continue
            b = joblib.load(p)
            if b["features"] != names:
                log("ML feature list changed; retrain needed"); return None
            trained = b["trained_through"]
            rows = [k for k in range(len(times)) if lead[k] == d and not np.isnan(mean[k])]
            if not rows:
                continue
            pred = mean[rows] + b["model"].predict(X[np.ix_(rows, b["used"])])
            for k, y in zip(rows, pred):
                series[v][k] = max(float(y), 0.0) if v == "wind_speed_10m" else float(y)
    if not any(x is not None for x in series["temperature_2m"]):
        return None
    report = load(os.path.join(OUT_DIR, "ml_report.json"), {})
    return dict(name="Local ML", kind="ml", family="ml", run=sources.get("gfs", {}).get("run"),
                note=f"KCOI-trained gradient boosting on the model forecasts; trained through {trained} UTC",
                trained=report.get("trained"), holdout=report.get("scores"), series=series)


def seed_ml_scores(V, src):
    """Until the hourly archive has 24+ matched hours, score Local ML with its training holdout."""
    if not src or not src.get("holdout"):
        return
    for w in V:
        cur = V[w].setdefault("ml", {})
        for v, leads in src["holdout"].items():
            for d, sc in leads.items():
                if not (cur.get(v) or {}).get(d):
                    cur.setdefault(v, {})[d] = dict(mae=sc["ml"], bias=sc["ml_bias"], n=sc["n_holdout"], source="training holdout")


# ---------------------------------------------------------------- per location
def build(L, refs_rec, refs_err):
    det, times = fetch_det(L)
    if not times:
        raise RuntimeError("no deterministic data")
    sources = dict(det)
    sources.update(fetch_lagged(L, times, det))
    sources.update(fetch_ens(L, times))
    rs = refs_source(L, times, refs_rec)
    sources["refs"] = rs or dict(name="REFS mean", kind="ens", family="rrfs",
                                 error=refs_err or "outside the REFS CONUS grid or no data")

    now_key = L.key(datetime.now(timezone.utc))
    if L.ml:
        ml = ml_source(L, sources, times, now_key)
        if ml:
            sources["ml"] = ml
    obs, station = fetch_obs(L)

    ap = os.path.join(OUT_DIR, f"archive_{L.id}.json")
    archive = load(ap, {})
    # backyard Tempest: correct toward the yard, and score models against the yard once it has a week of data
    tinfo, vobs, vstation = None, obs, station
    if L.tempest:
        import tempest
        tp = tempest.update(L)
        if tp:
            offs = tempest.yard_offsets(tp, obs or {})
            dev = tp.get("device", {})
            label = f"Tempest {dev.get('serial') or ''}".strip()
            if obs and offs and offs.get("ready"):
                base = {}
                detk = [k for k, *_ in DET if "series" in sources.get(k, {})]
                for v in VARS:
                    mlv = sources.get("ml", {}).get("series", {}).get(v)
                    base[v] = [mlv[k] if mlv and mlv[k] is not None else
                               (lambda xs: sum(xs) / len(xs) if xs else None)([sources[m]["series"][v][k] for m in detk if sources[m]["series"][v][k] is not None])
                               for k in range(len(times))]
                sources["yard"] = tempest.yard_source(times, base, offs, (station or "the airport").split(" (")[0])
            yv = tempest.obs_for_verification(tp)
            calibration = {}
            if yv and offs and offs.get("ready") and "series" in sources.get("ml", {}):
                from yard_calibration import fallback
                yard, calibration = fallback(times, now_key, sources["ml"]["series"],
                                             archive.get("ml", {}), yv, sources.pop("yard", None))
                if yard:
                    sources["yard"] = yard
            if yv:
                vobs, vstation = yv, f"{label} (your yard)"
            tinfo = dict(device=dev, latest=tp.get("latest"), hours=len(tp["hourly"]),
                         days=(offs or {}).get("days"), correction_ready="yard" in sources,
                         calibration=calibration,
                         offsets=(offs or {}).get("offsets"), verifying_against_yard=bool(yv),
                         sun_heated_hours=sum(1 for x in tp["hourly"].values() if x.get("sun_heated")))

    good = {k: s for k, s in sources.items() if "series" in s}
    archive = update_archive(L, archive, good, times, now_key)
    save(ap, archive)

    obs, station = vobs, vstation
    V = verify(L, good, obs, archive, now_key) if obs else {}
    if V and "ml" in good and not (tinfo and tinfo["verifying_against_yard"]):
        seed_ml_scores(V, good["ml"])
    W = {w: weights(good, V[w]) for w in V} if V else None

    for s in sources.values():
        for grp in ("series", "p10", "p90"):
            if grp in s:
                s[grp] = {v: [rnd(x, 3 if v == "precipitation" else 1) for x in arr] for v, arr in s[grp].items()}
        for m in s.get("members", []):
            m["temperature_2m"] = [rnd(x, 1) for x in m["temperature_2m"]]
            m["precipitation"] = [rnd(x, 3) for x in m["precipitation"]]
    n_obs = {str(w): sum(1 for t in obs if t >= L.key(datetime.now(timezone.utc) - timedelta(days=w))) for w in WINDOWS}
    result = dict(id=L.id, name=L.name, generated=datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                lat=L.lat, lon=L.lon, tz=L.tzname, times=times, sources=sources,
                verification=dict(station=station, windows=WINDOWS, scores=V, n_obs=n_obs), weights=W, tempest=tinfo)
    if tinfo:
        try:
            import backyard_now
            result["nowcast"] = backyard_now.experiment(result, tp["hourly"], L, OUT_DIR, save)
        except Exception as exc:
            log("::warning::Backyard nowcast unavailable", type(exc).__name__)
    return result


def main():
    global _iem_failures
    _iem_failures = 0
    os.makedirs(OUT_DIR, exist_ok=True)
    locs = [Loc(d) for d in load(os.path.join(HERE, "locations.json"), [])]
    if not locs:
        log("locations.json is empty"); sys.exit(1)
    if len({L.id for L in locs}) != len(locs):
        log("duplicate location ids in locations.json"); sys.exit(1)
    refs_all, refs_err = fetch_refs_all(locs)
    menu, failures = [], 0
    for L in locs:
        try:
            out = build(L, refs_all.get(L.id), refs_err)
            save(os.path.join(OUT_DIR, f"{L.id}.json"), out)
            log("ok", L.id, {k: ("ok" if "series" in s else s.get("error")) for k, s in out["sources"].items()})
        except Exception as e:
            failures += 1; log("FAILED", L.id, e)
        if os.path.exists(os.path.join(OUT_DIR, f"{L.id}.json")) and not L.hidden:
            menu.append(dict(id=L.id, name=L.name, lat=L.lat, lon=L.lon))
    marine_menu = []
    try:
        import marine
        marine.OUT_DIR = OUT_DIR
        marine_menu = marine.main()
    except Exception as e:
        log("marine step failed", e)
    if any(area["id"] == "topsail" for area in marine_menu):
        try:
            import reef_satellite
            reef_satellite.update(OUT_DIR, S, save, log)
        except Exception as exc:
            log("::warning::Satellite refresh unavailable", type(exc).__name__)
    save(os.path.join(OUT_DIR, "locations.json"), dict(generated=datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                                                       locations=menu, marine=marine_menu))
    if failures == len(locs):
        sys.exit(1)


if __name__ == "__main__":
    main()
