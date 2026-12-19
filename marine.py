#!/usr/bin/env python3
"""
Boating / inlet data for the Boating tab. Called from fetch.py every hour; writes
  data/marine_<id>.json        wave models, blend, time-lagged members + probabilities, buoys, tides, marine zone text
  data/marine_grid_<id>.json   gridded ocean + wind fields for the map (rebuilt every `grid.every_hours`)

Sources (all probed live 2026-12-18):
  * Wave models ....... Open-Meteo marine API: ncep_gfswave016, ncep_gfswave025, ecmwf_wam (9 km), ecmwf_wam025,
                        meteofrance_wave, dwd_gwam. Each also gives wave_height_previous_dayN, used both as
                        time-lagged members (probabilities) and for verification.
                        (GEFS-wave / ECMWF wave ensembles are listed by the API but return no data there today.)
  * Currents/SST/tide . Open-Meteo meteofrance_currents (sea_level_height_msl, SST, ocean current)
  * Buoys ............. NDBC realtime2 (45 days): 41110 Masonboro Inlet CDIP 150 (waves), 41159 Onslow Bay outer
                        CDIP 217 (waves), 41038 Wrightsville nearshore (wind)
  * Tides ............. NOAA CO-OPS predictions: 8658163 Wrightsville Beach (ocean phase -> ebb/flood at the inlet),
                        8657813 Hampstead (marina water level)
  * Marine zone ....... api.weather.gov zone AMZ250 (Surf City to Cape Fear out 20 nm)
"""
import json, math, os, statistics, time
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import fetch
from fetch import get_json, load, save, log, S

HERE = os.path.dirname(os.path.abspath(__file__))
OUT_DIR = fetch.OUT_DIR
M2FT = 3.28084
WAVE_MODELS = [  # key, name, Open-Meteo id, meta folder (for run time)
    ("gfsw16",  "GFS-Wave 0.16°",  "ncep_gfswave016",  "ncep_gfswave016"),
    ("gfsw25",  "GFS-Wave 0.25°",  "ncep_gfswave025",  "ncep_gfswave025"),
    ("wam9",    "ECMWF WAM 9 km",  "ecmwf_wam",        "ecmwf_wam"),
    ("wam25",   "ECMWF WAM 0.25°", "ecmwf_wam025",     "ecmwf_wam025"),
    ("mfwam",   "Météo-France MFWAM", "meteofrance_wave", "meteofrance_wave"),
    ("gwam",    "DWD GWAM",        "dwd_gwam",         "dwd_gwam"),
]
WVARS = ["wave_height", "wave_period", "wave_direction", "wind_wave_height", "wind_wave_period",
         "swell_wave_height", "swell_wave_period", "swell_wave_direction", "wave_peak_period"]
FT_VARS = {"wave_height", "wind_wave_height", "swell_wave_height"}
LAGS = [1, 2]               # previous runs used as extra members
VERIF = ["wave_height", "wave_period"]
LEADS = [1, 2, 3]
WINDOWS = [7, 30]


def local_axis(tz, days=4):
    now = datetime.now(tz).replace(minute=0, second=0, microsecond=0)
    start = now.replace(hour=0)
    return [(start + timedelta(hours=h)).strftime("%Y-%m-%dT%H:00") for h in range(24 * days)]


def align(t_src, v_src, times):
    return fetch.align(t_src, v_src, times)


def conv(v, x):
    if x is None:
        return None
    return x * M2FT if v in FT_VARS else x


# ---------------------------------------------------------------- wave models at a point
def wave_point(pt, times, tzname):
    """Per model: latest-run series + lagged members of wave height/period."""
    out = {}
    hv = WVARS + [f"{v}_previous_day{d}" for v in ("wave_height", "wave_period") for d in LAGS]
    for key, name, mid, meta in WAVE_MODELS:
        try:
            j = get_json("https://marine-api.open-meteo.com/v1/marine",
                         dict(latitude=pt["lat"], longitude=pt["lon"], hourly=",".join(hv), models=mid,
                              forecast_days=4, timezone=tzname))
            h = j["hourly"]
            ser = {v: align(h["time"], [conv(v, x) for x in (h.get(v) or [None] * len(h["time"]))], times) for v in WVARS}
            if not any(x is not None for x in ser["wave_height"]):
                raise ValueError("no wave data at this point (land-masked grid cell)")
            lag = {}
            for d in LAGS:
                lag[str(d)] = dict(wave_height=align(h["time"], [conv("wave_height", x) for x in (h.get(f"wave_height_previous_day{d}") or [])], times),
                                   wave_period=align(h["time"], h.get(f"wave_period_previous_day{d}") or [], times))
            out[key] = dict(name=name, run=fetch.run_meta(meta, "https://marine-api.open-meteo.com"),
                            grid=dict(lat=j.get("latitude"), lon=j.get("longitude")), series=ser, lagged=lag)
        except Exception as e:
            log("wave model failed", key, pt["id"], e)
            out[key] = dict(name=name, error=str(e))
    return out


def currents_point(pt, times, tzname):
    try:
        j = get_json("https://marine-api.open-meteo.com/v1/marine",
                     dict(latitude=pt["lat"], longitude=pt["lon"], models="meteofrance_currents", forecast_days=4, timezone=tzname,
                          hourly="sea_level_height_msl,sea_surface_temperature,ocean_current_velocity,ocean_current_direction"))
        h = j["hourly"]
        f = lambda v, fn=lambda x: x: align(h["time"], [None if x is None else fn(x) for x in (h.get(v) or [])], times)
        return dict(sea_level_ft=f("sea_level_height_msl", lambda x: x * M2FT), sst_f=f("sea_surface_temperature", lambda c: c * 9 / 5 + 32),
                    current_kt=f("ocean_current_velocity", lambda kmh: kmh / 1.852), current_dir=f("ocean_current_direction"))
    except Exception as e:
        log("currents failed", pt["id"], e)
        return None


# ---------------------------------------------------------------- buoys (NDBC realtime2)
def ndbc(bid, tz):
    r = S.get(f"https://www.ndbc.noaa.gov/data/realtime2/{bid}.txt", timeout=60); r.raise_for_status()
    lines = r.text.strip().split("\n")
    head = lines[0].lstrip("#").split()
    rows = []
    for l in lines[2:]:
        p = l.split()
        if len(p) != len(head):
            continue
        rec = dict(zip(head, p))
        t = datetime(int(rec["YY"]), int(rec["MM"]), int(rec["DD"]), int(rec["hh"]), int(rec["mm"]), tzinfo=timezone.utc)
        g = lambda k, fn=float: None if rec.get(k, "MM") == "MM" else fn(rec[k])
        rows.append(dict(t=t, wvht=g("WVHT", lambda x: float(x) * M2FT), dpd=g("DPD"), apd=g("APD"), mwd=g("MWD"),
                         wspd=g("WSPD", lambda x: float(x) * 1.943844), gst=g("GST", lambda x: float(x) * 1.943844), wdir=g("WDIR"),
                         wtmp=g("WTMP", lambda c: float(c) * 9 / 5 + 32)))
    best = {}
    for rec in rows:  # nearest report to each top of the hour, within 20 min
        top = (rec["t"] + timedelta(minutes=30)).replace(minute=0, second=0, microsecond=0)
        dt = abs((rec["t"] - top).total_seconds())
        if dt > 1200:
            continue
        k = top.astimezone(tz).strftime("%Y-%m-%dT%H:00")
        if k not in best or dt < best[k]["dt"]:
            best[k] = dict(rec, dt=dt)
    for v in best.values():
        v.pop("t"); v.pop("dt")
    latest = rows[0] if rows else None
    if latest:
        latest = {k: v for k, v in latest.items() if k != "t"} | dict(time=rows[0]["t"].strftime("%Y-%m-%dT%H:%MZ"))
    return best, latest


# ---------------------------------------------------------------- verification of wave models at the buoy
def verify(buoy, obs, tz, tzname):
    now_key = datetime.now(tz).strftime("%Y-%m-%dT%H:00")
    starts = {w: (datetime.now(tz) - timedelta(days=w)).strftime("%Y-%m-%dT%H:00") for w in WINDOWS}
    hv = ",".join(f"{v}_previous_day{d}" for v in VERIF for d in LEADS)
    V = {str(w): {} for w in WINDOWS}
    obs_key = {"wave_height": "wvht", "wave_period": "apd"}   # mean model period vs buoy average period
    for key, name, mid, meta in WAVE_MODELS:
        try:
            j = get_json("https://marine-api.open-meteo.com/v1/marine",
                         dict(latitude=buoy["lat"], longitude=buoy["lon"], hourly=hv, models=mid, past_days=31, forecast_days=1, timezone=tzname))
        except Exception as e:
            log("wave verify failed", key, e); continue
        h = j["hourly"]
        for w in WINDOWS:
            V[str(w)][key] = {}
            for v in VERIF:
                V[str(w)][key][v] = {}
                for d in LEADS:
                    errs = []
                    for t, x in zip(h["time"], h.get(f"{v}_previous_day{d}") or []):
                        if x is None or not (starts[w] <= t < now_key) or t not in obs:
                            continue
                        o = obs[t][obs_key[v]]
                        if o is None:
                            continue
                        errs.append(conv(v, x) - o)
                    V[str(w)][key][v][str(d)] = (dict(mae=round(sum(map(abs, errs)) / len(errs), 2), bias=round(sum(errs) / len(errs), 2), n=len(errs))
                                                 if len(errs) >= 24 else None)
    return V


def weights(V, keys):
    W = {}
    for w, Vw in V.items():
        W[w] = {}
        for v in VERIF:
            W[w][v] = {}
            for d in LEADS:
                mae = {}
                for k in keys:
                    for l in range(d, 0, -1):
                        sc = (Vw.get(k) or {}).get(v, {}).get(str(l))
                        if sc:
                            mae[k] = sc["mae"] * 1.25 ** (d - l); break
                if not mae:
                    continue
                med = statistics.median(mae.values())
                floor = 0.2 if v == "wave_height" else 0.3
                raw = {k: 1 / max(mae.get(k, med * 1.25), floor) ** 2 for k in keys}
                for k in sorted(raw, key=raw.get, reverse=True):
                    raw[k] = min(raw[k], sum(x for k2, x in raw.items() if k2 != k))
                W[w][v][str(d)] = {k: round(x, 4) for k, x in raw.items()}
    return W


# ---------------------------------------------------------------- tides (NOAA CO-OPS)
def tides(station, tz):
    begin = datetime.now(tz).strftime("%Y%m%d")
    base = dict(product="predictions", application="AmbrosiaWx", begin_date=begin, range=96, datum="MLLW",
                station=station, time_zone="lst_ldt", units="english", format="json")
    out = {}
    try:
        h = get_json("https://api.tidesandcurrents.noaa.gov/api/prod/datagetter", dict(base, interval="h"))
        out["hourly"] = {p["t"].replace(" ", "T")[:13] + ":00": float(p["v"]) for p in h.get("predictions", [])}
        hl = get_json("https://api.tidesandcurrents.noaa.gov/api/prod/datagetter", dict(base, interval="hilo"))
        out["hilo"] = [dict(t=p["t"].replace(" ", "T"), v=float(p["v"]), type=p["type"]) for p in hl.get("predictions", [])]
    except Exception as e:
        log("tides failed", station, e)
    return out


def zone_forecast(zone):
    try:
        j = get_json(f"https://api.weather.gov/zones/forecast/{zone}/forecast")
        n = get_json(f"https://api.weather.gov/zones/marine/{zone}")
        return dict(zone=zone, name=n["properties"].get("name"), updated=j["properties"].get("updated"),
                    periods=[dict(name=p["name"], text=p["detailedForecast"]) for p in j["properties"]["periods"][:6]])
    except Exception as e:
        log("zone forecast failed", zone, e)
        return None


# ---------------------------------------------------------------- map grid
NE_LAND = "https://raw.githubusercontent.com/nvkelso/natural-earth-vector/master/geojson/ne_10m_land.geojson"


def coast(cfg):
    """Natural Earth 1:10m land, clipped to the map box and simplified. Built once and kept in data/coast_<id>.json."""
    path = os.path.join(OUT_DIR, f"coast_{cfg['id']}.json")
    g = cfg["grid"]
    old = load(path, {})
    if old.get("bbox") == [g["lon"][0], g["lat"][0], g["lon"][1], g["lat"][1]]:
        return old
    from shapely.geometry import shape, box, mapping
    from shapely.ops import unary_union
    r = S.get(NE_LAND, timeout=180); r.raise_for_status()
    bb = box(g["lon"][0] - 0.2, g["lat"][0] - 0.2, g["lon"][1] + 0.2, g["lat"][1] + 0.2)
    parts = [shape(f["geometry"]).intersection(bb) for f in r.json()["features"] if shape(f["geometry"]).intersects(bb)]
    land = unary_union(parts).simplify(0.002)
    out = dict(bbox=[g["lon"][0], g["lat"][0], g["lon"][1], g["lat"][1]], source="Natural Earth 1:10m land",
               land=json.loads(json.dumps(mapping(land))))
    save(path, out)
    return out


def build_grid(cfg, tz):
    g = cfg["grid"]
    lats, lons = [], []
    a = g["lat"][0]
    while a <= g["lat"][1] + 1e-9:
        o = g["lon"][0]
        while o <= g["lon"][1] + 1e-9:
            lats.append(round(a, 4)); lons.append(round(o, 4)); o += g["step"]
        a += g["step"]
    # land points: the marine API snaps them to the nearest sea cell, which is what painted waves over land
    try:
        from shapely.geometry import shape, Point
        land = shape(coast(cfg)["land"])
        on_land = [land.contains(Point(lo, la)) for la, lo in zip(lats, lons)]
    except Exception as e:
        log("coast mask failed", e); on_land = [False] * len(lats)

    def multi(url, params, chunk=250):
        out = []
        for i in range(0, len(lats), chunk):
            q = dict(params, latitude=",".join(map(str, lats[i:i + chunk])), longitude=",".join(map(str, lons[i:i + chunk])),
                     forecast_days=4, timezone="GMT")
            j = get_json(url, q, tries=4, timeout=120)
            out += j if isinstance(j, list) else [j]
        return out

    mar = multi("https://marine-api.open-meteo.com/v1/marine",
                dict(hourly="wave_height,wave_period,wave_direction,sea_surface_temperature,ocean_current_velocity,ocean_current_direction"))
    wnd = multi("https://api.open-meteo.com/v1/forecast",
                dict(hourly="wind_speed_10m,wind_direction_10m,wind_gusts_10m", models="gfs_seamless", wind_speed_unit="kn"))
    utc = mar[0]["hourly"]["time"]
    now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:00")
    step_h = g.get("frame_hours", 2)
    idx = [i for i, t in enumerate(utc) if t >= now][:72 + 1:step_h]
    to_local = lambda t: datetime.strptime(t, "%Y-%m-%dT%H:%M").replace(tzinfo=timezone.utc).astimezone(tz).strftime("%Y-%m-%dT%H:00")

    def field(src, v, fn=lambda x: x, nd=1, ocean=True):
        rows = []
        for i in idx:
            row = []
            for j, p in enumerate(src):
                x = p["hourly"].get(v, [None] * len(utc))[i]
                row.append(None if x is None or (ocean and on_land[j]) else round(fn(x), nd))
            rows.append(row)
        return rows
    return dict(generated=datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"), lat=lats, lon=lons, step=g["step"], config=g,
                times=[to_local(utc[i]) for i in idx], frame_hours=step_h,
                fields=dict(wave_height=field(mar, "wave_height", lambda m: m * M2FT),
                            wave_period=field(mar, "wave_period"),
                            wave_direction=field(mar, "wave_direction", nd=0),
                            sst=field(mar, "sea_surface_temperature", lambda c: c * 9 / 5 + 32),
                            current_kt=field(mar, "ocean_current_velocity", lambda k: k / 1.852, nd=2),
                            current_dir=field(mar, "ocean_current_direction", nd=0),
                            wind_kt=field(wnd, "wind_speed_10m", ocean=False), wind_dir=field(wnd, "wind_direction_10m", nd=0, ocean=False),
                            gust_kt=field(wnd, "wind_gusts_10m", ocean=False)),
                models=dict(ocean="Open-Meteo marine best match (MFWAM / Météo-France currents), land masked with Natural Earth 1:10m",
                            wind="GFS seamless (HRRR first 48 h)"))


# ---------------------------------------------------------------- main
def rnd_series(d, n):
    return [None if x is None else round(x, n) for x in d]


def build(cfg):
    tz = ZoneInfo(cfg.get("tz", "America/New_York")); tzname = cfg.get("tz", "America/New_York")
    times = local_axis(tz)
    points = {}
    for pt in cfg["points"]:
        models = wave_point(pt, times, tzname)
        for m in models.values():
            if "series" in m:
                m["series"] = {v: rnd_series(s, 2 if v in FT_VARS else 1) for v, s in m["series"].items()}
                m["lagged"] = {d: {v: rnd_series(s, 2) for v, s in x.items()} for d, x in m["lagged"].items()}
        points[pt["id"]] = dict(name=pt["name"], lat=pt["lat"], lon=pt["lon"], models=models,
                                ocean=currents_point(pt, times, tzname))
    buoys, vb = {}, None
    for b in cfg["buoys"]:
        try:
            obs, latest = ndbc(b["id"], tz)
            since = (datetime.now(tz) - timedelta(days=3)).strftime("%Y-%m-%dT%H:00")
            keep = {t: {k: (None if x is None else round(x, 2)) for k, x in o.items()} for t, o in obs.items() if t >= since}
            buoys[b["id"]] = dict(b, latest=latest, recent=keep)
            if b["id"] == cfg.get("verify_buoy"):
                vb = (b, obs)
        except Exception as e:
            log("buoy failed", b["id"], e)
            buoys[b["id"]] = dict(b, error=str(e))
    V = verify(vb[0], vb[1], tz, tzname) if vb else {}
    W = weights(V, [k for k, *_ in WAVE_MODELS]) if V else None
    return dict(id=cfg["id"], name=cfg["name"], tz=tzname, generated=datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                times=times, points=points, buoys=buoys,
                verification=dict(buoy=cfg.get("verify_buoy"), scores=V, note="height vs WVHT, model mean period vs buoy APD"),
                weights=W, tide=dict(station=cfg["tide_station"], **tides(cfg["tide_station"]["id"], tz)),
                marina_tide=dict(station=cfg["marina_tide_station"], **tides(cfg["marina_tide_station"]["id"], tz)),
                zone=zone_forecast(cfg["marine_zone"]) if cfg.get("marine_zone") else None,
                wind_location=cfg.get("wind_location"), onshore_from=cfg.get("onshore_from"),
                thresholds=cfg["thresholds"], lags=LAGS, models=[dict(key=k, name=n) for k, n, *_ in WAVE_MODELS])


def main():
    cfgs = load(os.path.join(HERE, "marine.json"), [])
    menu = []
    for cfg in cfgs:
        try:
            save(os.path.join(OUT_DIR, f"marine_{cfg['id']}.json"), build(cfg))
            menu.append(dict(id=cfg["id"], name=cfg["name"]))
            gp = os.path.join(OUT_DIR, f"marine_grid_{cfg['id']}.json")
            old = load(gp, {})
            age_h = 999
            if old.get("generated"):
                age_h = (datetime.now(timezone.utc) - datetime.strptime(old["generated"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)).total_seconds() / 3600
            if age_h >= cfg["grid"].get("every_hours", 6) - 0.25 or old.get("config") != cfg["grid"]:
                save(gp, build_grid(cfg, ZoneInfo(cfg.get("tz", "America/New_York"))))
            log("marine ok", cfg["id"])
        except Exception as e:
            log("marine FAILED", cfg["id"], e)
    return menu


if __name__ == "__main__":
    main()
