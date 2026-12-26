"""Render the Topsail fishing atlas. All raster operations use native grid spacing."""
import json
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import matplotlib
matplotlib.use("Agg")
import cartopy.crs as ccrs
import matplotlib.patheffects as pe
import matplotlib.pyplot as plt
import numpy as np
from scipy.interpolate import RegularGridInterpolator
from shapely.geometry import shape

OUT = Path("data/maps/fishing")
OUT.mkdir(parents=True, exist_ok=True)
now = datetime.now(timezone.utc)
east = ZoneInfo("America/New_York")
pc = ccrs.PlateCarree()
box = [-77.89, -77.235, 34.035, 34.469]
reefs = [(360,20.982,36.183), (364,14.806,42.855), (362,15.657,30.392),
         (370,10.453,45.281), (366,12.950,25.250), (368,9.514,25.782)]
sites = {str(i):(34+n/60,-77-w/60) for i,n,w in reefs}
atlas = dict(generated=now.isoformat(), maps=[], species=[], inputs=[])


def read(name):
    path = Path(f"data/{name}_topsail.json")
    return json.loads(path.read_text()) if path.exists() else {}


def age(stamp):
    return (now - datetime.fromisoformat(stamp)).total_seconds()/3600


def shoreline():
    # Read only GSHHG level-one polygons intersecting the Topsail domain.
    from mpl_toolkits import basemap_data
    from shapely import Polygon, box as rectangle, clip_by_rect, union_all
    root = Path(next(iter(basemap_data.__path__)))
    bounds = (-77.95,34,-77.2,34.5)
    region = rectangle(*bounds)
    polygons = []
    with (root/"gshhs_f.dat").open("rb") as f:
        for row in (root/"gshhsmeta_f.dat").read_text().splitlines():
            level,area,_,south,north,pos,size,_ = row.split()
            if level!="1" or float(area)<.01 or float(north)<34 or float(south)>34.5:
                continue
            f.seek(int(pos))
            points = np.frombuffer(f.read(int(size)),dtype="<f4").reshape(-1,2)
            if len(points)<3 or points[:,0].min()>-77.2 or points[:,0].max()<-77.95:
                continue
            clipped = clip_by_rect(Polygon(points),*region.bounds)
            if not clipped.is_empty:
                polygons.append(clipped.buffer(0))
    return union_all(polygons).simplify(.00025) if polygons else shape(read("coast")["land"])


land = shoreline()
b = json.loads(Path("fishing/gebco.json").read_text())
y, x = np.array(b["lat"]), np.array(b["lon"])
X, Y = np.meshgrid(x, y)
depth = -np.array(b["elevation_m"])/0.3048
depth[depth <= 0] = np.nan


def resample(yy, xx, z):
    interp = RegularGridInterpolator((yy,xx),z,bounds_error=False,fill_value=np.nan)
    return interp((Y,X))


def derivative(z, coords, axis):
    # Use one-sided differences next to gaps. Never differentiate across a gap.
    a = np.moveaxis(z, axis, 0)
    d = np.diff(a, axis=0)/np.diff(np.asarray(coords))[:,None]
    f = np.vstack((d, np.full_like(a[:1],np.nan)))
    r = np.vstack((np.full_like(a[:1],np.nan), d))
    return np.moveaxis(np.where(np.isfinite(f+r),(f+r)/2,np.fmax(f,r)),0,axis)


def gradient(z, yy, xx):
    return np.hypot(derivative(z,xx*92,1),derivative(z,yy*111,0))


def render(key, title, unit, note, z, limits, cmap, stamp="", yy=y, xx=x,
           ticks=None, log=False, arrows=None, reasons=None):
    if not np.isfinite(z).any():
        return
    fig = plt.figure(figsize=(8,7),dpi=154,facecolor="#100d26")
    ax = fig.add_axes([.02,.15,.96,.84], projection=ccrs.Mercator())
    ax.set_extent(box, crs=pc)
    ax.set_facecolor("#101d36")
    lo, hi = limits
    levels = np.linspace(lo,hi,65)
    colors = ax.contourf(xx,yy,z,levels,transform=pc,cmap=cmap,extend="both",
                         corner_mask=False,antialiased=False)
    lines = ax.contour(x,y,np.where(np.isfinite(depth),smooth,np.nan),[30,60,90],colors="white",alpha=.58,
                       linewidths=.9,transform=pc)
    ax.clabel(lines,fmt="%d′",fontsize=11)
    if arrows is not None:
        ax.quiver(xx,yy,*arrows,transform=pc,color="#122038",scale=4,width=.005)
    ax.add_geometries([land],pc,facecolor="#302940",edgecolor="#f4e4cc",linewidth=1.25,zorder=4)
    ax.gridlines(crs=pc,xlocs=[-77.8,-77.6,-77.4],ylocs=[34.1,34.2,34.3,34.4],
                 color="white",alpha=.21,linestyle=":",zorder=5)
    halo = [pe.withStroke(linewidth=3.8,foreground="#110e24")]
    def label(lon, lat, name, color, size, off=(0,0), align="left"):
        ax.annotate(name,(lon,lat),transform=pc,xytext=off,textcoords="offset points",
                    fontsize=size,weight="bold",ha=align,va="center",color=color,
                    path_effects=halo,zorder=8)
    for lon,lat,name in [(-77.71,34.368,"Hampstead"),(-77.546,34.427,"Surf City"),
                         (-77.813,34.208,"Wrightsville\nBeach")]:
        label(lon,lat,name,"#dfd7ea",13,(0,5),"center")
    for i,(lat,lon) in dict(sites,Inlet=(34.338,-77.658)).items():
        inlet = i=="Inlet"
        color = "#ffdb6d" if inlet else "white"
        ax.plot(lon,lat,"*" if inlet else "o",ms=16 if inlet else 10,
                markeredgecolor="#110e24",markeredgewidth=2,color=color,transform=pc,zorder=7)
        label(lon,lat,i,color,16,(-11,0) if inlet else (9,0),"right" if inlet else "left")
    label(-77.26,34.437,"↑ N","white",15,align="right")
    ax.plot([-77.87,-77.87+9.26/92],[34.055]*2,color="white",lw=3,
            transform=pc,path_effects=halo,zorder=7)
    label(-77.82,34.072,"5 nm","white",12,align="center")
    cb = fig.colorbar(colors,cax=fig.add_axes([.08,.095,.84,.031]),orientation="horizontal",
                      ticks=ticks if ticks is not None else np.linspace(lo,hi,5))
    if log:
        cb.set_ticklabels([f"{10**v:g}" for v in ticks])
    cb.ax.tick_params(colors="white",labelsize=14)
    cb.set_label(unit,color="white",fontsize=14)
    fig.savefig(OUT/(key+".png"))
    plt.close(fig)
    values = {}
    for i,(lat,lon) in sites.items():
        j,k = abs(yy-lat).argmin(),abs(xx-lon).argmin()
        v = z[j,k]
        if np.isfinite(v):
            values[i] = round(float(10**v if log else v),3)
    item = dict(id=key,title=title,unit=unit,note=note,time=stamp,values=values)
    if reasons is not None:
        item["reasons"] = reasons
        atlas["species"].append(item)
    else:
        atlas["maps"].append(item)
    print(key,values,flush=True)


def satellites():
    sat = read("satellite")
    for kind in ("sst","chl"):
        grid = sat.get(kind,{})
        fresh = False
        temp = kind=="sst"
        name = "MUR SST" if temp else "VIIRS chlorophyll"
        for n,frame in enumerate(grid.get("frames",[])):
            stamp = frame["time"]
            hours = age(stamp)
            if not 0 <= hours < 192:
                continue
            yy,xx = np.array(grid["lat"]),np.array(grid["lon"])
            z = np.array(frame["values"],float).reshape(len(yy),len(xx))
            if not np.isfinite(z).any():
                continue
            if temp:
                unit, cmap = "°F","turbo"
                low,high = np.nanpercentile(z,[2,98])
                mid = round((low+high)/2)
                span = max(2,2*np.ceil((high-low)/4))
                lim,ticks = (mid-span,mid+span),None
                note = "MUR daily surface temperature analysis · ~1 km. Bottom temperatures can differ."
            else:
                z[z<=0] = np.nan
                z = np.log10(z)
                unit,cmap = "mg/m³","viridis"
                lim,ticks = (-1.3,1),np.log10([.05,.2,1,3,10])
                note = "NOAA-20 VIIRS · ~4 km. Log scale. Sediment can affect coastal chlorophyll estimates."
            render(kind+str(n),name+" · "+stamp[5:10],unit,note,z,lim,cmap,stamp,yy,xx,ticks,not temp)
            if not fresh:
                edge = gradient(z,yy,xx)
                render(kind+"edge",("Temperature" if temp else "Ocean color")+" breaks",
                       "°F/km" if temp else "log₁₀(chlorophyll) change/km",
                       "Brighter shading marks sharper changes. "+note,edge,
                       (0,.6 if temp else .12),"magma",stamp,yy,xx)
                fresh = True
                used = hours <= 72
                atlas["inputs"].append(name+" "+stamp[:10]+(" UTC" if used else " UTC · excluded (>72 h)"))
                if used:
                    if temp:
                        fields["sst"] = resample(yy,xx,z)
                    fields[kind+"edge"] = np.clip(resample(yy,xx,edge)/(.45 if temp else .08),0,1)
        if not fresh:
            atlas["inputs"].append(name+" unavailable")


def movement():
    grid = read("marine_grid")
    local = now.astimezone(east)
    times = [datetime.fromisoformat(t).replace(tzinfo=east) for t in grid.get("times",[])]
    if times and 0 <= age(grid["generated"]) <= 12:
        n = min(range(len(times)),key=lambda i:abs(times[i]-local))
        if abs(age(times[n].isoformat())) <= 1.5:
            yy,xx = np.unique(grid["lat"]),np.unique(grid["lon"])
            def field(key):
                return np.array(grid["fields"][key][n],float).reshape(len(yy),len(xx))
            speed, angle = field("current_kt")*.514444,np.radians(field("current_dir"))
            u,v = speed*np.sin(angle),speed*np.cos(angle)
            conv = -1e5*(derivative(u,xx*92000,1)+derivative(v,yy*111000,0))
            if np.isfinite(conv).any():
                render("flow","Surface convergence","10⁻⁵ s⁻¹",
                       "Red indicates convergence, blue divergence. Arrows show flow toward. Regional model (~9 km), too coarse for inlet currents.",
                       conv,(-3,3),"RdBu_r",times[n].isoformat(),yy,xx,arrows=(u,v))
                fields["flow"] = np.clip(resample(yy,xx,conv)/2,0,1)
                atlas["inputs"].append(times[n].strftime("Flow %b %d %H:%M ET"))
    if "flow" not in fields:
        atlas["inputs"].append("Flow unavailable")
    tide = read("marine").get("tide",{})
    from datetime import timedelta
    h = local.replace(minute=0,second=0,microsecond=0)
    a,b = [tide.get("hourly",{}).get((h+timedelta(hours=i)).strftime("%Y-%m-%dT%H:00")) for i in (-1,1)]
    if a is not None and b is not None:
        rate = (b-a)/2
        phase = "near turn" if abs(rate)<.15 else ("rising" if rate>0 else "falling")
        atlas["inputs"].append(f"Wrightsville Beach {h:%H:%M} ET · {phase} ({rate:+.2f} ft/h)")
        fields["tide"] = np.full_like(depth,min(abs(rate),1))


# Exploratory weights. No catch labels are available for calibration.
# Order: temperature, SST edge, color edge, convergence, relief, reef, depth, tide.
profiles = [
    ("bass","Black sea bass",None,(0,4,4,7,22,42,17,4),
     "Bottom structure dominates. Surface temperature is not a bottom reading."),
    ("king","King mackerel",(68,80),(32,20,8,12,6,11,7,4),
     "Warmer shelf water, thermal edges and structure. Cool water limits the score."),
    ("spanish","Spanish mackerel",(68,82),(32,15,11,11,4,8,15,4),
     "Warm, shallow shelf water and color breaks. Cool water limits the score."),
    ("mahi","Mahi-mahi",(77,84),(34,18,16,17,2,0,10,3),
     "Warm water, fronts and converging flow. This nearshore map misses most offshore habitat.")
]
keys = ["temp","sstedge","chledge","flow","relief","reef","depth","tide"]
labels = ["SST fit","thermal break","color break","convergence","bottom relief","reef proximity","depth fit","tide change"]


def rank():
    for key,name,band,weights,note in profiles:
        if band:
            if "sst" not in fields:
                continue
            sst = fields["sst"]
            fit = np.clip(1-np.maximum(band[0]-sst,sst-band[1])/10,0,1)
            fields["temp"] = fit
            note += f" SST guide {band[0]}–{band[1]} °F."
        fields["depth"] = {
            "bass":np.clip(depth/55,0,1), "spanish":np.clip((100-depth)/65,0,1),
            "king":np.clip(depth/65,0,1), "mahi":np.clip(depth/150,0,1)
        }[key]
        total,used = np.zeros_like(depth),np.zeros_like(depth)
        parts = {}
        for k,label,w in zip(keys,labels,weights):
            if w and k in fields:
                part = fields[k]*w
                parts[label] = part
                total += np.nan_to_num(part)
                used += np.isfinite(part)*w
        score = 100*total/used
        if band:
            score *= .15+.85*fit
        score[~np.isfinite(depth)] = np.nan
        reasons = {}
        for i,(lat,lon) in sites.items():
            p = abs(y-lat).argmin(),abs(x-lon).argmin()
            factors = sorted((float(v[p]),k) for k,v in parts.items() if v[p]>0)
            info = [k for _,k in factors[-2:][::-1]]
            if band and np.isfinite(sst[p]):
                info.insert(0,f"{sst[p]:.1f} °F"+(" · cool" if sst[p]<band[0] else ""))
            info.append(f"{used[p]:.0f}/100 input weight")
            reasons[i] = " · ".join(info)
        render(key,name,"Habitat fit / 100",note,score,(0,100),"inferno",reasons=reasons)


if __name__ == "__main__":
    from scipy.ndimage import gaussian_filter
    smooth = gaussian_filter(np.nan_to_num(depth),1.2)/np.maximum(gaussian_filter(np.isfinite(depth).astype(float),1.2),.001)
    relief = gradient(smooth,y,x)
    relief[~np.isfinite(depth)] = np.nan
    distance = np.minimum.reduce([np.hypot((X-lon)*92,(Y-lat)*111) for lat,lon in sites.values()])
    fields = dict(relief=np.clip(relief/8,0,1),reef=np.exp(-distance/1.5))
    satellites()
    movement()
    render("depth","Seafloor depth","ft","GEBCO 2020 · approximate grid depth, which may differ from listed reef depths.",depth,(0,120),"Blues")
    render("relief","Bottom breaks","ft/km","Slope of smoothed GEBCO depth. Small wrecks and ledges may be unresolved.",relief,(0,12),"cividis")
    rank()
    (OUT/"manifest.json").write_text(json.dumps(atlas,allow_nan=False))
