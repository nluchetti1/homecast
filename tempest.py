"""
Tempest backyard station (WeatherFlow REST API). Used by fetch.py for any location with "tempest": true.

* Token: GitHub secret TEMPEST_TOKEN (env var). Never written to disk or logs.
* Station/device discovery: GET /swd/rest/stations -> first device with device_type "ST" (or TEMPEST_DEVICE_ID).
* Observations: GET /swd/rest/observations/device/{id}?time_start&time_end (1-min data, <= 5 days per call),
  obs_st order: 0 epoch, 1 lull, 2 wind avg (m/s), 3 gust, 4 dir, 5 interval, 6 pressure, 7 temp (C), 8 RH,
  9 lux, 10 UV, 11 solar W/m2, 12 rain mm (last min), ...
* Hourly value = mean of the 10 minutes ending at the top of the hour (like an ASOS 2-min/10-min ob).
  Temperature (and dew point) is flagged when solar > 600 W/m2 and wind < 1 m/s: the Tempest's shield is unaspirated.
"""
import json, math, os
from datetime import datetime, timedelta, timezone

import fetch
from fetch import log, load, save, S

API = "https://swd.weatherflow.com/swd/rest"
KEEP_DAYS = 45


def _get(path, params):
    tok = os.environ.get("TEMPEST_TOKEN")
    r = S.get(f"{API}/{path}", params=dict(params, token=tok), timeout=60)
    if r.status_code != 200:
        raise RuntimeError(f"Tempest API {path.split('/')[0]} returned HTTP {r.status_code}")  # no URL: it holds the token
    j = r.json()
    st = j.get("status", {})
    if st and st.get("status_code") not in (0, None):
        raise RuntimeError(f"Tempest API: {st.get('status_message')}")
    return j


def dewpoint_c(t, rh):
    if t is None or rh is None or rh <= 0:
        return None
    a, b = 17.625, 243.04
    g = math.log(rh / 100) + a * t / (b + t)
    return b * g / (a - g)


def discover():
    dev = os.environ.get("TEMPEST_DEVICE_ID")
    j = _get("stations", {})
    for st in j.get("stations", []):
        for d in st.get("devices", []):
            if (dev and str(d.get("device_id")) == dev) or (not dev and d.get("device_type") == "ST"):
                ht = (st.get("station_meta") or {}).get("elevation")
                agl = (d.get("device_meta") or {}).get("agl")
                return dict(device_id=d["device_id"], station_id=st.get("station_id"), name=st.get("name") or st.get("public_name"),
                            serial=d.get("serial_number"), agl_m=agl, elevation_m=ht)
    raise RuntimeError("no Tempest (ST) device found for this token")


def archive_hours(L, hourly, fresh, now):
    """Keep monthly UTC targets for future training, independent of cache expiry.

    Each record represents the final ten minutes ending at valid time.
    Temperatures are Fahrenheit, speeds mph, direction degrees. Exclude
    sun_heated records for temperature and dewpoint training. Older cache
    rows have no sample count, humidity, pressure or radiation metadata.
    """
    months = {}
    for local, row in hourly.items():
        # Legacy cache keys lack an offset. Never guess a repeated DST hour.
        dt = datetime.fromisoformat(local).replace(tzinfo=L.tz)
        if dt.utcoffset() != dt.replace(fold=1).utcoffset():
            continue
        utc = dt.astimezone(timezone.utc)
        if utc <= now:
            key = utc.strftime("%Y-%m-%dT%H:%MZ")
            months.setdefault(key[:7], {})[key] = row
    root = os.path.join(fetch.OUT_DIR, "tempest_history", L.id)
    os.makedirs(root, exist_ok=True)
    for key in fresh:
        months.setdefault(key[:7], {})
    for month, cached in months.items():
        path = os.path.join(root, month + ".json")
        # Read strictly: never replace an unreadable archive with a short cache.
        try:
            with open(path, encoding="utf-8") as src:
                records = json.load(src)
        except FileNotFoundError:
            records = {}
        if not isinstance(records, dict):
            raise ValueError("Invalid Tempest history: " + month)
        old = records.copy()
        for key, row in cached.items():
            records.setdefault(key, row)
        for key, row in fresh.items():
            if key[:7] == month and row["samples"] >= records.get(key, {}).get("samples", 0):
                records[key] = row
        if records == old:
            continue
        tmp = path + ".tmp"
        try:
            with open(tmp, "w", encoding="utf-8") as dst:
                json.dump(records, dst, sort_keys=True, indent=1, allow_nan=False)
                dst.write("\n")
            os.replace(tmp, path)
        finally:
            if os.path.exists(tmp):
                os.remove(tmp)
        log(L.id, "Tempest history", month, len(records), "hours")


def update(L):
    """Returns cache dict {device, hourly{local key: {...}}, latest} or None when no token is configured."""
    if not os.environ.get("TEMPEST_TOKEN"):
        return None
    path = os.path.join(fetch.OUT_DIR, f"tempest_{L.id}.json")
    cache = load(path, {})
    try:
        if not cache.get("device"):
            cache["device"] = discover()
        dev = cache["device"]["device_id"]
        now = datetime.now(timezone.utc)
        last = cache.get("last_epoch")
        start = datetime.fromtimestamp(last, timezone.utc) - timedelta(hours=2) if last else now - timedelta(days=KEEP_DAYS)
        start = max(start, now - timedelta(days=KEEP_DAYS))
        minutes = {}
        t = start
        while t < now:
            t2 = min(t + timedelta(days=1), now)
            j = _get(f"observations/device/{dev}", dict(time_start=int(t.timestamp()), time_end=int(t2.timestamp())))
            for o in j.get("obs") or []:
                if o and len(o) > 11:
                    minutes[int(o[0])] = o
            t = t2
        hourly = cache.get("hourly", {})
        fresh = {}
        for top_epoch in sorted({(e // 3600 + (1 if e % 3600 else 0)) * 3600 for e in minutes}):
            win = [minutes[e] for e in minutes if top_epoch - 600 < e <= top_epoch]
            if len(win) < 3:
                continue
            f = lambda i: [w[i] for w in win if w[i] is not None]
            tc, rh, wa, wg, sol = f(7), f(8), f(2), f(3), f(11)
            T = sum(tc) / len(tc) if tc else None
            RH = sum(rh) / len(rh) if rh else None
            W = sum(wa) / len(wa) if wa else None
            u = sum(math.sin(math.radians(w[4])) * (w[2] or 0) for w in win if w[4] is not None)
            v = sum(math.cos(math.radians(w[4])) * (w[2] or 0) for w in win if w[4] is not None)
            flag = bool(sol and W is not None and max(sol) > 600 and W < 1.0)
            k = L.key(datetime.fromtimestamp(top_epoch, timezone.utc))
            td = dewpoint_c(T, RH)
            hourly[k] = dict(temperature_2m=None if T is None else round(T * 9 / 5 + 32, 1),
                             dew_point_2m=None if td is None else round(td * 9 / 5 + 32, 1),
                             wind_speed_10m=None if W is None else round(W * 2.236936, 1),
                             wind_gusts_10m=round(max(wg) * 2.236936, 1) if wg else None,
                             wind_direction_10m=round((math.degrees(math.atan2(u, v)) + 360) % 360) if (u or v) else None,
                             sun_heated=flag)
            if top_epoch <= now.timestamp():
                valid = datetime.fromtimestamp(top_epoch, timezone.utc).strftime("%Y-%m-%dT%H:%MZ")
                pressure = f(6)
                fresh[valid] = dict(hourly[k], samples=len(win),
                                    humidity_pct=round(RH, 2) if RH is not None else None,
                                    solar_w_m2=round(sum(sol) / len(sol), 2) if sol else None,
                                    pressure_hpa=round(sum(pressure) / len(pressure), 2) if pressure else None)
        try:
            archive_hours(L, hourly, fresh, now)
        except Exception as err:
            log("::warning::Tempest history update failed", L.id, type(err).__name__)
        if minutes:
            e = max(minutes); o = minutes[e]
            td = dewpoint_c(o[7], o[8])
            cache["latest"] = dict(time=datetime.fromtimestamp(e, timezone.utc).strftime("%Y-%m-%dT%H:%MZ"),
                                   temperature_2m=None if o[7] is None else round(o[7] * 9 / 5 + 32, 1),
                                   dew_point_2m=None if td is None else round(td * 9 / 5 + 32, 1),
                                   relative_humidity_2m=o[8], wind_speed_10m=None if o[2] is None else round(o[2] * 2.236936, 1),
                                   wind_gusts_10m=None if o[3] is None else round(o[3] * 2.236936, 1), wind_direction_10m=o[4],
                                   solar=o[11], rain_today_in=round((o[18] or 0) / 25.4, 2) if len(o) > 18 and o[18] is not None else None)
            cache["last_epoch"] = e
        cutoff = L.key(now - timedelta(days=KEEP_DAYS))
        cache["hourly"] = {k: x for k, x in sorted(hourly.items()) if k >= cutoff}
        save(path, cache)
        log(L.id, "tempest hours:", len(cache["hourly"]))
    except Exception as e:
        log(L.id, "tempest update failed:", e)
    return cache if cache.get("hourly") else None


def obs_for_verification(tp, min_hours=24 * 7):
    """Tempest hourly obs in the same shape as fetch_obs(); sun-heated temperatures left out."""
    if not tp:
        return None
    out = {}
    for k, x in tp["hourly"].items():
        out[k] = dict(temperature_2m=None if x["sun_heated"] else x["temperature_2m"],
                      dew_point_2m=None if x["sun_heated"] else x["dew_point_2m"], wind_speed_10m=x["wind_speed_10m"])
    n = sum(1 for x in out.values() if x["temperature_2m"] is not None)
    return out if n >= min_hours * 0.8 else None


def yard_offsets(tp, ref_obs, days=30, min_days=7):
    """Per variable and hour of day: shrunken mean of (backyard − reference station), smoothed ±1 h."""
    if not tp:
        return None
    cutoff = None
    keys = sorted(tp["hourly"])
    if not keys:
        return None
    first = datetime.strptime(keys[0], "%Y-%m-%dT%H:00")
    span = (datetime.strptime(keys[-1], "%Y-%m-%dT%H:00") - first).days
    if span < min_days:
        return dict(ready=False, days=span)
    last = datetime.strptime(keys[-1], "%Y-%m-%dT%H:00")
    cutoff = (last - timedelta(days=days)).strftime("%Y-%m-%dT%H:00")
    out = dict(ready=True, days=span, offsets={})
    for v in ("temperature_2m", "dew_point_2m", "wind_speed_10m"):
        bins = [[] for _ in range(24)]
        for k, x in tp["hourly"].items():
            if k < cutoff or k not in ref_obs:
                continue
            a, b = x.get(v), ref_obs[k].get(v)
            if a is None or b is None or (v != "wind_speed_10m" and x.get("sun_heated")):
                continue
            bins[int(k[11:13])].append(a - b)
        off = []
        for h in range(24):
            xs = bins[(h - 1) % 24] + bins[h] + bins[(h + 1) % 24]
            n = len(xs)
            off.append(round(sum(xs) / n * n / (n + 15), 2) if n else 0.0)
        if v == "wind_speed_10m":   # wind is better as a ratio (sheltering / mounting height)
            num = [[] for _ in range(24)]; den = [[] for _ in range(24)]
            for k, x in tp["hourly"].items():
                if k >= cutoff and k in ref_obs and x.get(v) is not None and ref_obs[k].get(v) is not None:
                    num[int(k[11:13])].append(x[v]); den[int(k[11:13])].append(ref_obs[k][v])
            ratio = []
            for h in range(24):
                a = sum(num[(h - 1) % 24] + num[h] + num[(h + 1) % 24]); b = sum(den[(h - 1) % 24] + den[h] + den[(h + 1) % 24])
                ratio.append(round(min(max(a / b, 0.3), 1.5), 3) if b > 20 else 1.0)
            out["offsets"][v] = dict(ratio=ratio)
        else:
            out["offsets"][v] = dict(add=off)
    return out


def yard_source(times, base, offs, station_label):
    """Apply backyard offsets to a base series dict {var: list}."""
    series = {v: [None] * len(times) for v in base}
    for v, o in offs["offsets"].items():
        b = base.get(v)
        if not b:
            continue
        for k, t in enumerate(times):
            x = b[k]
            if x is None:
                continue
            h = int(t[11:13])
            series[v][k] = max(0.0, x * o["ratio"][h]) if "ratio" in o else x + o["add"][h]
    return dict(name="Backyard (Tempest)", kind="ml", family="yard", series=series,
                note=f"Local ML (or the model mean) adjusted by how your yard differs from {station_label}, by hour of day")
