"""
Ocean map images for the Boating tab, drawn here instead of on map tiles.

* Shoreline: GSHHG full resolution (University of Hawaii / SOEST), which includes Topsail Island, the sounds
  and the inlets. Downloaded once (~150 MB zip), clipped to the map box, and kept in data/coast_<id>.json.
  Falls back to Natural Earth 1:10m if GSHHG can't be fetched.
* Fields come from data/marine_grid_<id>.json (built by marine.py). Ocean fields are filled a little way into
  the land-masked cells so the color reaches the real shoreline, then the land is painted over them.
* Direction marks: every arrow (wind, waves, currents) points the way things are moving, so an arrow pointing
  up is a south wind. The tap readout and chart labels name the direction wind and waves come FROM.
* Plain lon/lat axes with a cos(latitude) aspect, so a tap on the image maps straight back to lon/lat.

Writes  _site-ready PNGs to data/maps/<id>/<view>_<var>_<frame>.png and data/maps/<id>/manifest.json.
"""
import io, json, math, os, zipfile
import numpy as np

import fetch
from fetch import log, load, save, S

GSHHG = "https://www.soest.hawaii.edu/pwessel/gshhg/gshhg-shp-2.3.7.zip"
NE_LAND = "https://raw.githubusercontent.com/nvkelso/natural-earth-vector/master/geojson/ne_10m_land.geojson"

# discrete classes — the page legend uses the same edges and colors
SEQ = ["#16346b", "#1f6fb8", "#14a3a8", "#3ccf7a", "#ffd23f", "#ff8a3d", "#ff2e88", "#b3176b"]
CLASSES = {
    "wave_height": dict(edges=[0, 1, 2, 3, 4, 5, 6, 8], colors=SEQ, unit="ft", label="Wave height", dir="wave_direction", mark="arrow_from"),
    "wave_period": dict(edges=[0, 3, 4, 5, 6, 8, 10, 12], colors=SEQ[::-1], unit="s", label="Wave period", dir="wave_direction", mark="arrow_from"),
    "wind_kt": dict(edges=[0, 5, 10, 15, 20, 25, 30, 35], colors=SEQ, unit="kt", label="Wind", dir="wind_dir", mark="arrow_from", ocean=False),
    "gust_kt": dict(edges=[0, 10, 15, 20, 25, 30, 35, 40], colors=SEQ, unit="kt", label="Wind gusts", dir="wind_dir", mark="arrow_from", ocean=False, speed="wind_kt"),
    "sst": dict(edges=[40, 50, 55, 60, 65, 70, 75, 80], colors=["#3d1a7a", "#16346b", "#1f6fb8", "#14a3a8", "#3ccf7a", "#ffd23f", "#ff8a3d", "#ff2e88"], unit="°F", label="Water temperature"),
    "current_kt": dict(edges=[0, 0.25, 0.5, 0.75, 1, 1.5, 2, 3], colors=SEQ, unit="kt", label="Current", dir="current_dir", mark="arrow_to"),
}
VIEWS = {
    "bay": dict(name="Onslow Bay", vars=["wave_height", "wave_period", "wind_kt", "gust_kt", "sst", "current_kt"], width_in=9.0, every=1),
    "inlet": dict(name="Topsail close-up", box=[-77.95, 34.12, -77.30, 34.58], vars=["wave_height", "wave_period", "wind_kt"], width_in=9.0, every=1),
}
PLACES = [("Wilmington", 34.2257, -77.9447), ("Hampstead", 34.3677, -77.7108), ("Surf City", 34.4271, -77.5461),
          ("Topsail Beach", 34.3655, -77.6305), ("Wrightsville Beach", 34.2085, -77.7964), ("Jacksonville", 34.7541, -77.4302),
          ("Sneads Ferry", 34.5527, -77.3966), ("Carolina Beach", 34.0352, -77.8936), ("Cape Fear", 33.84, -77.96),
          ("Morehead City", 34.7229, -76.7260), ("Swansboro", 34.6876, -77.1191), ("Southport", 33.9210, -78.0203)]
LABEL_OFF = {"Hampstead": (-0.008, 0.006, "right"), "Topsail Beach": (0.012, -0.018, "left"), "Wrightsville Beach": (0.01, -0.018, "left")}
BG, LAND, COASTC, INK = "#0d0624", "#2b2147", "#e8e2ff", "#f4f0ff"


# ---------------------------------------------------------------- shoreline
def coastline(cfg, box):
    """GeoJSON (Multi)Polygon of land clipped to box [w, s, e, n]; cached in data/coast_<id>.json."""
    from shapely.geometry import shape, mapping, box as sbox, Polygon
    from shapely.ops import unary_union
    path = os.path.join(fetch.OUT_DIR, f"coast_{cfg['id']}.json")
    old = load(path, {})
    if old.get("bbox") == box and old.get("source", "").startswith("GSHHG"):
        return old
    bb = sbox(box[0] - 0.05, box[1] - 0.05, box[2] + 0.05, box[3] + 0.05)
    land, source = None, None
    try:
        import shapefile
        r = S.get(GSHHG, timeout=600); r.raise_for_status()
        z = zipfile.ZipFile(io.BytesIO(r.content))
        rd = shapefile.Reader(shp=io.BytesIO(z.read("GSHHS_shp/f/GSHHS_f_L1.shp")), shx=io.BytesIO(z.read("GSHHS_shp/f/GSHHS_f_L1.shx")),
                              dbf=io.BytesIO(z.read("GSHHS_shp/f/GSHHS_f_L1.dbf")))
        polys = []
        for shp in rd.iterShapes(bbox=list(bb.bounds)):
            pts, parts = shp.points, list(shp.parts) + [len(shp.points)]
            for a, b in zip(parts, parts[1:]):
                p = Polygon(pts[a:b])
                if p.is_valid and p.intersects(bb):
                    polys.append(p.intersection(bb))
        land, source = unary_union(polys), "GSHHG 2.3.7 full resolution"
    except Exception as e:
        log("GSHHG failed, using Natural Earth:", e)
        g = S.get(NE_LAND, timeout=180).json()
        land = unary_union([shape(f["geometry"]).intersection(bb) for f in g["features"] if shape(f["geometry"]).intersects(bb)])
        source = "Natural Earth 1:10m"
    land = land.simplify(0.0003)
    out = dict(bbox=box, source=source, land=json.loads(json.dumps(mapping(land))))
    save(path, out)
    return out


# ---------------------------------------------------------------- helpers
def fill_nan(a, iters=3):
    """Spread values a few cells into NaN (land-masked) cells so color reaches the shoreline."""
    a = a.copy()
    for _ in range(iters):
        m = np.isnan(a)
        if not m.any():
            break
        p = np.pad(a, 1, constant_values=np.nan)
        nb = np.stack([p[:-2, 1:-1], p[2:, 1:-1], p[1:-1, :-2], p[1:-1, 2:], p[:-2, :-2], p[2:, 2:], p[:-2, 2:], p[2:, :-2]])
        cnt = (~np.isnan(nb)).sum(0)
        mean = np.where(cnt > 0, np.nansum(nb, 0) / np.maximum(cnt, 1), np.nan)
        a[m] = mean[m]
    return a


def land_patches(geo):
    from matplotlib.path import Path
    from matplotlib.patches import PathPatch
    polys = [geo["coordinates"]] if geo["type"] == "Polygon" else geo["coordinates"]
    verts, codes = [], []
    for poly in polys:
        for ring in poly:
            ring = [tuple(p) for p in ring]
            verts += ring; codes += [Path.MOVETO] + [Path.LINETO] * (len(ring) - 2) + [Path.CLOSEPOLY]
    return Path(verts, codes)


# ---------------------------------------------------------------- render
def render(cfg, G, marine_points, buoys):
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    from matplotlib.colors import ListedColormap, BoundaryNorm
    from matplotlib.patches import PathPatch
    from PIL import Image

    lats_all = np.array(G["lat"]); lons_all = np.array(G["lon"])
    ulat = np.unique(lats_all); ulon = np.unique(lons_all)
    iy = {v: i for i, v in enumerate(ulat)}; ix = {v: i for i, v in enumerate(ulon)}
    rows = np.array([iy[a] for a in lats_all]); cols = np.array([ix[o] for o in lons_all])
    LON, LAT = np.meshgrid(ulon, ulat)
    full_box = [float(ulon[0]), float(ulat[0]), float(ulon[-1]), float(ulat[-1])]
    coast = coastline(cfg, full_box)
    land_path = land_patches(coast["land"])

    def grid2d(flat):
        a = np.full((len(ulat), len(ulon)), np.nan)
        v = np.array([np.nan if x is None else x for x in flat], dtype=float)
        a[rows, cols] = v
        return a

    out_dir = os.path.join(fetch.OUT_DIR, "maps", cfg["id"]); os.makedirs(out_dir, exist_ok=True)
    for f in os.listdir(out_dir):
        if f.endswith(".png"):
            os.remove(os.path.join(out_dir, f))
    manifest = dict(generated=G["generated"], times=G["times"], coast_source=coast["source"], views={}, classes=CLASSES)
    nt = len(G["times"])

    for vid, view in VIEWS.items():
        box = view.get("box") or full_box
        w, s, e, n = box
        lat0 = (s + n) / 2
        aspect = 1 / math.cos(math.radians(lat0))
        width = view["width_in"]
        height = width * (n - s) * aspect / (e - w)
        fig = plt.figure(figsize=(width, height), dpi=110, facecolor=BG)
        ax = fig.add_axes([0, 0, 1, 1]); ax.set_facecolor("#13233d")
        ax.set_xlim(w, e); ax.set_ylim(s, n); ax.set_aspect("auto"); ax.axis("off")   # figure size already carries the cos(lat) aspect
        land_patch = ax.add_patch(PathPatch(land_path, facecolor=LAND, edgecolor=COASTC, linewidth=0.7, zorder=3))
        # graticule
        for lo in np.arange(math.ceil(w * 4) / 4, e, 0.25):
            ax.plot([lo, lo], [s, n], color="#ffffff", alpha=0.08, lw=0.6, zorder=4)
        for la in np.arange(math.ceil(s * 4) / 4, n, 0.25):
            ax.plot([w, e], [la, la], color="#ffffff", alpha=0.08, lw=0.6, zorder=4)
        for name, la, lo in PLACES:
            if w < lo < e and s < la < n:
                ax.plot(lo, la, "o", ms=2.5, color=INK, zorder=6)
                dx, dy, ha = LABEL_OFF.get(name, (0.008, 0.006, "left"))
                ax.text(lo + dx, la + dy, name, color=INK, fontsize=11, zorder=6, ha=ha,
                        bbox=dict(boxstyle="round,pad=0.15", fc=BG, ec="none", alpha=0.55))
        for p in marine_points.values():
            ax.plot(p["lon"], p["lat"], "o", ms=8, mfc="#ff2e88", mec="white", mew=1.5, zorder=8)
        for b in buoys.values():
            if b.get("lat") and b.get("kind") != "wind" and w < b["lon"] < e and s < b["lat"] < n:
                ax.plot(b["lon"], b["lat"], "D", ms=5, mfc="#ffd23f", mec=BG, mew=1, zorder=8)
                ax.text(b["lon"] + 0.012, b["lat"] - 0.025, b["id"], color="#ffd23f", fontsize=10, zorder=8)
        stamp = ax.text(0.012, 0.985, "", transform=ax.transAxes, va="top", ha="left", color=INK, fontsize=15, fontweight="bold", zorder=9,
                        bbox=dict(boxstyle="round,pad=0.35", fc=BG, ec="#ff2e88", alpha=0.9))
        # thin the direction marks so they stay readable at this zoom
        cells_across = (e - w) / G["step"]
        stride = max(1, int(round(cells_across / 16)))
        sub = (slice(None, None, stride), slice(None, None, stride))
        inbox = (LON >= w) & (LON <= e) & (LAT >= s) & (LAT <= n)

        vfiles = {}
        for var in view["vars"]:
            c = CLASSES[var]
            cmap = ListedColormap(c["colors"]); levels = c["edges"] + [1e9]
            norm = BoundaryNorm(levels, cmap.N)
            files = []
            land_patch.set_alpha(1.0 if c.get("ocean", True) else 0.45)   # wind is real over land too, so let it show through
            for ti in range(nt):
                arts = []
                a = grid2d(G["fields"][var][ti])
                if c.get("ocean", True):
                    a = fill_nan(a)
                arts.append(ax.contourf(LON, LAT, a, levels=levels, cmap=cmap, norm=norm, alpha=0.88, zorder=1, extend="neither"))
                if c.get("dir"):
                    d = grid2d(G["fields"][c["dir"]][ti])
                    spd = grid2d(G["fields"][c.get("speed", var)][ti])
                    ok = inbox & ~np.isnan(d) & ~np.isnan(spd)
                    if c["mark"] == "barb":
                        rad = np.radians(d)
                        u = -spd * np.sin(rad); v = -spd * np.cos(rad)        # wind vector (toward); barbs point into the wind
                        m = ok[sub]
                        arts.append(ax.barbs(LON[sub][m], LAT[sub][m], u[sub][m], v[sub][m], length=6.5, lw=1.1, color="white", zorder=7,
                                             sizes=dict(emptybarb=0.12)))
                    else:
                        rad = np.radians(d)
                        # quiver's default angles="uv" draws (u, v) in screen space, so compass bearings stay true.
                        # Arrows always show motion: waves (given as "from") are flipped to their travel direction;
                        # currents are already given as the direction the water flows toward.
                        if c["mark"] == "arrow_from":
                            u, v = -np.sin(rad), -np.cos(rad)
                        else:
                            u, v = np.sin(rad), np.cos(rad)
                        m = ok[sub]
                        arts.append(ax.quiver(LON[sub][m], LAT[sub][m], u[sub][m], v[sub][m], color="white", zorder=7, pivot="middle",
                                              scale=20, width=0.0038, headwidth=4, headlength=4.5, headaxislength=4))
                when = G["times"][ti]
                hh = int(when[11:13]); ampm = "a" if hh < 12 else "p"
                from datetime import datetime
                dname = datetime.strptime(when[:10], "%Y-%m-%d").strftime("%a %b %-d")
                stamp.set_text(f"{c['label']} · {dname} {hh % 12 or 12}{ampm}")
                fn = f"{vid}_{var}_{ti:02d}.png"
                buf = io.BytesIO(); fig.savefig(buf, format="png", facecolor=BG); buf.seek(0)
                Image.open(buf).convert("RGB").quantize(colors=128, method=Image.Quantize.MEDIANCUT).save(os.path.join(out_dir, fn), optimize=False)
                files.append(fn)
                for art in arts:
                    art.remove()
            vfiles[var] = files
        px_w, px_h = fig.get_size_inches() * fig.dpi
        manifest["views"][vid] = dict(name=view["name"], box=[w, s, e, n], aspect=aspect, px=[int(round(px_w)), int(round(px_h))], files=vfiles)
        plt.close(fig)
    save(os.path.join(out_dir, "manifest.json"), manifest)
    log("maps rendered:", sum(len(f) for v in manifest["views"].values() for f in v["files"].values()), "images")
    return manifest


def main():
    """Render maps for each marine area whose grid is newer than the maps already on disk (restored from the Actions cache)."""
    cfgs = load(os.path.join(os.path.dirname(os.path.abspath(__file__)), "marine.json"), [])
    for cfg in cfgs:
        G = load(os.path.join(fetch.OUT_DIR, f"marine_grid_{cfg['id']}.json"), None)
        M = load(os.path.join(fetch.OUT_DIR, f"marine_{cfg['id']}.json"), {})
        if not G:
            log("no grid for", cfg["id"]); continue
        man = load(os.path.join(fetch.OUT_DIR, "maps", cfg["id"], "manifest.json"), {})
        if man.get("generated") == G["generated"]:
            log("maps up to date for", cfg["id"]); continue
        render(cfg, G, {p["id"]: p for p in cfg["points"]}, {b["id"]: b for b in cfg["buoys"]})


if __name__ == "__main__":
    main()
