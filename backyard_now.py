"""Shadow forecast only. No output from this module is a blend input."""
from datetime import datetime, timedelta, timezone
from math import isfinite
from pathlib import Path
import json

VARS = ("temperature_2m", "dew_point_2m", "wind_speed_10m")
HOUR = timedelta(hours=1)


def baseline(data, i, v):
    """Mirror Homecast's default 7-day, bias-corrected, lagged, skill blend."""
    sources = data["sources"]
    scores = data["verification"]["scores"].get("7", {})
    weights = (data.get("weights") or {}).get("7", {}).get(v, {}).get("1", {})
    total = den = 0.
    for k, s in sources.items():
        if "series" not in s or (s["kind"] == "det" and "series" in sources.get(k+"_tl", {})):
            continue
        values = s["series"].get(v)
        if not values or values[i] is None:
            continue
        x = values[i]
        sc = scores.get(k, scores.get(s.get("family"), {}) if s["kind"] == "tl" else {})
        stat = sc.get(v, {}).get("1")
        if s["kind"] != "ml" and stat and stat["n"] >= 48:
            x -= stat["bias"]
        w = weights.get(k, 1)
        total += w * (max(0, x) if v == VARS[2] else x)
        den += w
    return total / den if den else None


def observation(row, v):
    x = row.get(v)
    if x is None or not isfinite(x) or (v != VARS[2] and row.get("sun_heated")):
        return None
    return x


def experiment(data, hourly, loc, directory, save):
    """Forecast at whole-hour targets, starting from the latest complete hour.
    Replay only the first forecast issued per cycle. Skip ambiguous local hours.
    """
    now = datetime.fromisoformat(data["generated"]).astimezone(timezone.utc)
    top = now.replace(minute=0, second=0, microsecond=0)
    def key(t):
        local = t.astimezone(loc.tz)
        if local.replace(fold=0).utcoffset() != local.replace(fold=1).utcoffset():
            return None
        return loc.key(t)
    keys = [key(top + n*HOUR) for n in range(7)]
    if not keys[0] or keys[0] not in hourly or keys[0] not in data["times"]:
        return None
    obs = hourly[keys[0]]
    base = [baseline(data, data["times"].index(keys[0]), v) for v in VARS]
    delta = []
    for v, b, limit in zip(VARS, base, (8, 8, 6)):
        x = observation(obs, v)
        delta.append(None if x is None or b is None else max(-limit, min(limit, x-b)))
    if all(x is None for x in delta):
        return None
    frames = []
    for n, k in enumerate(keys):
        if not k or k not in data["times"]:
            continue
        i = data["times"].index(k)
        raw = [baseline(data, i, v) for v in VARS]
        # Wind changes faster. The six-hour endpoint is a return to guidance.
        pred = []
        for j, (x, diff) in enumerate(zip(raw, delta)):
            if x is None or diff is None:
                pred.append(None)
                continue
            decay = max(0, 1 - n/6) ** (2 if j == 2 else 1)
            value = observation(obs, VARS[j]) if not n else x + decay*diff
            pred.append(round(max(0, value) if j == 2 else value, 2))
        if None not in pred[:2]:
            pred[1] = min(pred[0], pred[1])
        frames.append(dict(h=n, valid=(top+n*HOUR).isoformat(),
                           base=[round(x, 2) if x is not None else None for x in raw], pred=pred))
    path = Path(directory) / f"archive_nowcast_{loc.id}.json"
    history = json.loads(path.read_text()) if path.exists() else {}
    history = {k: row for k, row in history.items() if top-31*24*HOUR <= datetime.fromisoformat(k) <= top}
    history.setdefault(top.isoformat(), dict(issued=data["generated"], frames=frames[1:]))
    save(str(path), history)
    scores = {}
    for h in (1, 3, 6):
        errors = [[] for _ in VARS]
        for entry in history.values():
            for frame in entry["frames"]:
                t = datetime.fromisoformat(frame["valid"])
                if frame["h"] != h or t >= top or t < top-30*24*HOUR:
                    continue
                actual = hourly.get(key(t), {})
                for j, v in enumerate(VARS):
                    x, b, a = observation(actual, v), frame["base"][j], frame["pred"][j]
                    if None not in (x, b, a):
                        errors[j].append((abs(b-x), abs(a-x)))
        scores[str(h)] = [dict(n=len(e), mae=[round(sum(c)/len(c), 2) for c in zip(*e)]) for e in errors]
    return dict(frames=frames, scores=scores)
