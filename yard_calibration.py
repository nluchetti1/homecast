"""Backyard fallback for neutral airport adjustments. No live API dependencies."""
from datetime import datetime, timedelta
from math import isfinite

VARIABLES = ("temperature_2m", "dew_point_2m", "wind_speed_10m")
WINDOW = timedelta(days=7)
MIN_PAIRS = 48


def fit(rows, issue, wind):
    # Only observations strictly before forecast issue time are available.
    pairs = [(x, y) for t, x, y in rows if issue - WINDOW <= t < issue]
    if len(pairs) < MIN_PAIRS:
        return None
    if wind:
        total = sum(x for x, _ in pairs)
        if total < len(pairs):  # Avoid unstable ratios in near-calm periods.
            return None
        return min(1.5, max(0.3, sum(y for _, y in pairs) / total))
    # Shrink toward zero with the same 15-hour prior as the airport offsets.
    return sum(y - x for x, y in pairs) / (len(pairs) + 15)


def apply(x, value, wind):
    return max(0, x * value) if wind else x + value


def assess(forecasts, obs, variable, days, now):
    """Compare against uncorrected Local ML on identical rolling-origin cases."""
    wind = variable == "wind_speed_10m"
    lead = timedelta(days=days)
    rows = []
    for key, x in forecasts.items():
        y = obs.get(key, {}).get(variable)
        if x is None or y is None or not (isfinite(x) and isfinite(y)):
            continue
        t = datetime.fromisoformat(key)
        if now - 2 * WINDOW - lead <= t < now:
            rows.append((t, x, y))
    errors = []
    for t, x, y in rows:
        if t < now - WINDOW:
            continue
        value = fit(rows, t - lead, wind)
        if value is not None:
            errors.append((abs(x - y), abs(apply(x, value, wind) - y)))
    n = len(errors)
    result = dict(n=n, active=False)
    if not n:
        return result
    raw, adjusted = [sum(col) / n for col in zip(*errors)]
    result.update(raw_mae=round(raw, 3), adjusted_mae=round(adjusted, 3))
    value = fit(rows, now, wind)
    recent = any(t >= now - timedelta(hours=6) for t, _, _ in rows)
    if n >= MIN_PAIRS and recent and value is not None and adjusted < 0.95 * raw:
        result.update(active=True, value=round(value, 4))
    return result


def fallback(times, now_key, ml, archive, obs, yard):
    """Retain airport corrections. Never feed an identical ML copy into the blend."""
    now = datetime.fromisoformat(now_key)
    series = yard["series"] if yard else {v: [None] * len(times) for v in ml}
    report = {}
    k0 = times.index(now_key) if now_key in times else 0
    for var in VARIABLES:
        raw = ml.get(var)
        if not raw:
            continue
        scores = report[var] = {}
        for day in (1, 2, 3):
            scores[str(day)] = assess(archive.get(var, {}).get(str(day), {}), obs, var, day, now)
        for i, x in enumerate(raw):
            if x is None:
                continue
            old = series[var][i]
            if old is not None and round(old, 1) != round(x, 1):
                continue
            series[var][i] = None
            if i < k0:
                continue
            day = "1" if i - k0 < 36 else "2" if i - k0 < 60 else "3"
            score = scores[day]
            if score["active"]:
                val = apply(x, score["value"], var == "wind_speed_10m")
                if round(val, 1) != round(x, 1):
                    series[var][i] = val
                    score["used"] = True
    if not any(x is not None for v in VARIABLES for x in series[v][k0:]):
        return None, report
    return dict(name="Backyard (Tempest)", kind="ml", family="yard", series=series,
                note="Airport-to-yard adjustment with verified Local ML error correction for neutral hours."), report
