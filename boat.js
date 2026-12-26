/* Boating tab: New Topsail Inlet outlook. Reads data/marine_<id>.json, data/<wind location>.json and data/marine_grid_<id>.json. */
{
"use strict";
const A = window.AWX;
const { $, esc, valid, r0, r1, avg, sum, compass, runLabel, ago, hourLabel, dayName, shortDate, dateOf, hourOf, addDays, crosshair } = A;
const MPH2KT = 0.868976;
const WCOL = { gfsw16: "#1fa2e0", gfsw25: "#3d6bff", wam9: "#9a6cf0", wam25: "#e86bb0", mfwam: "#00b38a", gwam: "#c79500" };
const LVL = ["Good", "Fair", "Rough", "No-go"], LVLC = ["#00b38a", "#d9a400", "#f2701f", "#ff2e88"];
const B = { M: null, W: null, G: null, id: null, pt: "inlet", sel: null, charts: {}, map: null, overlay: null, loaded: false };

const fmtKeyFor = tz => { const f = new Intl.DateTimeFormat("en-CA", { timeZone: tz, year: "numeric", month: "2-digit", day: "2-digit", hour: "2-digit", hourCycle: "h23" });
  return d => { const p = Object.fromEntries(f.formatToParts(d).map(x => [x.type, x.value])); return `${p.year}-${p.month}-${p.day}T${p.hour}:00`; }; };
const ft1 = v => valid(v) ? v.toFixed(1) : "–";
function sunTimes(d, lat, lon) {
  const rad = Math.PI / 180, sin = x => Math.sin(x * rad), cos = x => Math.cos(x * rad);
  const jdNoon = Date.UTC(+d.slice(0, 4), +d.slice(5, 7) - 1, +d.slice(8, 10), 12) / 864e5 + 2440587.5;
  const n = Math.round(jdNoon - 2451545.0 + 0.0008), Js = n - lon / 360;
  const M = (357.5291 + 0.98560028 * Js) % 360, C = 1.9148 * sin(M) + 0.02 * sin(2 * M) + 0.0003 * sin(3 * M);
  const lam = (M + C + 180 + 102.9372) % 360, Jt = 2451545.0 + Js + 0.0053 * sin(M) - 0.0069 * sin(2 * lam);
  const dec = Math.asin(sin(lam) * sin(23.44)) / rad;
  const cw = (sin(-0.833) - sin(lat) * sin(dec)) / (cos(lat) * cos(dec));
  if (cw > 1 || cw < -1) return null;
  const w = Math.acos(cw) / rad, ms = J => new Date((J - 2440587.5) * 864e5);
  return { rise: ms(Jt - w / 360), set: ms(Jt + w / 360) };
}
const tKey = d => fmtKeyFor(B.M.tz)(d);
const hm = d => d.toLocaleTimeString("en-US", { timeZone: B.M.tz, hour: "numeric", minute: "2-digit" }).replace(":00", "").replace(" AM", "a").replace(" PM", "p");
function sunFor(date) {
  B.sun = B.sun || {};
  if (!B.sun[date]) { const p = B.M.points.inlet || Object.values(B.M.points)[0], s = sunTimes(date, p.lat, p.lon);
    B.sun[date] = s ? { rise: s.rise, set: s.set, riseKey: tKey(new Date(s.rise.getTime() + 30 * 60e3)), setKey: tKey(s.set) } : null; }
  return B.sun[date];
}
// NWS alerts -> minimum outlook level for the hours they cover
const ALERT_LVL = [[/gale|storm|hurricane|special marine warning|hazardous seas warning|tsunami/i, 3], [/small craft|hazardous seas watch|rough bar|dense fog|brisk wind/i, 2], [/marine weather statement|low water/i, 1]];
function alertLevel(time) {
  let lvl = 0, why = null;
  (B.alerts || []).forEach(a => { const p = a.properties, on = tKey(new Date(p.onset || p.effective)), off = tKey(new Date(p.ends || p.expires));
    if (time >= on && time < off) ALERT_LVL.forEach(([re, l]) => { if (re.test(p.event) && l > lvl) { lvl = l; why = p.event; } }); });
  return { lvl, why };
}
function thresholds() {
  let t = Object.assign({}, B.M.thresholds);
  try { Object.assign(t, JSON.parse(localStorage.getItem("ambrosia_boat_thr") || "{}")); } catch (e) {}
  return t;
}

// ---------- wave blend + members ----------
const leadOf = k => { const h = k - B.nowIdx; return h < 36 ? 1 : h < 60 ? 2 : 3; };
function wWeight(v, key, lead) {
  const W = B.M.weights && B.M.weights[A.S.win];
  const w = W && W[v] && W[v][String(lead)];
  return A.S.mode === "skill" && w && valid(w[key]) ? w[key] : 1;
}
// Wave bias vs the buoy (same window as the weights); applied to every run of a model when the switch is on.
function wBias(key, v, lead) {
  if (!A.S.biasCorr) return 0;
  const sc = B.M.verification && B.M.verification.scores && B.M.verification.scores[A.S.win];
  const x = sc && sc[key] && sc[key][v] && (sc[key][v][String(lead)] || sc[key][v]["1"]);
  return x && x.n >= 48 ? x.bias : 0;
}
const corrV = (key, v, k, x) => { if (!valid(x) || (v !== "wave_height" && v !== "wave_period")) return x; const y = x - wBias(key, v, leadOf(k)); return Math.max(v === "wave_height" ? 0 : 1, y); };
const models = pt => Object.entries(B.M.points[pt].models).filter(([k, m]) => m.series);
function blend(pt, v) {
  const ms = models(pt), wv = v === "wave_period" ? "wave_period" : "wave_height";
  return B.M.times.map((_, k) => { let a = 0, b = 0; ms.forEach(([key, m]) => { const x = corrV(key, v, k, m.series[v][k]); if (valid(x)) { const w = wWeight(wv, key, leadOf(k)); a += w * x; b += w; } }); return b ? a / b : null; });
}
function blendDir(pt) {
  const ms = models(pt);
  return B.M.times.map((_, k) => { let u = 0, w = 0, n = 0; ms.forEach(([, m]) => { const d = m.series.wave_direction[k], h = m.series.wave_height[k];
    if (valid(d) && valid(h)) { u += h * Math.sin(d * Math.PI / 180); w += h * Math.cos(d * Math.PI / 180); n++; } });
    return n ? (Math.atan2(u, w) * 180 / Math.PI + 360) % 360 : null; });
}
function members(pt, v) {   // every model's latest run plus its previous runs
  const out = B.M.times.map(() => []);
  models(pt).forEach(([key, m]) => {
    B.M.times.forEach((_, k) => { const x = corrV(key, v, k, m.series[v][k]); if (valid(x)) out[k].push(x); });
    Object.values(m.lagged || {}).forEach(l => B.M.times.forEach((_, k) => { const x = corrV(key, v, k, (l[v] || [])[k]); if (valid(x)) out[k].push(x); }));
  });
  return out;
}

// ---------- wind (from the hidden inlet location built by the hourly job) ----------
function windSeries() {
  const D = B.W; if (!D) return null;
  const idx = new Map(D.times.map((t, i) => [t, i]));
  const keys = Object.keys(D.sources).filter(k => { const s = D.sources[k]; if (!s.series || k === "ml") return false;
    if (s.kind === "det" && D.sources[k + "_tl"] && D.sources[k + "_tl"].series) return false; return true; });
  const W = D.weights && D.weights[A.S.win];
  const wt = (k, lead) => { const w = W && W.wind_speed_10m && W.wind_speed_10m[String(lead)]; return A.S.mode === "skill" && w && valid(w[k]) ? w[k] : 1; };
  const get = v => B.M.times.map((t, kk) => { const i = idx.get(t); if (i === undefined) return null; let a = 0, b = 0;
    keys.forEach(k => { const x = D.sources[k].series[v] && D.sources[k].series[v][i]; if (valid(x)) { const w = wt(k, leadOf(kk)); a += w * x; b += w; } });
    return b ? a / b * MPH2KT : null; });
  const dir = B.M.times.map((t, kk) => { const i = idx.get(t); if (i === undefined) return null; let u = 0, w = 0, n = 0;
    keys.forEach(k => { const s = D.sources[k].series, sp = s.wind_speed_10m && s.wind_speed_10m[i], d = s.wind_direction_10m && s.wind_direction_10m[i];
      if (valid(sp) && valid(d)) { u += sp * Math.sin(d * Math.PI / 180); w += sp * Math.cos(d * Math.PI / 180); n++; } });
    return n ? (Math.atan2(u, w) * 180 / Math.PI + 360) % 360 : null; });
  const mem = B.M.times.map((t) => { const i = idx.get(t); return i === undefined ? [] : keys.map(k => D.sources[k].series.wind_speed_10m && D.sources[k].series.wind_speed_10m[i]).filter(valid).map(x => x * MPH2KT); });
  return { speed: get("wind_speed_10m"), gust: get("wind_gusts_10m"), dir, mem, n: keys.length };
}

// ---------- tide phase ----------
function tideAt(tideObj) {
  const h = tideObj && tideObj.hourly || {};
  return B.M.times.map(t => valid(h[t]) ? h[t] : null);
}
function phase(tide) { return tide.map((v, k) => { const n = tide[k + 1], p = tide[k - 1];
  if (!valid(v)) return null; if (valid(n)) return n < v ? "ebb" : "flood"; if (valid(p)) return v < p ? "ebb" : "flood"; return null; }); }

// ---------- rating ----------
function rate(k, H, T, Wk, G, dir, ph, wwH, wwT, time) {
  const t = thresholds(); let lvl = 0; const why = [];
  if (!valid(H)) return { lvl: null, why: ["no wave data"] };
  if (H >= t.wave_good) { lvl = 1; }
  if (H > t.wave_max) { lvl = 2; why.push(`${ft1(H)} ft seas (over ${t.wave_max})`); }
  if (H >= t.wave_rough) { lvl = 3; why.push(`${ft1(H)} ft seas (${t.wave_rough}+ is rough)`); }
  if (valid(T) && H >= 2) {
    if (T <= t.period_dicey) { lvl = Math.max(lvl, H >= t.wave_max - 0.25 ? 3 : 2); why.push(`short ${r0(T)} s period`); }
    else if (T < t.period_good) { lvl = Math.max(lvl, 1); why.push(`${r0(T)} s period (choppy)`); }
  }
  if (valid(Wk)) {
    if (Wk >= t.wind_nogo) { lvl = 3; why.push(`wind ${r0(Wk)} kt`); }
    else if (Wk >= t.wind_caution) { lvl = Math.max(lvl, 2); why.push(`wind ${r0(Wk)} kt`); }
    else if (Wk >= t.wind_caution - 5) { lvl = Math.max(lvl, 1); }
    if (valid(G) && G >= t.wind_nogo + 5) { lvl = Math.max(lvl, 2); why.push(`gusts ${r0(G)} kt`); }
  }
  if (valid(wwH) && valid(wwT) && wwT <= 4 && wwH >= 1.5) { lvl = Math.max(lvl, wwH >= 2.5 ? 2 : 1); why.push(`short-period wind chop ${ft1(wwH)} ft at ${r0(wwT)} s`); }
  const on = B.M.onshore_from || [45, 225];
  if (ph === "ebb" && valid(dir) && dir >= on[0] && dir <= on[1] && H >= 2 && lvl < 3) { lvl += 1; why.push("ebb tide against incoming swell"); }
  const al = time ? alertLevel(time) : { lvl: 0 };
  if (al.lvl > lvl) { lvl = al.lvl; why.push(`NWS ${al.why} in effect`); } else if (al.lvl) why.push(`NWS ${al.why} in effect`);
  return { lvl, why };
}
function isDay(t) { const s = sunFor(dateOf(t)); if (!s) { const h = hourOf(t); return h >= 7 && h <= 18; } return t >= s.riseKey && t <= s.setKey; }

// ---------- compute everything for the selected point ----------
function compute() {
  const pt = B.pt, t = thresholds();
  const H = blend(pt, "wave_height"), T = blend(pt, "wave_period"), D = blendDir(pt);
  const rawMean = v => B.M.times.map((_, k) => { const xs = models(pt).map(([, m]) => m.series[v] && m.series[v][k]).filter(valid); return xs.length ? avg(xs) : null; });
  const WWH = rawMean("wind_wave_height"), WWT = rawMean("wind_wave_period");
  const mem = members(pt, "wave_height"), memT = members(pt, "wave_period");
  const wind = windSeries() || { speed: [], gust: [], dir: [], mem: [] };
  const tide = tideAt(B.M.tide), ph = phase(tide);
  const rows = B.M.times.map((time, k) => {
    const m = mem[k], n = m.length, over = m.filter(x => x > t.wave_max).length, rough = m.filter(x => x >= t.wave_rough).length;
    const shortT = memT[k].filter(x => x < t.period_good).length;
    const wm = wind.mem[k] || [], windy = wm.filter(x => x >= t.wind_caution).length;
    const r = rate(k, H[k], T[k], wind.speed[k], wind.gust[k], D[k], ph[k], WWH[k], WWT[k], time);
    return { time, k, H: H[k], T: T[k], dir: D[k], lo: n ? Math.min(...m) : null, hi: n ? Math.max(...m) : null, n, over, rough,
             pOver: n ? over / n : null, pRough: n ? rough / n : null, pShort: memT[k].length ? shortT / memT[k].length : null,
             W: wind.speed[k], G: wind.gust[k], wdir: wind.dir[k], pWindy: wm.length ? windy / wm.length : null, nw: wm.length,
             tide: tide[k], ph: ph[k], wwH: WWH[k], wwT: WWT[k], ...r };
  });
  return rows;
}

// ---------- render ----------
function renderNow() {
  const b = B.M.buoys || {}, wave = b[B.M.verification.buoy] || Object.values(b).find(x => x.kind === "wave"), wnd = Object.values(b).find(x => x.kind === "wind");
  const L = wave && wave.latest, Lw = wnd && wnd.latest;
  const key = fmtKeyFor(B.M.tz)(new Date()), tide = tideAt(B.M.tide), k = B.M.times.indexOf(key), ph = phase(tide)[k];
  const next = (B.M.tide.hilo || []).filter(x => x.t > new Date().toLocaleString("sv-SE", { timeZone: B.M.tz }).replace(" ", "T")).slice(0, 2);
  const zone = B.M.zone && B.M.zone.periods && B.M.zone.periods[0];
  const item = (label, html) => `<div class="nowi"><div class="lbl">${label}</div><div>${html}</div></div>`;
  $("bnow").innerHTML = `<h2>Right now</h2><div class="nowg">` +
    item(esc(wave ? `Waves · ${wave.name}` : "Waves"), L ? `<span class="bigv">${ft1(L.wvht)} ft</span><br>${valid(L.dpd) ? r0(L.dpd) + " s dominant" : ""}${valid(L.apd) ? ` · ${r1(L.apd)} s average` : ""}${valid(L.mwd) ? ` · from ${compass(L.mwd)}` : ""}<br><span class="r">${valid(L.wtmp) ? `water ${r0(L.wtmp)}°F · ` : ""}${ago(L.time)}</span>` : "no recent report") +
    item(esc(wnd ? `Wind · ${wnd.name}` : "Wind"), Lw && valid(Lw.wspd) ? `<span class="bigv">${r0(Lw.wspd)} kt</span><br>${compass(Lw.wdir)}${valid(Lw.gst) ? `, gusts ${r0(Lw.gst)} kt` : ""}<br><span class="r">${ago(Lw.time)}</span>` : "no recent report") +
    item(`Tide · ${esc(B.M.tide.station.name)}`, `<span class="bigv">${ph ? (ph === "ebb" ? "Falling" : "Rising") : "–"}</span><br>${ph === "ebb" ? "ebb (outgoing)" : ph ? "flood (incoming)" : ""}${next.map(x => `<br>${x.type === "H" ? "High" : "Low"} ${new Date(x.t).toLocaleTimeString("en-US", { hour: "numeric", minute: "2-digit" })} (${x.v.toFixed(1)} ft)`).join("")}`) +
    (zone ? item(`NWS ${esc(B.M.zone.zone)}`, `${esc(zone.name)}: ${esc(zone.text)}`) : "") + `</div>`;
}

function renderOutHead() {
  const p = B.M.points[B.pt];
  $("bouth").textContent = `${p.name} — next 3 days`;
  $("boutsub").textContent = B.pt === "inlet"
    ? `The ebb-tide bar just off the mouth of New Topsail Inlet, between the south end of Topsail Beach and Lea-Hutaff Island (${p.lat.toFixed(3)}, ${p.lon.toFixed(3)}). Switch to 2 or 5 mi out for conditions once you're through.`
    : `${p.name} on a 140° heading straight offshore (${p.lat.toFixed(3)}, ${p.lon.toFixed(3)}).`;
}
function renderPoints() {
  $("bpoints").innerHTML = B.M.points ? Object.entries(B.M.points).map(([id, p]) => `<label><input type="radio" name="bpt" value="${esc(id)}" ${id === B.pt ? "checked" : ""}> ${esc(p.name)}</label>`).join("") : "";
  $("bpoints").querySelectorAll("input").forEach(r => r.addEventListener("change", e => { B.pt = e.target.value; renderAll(); }));
}

function renderStrip(rows) {
  const from = B.nowIdx, to = Math.min(rows.length - 1, from + 72);
  let html = "", lastDay = null;
  for (let k = from; k <= to; k++) {
    const r = rows[k], d = dateOf(r.time), first = d !== lastDay; lastDay = d;
    const pc = valid(r.pOver) ? Math.round(r.pOver * 100) : null;
    html += `<div class="stripcol"><div class="stripday">${first ? dayName(d).slice(0, 3) + " " + hourLabel(r.time).split(" ")[1] : ""}</div>
      <button class="h ${r.lvl === null ? "" : "lvl" + r.lvl} ${isDay(r.time) ? "" : "night"} ${B.sel === k ? "sel" : ""}" data-k="${k}" aria-label="${hourLabel(r.time)} ${r.lvl === null ? "no data" : LVL[r.lvl]}"></button>
      <div class="p" title="chance over ${thresholds().wave_max} ft" style="background:rgba(255,46,136,${pc === null ? 0 : pc / 100})"></div></div>`;
  }
  $("bstrip").innerHTML = html;
  if (!$("bkey")) $("bdetail").insertAdjacentHTML("beforebegin", `<div class="key" id="bkey">${LVL.map((l, i) => `<span style="--c:${LVLC[i]}">${l}</span>`).join("")}<span style="--c:rgba(255,46,136,.6)">Pink row = chance seas top your max</span><span style="--c:rgba(255,255,255,.25)">Dim = night</span></div>`);
  $("bstrip").querySelectorAll("button.h").forEach(b => b.addEventListener("click", e => { B.sel = +e.currentTarget.dataset.k; renderStrip(rows); renderDetail(rows[B.sel]); }));
  if (B.sel !== null && rows[B.sel]) renderDetail(rows[B.sel]);
}
function renderDetail(r) {
  if (!r) return;
  const t = thresholds();
  $("bdetail").innerHTML = `<b>${hourLabel(r.time)} · ${r.lvl === null ? "no data" : LVL[r.lvl]}</b> — seas ${ft1(r.H)} ft (runs ${ft1(r.lo)}–${ft1(r.hi)}) from ${compass(r.dir)},
    ${valid(r.T) ? r0(r.T) + " s" : "–"} period${valid(r.wwH) ? ` (wind chop ${ft1(r.wwH)} ft at ${r0(r.wwT)} s)` : ""} · wind ${compass(r.wdir)} ${r0(r.W)} kt${valid(r.G) ? `, gusts ${r0(r.G)}` : ""} · tide ${r.ph || "–"}.
    Of ${r.n} model runs, <b>${r.over}</b> show over ${t.wave_max} ft and <b>${r.rough}</b> show ${t.wave_rough} ft or more.
    ${r.why.length ? "Why: " + r.why.join("; ") + "." : ""}`;
}

function renderDays(rows) {
  const t = thresholds(), today = dateOf(B.M.times[B.nowIdx]);
  $("bdays").innerHTML = [0, 1, 2, 3].map(off => {
    const d = addDays(today, off), rs = rows.filter(r => dateOf(r.time) === d && r.k >= B.nowIdx && isDay(r.time));
    if (!rs.length) return "";
    const mx = Math.max(...rs.map(r => r.H).filter(valid)), pmax = Math.max(...rs.map(r => r.pOver).filter(valid));
    const wmax = Math.max(...rs.map(r => r.W).filter(valid)), gmax = Math.max(...rs.map(r => r.G).filter(valid));
    const tmin = Math.min(...rs.map(r => r.T).filter(valid)), worst = Math.max(...rs.map(r => r.lvl).filter(valid)), best = Math.min(...rs.map(r => r.lvl).filter(valid));
    const hilo = (B.M.tide.hilo || []).filter(x => x.t.slice(0, 10) === d).map(x => `<span style="white-space:nowrap">${x.type === "H" ? "High" : "Low"} ${new Date(x.t).toLocaleTimeString("en-US", { hour: "numeric", minute: "2-digit" })}</span>`).join(" · ");
    const sn = sunFor(d);
    return `<article class="day" style="border-top-color:${LVLC[best] || "#888"}"><div class="name">${off === 0 ? "Today" : dayName(d)}</div><div class="date">${shortDate(d)} · daylight ${sn ? hm(sn.rise) + "–" + hm(sn.set) : "7a–7p"}</div>
      <div class="temps"><div><div class="lbl">Max seas</div><div class="big" style="color:${LVLC[worst]}">${ft1(mx)} ft</div></div>
      <div><div class="lbl">Chance over ${t.wave_max} ft</div><div class="big">${isFinite(pmax) ? Math.round(pmax * 100) : "–"}%</div></div></div>
      <div class="kv"><span>Best hour</span><span>${LVL[best] || "–"}</span><span>Shortest period</span><span>${isFinite(tmin) ? r0(tmin) + " s" : "–"}</span>
      <span>Wind</span><span>up to ${isFinite(wmax) ? r0(wmax) : "–"} kt${isFinite(gmax) ? `, gusts ${r0(gmax)}` : ""}</span><span>Tides</span><span>${hilo || "–"}</span></div></article>`;
  }).join("");
}

function renderWindows(rows) {
  const out = [], today = dateOf(B.M.times[B.nowIdx]);
  for (let off = 0; off < 4; off++) {
    const d = addDays(today, off), rs = rows.filter(r => dateOf(r.time) === d && r.k >= B.nowIdx && isDay(r.time));
    const wins = []; let cur = null;
    rs.forEach(r => { if (r.lvl !== null && r.lvl <= 1) { if (!cur) cur = { a: r, b: r, worst: r.lvl, p: r.pOver || 0 }; else { cur.b = r; cur.worst = Math.max(cur.worst, r.lvl); cur.p = Math.max(cur.p, r.pOver || 0); } } else if (cur) { wins.push(cur); cur = null; } });
    if (cur) wins.push(cur);
    const good = wins.filter(w => w.b.k - w.a.k >= 1);
    out.push(`<p><b>${off === 0 ? "Today" : dayName(d)}:</b> ${good.length ? good.map(w => `${hourLabel(w.a.time).split(" ")[1]}–${hourLabel(B.M.times[w.b.k + 1] || w.b.time).split(" ")[1]} (${w.worst ? "fair" : "good"}, ${Math.round(w.p * 100)}% chance over ${thresholds().wave_max} ft)`).join("; ") : "no good or fair daylight window"}</p>`);
  }
  $("bwindows").innerHTML = out.join("");
}

// Direction row along the top of a chart, with the "from" compass label under each mark.
//  Arrows point the way wind/waves are moving (up arrow = from the south); the label names the "from" direction.
//  (drawBarb is kept for opt.kind === "barb" but no chart uses it.)
function drawBarb(ctx, x, y, from, kt, color) {
  const a = from * Math.PI / 180, ux = Math.sin(a), uy = -Math.cos(a);   // unit vector toward the source
  const Ls = 20, tipx = x + ux * Ls, tipy = y + uy * Ls;
  const px = -uy, py = ux;                                               // clockwise side of the staff (Northern Hemisphere)
  ctx.strokeStyle = ctx.fillStyle = color; ctx.lineWidth = 1.8;
  ctx.beginPath(); ctx.arc(x, y, 2.2, 0, 7); ctx.fill();
  ctx.beginPath(); ctx.moveTo(x, y); ctx.lineTo(tipx, tipy); ctx.stroke();
  let s = Math.round(kt / 5) * 5, pos = 0;
  const fl = 10, step = 4;
  const at = p => [tipx - ux * p, tipy - uy * p];
  while (s >= 50) { const [bx, by] = at(pos), [cx, cy] = at(pos + 5); ctx.beginPath(); ctx.moveTo(bx, by); ctx.lineTo(bx + px * fl + ux * 2, by + py * fl + uy * 2); ctx.lineTo(cx, cy); ctx.closePath(); ctx.fill(); pos += 7; s -= 50; }
  while (s >= 10) { const [bx, by] = at(pos); ctx.beginPath(); ctx.moveTo(bx, by); ctx.lineTo(bx + px * fl + ux * 3, by + py * fl + uy * 3); ctx.stroke(); pos += step; s -= 10; }
  if (s >= 5) { if (pos === 0) pos = step; const [bx, by] = at(pos); ctx.beginPath(); ctx.moveTo(bx, by); ctx.lineTo(bx + px * fl / 2 + ux * 1.5, by + py * fl / 2 + uy * 1.5); ctx.stroke(); }
}
function drawMoveArrow(ctx, x, y, from, color) {
  const a = (from + 180) * Math.PI / 180, L2 = 8, dx = Math.sin(a) * L2, dy = -Math.cos(a) * L2, hx = x + dx, hy = y + dy;
  ctx.strokeStyle = color; ctx.lineWidth = 2; ctx.beginPath(); ctx.moveTo(x - dx, y - dy); ctx.lineTo(hx, hy);
  const a1 = a + Math.PI * 0.78, a2 = a - Math.PI * 0.78;
  ctx.moveTo(hx, hy); ctx.lineTo(hx + Math.sin(a1) * 5, hy - Math.cos(a1) * 5); ctx.moveTo(hx, hy); ctx.lineTo(hx + Math.sin(a2) * 5, hy - Math.cos(a2) * 5); ctx.stroke();
}
const dirArrows = { id: "dirArrows", afterDatasetsDraw(c, _a, opt) {
  if (!opt || !opt.dirs) return;
  const { ctx, chartArea: { left, right, top } } = c, xs = c.scales.x, n = opt.dirs.length;
  const every = Math.max(1, Math.ceil(n / Math.max(5, Math.floor((right - left) / 46))));
  ctx.save(); ctx.lineCap = "round"; ctx.textAlign = "center"; ctx.font = "600 11px Barlow, system-ui, sans-serif";
  for (let i = 0; i < n; i += every) {
    const d = opt.dirs[i]; if (!valid(d)) continue;
    const x = xs.getPixelForValue(i), y = top - 30;
    if (opt.kind === "barb") drawBarb(ctx, x, y, d, opt.speed[i] || 0, opt.color || "#ffd23f");
    else drawMoveArrow(ctx, x, y, d, opt.color || "#00e5c8");
    ctx.fillStyle = A.css("--ink"); ctx.fillText(compass(d), x, top - 6);
  }
  ctx.restore();
} };
function chart(id, labels, datasets, o = {}) {
  if (!window.Chart) return;
  if (B.charts[id]) B.charts[id].destroy();
  const txt = A.css("--ink-2"), grid = A.css("--grid");
  B.charts[id] = new Chart($(id), { type: o.type || "line", data: { labels, datasets }, plugins: [crosshair, dirArrows],
    options: { responsive: true, maintainAspectRatio: false, animation: false, interaction: { mode: "index", intersect: false }, layout: { padding: { top: o.dirs ? 52 : 0 } },
      plugins: { dirArrows: o.dirs ? { dirs: o.dirs, color: o.dirColor, kind: o.dirKind, speed: o.speed } : false, legend: { display: !!o.legend, labels: { color: txt, boxWidth: 12, filter: it => !it.text.startsWith("_") } },
        tooltip: { backgroundColor: "#1e1042", borderColor: "#ff2e88", borderWidth: 1, filter: it => !it.dataset.label.startsWith("_") && valid(it.parsed.y),
          callbacks: { label: it => ` ${it.dataset.label}: ${o.fmt ? o.fmt(it.parsed.y) : it.parsed.y.toFixed(1)}` } } },
      scales: { x: { stacked: !!o.stacked, ticks: { color: txt, maxRotation: 0, autoSkip: true, maxTicksLimit: 9 }, grid: { color: grid } },
                y: { stacked: !!o.stacked, ticks: { color: txt }, grid: { color: grid }, min: o.min, max: o.max, beginAtZero: o.zero !== false } } } });
}
const hline = (v, label, color, n) => ({ label: "_" + label, data: Array(n).fill(v), borderColor: color, borderWidth: 1, borderDash: [5, 4], pointRadius: 0 });

function renderCharts(rows) {
  const t = thresholds(), from = Math.max(0, B.nowIdx - 24), to = Math.min(rows.length - 1, B.nowIdx + 72);
  const rs = rows.slice(from, to + 1), labels = rs.map(r => hourLabel(r.time)), n = rs.length, pt = B.pt;
  // probability
  $("bprobh").textContent = `Chance of seas over ${t.wave_max} ft — ${B.M.points[pt].name}`;
  chart("b_prob", labels, [
    { label: `Over ${t.wave_max} ft`, data: rs.map(r => valid(r.pOver) ? 100 * r.pOver : null), backgroundColor: "#ff2e88", type: "bar", barPercentage: 1, categoryPercentage: 1 },
    { label: `${t.wave_rough} ft or more`, data: rs.map(r => valid(r.pRough) ? 100 * r.pRough : null), borderColor: "#ffd23f", backgroundColor: "#ffd23f", borderWidth: 2, pointRadius: 0 },
    { label: `Wind ${t.wind_caution}+ kt`, data: rs.map(r => valid(r.pWindy) ? 100 * r.pWindy : null), borderColor: "#00e5c8", borderWidth: 2, borderDash: [5, 3], pointRadius: 0 }
  ], { min: 0, max: 100, legend: true, fmt: y => Math.round(y) + "%" });
  const nm = Math.max(...rs.map(r => r.n));
  $("bprobnote").textContent = `Out of ${nm} wave-model runs (6 models × latest + 2 earlier runs). Wind chance is out of ${Math.max(...rs.map(r => r.nw))} weather models at the inlet. The GEFS and ECMWF wave ensembles would add real ensemble members, but they currently return no data from the source.`;
  // wave height: models, member range, blend, buoy obs
  const buoy = B.M.buoys[B.M.verification.buoy] || {};
  const obsH = rs.map(r => buoy.recent && buoy.recent[r.time] ? buoy.recent[r.time].wvht : null);
  const ds = [{ label: "_lo", data: rs.map(r => r.lo), borderWidth: 0, pointRadius: 0, fill: false },
              { label: "_hi", data: rs.map(r => r.hi), borderWidth: 0, pointRadius: 0, backgroundColor: "rgba(0,229,200,.12)", fill: "-1" }];
  models(pt).forEach(([k, m]) => ds.push({ label: m.name, data: m.series.wave_height.slice(from, to + 1).map((x, i) => corrV(k, "wave_height", from + i, x)), borderColor: WCOL[k], borderWidth: 1.3, pointRadius: 0, tension: .25 }));
  ds.push({ label: "Blend", data: rs.map(r => r.H), borderColor: "#fff", borderWidth: 3, pointRadius: 0, tension: .25 });
  ds.push({ label: `Buoy ${buoy.id || ""}`, data: obsH, borderColor: "#ffd23f", backgroundColor: "#ffd23f", showLine: false, pointRadius: 2.5 });
  ds.push(hline(t.wave_max, "max", "#d9a400", n), hline(t.wave_rough, "rough", "#ff2e88", n));
  chart("b_hs", labels, ds, { fmt: y => y.toFixed(1) + " ft", dirs: rs.map(r => r.dir) });
  // period
  const obsT = rs.map(r => buoy.recent && buoy.recent[r.time] ? buoy.recent[r.time].apd : null);
  const dp = models(pt).map(([k, m]) => ({ label: m.name, data: m.series.wave_period.slice(from, to + 1).map((x, i) => corrV(k, "wave_period", from + i, x)), borderColor: WCOL[k], borderWidth: 1.3, pointRadius: 0, tension: .25 }));
  dp.push({ label: "Blend", data: rs.map(r => r.T), borderColor: "#fff", borderWidth: 3, pointRadius: 0 });
  dp.push({ label: `Buoy avg period`, data: obsT, borderColor: "#ffd23f", backgroundColor: "#ffd23f", showLine: false, pointRadius: 2.5 });
  dp.push(hline(t.period_good, "good", "#00b38a", n), hline(t.period_dicey, "dicey", "#ff2e88", n));
  chart("b_tp", labels, dp, { fmt: y => y.toFixed(1) + " s", dirs: rs.map(r => r.dir) });
  // wind
  chart("b_wind", labels, [
    { label: "Sustained", data: rs.map(r => r.W), borderColor: "#fff", borderWidth: 3, pointRadius: 0 },
    { label: "Gusts", data: rs.map(r => r.G), borderColor: "#ff8a3d", borderWidth: 1.5, borderDash: [4, 3], pointRadius: 0 },
    hline(t.wind_caution, "caution", "#d9a400", n), hline(t.wind_nogo, "nogo", "#ff2e88", n)
  ], { fmt: y => Math.round(y) + " kt", dirs: rs.map(r => r.wdir), dirColor: "#ffd23f" });
  // tide
  const mar = tideAt(B.M.marina_tide).slice(from, to + 1);
  $("btideh").textContent = `Tide ft (MLLW) — ${B.M.tide.station.name}${mar.some(valid) ? " and " + B.M.marina_tide.station.name : ""}`;
  chart("b_tide", labels, [
    { label: B.M.tide.station.name, data: rs.map(r => r.tide), borderColor: "#00e5c8", borderWidth: 2.5, pointRadius: 0, fill: "origin", backgroundColor: "rgba(0,229,200,.10)", segment: { backgroundColor: c => rs[c.p0DataIndex] && rs[c.p0DataIndex].ph === "ebb" ? "rgba(255,46,136,.18)" : "rgba(0,229,200,.10)" } },
    { label: B.M.marina_tide.station.name, data: mar, borderColor: "#9a6cf0", borderWidth: 1.5, pointRadius: 0 }
  ], { legend: true, zero: false, fmt: y => y.toFixed(1) + " ft" });
}

function renderVerif() {
  const V = B.M.verification && B.M.verification.scores && B.M.verification.scores[A.S.win], L = String(A.S.lead || 1);
  if (!V || !Object.keys(V).length) { $("bverif").innerHTML = ""; $("bverifnote").textContent = "No verification yet."; return; }
  const keys = B.M.models.map(m => m.key).filter(k => V[k]);
  const best = {}; ["wave_height", "wave_period"].forEach(v => { let b = null; keys.forEach(k => { const s = V[k][v] && V[k][v][L]; if (s && (!b || s.mae < b.mae)) b = { k, mae: s.mae }; }); best[v] = b && b.k; });
  const norm = v => { const W = B.M.weights && B.M.weights[A.S.win] && B.M.weights[A.S.win][v] && B.M.weights[A.S.win][v]["1"]; if (!W) return {}; const s = sum(keys.map(k => W[k] || 0)); return Object.fromEntries(keys.map(k => [k, (W[k] || 0) / s])); };
  const wh = norm("wave_height");
  $("bverif").innerHTML = `<thead><tr><th>Model</th><th>Run</th><th>Height MAE ft</th><th>bias</th><th>Period MAE s</th><th>bias</th><th>hrs</th><th>Blend wt (height, D1)</th></tr></thead><tbody>` +
    keys.map(k => { const m = B.M.points[B.pt].models[k] || {}, h = V[k].wave_height && V[k].wave_height[L], p = V[k].wave_period && V[k].wave_period[L];
      return `<tr><td><span class="sw" style="border-top-color:${WCOL[k]}"></span>${esc(m.name || k)}</td><td class="l">${runLabel(m.run)}</td>
        <td class="${best.wave_height === k ? "best" : ""}">${h ? h.mae.toFixed(2) : "–"}</td><td class="r">${h ? (h.bias >= 0 ? "+" : "") + h.bias.toFixed(2) : ""}</td>
        <td class="${best.wave_period === k ? "best" : ""}">${p ? p.mae.toFixed(1) : "–"}</td><td class="r">${p ? (p.bias >= 0 ? "+" : "") + p.bias.toFixed(1) : ""}</td>
        <td class="r">${h ? h.n : "–"}</td><td>${valid(wh[k]) ? r0(100 * wh[k]) + "%" : "–"}</td></tr>`; }).join("") + "</tbody>";
  $("bverifnote").textContent = `Each model's forecast from ${L} day${L === "1" ? "" : "s"} earlier, checked against NDBC buoy ${B.M.verification.buoy} (Masonboro Inlet, the nearest nearshore wave buoy, about 25 km SW of the inlet) over the last ${A.S.win} days. Height is significant wave height; period compares each model's mean period with the buoy's average period. The blend on this tab uses these scores the same way the weather tab does (1/MAE², set by lead day, no model over half). The 7/30-day, equal-weight and bias-removal switches on the Weather tab apply here too.`;
}

function renderZone() {
  const z = B.M.zone;
  $("bzone").innerHTML = z ? `<b>${esc(z.name)}</b> <span class="r">(updated ${z.updated ? ago(z.updated) : "–"})</span>` + z.periods.map(p => `<p><b>${esc(p.name)}:</b> ${esc(p.text)}</p>`).join("") : "Marine zone forecast unavailable.";
}

function renderThresholds() {
  const t = thresholds(), labels = { wave_good: "Comfortable seas under (ft)", wave_max: "Max seas (ft)", wave_rough: "Rough at (ft)", period_good: "Good period from (s)", period_dicey: "Dicey period at or under (s)", wind_caution: "Wind caution (kt)", wind_nogo: "Wind no-go (kt)" };
  $("bthr").innerHTML = Object.entries(labels).map(([k, l]) => `<label>${l}<input type="number" step="0.5" id="thr_${k}" value="${t[k]}"></label>`).join("") + `<label><button class="ghost" id="thr_reset" style="color:var(--ink)">Reset to defaults</button></label>`;
  Object.keys(labels).forEach(k => $("thr_" + k).addEventListener("change", () => {
    const cur = {}; Object.keys(labels).forEach(x => { const v = parseFloat($("thr_" + x).value); if (valid(v)) cur[x] = v; });
    try { localStorage.setItem("ambrosia_boat_thr", JSON.stringify(cur)); } catch (e) {} renderAll(); }));
  $("thr_reset").addEventListener("click", () => { try { localStorage.removeItem("ambrosia_boat_thr"); } catch (e) {} renderThresholds(); renderAll(); });
}

// ---------- map ----------
// Discrete color classes, so a color reads as a value range. `lim` marks the class that starts at Dad's limit.
const SEQ7 = ["#16346b", "#1f6fb8", "#14a3a8", "#3ccf7a", "#ffd23f", "#ff8a3d", "#ff2e88", "#b3176b"];
const CLASSES = {
  wave_height: { edges: [0, 1, 2, 3, 4, 5, 6, 8], unit: "ft", colors: SEQ7, dir: "wave_direction", limKey: "wave_max" },
  wave_period: { edges: [0, 3, 4, 5, 6, 8, 10, 12], unit: "s", colors: ["#b3176b", "#ff2e88", "#ff8a3d", "#ffd23f", "#3ccf7a", "#14a3a8", "#1f6fb8", "#16346b"], dir: "wave_direction", limKey: "period_good" },
  wind_kt: { edges: [0, 5, 10, 15, 20, 25, 30, 35], unit: "kt", colors: SEQ7, dir: "wind_dir", limKey: "wind_caution" },
  gust_kt: { edges: [0, 10, 15, 20, 25, 30, 35, 40], unit: "kt", colors: SEQ7, dir: "wind_dir", limKey: "wind_nogo" },
  sst: { edges: [40, 50, 55, 60, 65, 70, 75, 80], unit: "°F", colors: ["#3d1a7a", "#16346b", "#1f6fb8", "#14a3a8", "#3ccf7a", "#ffd23f", "#ff8a3d", "#ff2e88"] },
  current_kt: { edges: [0, 0.25, 0.5, 0.75, 1, 1.5, 2, 3], unit: "kt", colors: SEQ7, dir: "current_dir", to: true },
};
const hex = h => [1, 3, 5].map(i => parseInt(h.slice(i, i + 2), 16));
function classOf(c, v) { let i = 0; while (i + 1 < c.edges.length && v >= c.edges[i + 1]) i++; return i; }
function renderLegend(v) {
  const c = CLASSES[v], t = thresholds(), lim = c.limKey ? t[c.limKey] : null;
  $("maplegend").innerHTML = c.edges.map((e, i) => `<div><div class="sw2 ${lim !== null && e === lim ? "lim" : ""}" style="background:${c.colors[i]}" title="${e}${i + 1 < c.edges.length ? "–" + c.edges[i + 1] : "+"} ${c.unit}"></div>
    <div class="tk">${i + 1 < c.edges.length ? e : `${e}+ <span class="unit">${c.unit}</span>`}</div></div>`).join("");
}
// ---------- ocean map: images drawn by the hourly job (mapplots.py) ----------
function sample(vals, ix, iy, nx, ny, cell) {   // bilinear on the grid, ignoring land (null) points, else nearest water point
  const x0 = Math.floor(ix), y0 = Math.floor(iy), fx = ix - x0, fy = iy - y0; let a = 0, w = 0;
  [[0, 0], [1, 0], [0, 1], [1, 1]].forEach(([dx, dy]) => { const x = x0 + dx, y = y0 + dy; if (x < 0 || y < 0 || x >= nx || y >= ny) return;
    const v = vals[cell(x, y)]; if (!valid(v)) return; const ww = (dx ? fx : 1 - fx) * (dy ? fy : 1 - fy); a += v * ww; w += ww; });
  return w > 0.2 ? a / w : null;
}
const MAPNOTE = {
  wind_kt: "Arrows point the way the wind is blowing (an up arrow = south wind). Tap for the \"from\" direction.",
  gust_kt: "Colors are gusts; arrows point the way the wind is blowing (an up arrow = south wind).",
  wave_height: "Arrows point the way the waves are moving (an up arrow = waves from the south). Tap for the \"from\" direction.",
  wave_period: "Arrows point the way the waves are moving (an up arrow = waves from the south). Tap for the \"from\" direction.",
  current_kt: "Arrows show which way the water is flowing.",
  sst: "",
};
function mapView() { return B.maps && B.maps.views[$("mapview").value]; }
function fillMapVars() {
  const v = mapView(); if (!v) return;
  const cur = $("mapvar").value, names = { wave_height: "Wave height (ft)", wave_period: "Wave period (s)", wind_kt: "Wind (kt)", gust_kt: "Gusts (kt)", sst: "Water temp (°F)", current_kt: "Current (kt)" };
  $("mapvar").innerHTML = Object.keys(v.files).map(k => `<option value="${k}">${names[k] || k}</option>`).join("");
  if (v.files[cur]) $("mapvar").value = cur;
}
function renderLegendM(v) {
  const c = (B.maps && B.maps.classes[v]) || CLASSES[v]; if (!c) return;
  const t = thresholds(), lim = CLASSES[v] && CLASSES[v].limKey ? t[CLASSES[v].limKey] : null;
  $("maplegend").innerHTML = c.edges.map((e, i) => `<div><div class="sw2 ${lim !== null && e === lim ? "lim" : ""}" style="background:${c.colors[i]}"></div>
    <div class="tk">${i + 1 < c.edges.length ? e : `${e}+ <span class="unit">${c.unit}</span>`}</div></div>`).join("");
}
function drawMap() {
  const view = mapView(); if (!view) return;
  const v = $("mapvar").value, ti = Math.min(+$("maptime").value, view.files[v].length - 1);
  $("maptimel").textContent = B.maps.times[ti] ? hourLabel(B.maps.times[ti]) : "";
  $("mapimg").src = `data/maps/${B.id}/${view.files[v][ti]}?g=${encodeURIComponent(B.maps.generated)}`;
  renderLegendM(v);
  $("mapsrc").textContent = `${MAPNOTE[v] || ""} White outline in the key = your limit. Tap the map for the exact value. Shoreline: ${B.maps.coast_source}.`;
  $("maptip").hidden = true;
}
function preload() {   // fetch the current animation's frames ahead so playback is smooth on a phone
  const view = mapView(); if (!view) return; const v = $("mapvar").value;
  (B.pre = B.pre || {});
  view.files[v].forEach(f => { const u = `data/maps/${B.id}/${f}?g=${encodeURIComponent(B.maps.generated)}`; if (!B.pre[u]) { const i = new Image(); i.src = u; B.pre[u] = i; } });
}
function togglePlay(force) {
  const btn = $("mapplay"), play = force !== undefined ? force : !B.timer;
  if (B.timer) { clearInterval(B.timer); B.timer = null; }
  if (play && mapView()) {
    preload();
    B.timer = setInterval(() => {
      if ($("boatmain").hidden || document.hidden) return togglePlay(false);
      const n = B.maps.times.length; $("maptime").value = (+$("maptime").value + 1) % n; drawMap();
    }, +$("mapspeed").value);
  }
  btn.textContent = B.timer ? "❚❚ Pause" : "▶ Play"; btn.setAttribute("aria-pressed", String(!!B.timer));
}
function initMap() {
  if (B.mapInit || !B.maps) return; B.mapInit = true;
  fillMapVars();
  $("maptime").max = Math.max(0, B.maps.times.length - 1);
  $("maptime").addEventListener("input", () => { togglePlay(false); drawMap(); });
  $("mapvar").addEventListener("change", () => { drawMap(); if (B.timer) preload(); });
  $("mapview").addEventListener("change", () => { fillMapVars(); drawMap(); if (B.timer) preload(); });
  $("mapplay").addEventListener("click", () => togglePlay());
  $("mapspeed").addEventListener("change", () => { if (B.timer) togglePlay(true); });
  $("mapimg").addEventListener("click", e => {
    const view = mapView(), G = B.G; if (!view || !G) return;
    const r = e.currentTarget.getBoundingClientRect(), fx = (e.clientX - r.left) / r.width, fy = (e.clientY - r.top) / r.height;
    const [w, s, east, n] = view.box, lon = w + fx * (east - w), lat = n - fy * (n - s);
    const v = $("mapvar").value, ti = +$("maptime").value, c = B.maps.classes[v];
    const lats = [...new Set(G.lat)].sort((a, b) => b - a), lons = [...new Set(G.lon)].sort((a, b) => a - b), idx = new Map(G.lat.map((la, i) => [la + "," + G.lon[i], i]));
    const cell = (x, y) => idx.get(lats[y] + "," + lons[x]), iy = (lats[0] - lat) / G.step, ix = (lon - lons[0]) / G.step;
    const gti = Math.max(0, G.times.indexOf(B.maps.times[ti]));
    const val = sample(G.fields[v][gti], ix, iy, lons.length, lats.length, cell);
    const d = c.dir && G.fields[c.dir] ? sample(G.fields[c.dir][gti], ix, iy, lons.length, lats.length, cell) : null;
    const tip = $("maptip");
    tip.innerHTML = valid(val) ? `${esc(c.label)}: ${val.toFixed(v === "current_kt" ? 2 : 1)} ${esc(c.unit)}${valid(d) ? ` · ${v === "current_kt" ? "toward" : "from"} ${compass(d)}` : ""}` : "Land — no ocean data";
    tip.style.left = (fx * 100) + "%"; tip.style.top = (fy * 100) + "%"; tip.hidden = false;
  });
  drawMap();
}

function renderAlerts() {
  const el = $("balerts"); if (!el) return;
  const al = B.alerts || [];
  el.innerHTML = al.length ? al.map(a => { const p = a.properties, lv = ALERT_LVL.find(([re]) => re.test(p.event)), c = lv ? LVLC[lv[1]] : "#9a6cf0";
    return `<details class="alert" style="border-color:${c}"><summary><b style="color:${c}">${esc(p.event)}</b> · until ${esc(new Date(p.ends || p.expires).toLocaleString("en-US", { timeZone: B.M.tz, weekday: "short", hour: "numeric", minute: "2-digit" }))}<span class="r"> · ${esc(p.senderName || "")}</span></summary>
      <p>${esc(p.headline || "")}</p><p style="white-space:pre-line">${esc(p.description || "")}</p>${p.instruction ? `<p><b>What to do:</b> ${esc(p.instruction)}</p>` : ""}</details>`; }).join("") : "";
}
async function loadAlerts() {
  const H = { headers: { Accept: "application/geo+json" } }, seen = new Set(), out = [];
  const p = B.M.points.inlet || Object.values(B.M.points)[0];
  const urls = [`https://api.weather.gov/alerts/active?point=${p.lat.toFixed(4)},${p.lon.toFixed(4)}`];
  if (B.M.zone && B.M.zone.zone) urls.push(`https://api.weather.gov/alerts/active?zone=${B.M.zone.zone}`);
  for (const u of urls) { try { const j = await (await fetch(u, H)).json(); (j.features || []).forEach(f => { if (!seen.has(f.id)) { seen.add(f.id); out.push(f); } }); } catch (e) {} }
  B.alerts = out;
  renderAll();
}
function renderHeader() {
  $("locname").textContent = B.M.name;
  const pts = Object.values(B.M.points);
  $("locline").textContent = pts.map(p => `${p.name} ${p.lat.toFixed(3)}, ${p.lon.toFixed(3)}`).join(" · ");
  $("updated").textContent = `Marine data built ${ago(B.M.generated)}${B.G ? ` · map ${ago(B.G.generated)}` : ""}`;
  const failed = [];
  Object.values(B.M.points).forEach(p => Object.values(p.models).forEach(m => { if (m.error && !failed.includes(m.name)) failed.push(m.name); }));
  const old = (Date.now() - new Date(B.M.generated)) / 3.6e6;
  $("bwarn").innerHTML = (old > 3 ? `<div class="warn">Marine data is ${old.toFixed(1)} h old; the hourly job may have failed.</div>` : "") +
    (failed.length ? `<div class="warn">Missing at some points: ${failed.map(esc).join(", ")}. A wave model's grid cell can fall on land right at the inlet.</div>` : "") +
    (!B.W ? `<div class="warn">Inlet wind data isn't built yet, so wind isn't part of the outlook.</div>` : "");
}

function renderAll() {
  if (!B.M) return;
  B.nowIdx = Math.max(0, B.M.times.indexOf(fmtKeyFor(B.M.tz)(new Date())));
  renderHeader(); renderAlerts(); renderPoints(); renderOutHead(); renderNow();
  const rows = compute();
  renderStrip(rows); renderDays(rows); renderWindows(rows); renderCharts(rows); renderVerif(); renderZone();
}

// Optional Topsail observations stay independent of the forecast pipeline.
async function updateBanksChannel() {
  const el = $("bank-level");
  if (!el) return;
  try {
    const r = await fetch("https://api.water.noaa.gov/nwps/v1/gauges/TSBN7/stageflow/observed",
      {signal: AbortSignal.timeout(10000), cache: "no-store"});
    if (!r.ok) throw Error();
    const data = await r.json(), obs = data.observed || data;
    if (!/^(ft|feet)$/i.test(obs.primaryUnits)) throw Error();
    const pts = obs.data.map(p => ({t: Date.parse(p.validTime), h: p.primary}))
      .filter(p => Number.isFinite(p.h) && Math.abs(p.h) < 100 && p.t <= Date.now())
      .sort((a,b) => b.t - a.t);
    const last = pts[0];
    if (!last || Date.now() - last.t > 7200000) throw Error();
    const prev = pts.find(p => last.t - p.t >= 3600000 && last.t - p.t <= 4500000);
    const delta = prev && last.h - prev.h;
    const trend = prev ? " · " + (delta > 0 ? "+" : "") + delta.toFixed(2) + " ft in " +
      Math.round((last.t-prev.t)/60000) + " min" : "";
    el.textContent = last.h.toFixed(2) + " ft" + trend + " · " +
      new Date(last.t).toLocaleString("en-US", {timeZone:"America/New_York", weekday:"short",
        hour:"numeric", minute:"2-digit", timeZoneName:"short"});
  } catch {
    el.textContent = "No recent reading available here. Check NOAA below.";
  }
}

// NC DMF Angler's Guide: ID, name, listed depth (ft), minutes N and W at 34° N, 77° W.
const topsailReefs = [
  [360,"Topsail",44,20.982,36.183], [364,"Billy Murrell",44,14.806,42.855],
  [362,"Tom Boyette",54,15.657,30.392], [370,"Meares Harris",52,10.453,45.281],
  [366,"",66,12.950,25.250], [368,"",66,9.514,25.782]
];
// Cartopy atlas is generated independently of the forecast and map time slider.
async function satellitePanel() {
  const panel = $("reef-sat");
  if (!panel) return;
  const root = "data/maps/fishing/";
  const message = "Fishing maps unavailable. See NOAA CoastWatch below for regional imagery.";
  try {
    const res = await fetch(root+"manifest.json?t="+Date.now(),{cache:"no-store"});
    if (!res.ok) throw Error();
    const data = await res.json();
    const age = stamp => (Date.now()-Date.parse(stamp))/3600000;
    const old = age(data.generated)>6;
    const species = data.species;
    const layers = [{title:"Species habitat fit"},...data.maps];
    if (!species.length) throw Error();
    panel.innerHTML = `<div class="fishbar"><b>Fishing atlas · New Topsail</b></div>
      <div class="fishbar"><label for="fish-species">Target species</label><select id="fish-species"></select></div>
      <div class="fishbar"><label for="fish-layer">Map layer</label><select id="fish-layer"></select></div>
      <div id="fish-date" aria-live="polite"></div>
      <a id="fish-full" target="_blank" rel="noopener"><img id="fish-image" style="width:100%;display:block;margin:8px 0;border-radius:9px" alt=""></a>
      <div id="fish-info"></div><div id="fish-values"></div>
      <details style="margin-top:12px"><summary>How to read these maps</summary>
      <p>Experimental habitat scores compare conditions on a 0–100 scale. They are not catch probabilities. A top-ranked reef can still be a poor match. Small differences may be noise.</p>
      <p>Species weights combine depth, reef distance, bottom slope, temperature and color breaks, surface convergence and tide change. Warm-water species also get a temperature penalty. Missing factors are omitted and remaining weights rescaled. Input weight shows how much of the original mix was available.</p>
      <p>Satellite fields older than 72 hours at build time are excluded. Warm-water species require recent SST. Wrightsville Beach tide change is a shared timing proxy, not inlet flow.</p>
      <p>Tap a map to enlarge. White contours mark depths in feet. Dark ocean gaps indicate missing coverage. Shading interpolates between grid points. Reef values use the nearest grid point. These maps are unsuitable for navigation.</p>
      <p>GSHHG shoreline · GEBCO Compilation Group (2020) GEBCO_2020 Grid via NOAA CoastWatch · Open-Meteo marine forecast. Species guidance from
      <a href="https://www.fisheries.noaa.gov/species/king-mackerel">NOAA Fisheries</a> and
      <a href="https://ncseagrant.ncsu.edu/hooklinescience/what-depth-and-water-temperature-do-mahi-mahi-prefer/">NC Sea Grant</a>. Weights are experimental.</p></details>`;
    const target = $("fish-species"), menu = $("fish-layer"), img = $("fish-image");
    species.forEach((s,i)=>target.add(new Option(s.title,i)));
    layers.forEach((s,i)=>menu.add(new Option(s.title,i)));
    function paint() {
      const fit = menu.selectedIndex===0;
      const layer = fit ? species[target.selectedIndex] : layers[menu.selectedIndex];
      const time = layer.time || data.generated;
      const when = new Date(time).toLocaleString("en-US",{timeZone:"America/New_York",month:"short",day:"numeric",hour:"numeric",minute:"2-digit"});
      const satellite = /^(sst|chl)/.test(layer.id);
      const stamp = satellite ? layer.time.slice(0,10)+" UTC"+(age(time)>72?" · Older than 3 days":"") :
        (layer.id==="flow"?"Forecast ":"Built ")+when+" ET";
      $("fish-date").textContent = (old?"Older build · check dates. ":"")+stamp+(fit?" · "+data.inputs.join(" · "):"");
      const link = $("fish-full");
      link.hidden=false;
      img.onerror=()=>{link.hidden=true; $("fish-info").textContent=message;};
      img.alt=layer.title+" near New Topsail Inlet · "+stamp;
      link.href=img.src=root+layer.id+".png?v="+encodeURIComponent(data.generated);
      const rows = topsailReefs.slice();
      if(fit) rows.sort(([a],[b])=>(layer.values[b]??-1)-(layer.values[a]??-1));
      const weak = fit && (layer.values[rows[0][0]]??100)<35;
      $("fish-info").textContent = (weak?"Low fit at every scored reef. ":"")+layer.note+
        (fit?" Experimental habitat index, not catch odds."+(species.length<4?" Some targets lack recent SST.":""):"");
      $("fish-values").innerHTML = rows.map(([id,name])=>{
        const v = layer.values[id];
        const value = !Number.isFinite(v)?"No coverage":fit?Math.round(v)+" / 100":v+" "+layer.unit;
        return `<div style="border-bottom:1px solid var(--line);padding:8px 0"><div class="fishbar" style="margin:0"><b>AR-${id} ${esc(name)}</b><span>${esc(value)}</span></div>
          ${fit && Number.isFinite(v)?esc(layer.reasons[id]):""}</div>`;
      }).join("");
    }
    target.onchange=()=>{menu.selectedIndex=0;paint();};
    menu.onchange=paint;
    paint();
  } catch (error) { panel.textContent=message; console.warn(message,error); }
}

function renderReefs() {
  const list = $("reef-list"), menu = $("reef-time"), g = B.G;
  if (!list || !menu) return;
  const bar = B.M.points?.inlet || {lat:34.338, lon:-77.658};
  const dist = (a,b,c,d) => 60*Math.hypot(a-c,(b-d)*Math.cos((a+c)*Math.PI/360));
  const now = fmtKeyFor("America/New_York")(new Date());
  const age = Date.now() - Date.parse(g?.generated);
  const frames = age >= -300000 && age <= 12*3600000 && Array.isArray(g?.times) && g.fields &&
    Array.isArray(g.lat) && Array.isArray(g.lon) ? g.times.map((t,i)=>({t,i})).filter(f=>f.t>=now) : [];
  menu.hidden = !frames.length;
  menu.replaceChildren(...frames.map(f=>new Option(f.t.slice(5,10)+" · "+hourLabel(f.t)+" ET",f.i)));
  $("reef-status").textContent = frames.length ? "Model forecast · grid built " + ago(g.generated) :
    "Forecast grid unavailable or out of date. Showing reef locations only.";
  const reefs = topsailReefs.map(([id,name,depth,n,w])=>{
    const lat=34+n/60, lon=-77-w/60;
    let j=-1, best=Infinity;
    if (frames.length) g.lat.forEach((a,k)=>{
      const d=dist(lat,lon,a,g.lon[k]);
      if (d<best && d<=g.step*43) { best=d; j=k; }
    });
    return {id,name,depth,lat,lon,j,miles:dist(lat,lon,bar.lat,bar.lon)};
  }).sort((a,b)=>a.miles-b.miles);
  const draw = () => {
    list.innerHTML = reefs.map(r=>{
      const value = k => frames.length ? g.fields[k]?.[menu.value]?.[r.j] : null;
      const show = (k,n,u) => Number.isFinite(value(k)) ? value(k).toFixed(n)+u : "—";
      const dir = Number.isFinite(value("current_dir")) && value("current_kt")>0 ?
        " toward "+compass(value("current_dir")) : "";
      return `<details><summary><b>AR-${r.id} ${r.name}</b> · ${r.miles.toFixed(1)} nm
        ${frames.length ? `<div class="sub">Water ${show("sst",1,"°F")} · Current ${show("current_kt",2," kt")}${dir} · Seas ${show("wave_height",1," ft")}</div>` : ""}
        </summary><div>${r.depth} ft · ${r.lat.toFixed(5)}° N, ${(-r.lon).toFixed(5)}° W</div></details>`;
    }).join("");
  };
  menu.onchange = draw;
  draw();
}

async function load() {
  try {
    const menu = await (await fetch("data/locations.json?t=" + Date.now(), { cache: "no-store" })).json();
    const m = (menu.marine || [])[0];
    if (!m) throw new Error("no marine area in data/locations.json yet");
    B.id = m.id;
    B.M = await (await fetch(`data/marine_${m.id}.json?t=` + Date.now(), { cache: "no-store" })).json();
    try { B.W = await (await fetch(`data/${B.M.wind_location}.json?t=` + Date.now(), { cache: "no-store" })).json(); } catch (e) { B.W = null; }
    try { B.G = await (await fetch(`data/marine_grid_${m.id}.json?t=` + Date.now(), { cache: "no-store" })).json(); } catch (e) { B.G = null; }
    try { B.maps = await (await fetch(`data/maps/${m.id}/manifest.json?t=` + Date.now(), { cache: "no-store" })).json(); } catch (e) { B.maps = null; }
  } catch (e) {
    $("bwarn").innerHTML = `<div class="warn"><b>Couldn't load the boating data</b> (${esc(e.message)}). It's built by the hourly GitHub Actions job; run it once after adding marine.json.</div>`;
    return;
  }
  B.loaded = true;
  if (B.id === "topsail") {
    updateBanksChannel();
    satellitePanel();
    try { renderReefs(); } catch (err) { console.warn("Reef display unavailable", err); }
  }
  renderThresholds(); renderAll(); initMap(); loadAlerts();
}

window.BOAT = { show() { if (!B.loaded) load(); else { renderAll();  } } };
document.querySelectorAll("input[name=wmode], input[name=vwin], #biascorr").forEach(r => r.addEventListener("change", () => { if (B.loaded && !$("boatmain").hidden) renderAll(); }));
if (!$("boatmain").hidden) window.BOAT.show();
setInterval(() => { if (B.loaded) { B.loaded = false; if (!$("boatmain").hidden) load(); } }, 30 * 60 * 1000);
}
