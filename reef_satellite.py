"""Small NOAA CoastWatch ERDDAP subsets for the Topsail reef panel."""
import csv
import io
import math
from datetime import datetime, timezone, timedelta
from pathlib import Path
import json

BASE = "https://coastwatch.pfeg.noaa.gov/erddap/griddap/"
# Chlorophyll has descending latitude and a singleton altitude dimension.
PRODUCTS = {
    "sst": ("jplMURSST41", "analysed_sst", "[(34.02):1:(34.48)]", 1),
    "chl": ("nesdisVHNnoaa20chlaDaily", "chlor_a", "[0][(34.48):1:(34.02)]", 5),
}


def subset(kind, session, now):
    name, field, axes, days = PRODUCTS[kind]
    query = field + ("[last]" if days == 1 else "[last-4:1:last]") + axes + "[(-77.90):1:(-77.22)]"
    response = session.get(BASE + name + ".csv?" + query, timeout=(5, 16))
    response.raise_for_status()
    reader = csv.DictReader(io.StringIO(response.text))
    units = next(reader)
    if kind == "sst" and units[field] not in ("degree_C", "degrees_C", "degree_Celsius", "°C"):
        raise ValueError("Unexpected SST units")
    grids, lats, lons = {}, set(), set()
    for row in reader:
        ts = row["time"]
        if not -timedelta(days=1) < now - datetime.fromisoformat(ts) < timedelta(days=8):
            continue
        lat, lon = round(float(row["latitude"]), 5), round(float(row["longitude"]), 5)
        lats.add(lat)
        lons.add(lon)
        plane = grids.setdefault(ts, {})
        x = float(row[field] or 'nan')
        if math.isfinite(x) and ((kind == "sst" and -2.5 <= x <= 40) or (kind == "chl" and 0 < x <= 1000)):
            plane[lat, lon] = round(x*1.8+32, 1) if kind == "sst" else round(x, 3)
    lat, lon = sorted(lats, reverse=True), sorted(lons)
    if len(lat) < 2 or len(lon) < 2:
        raise ValueError("No recent data")
    frames = [dict(time=t, values=[grids[t].get((y, x)) for y in lat for x in lon])
              for t in sorted(grids, reverse=True) if grids[t]]
    if not frames:
        raise ValueError("No usable pixels")
    return dict(lat=lat, lon=lon, frames=frames, fetched=now.isoformat())


def update(directory, session, save, log):
    path = Path(directory) / 'satellite_topsail.json'
    data = json.loads(path.read_text()) if path.exists() else {}
    now = datetime.now(timezone.utc)
    for kind in PRODUCTS:
        old = data.get(kind)
        if old and now - datetime.fromisoformat(old["fetched"]) < timedelta(hours=6):
            continue
        try:
            new = subset(kind, session, now)
            if not old or new["frames"][0]["time"] >= old["frames"][0]["time"]:
                data[kind] = new
            log("Topsail satellite", kind, data[kind]["frames"][0]["time"], len(new["frames"]), "frames")
        except Exception as exc:
            log("::warning::Topsail satellite", kind, str(exc)[:180])
    if data:
        save(str(path), data)
