# Ambrosia Wx

A multi-model, skill-weighted 3-day forecast page for one point on Merritt Island, rebuilt every hour by GitHub Actions.

## How it works
- `fetch.py` runs hourly (`.github/workflows/update.yml`, at :41 past the hour). For every place in `locations.json` it writes `data/<id>.json`, and it writes `data/locations.json`, which is the page's location menu:
  - **Latest runs:** HRRR, RRFS, NBM, GFS, ECMWF IFS, ECMWF AIFS, ICON and GEM, from the Open-Meteo forecast API.
  - **Run times:** the run each model came from, from Open-Meteo's `/data/<model>/static/meta.json`.
  - **Time-lagged runs:** the last 4 available HRRR runs and the last 3 RRFS runs, from the Open-Meteo single-runs API, averaged into a "TL mean".
  - **GEFS and EPS:** the 31 GEFS and 51 EPS members from the Open-Meteo ensemble API, reduced to a mean, the 10th and 90th percentiles, and a rain chance from the members.
  - **REFS:** the weighted ensemble mean from NOMADS (`refs.YYYYMMDD/HH/ensprod/refs.tHHz.mean.fNN.conus.grib2`). Only the needed fields are downloaded, by byte range from the `.idx` files, then read at the house's grid point with eccodes. That's every 3 h out to 60 h, filled in to hourly. It's only downloaded again when a new REFS cycle appears.
  - **Verification:** each model is scored on temperature, dew point and wind against KCOI observations (KXMR fallback) over two windows, the last 7 days and the last 30 days. The observations come from the Iowa Environmental Mesonet archive, with api.weather.gov as a 7-day-only fallback.
    - The latest-run models are scored from Open-Meteo's previous-runs API.
    - The TL means, GEFS, EPS and REFS are scored from `data/archive.json`, which `fetch.py` adds to each hour, so their 7-day scores fill in over the first week and their 30-day scores over the first month.
  - **Weights:** each model's weight is 1/MAE², set separately for each variable, lead day and window. The page has a 7-day / 30-day toggle.
- `index.html` reads the saved locations' files. Only the NWS forecast loads live from api.weather.gov.
- **Custom location** (in the menu): search an address or type a lat/lon. The page then builds the same forecast live in the browser from Open-Meteo, the Iowa Environmental Mesonet (IEM) and NWS, using the nearest NWS observing station for scoring. It leaves out two things:
  - REFS, which needs the GRIB step.
  - The forecast archive. GEFS/EPS and the time-lagged means get estimated weights.
- **Share links:** `?loc=<id>` for a saved location, `?lat=..&lon=..&name=..` for a custom one. The page's "Copy share link" button makes them.

## Adding family locations
Edit `locations.json` and commit; the push triggers a rebuild:
```json
[
  { "id": "home", "name": "Home · Merritt Island", "lat": 28.4501, "lon": -80.6893, "station": "KCOI", "tz": "America/New_York" },
  { "name": "Mom & Dad", "lat": 35.78, "lon": -78.64, "tz": "America/New_York" }
]
```
- `id` is optional. If you leave it out, it's made from the name ("mom-dad"), and it's what goes in share links.
- `station` is optional. Without it, the job uses the nearest NWS observing station that has 300+ hours in the IEM archive.
- `tz` defaults to `America/New_York`.
- REFS only covers CONUS. A location outside it just shows REFS as unavailable.
- **Each location adds about 35 Open-Meteo requests an hour.** The free tier allows 10,000 a day, which works out to roughly 8–10 locations.
- **The repo is public, so these coordinates are too.** For family homes, round them to two decimals (about 1 km); at 2.5–3 km grid spacing it makes no real difference to the forecast.

## Setup
1. Create a new **public** repo (GitHub Pages needs a public repo on a free plan), e.g. `ambrosia-wx`, and upload everything in this folder, keeping `.github/workflows/update.yml` at that path.
2. Settings → Actions → General → Workflow permissions → **Read and write permissions** → Save.
3. Settings → Pages → Build and deployment → Source: **GitHub Actions**. The workflow deploys the site itself after each data update, so don't pick "Deploy from a branch".
4. Actions tab → **Update forecast data** → **Run workflow** to build the first `data/latest.json` (about 2–5 min; longer when a new REFS cycle is downloaded).
5. Open `https://<user>.github.io/ambrosia-wx/`. On iPhone, open it in Safari, then Share → Add to Home Screen.

## Notes
- Each run adds one data commit. GitHub turns scheduled workflows off after 60 days with no repo activity; those data commits count as activity.
- The location is set by `LAT`/`LON` at the top of `fetch.py`.

## Local ML correction (home)
- `train.py` (monthly, `.github/workflows/train.yml`, or Actions → **Train local ML correction** → Run workflow) learns KCOI's errors from about 2 years of history:
  - **Inputs:** each model's day-1/2/3 forecasts for KCOI, from Open-Meteo's previous-runs archive.
  - **Truth:** the KCOI observations from IEM.
  - **Model:** one gradient-boosted model per variable (temperature, dew point, wind) and lead day. Each one predicts a correction to the model mean, using every model's forecast, the spread, wind direction, cloud cover and time of day. The time-of-year terms are only used once there's a full year of data.
  - **Deploy guard:** each model is tested on the last 90 days, which are held out of training. It's only deployed if it beats the plain model mean there by at least 2%. Results are in `data/ml_report.json`.
- **Live:** `fetch.py` applies the models to the latest runs for any location with `"ml": true` (only home, since they're trained on KCOI), which gives a "Local ML" line in gold.
  - **Scoring:** it's scored and weighted like every other source. Until the live archive builds up, it starts from its holdout score.
  - **Weight cap:** no single source can take more than half the blend.
- **Tempest (next step):** once your station is reporting, the hourly job will add a rolling correction from KCOI to your backyard on top of this.
