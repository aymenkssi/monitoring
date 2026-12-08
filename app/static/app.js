"use strict";
const $ = (s, el = document) => el.querySelector(s);
const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
const css = (v) => getComputedStyle(document.documentElement).getPropertyValue(v).trim();
const C = { cpu: css("--cpu"), mem: css("--mem"), swap: css("--swap"), disk: css("--disk"), rx: css("--rx"), tx: css("--tx"),
  up: css("--up"), down: css("--down"), warn: css("--warn"), pending: css("--pending") };

let DATA = null;
let sysRange = 24;
let ctrSort = { key: "cpu_pct", dir: -1 };

// ---------------------------------------------------------------- format
function fmtBytes(b, d = 1) {
  if (b == null) return "–";
  const u = ["o", "Ko", "Mo", "Go", "To"]; let i = 0;
  while (Math.abs(b) >= 1024 && i < u.length - 1) { b /= 1024; i++; }
  return `${b.toFixed(i < 2 ? 0 : d).replace(".", ",")} ${u[i]}`;
}
const fmtRate = (b) => (b == null ? "–" : fmtBytes(b) + "/s");
function fmtPct(v, d = 1) {
  if (v == null) return "–";
  if (v > 0 && v < 0.1) return "< 0,1 %";
  return `${v.toFixed(d).replace(".", ",")} %`;
}
const fmtNum = (v, d = 1) => (v == null ? "–" : v.toFixed(d).replace(".", ","));
function fmtDur(s) {
  s = Math.max(0, Math.floor(s));
  const d = Math.floor(s / 86400), h = Math.floor((s % 86400) / 3600), m = Math.floor((s % 3600) / 60);
  if (d) return `${d} j ${h} h`; if (h) return `${h} h ${m} min`; if (m) return `${m} min`; return `${s} s`;
}
function fmtTime(ts, withDate) {
  const d = new Date(ts * 1000);
  const t = d.toLocaleTimeString("fr-FR", { hour: "2-digit", minute: "2-digit" });
  return withDate ? `${d.toLocaleDateString("fr-FR", { day: "2-digit", month: "2-digit" })} ${t}` : t;
}
function ago(ts) {
  const s = Date.now() / 1000 - ts;
  if (s < 60) return "à l'instant";
  return `il y a ${fmtDur(s)}`;
}
const levelColor = (v, warn = 75, crit = 90, base = C.up) => (v >= crit ? C.down : v >= warn ? C.warn : base);

// ---------------------------------------------------------------- chart
function niceMax(v) {
  if (!(v > 0)) return 1;
  const p = Math.pow(10, Math.floor(Math.log10(v)));
  for (const m of [1, 1.2, 1.5, 2, 2.5, 3, 4, 5, 6, 8, 10]) if (m * p >= v) return m * p;
  return 10 * p;
}

function lineChart(el, { series, max, fmt = (v) => fmtNum(v), area = true }) {
  el.innerHTML = "";
  const all = series.flatMap((s) => s.data.filter((d) => d[1] != null));
  if (!all.length) { el.innerHTML = '<div class="empty">Pas encore de données — l\'historique se remplit chaque minute.</div>'; return; }
  const W = el.clientWidth || 600, H = el.clientHeight || 200, L = 52, R = 10, T = 8, B = 22;
  const ts = [...new Set(series.flatMap((s) => s.data.map((d) => d[0])))].sort((a, b) => a - b);
  const t0 = ts[0], t1 = ts.length > 1 ? ts[ts.length - 1] : ts[0] + 60;
  const yMax = max ?? niceMax(Math.max(...all.map((d) => d[1])) * 1.05);
  const x = (t) => L + ((t - t0) / (t1 - t0 || 1)) * (W - L - R);
  const y = (v) => T + (1 - v / yMax) * (H - T - B);
  const steps = ts.slice(1).map((t, i) => t - ts[i]).sort((a, b) => a - b);
  const gap = (steps[Math.floor(steps.length / 2)] || 60) * 3;

  const NS = "http://www.w3.org/2000/svg";
  const svg = document.createElementNS(NS, "svg");
  svg.setAttribute("viewBox", `0 0 ${W} ${H}`);
  let s = '<g class="grid axis">';
  for (let i = 0; i <= 4; i++) {
    const v = (yMax * i) / 4, yy = y(v);
    s += `<line x1="${L}" x2="${W - R}" y1="${yy}" y2="${yy}"/><text x="${L - 8}" y="${yy + 4}" text-anchor="end">${esc(fmt(v))}</text>`;
  }
  const span = t1 - t0, withDate = span > 86400 * 1.5;
  for (let i = 0; i <= 4; i++) {
    const t = t0 + (span * i) / 4;
    s += `<text x="${x(t)}" y="${H - 4}" text-anchor="${i === 0 ? "start" : i === 4 ? "end" : "middle"}">${fmtTime(t, withDate)}</text>`;
  }
  s += "</g><defs>";
  series.forEach((se, i) => {
    s += `<linearGradient id="g${i}${el.id}" x1="0" x2="0" y1="0" y2="1"><stop offset="0" stop-color="${se.color}" stop-opacity=".28"/><stop offset="1" stop-color="${se.color}" stop-opacity="0"/></linearGradient>`;
  });
  s += "</defs>";
  series.forEach((se, i) => {
    const segs = []; let cur = [], prevT = null;
    for (const [t, v] of se.data) {
      if (v == null || (prevT != null && t - prevT > gap)) { if (cur.length) segs.push(cur); cur = []; }
      if (v != null) cur.push([x(t), y(Math.min(v, yMax))]);
      prevT = t;
    }
    if (cur.length) segs.push(cur);
    for (const sg of segs) {
      const d = sg.map((p, j) => `${j ? "L" : "M"}${p[0].toFixed(1)},${p[1].toFixed(1)}`).join("");
      if (area && i === 0 || se.area) s += `<path d="${d}L${sg[sg.length - 1][0]},${y(0)}L${sg[0][0]},${y(0)}Z" fill="url(#g${i}${el.id})"/>`;
      s += `<path d="${d}" fill="none" stroke="${se.color}" stroke-width="1.8" stroke-linejoin="round"/>`;
      if (sg.length === 1) s += `<circle cx="${sg[0][0]}" cy="${sg[0][1]}" r="2.5" fill="${se.color}"/>`;
    }
  });
  s += `<line class="hover-line" x1="0" x2="0" y1="${T}" y2="${H - B}" visibility="hidden"/>`;
  s += `<rect x="${L}" y="${T}" width="${W - L - R}" height="${H - T - B}" fill="transparent"/>`;
  svg.innerHTML = s;
  el.appendChild(svg);

  const hl = svg.querySelector(".hover-line"), tip = $("#tip");
  const maps = series.map((se) => new Map(se.data));
  svg.addEventListener("mousemove", (ev) => {
    const r = svg.getBoundingClientRect();
    const px = ((ev.clientX - r.left) / r.width) * W;
    const tt = t0 + ((px - L) / (W - L - R)) * (t1 - t0);
    let best = ts[0];
    for (const t of ts) if (Math.abs(t - tt) < Math.abs(best - tt)) best = t;
    hl.setAttribute("x1", x(best)); hl.setAttribute("x2", x(best)); hl.setAttribute("visibility", "visible");
    tip.innerHTML = `<div class="t-time">${fmtTime(best, true)}</div>` + series.map((se, i) =>
      `<div class="t-row"><span><i style="background:${se.color}"></i>${esc(se.name)}</span><b>${esc(maps[i].get(best) == null ? "–" : (se.fmt || fmt)(maps[i].get(best)))}</b></div>`).join("");
    tip.hidden = false;
    const tx = ev.clientX + 14, tw = tip.offsetWidth;
    tip.style.left = `${tx + tw > innerWidth ? ev.clientX - tw - 14 : tx}px`;
    tip.style.top = `${ev.clientY + 12}px`;
  });
  svg.addEventListener("mouseleave", () => { hl.setAttribute("visibility", "hidden"); tip.hidden = true; });
}

function legend(el, items) {
  el.innerHTML = items.map(([name, color]) => `<span><i style="background:${color}"></i>${esc(name)}</span>`).join("");
}

function segmented(el, opts, current, onChange) {
  el.innerHTML = opts.map(([v, l]) => `<button type="button" data-v="${v}" class="${v === current ? "active" : ""}">${l}</button>`).join("");
  el.onclick = (e) => {
    const b = e.target.closest("button"); if (!b) return;
    el.querySelectorAll("button").forEach((x) => x.classList.toggle("active", x === b));
    onChange(Number(b.dataset.v));
  };
}
const RANGES = [[1, "1 h"], [6, "6 h"], [24, "24 h"], [168, "7 j"]];

// ---------------------------------------------------------------- render
function renderKpis(d) {
  const s = d.system, ctrs = d.containers, mons = d.monitors;
  if (!s.ts) { $("#kpis").innerHTML = '<div class="kpi"><div class="label">Collecte</div><div class="value">…</div><div class="sub">Premières mesures dans quelques secondes</div></div>'; return; }
  const up = mons.filter((m) => m.status === "up").length, down = mons.filter((m) => m.status === "down");
  const paused = mons.filter((m) => m.status === "paused").length;
  const running = ctrs.filter((c) => c.state === "running").length;
  const unhealthy = ctrs.filter((c) => c.health === "unhealthy").length;
  const stopped = ctrs.length - running;
  const th = d.config.thresholds;
  const tile = (label, color, value, sub, pct, warn, crit) => `
    <div class="kpi"><div class="label"><span class="dot" style="background:${color}"></span>${label}</div>
    <div class="value">${value}</div><div class="sub">${sub}</div>
    ${pct == null ? "" : `<div class="meter"><span style="width:${Math.min(pct, 100)}%;background:${levelColor(pct, warn, crit, color)}"></span></div>`}</div>`;
  $("#kpis").innerHTML = [
    tile("CPU", C.cpu, fmtPct(s.cpu_pct), `Charge ${s.load.map((l) => fmtNum(l, 2)).join(" · ")} — ${s.ncpu} cœurs · iowait ${fmtPct(s.iowait_pct)}`, s.cpu_pct, 75, th.cpu || 90),
    tile("Mémoire", C.mem, fmtPct(s.mem_pct), `${fmtBytes(s.mem_used)} / ${fmtBytes(s.mem_total)} · cache ${fmtBytes(s.mem_cache)}`, s.mem_pct, 75, th.mem || 90),
    tile("Swap", C.swap, s.swap_total ? fmtPct(s.swap_pct) : "—", s.swap_total ? `${fmtBytes(s.swap_used)} / ${fmtBytes(s.swap_total)}` : "Pas de swap", s.swap_total ? s.swap_pct : null, 60, 85),
    tile("Disque /", C.disk, fmtPct(s.disk_pct), `${fmtBytes(s.disk_used)} / ${fmtBytes(s.disk_total)} · ${fmtBytes(s.disk_avail)} libres`, s.disk_pct, 80, th.disk || 90),
    tile("Réseau", C.rx, `<span style="font-size:18px">↓ ${fmtRate(s.net_rx)}<br>↑ ${fmtRate(s.net_tx)}</span>`, `Uptime serveur ${fmtDur(s.uptime)}`, null),
    tile("Sites", down.length ? C.down : C.up, `${up}<small> / ${mons.length - paused}</small>`,
      (down.length ? `<span class="bad">${down.length} hors ligne : ${esc(down.map((m) => m.name).join(", "))}</span>` : "Tous en ligne") +
      (paused ? ` · <span class="muted">${paused} en pause</span>` : ""), null),
    tile("Conteneurs", unhealthy || stopped ? C.warn : C.up, `${running}<small> / ${ctrs.length}</small>`,
      [stopped ? `<span class="bad">${stopped} arrêté(s)</span>` : "Tous démarrés", unhealthy ? `<span class="bad">${unhealthy} unhealthy</span>` : ""].filter(Boolean).join(" · "), null),
  ].join("");
}

function uptimeCell(st) {
  if (!st || st.uptime == null) return '<span class="muted">–</span>';
  const v = st.uptime, cls = v >= 99.9 ? "ok" : v >= 99 ? "warn" : "bad";
  return `<span class="${cls}">${v >= 99.995 ? "100" : fmtNum(v, 2)} %</span>`;
}

function renderSites(d) {
  const q = $("#site-filter").value.trim().toLowerCase();
  const order = { down: 0, pending: 1, up: 2, paused: 3 };
  const mons = d.monitors.filter((m) => !q || (m.name + m.url).toLowerCase().includes(q))
    .sort((a, b) => order[a.status] - order[b.status] || a.name.localeCompare(b.name));
  const nUp = d.monitors.filter((m) => m.status === "up").length;
  const nPaused = d.monitors.filter((m) => m.status === "paused").length;
  $("#sites-count").textContent = `${nUp}/${d.monitors.length - nPaused} en ligne` + (nPaused ? ` · ${nPaused} en pause` : "");
  $("#groups-list").innerHTML = [...new Set(d.monitors.map((m) => m.group).filter(Boolean))].sort().map((g) => `<option value="${esc(g)}">`).join("");
  $("#sites tbody").innerHTML = mons.map((m) => {
    const beats = Array(Math.max(0, 40 - m.recent.length)).fill('<span class="none"></span>').join("") +
      m.recent.map((b) => `<span class="${b.up ? "" : "down"}" title="${fmtTime(b.ts, true)} — ${b.up ? Math.round(b.ms) + " ms" : "échec"}"></span>`).join("");
    const last = m.last;
    const statusTxt = m.status === "paused" ? '<div class="small muted">En pause — ni test ni alerte</div>' : m.status === "down" ? `<div class="small bad">${esc(last?.err || "Hors ligne")} · depuis ${m.since ? fmtDur(d.now - m.since) : "?"}</div>` : "";
    const cert = m.cert_days == null ? (m.cert_error ? '<span class="bad" title="' + esc(m.cert_error) + '">erreur</span>' : '<span class="muted">–</span>')
      : `<span class="${m.cert_days < 14 ? "bad" : m.cert_days < 30 ? "warn" : "muted"}">${Math.floor(m.cert_days)} j</span>`;
    return `<tr data-site="${esc(m.name)}" class="${m.status === "paused" ? "is-paused" : ""}">
      <td><div class="cell-flex"><span class="status ${m.status}"></span><div><div class="site-name">${esc(m.name)}</div>
        <div class="site-url">${esc(m.url.replace(/^https?:\/\//, ""))}</div>${statusTxt}</div></div></td>
      <td><div class="beats">${beats}</div></td>
      <td class="num">${last ? (last.up ? Math.round(last.ms) + " ms" : '<span class="bad">' + (last.code || "—") + "</span>") : "–"}</td>
      <td class="num">${uptimeCell(m.stats["24h"])}</td>
      <td class="num">${uptimeCell(m.stats["30d"])}</td>
      <td class="num">${cert}</td>
      <td class="num"><button class="edit-btn" type="button" data-edit="${esc(m.name)}" title="Modifier, mettre en pause ou supprimer">✎</button></td></tr>`;
  }).join("") || '<tr><td colspan="7" class="muted">Aucun site surveillé — cliquez sur « + Ajouter ».</td></tr>';
}

function renderEvents(d) {
  const col = { critical: C.down, warning: C.warn, ok: C.up, info: C.pending };
  $("#events").innerHTML = d.events.map((e) => `<li><span class="ev-dot" style="background:${col[e.level] || C.pending}"></span>
    <div><div class="ev-target">${esc(e.target)}</div><div class="ev-msg">${esc(e.message)}</div>
    <div class="ev-time" title="${new Date(e.ts * 1000).toLocaleString("fr-FR")}">${fmtTime(e.ts, true)} · ${ago(e.ts)}</div></div></li>`).join("")
    || '<li class="muted">Aucun événement pour le moment.</li>';
}

function hbar(value, maxv, color, label) {
  const w = maxv > 0 && value != null ? Math.max((value / maxv) * 100, value > 0 ? 1 : 0) : 0;
  return `<div class="hbar"><div class="track"><div class="fill" style="width:${w}%;background:${color}"></div></div><div class="val">${label}</div></div>`;
}

const BUSY = new Set();
function actionsHtml(c, cfg) {
  const n = esc(c.name), busy = BUSY.has(c.name) ? "disabled" : "";
  if (BUSY.has(c.name)) return '<span class="muted small">en cours…</span>';
  if (c.state !== "running") return `<span class="acts"><button class="act start" data-act="start" data-name="${n}" type="button" ${busy}>▶ Démarrer</button></span>`;
  const prot = (cfg.protected || []).includes(c.name);
  return `<span class="acts"><button class="act" data-act="restart" data-name="${n}" type="button" title="Redémarrer">↻ Redémarrer</button>` +
    `<button class="act stop" data-act="stop" data-name="${n}" type="button" ${prot ? 'disabled title="Protégé : l\'arrêter couperait l\'accès au tableau de bord"' : 'title="Arrêter"'}>■ Arrêter</button></span>`;
}

let toastT;
function toast(msg, kind = "ok", ms = 4000) {
  const t = $("#toast"); t.textContent = msg; t.className = `toast ${kind}`; t.hidden = false;
  clearTimeout(toastT); toastT = setTimeout(() => (t.hidden = true), ms);
}

async function containerAction(name, act) {
  const verb = { start: "Démarrer", stop: "Arrêter", restart: "Redémarrer" }[act];
  const isSelf = name === DATA.config.self;
  const warn = act === "stop" ? "\n\nLe site ou service correspondant sera indisponible tant qu'il n'est pas redémarré."
    : isSelf ? "\n\nLe tableau de bord sera indisponible quelques secondes." : "";
  if (!confirm(`${verb} le conteneur « ${name} » ?${warn}`)) return;
  BUSY.add(name); renderContainers(DATA);
  try {
    const r = await api(`/api/containers/${encodeURIComponent(name)}/${act}`, { method: "POST" });
    if (r.pending) { toast("Redémarrage du tableau de bord… rechargement dans 10 s", "ok", 9000); setTimeout(() => location.reload(), 10000); return; }
    toast(`${name} : ${{ start: "démarré", stop: "arrêté", restart: "redémarré" }[act]}`);
  } catch (e) { toast(`${name} : ${e.message}`, "err", 8000); }
  finally { BUSY.delete(name); await refresh(); }
}

function renderContainers(d) {
  const s = d.system;
  $("#cap").textContent = s.ncpu ? `${s.ncpu} cœurs, ${fmtBytes(s.mem_total)} de RAM` : "…";
  const q = $("#ctr-filter").value.trim().toLowerCase();
  let rows = d.containers.filter((c) => !q || (c.name + c.project + c.image).toLowerCase().includes(q));
  const k = ctrSort.key;
  const val = (c) => (k === "mem" ? c.mem ?? -1 : k === "cpu_pct" ? c.cpu_pct ?? -1 : String(c[k] || ""));
  rows.sort((a, b) => { const x = val(a), y = val(b); return (typeof x === "string" ? x.localeCompare(y) : x - y) * ctrSort.dir; });
  document.querySelectorAll("#ctrs th[data-sort]").forEach((th) => {
    th.classList.toggle("sorted", th.dataset.sort === k); th.classList.toggle("asc", ctrSort.dir === 1);
  });
  const maxCpu = Math.max(...d.containers.map((c) => c.cpu_pct || 0), 0.01);
  const maxMem = Math.max(...d.containers.map((c) => c.mem || 0), 1);
  const running = d.containers.filter((c) => c.state === "running").length;
  $("#ctr-count").textContent = `${running}/${d.containers.length} démarrés`;
  const totCpu = d.containers.reduce((a, c) => a + (c.cpu_pct || 0), 0), totMem = d.containers.reduce((a, c) => a + (c.mem || 0), 0);

  const rowHtml = (c) => {
    const st = c.health === "unhealthy" ? "unhealthy" : c.state;
    const stLabel = c.state === "running" ? (c.health ? `actif · ${c.health}` : "actif") : c.state;
    const cpuL = c.cpu_pct == null ? "–" : `<b>${fmtPct(c.cpu_pct, 2)}</b> · ${fmtNum((c.cpu_pct * s.ncpu) / 100, 2)} cœur`;
    const memL = c.mem == null ? "–" : `<b>${fmtBytes(c.mem)}</b> · ${fmtPct(c.mem_pct)}`;
    return `<tr data-ctr="${esc(c.name)}">
      <td><div class="site-name">${esc(c.name)}</div><div class="site-url">${esc(c.image)}</div></td>
      <td class="muted">${esc(c.project || "—")}</td>
      <td><span class="badge ${st}" title="${esc(c.status)}">${esc(stLabel)}</span></td>
      <td>${hbar(c.cpu_pct, maxCpu, C.cpu, cpuL)}</td>
      <td>${hbar(c.mem, maxMem, C.mem, memL)}</td>
      <td class="num">${actionsHtml(c, d.config)}</td></tr>`;
  };

  let html = "";
  if ($("#group-proj").checked) {
    const groups = new Map();
    rows.forEach((c) => { const p = c.project || "(sans projet)"; if (!groups.has(p)) groups.set(p, []); groups.get(p).push(c); });
    const gl = [...groups.entries()].map(([p, cs]) => ({ p, cs, cpu: cs.reduce((a, c) => a + (c.cpu_pct || 0), 0), mem: cs.reduce((a, c) => a + (c.mem || 0), 0) }));
    gl.sort((a, b) => (k === "mem" ? b.mem - a.mem : k === "cpu_pct" ? b.cpu - a.cpu : a.p.localeCompare(b.p)));
    for (const g of gl) {
      html += `<tr class="group"><td colspan="3">${esc(g.p)} · ${g.cs.length} conteneur(s)</td><td>${fmtPct(g.cpu, 2)} CPU</td><td>${fmtBytes(g.mem)} · ${fmtPct((g.mem / s.mem_total) * 100)}</td><td></td></tr>`;
      html += g.cs.map(rowHtml).join("");
    }
  } else html = rows.map(rowHtml).join("");
  html += `<tr class="group"><td colspan="3">Total conteneurs</td><td>${fmtPct(totCpu, 1)} CPU</td><td>${fmtBytes(totMem)} · ${s.mem_total ? fmtPct((totMem / s.mem_total) * 100) : "–"}</td><td></td></tr>`;
  if (s.mem_total) {
    const oCpu = Math.max(s.cpu_pct - totCpu, 0), oMem = Math.max(s.mem_used - totMem, 0);
    html += `<tr class="group" title="Processus lancés directement sur l'hôte : MetaTrader/Wine, Xorg, dockerd, mongod système…"><td colspan="3">Hors Docker (système, MetaTrader…)</td><td>${fmtPct(oCpu, 1)} CPU</td><td>${fmtBytes(oMem)} · ${fmtPct((oMem / s.mem_total) * 100)}</td><td></td></tr>`;
  }
  $("#ctrs tbody").innerHTML = html;
}

function render() {
  const d = DATA; if (!d) return;
  const s = d.system;
  $("#title").textContent = `${d.server_name} Monitor`;
  $("#subtitle").textContent = s.hostname ? `${s.hostname} · ${s.ncpu} cœurs · ${fmtBytes(s.mem_total)} RAM · ${fmtBytes(s.disk_total)} disque` : "Collecte en cours…";
  const pill = $("#tg-pill");
  pill.textContent = d.config.telegram ? "Alertes Telegram actives" : "Alertes Telegram non configurées";
  pill.className = `pill ${d.config.telegram ? "on" : "off"}`;
  const errs = [d.docker_error && `Docker : ${d.docker_error}`, d.monitors_error].filter(Boolean);
  $("#banner").hidden = !errs.length; $("#banner").textContent = errs.join(" — ");
  renderKpis(d); renderSites(d); renderEvents(d); renderContainers(d);
  $("#updated").textContent = `Mis à jour ${fmtTime(d.now)}:${String(new Date(d.now * 1000).getSeconds()).padStart(2, "0")}`;
}

// ---------------------------------------------------------------- data
async function api(path, opts = {}) {
  opts = { ...opts, headers: { ...(opts.headers || {}) } };
  if (opts.method && opts.method !== "GET") opts.headers["X-Requested-With"] = "vps-monitor";
  if (opts.json !== undefined) { opts.headers["Content-Type"] = "application/json"; opts.body = JSON.stringify(opts.json); delete opts.json; }
  const r = await fetch(path, opts);
  if (!r.ok) throw new Error((await r.json().catch(() => ({}))).detail || `HTTP ${r.status}`);
  return r.json();
}

async function refresh() {
  try { DATA = await api("/api/overview"); render(); }
  catch (e) { $("#banner").hidden = false; $("#banner").textContent = `Impossible de joindre l'API : ${e.message}`; }
}

async function loadSysHistory() {
  const h = await api(`/api/history/system?hours=${sysRange}`).catch(() => []);
  const pts = (k) => h.map((p) => [p.t, p[k]]);
  lineChart($("#chart-sys"), { max: 100, fmt: (v) => `${Math.round(v)} %`, series: [
    { name: "CPU", color: C.cpu, data: pts("cpu"), fmt: (v) => fmtPct(v) },
    { name: "Mémoire", color: C.mem, data: pts("mem"), fmt: (v) => fmtPct(v) },
    { name: "Swap", color: C.swap, data: pts("swap"), fmt: (v) => fmtPct(v) },
    { name: "Disque", color: C.disk, data: pts("disk"), fmt: (v) => fmtPct(v) },
    { name: "iowait", color: "#f87171", data: pts("iowait"), fmt: (v) => fmtPct(v) },
  ] });
  lineChart($("#chart-load"), { series: [{ name: "Charge 1 min", color: C.cpu, data: pts("load1"), fmt: (v) => fmtNum(v, 2) }], fmt: (v) => fmtNum(v, 1) });
  lineChart($("#chart-net"), { fmt: fmtRate, series: [
    { name: "Entrant", color: C.rx, data: pts("rx") }, { name: "Sortant", color: C.tx, data: pts("tx") }] });
}

// ---------------------------------------------------------------- detail dialog
let dlgCtx = null;
async function openDetail(kind, name, hours = 24) {
  dlgCtx = { kind, name, hours };
  const dlg = $("#detail");
  if (!dlg.open) dlg.showModal();
  segmented($("#range-dlg"), kind === "site" ? [...RANGES, [720, "30 j"]] : RANGES, hours, (v) => openDetail(kind, name, v));
  $("#dlg-title").textContent = name;
  const extra = $("#dlg-extra");
  if (kind === "ctr") {
    const c = DATA.containers.find((x) => x.name === name) || {};
    $("#dlg-sub").textContent = `${c.image || ""} · ${c.status || ""}${c.mem_limit ? " · limite " + fmtBytes(c.mem_limit) : ""}`;
    legend($("#dlg-legend"), [["CPU (% du serveur)", C.cpu]]);
    const h = await api(`/api/history/container?name=${encodeURIComponent(name)}&hours=${hours}`);
    lineChart($("#chart-dlg"), { fmt: (v) => `${fmtNum(v, v < 10 ? 1 : 0)} %`, series: [{ name: "CPU", color: C.cpu, data: h.map((p) => [p.t, p.cpu]), fmt: (v) => fmtPct(v, 2) }] });
    extra.innerHTML = `<div class="legend" style="margin-top:14px"><span><i style="background:${C.mem}"></i>Mémoire utilisée</span></div><div class="chart" id="chart-dlg2"></div>`;
    lineChart($("#chart-dlg2"), { fmt: (v) => fmtBytes(v), series: [{ name: "Mémoire", color: C.mem, data: h.map((p) => [p.t, p.mem]) }] });
  } else {
    const m = DATA.monitors.find((x) => x.name === name) || {};
    const st = m.stats || {};
    $("#dlg-sub").innerHTML = `${esc(m.url)} · vérifié toutes les ${m.interval} s · uptime 24 h ${uptimeCell(st["24h"])} · 7 j ${uptimeCell(st["7d"])} · 30 j ${uptimeCell(st["30d"])}`;
    legend($("#dlg-legend"), [["Temps de réponse", C.cpu], ["Disponibilité (%)", C.up]]);
    const h = await api(`/api/history/monitor?name=${encodeURIComponent(name)}&hours=${hours}`);
    lineChart($("#chart-dlg"), { fmt: (v) => `${Math.round(v)} ms`, series: [{ name: "Réponse", color: C.cpu, data: h.points.map((p) => [p.t, p.ms]), fmt: (v) => `${Math.round(v)} ms` }] });
    extra.innerHTML = `<div class="chart small-chart" id="chart-dlg2" style="margin-top:14px"></div>` +
      (h.failures.length ? `<div class="fail-list"><div class="sub-title">Derniers échecs</div><table>${h.failures.map((f) =>
        `<tr><td class="muted">${new Date(f.ts * 1000).toLocaleString("fr-FR")}</td><td class="bad">${esc(f.err || f.code)}</td></tr>`).join("")}</table></div>`
        : '<p class="muted small">Aucun échec sur la période.</p>');
    lineChart($("#chart-dlg2"), { max: 100, area: false, fmt: (v) => `${Math.round(v)} %`, series: [{ name: "Disponibilité", color: C.up, data: h.points.map((p) => [p.t, p.up]), fmt: (v) => fmtPct(v, 2) }] });
  }
}

// ---------------------------------------------------------------- wiring
segmented($("#range-sys"), RANGES, sysRange, (v) => { sysRange = v; loadSysHistory(); });
legend($("#sys-legend"), [["CPU", C.cpu], ["Mémoire", C.mem], ["Swap", C.swap], ["Disque", C.disk], ["iowait", "#f87171"]]);
$("#site-filter").addEventListener("input", () => DATA && renderSites(DATA));
$("#ctr-filter").addEventListener("input", () => DATA && renderContainers(DATA));
$("#group-proj").addEventListener("change", () => DATA && renderContainers(DATA));
$("#ctrs thead").addEventListener("click", (e) => {
  const th = e.target.closest("th[data-sort]"); if (!th) return;
  const key = th.dataset.sort;
  ctrSort = { key, dir: ctrSort.key === key ? -ctrSort.dir : (key === "cpu_pct" || key === "mem" ? -1 : 1) };
  renderContainers(DATA);
});
$("#ctrs tbody").addEventListener("click", (e) => {
  const b = e.target.closest("button[data-act]");
  if (b) { e.stopPropagation(); if (!b.disabled) containerAction(b.dataset.name, b.dataset.act); return; }
  const tr = e.target.closest("tr[data-ctr]"); if (tr) openDetail("ctr", tr.dataset.ctr);
});
$("#sites tbody").addEventListener("click", (e) => {
  const b = e.target.closest("button[data-edit]");
  if (b) { e.stopPropagation(); openMonitorForm(b.dataset.edit); return; }
  const tr = e.target.closest("tr[data-site]"); if (tr) openDetail("site", tr.dataset.site);
});
$("#dlg-close").onclick = () => $("#detail").close();
$("#detail").addEventListener("click", (e) => { if (e.target.id === "detail") e.target.close(); });
$("#open-tg").onclick = openTelegram;
$("#tg-pill").onclick = openTelegram;
let resizeT; addEventListener("resize", () => { clearTimeout(resizeT); resizeT = setTimeout(loadSysHistory, 200); });

refresh(); loadSysHistory();
setInterval(refresh, 5000);
setInterval(loadSysHistory, 60000);

// ---------------------------------------------------------------- Telegram
let TGS = null, tgBot = "";
const setRes = (id, html, cls = "") => { const el = $(id); el.className = `small step-res ${cls}`; el.innerHTML = html; };

function tgSteps() {
  const tokenTyped = $("#tg-token").value.trim();
  const hasToken = !!(tokenTyped ? tgBot : TGS?.token_set);
  const chat = $("#tg-chat").value.trim();
  $("#st-1").classList.toggle("done", hasToken);
  $("#st-2").classList.toggle("done", hasToken);
  $("#st-3").classList.toggle("done", !!chat);
  $("#st-4").classList.toggle("done", $("#tg-enabled").checked && Object.values(tgCats()).some(Boolean));
  $("#st-5").classList.toggle("done", !!TGS?.active);
  const link = $("#tg-bot-link");
  if (tgBot) { link.href = `https://t.me/${tgBot}`; link.textContent = `@${tgBot}`; } else { link.removeAttribute("href"); link.textContent = "votre bot"; }
  const st = $("#tg-state");
  st.textContent = TGS?.active ? "Actives" : TGS?.token_set ? "Désactivées" : "Non configurées";
  st.className = `pill ${TGS?.active ? "on" : "off"}`;
}
const tgCats = () => Object.fromEntries([...document.querySelectorAll("#tg-cats input")].map((i) => [i.value, i.checked]));

async function openTelegram() {
  const dlg = $("#tg-dlg");
  try { TGS = await api("/api/settings/telegram"); } catch (e) { toast(e.message, "err"); return; }
  tgBot = TGS.bot || "";
  $("#tg-token").value = "";
  $("#tg-token").placeholder = TGS.token_set ? `Token enregistré : ${TGS.token_hint} — laisser vide pour le conserver` : "123456789:AAH…";
  setRes("#tg-token-res", TGS.token_set ? `Bot enregistré : <b>@${esc(tgBot)}</b>` : "");
  $("#tg-chat").value = TGS.chat_id || "";
  $("#tg-chat").dataset.title = TGS.chat_title || "";
  setRes("#tg-chat-res", TGS.chat_id ? `Destinataire : <b>${esc(TGS.chat_title || TGS.chat_id)}</b>` : "");
  $("#tg-chats").innerHTML = "";
  $("#tg-cats").innerHTML = Object.entries(TGS.category_labels).map(([k, l]) =>
    `<label><input type="checkbox" value="${k}" ${TGS.categories[k] ? "checked" : ""}> ${esc(l)}</label>`).join("");
  $("#tg-enabled").checked = TGS.enabled || !TGS.token_set;
  setRes("#tg-save-res", "");
  tgSteps();
  if (!dlg.open) dlg.showModal();
}

async function withBusy(btn, fn) {
  const t = btn.textContent; btn.disabled = true; btn.textContent = "…";
  try { await fn(); } finally { btn.disabled = false; btn.textContent = t; }
}

$("#tg-verify").onclick = (e) => withBusy(e.target, async () => {
  try {
    const r = await api("/api/settings/telegram/verify", { method: "POST", json: { token: $("#tg-token").value.trim() } });
    tgBot = r.username; setRes("#tg-token-res", `✓ Token valide — bot <b>@${esc(r.username)}</b> (${esc(r.name)})`, "ok");
  } catch (err) { tgBot = TGS?.bot || ""; setRes("#tg-token-res", `✗ ${esc(err.message)}`, "bad"); }
  tgSteps();
});

$("#tg-detect").onclick = (e) => withBusy(e.target, async () => {
  try {
    const chats = await api("/api/settings/telegram/detect", { method: "POST", json: { token: $("#tg-token").value.trim() } });
    if (!chats.length) {
      $("#tg-chats").innerHTML = "";
      setRes("#tg-chat-res", `Aucune conversation trouvée. Envoyez <code>/start</code> à ${tgBot ? "@" + esc(tgBot) : "votre bot"} puis réessayez.`, "warn");
      return;
    }
    const kind = { private: "privé", group: "groupe", supergroup: "groupe", channel: "canal" };
    $("#tg-chats").innerHTML = chats.map((c) => `<button type="button" class="chip" data-id="${esc(c.id)}" data-title="${esc(c.title)}">${esc(c.title)} · ${kind[c.type] || c.type}</button>`).join("");
    setRes("#tg-chat-res", chats.length === 1 ? "1 conversation trouvée — sélectionnée." : "Cliquez sur la conversation qui doit recevoir les alertes.", "ok");
    if (chats.length === 1) $("#tg-chats .chip").click();
  } catch (err) { setRes("#tg-chat-res", `✗ ${esc(err.message)}`, "bad"); }
});

$("#tg-chats").onclick = (e) => {
  const b = e.target.closest(".chip"); if (!b) return;
  document.querySelectorAll("#tg-chats .chip").forEach((x) => x.classList.toggle("sel", x === b));
  $("#tg-chat").value = b.dataset.id; $("#tg-chat").dataset.title = b.dataset.title;
  setRes("#tg-chat-res", `Destinataire : <b>${esc(b.dataset.title)}</b>`, "ok");
  tgSteps();
};
$("#tg-chat").addEventListener("input", () => { $("#tg-chat").dataset.title = ""; tgSteps(); });
$("#tg-token").addEventListener("input", () => { tgBot = ""; setRes("#tg-token-res", "Cliquez sur « Vérifier »."); tgSteps(); });
$("#tg-cats").addEventListener("change", tgSteps);
$("#tg-enabled").addEventListener("change", tgSteps);

async function saveTelegram() {
  const body = { chat_id: $("#tg-chat").value.trim(), chat_title: $("#tg-chat").dataset.title || "", enabled: $("#tg-enabled").checked, categories: tgCats() };
  const tok = $("#tg-token").value.trim(); if (tok) body.token = tok;
  TGS = await api("/api/settings/telegram", { method: "PUT", json: body });
  tgBot = TGS.bot || tgBot; $("#tg-token").value = "";
  $("#tg-token").placeholder = `Token enregistré : ${TGS.token_hint} — laisser vide pour le conserver`;
  tgSteps(); refresh();
}
$("#tg-save").onclick = (e) => withBusy(e.target, async () => {
  try { await saveTelegram(); setRes("#tg-save-res", TGS.active ? "✓ Enregistré — alertes actives." : "✓ Enregistré — alertes désactivées.", "ok"); }
  catch (err) { setRes("#tg-save-res", `✗ ${esc(err.message)}`, "bad"); }
});
$("#tg-test").onclick = (e) => withBusy(e.target, async () => {
  try {
    await saveTelegram();
    await api("/api/test-alert", { method: "POST" });
    setRes("#tg-save-res", "✓ Message de test envoyé — vérifiez Telegram.", "ok");
  } catch (err) { setRes("#tg-save-res", `✗ ${esc(err.message)}`, "bad"); }
});
$("#tg-close").onclick = () => $("#tg-dlg").close();
$("#tg-dlg").addEventListener("click", (e) => { if (e.target.id === "tg-dlg") e.target.close(); });


// ---------------------------------------------------------------- sites : ajout / modification / suppression
let monEditing = null;   // nom de la sonde en cours de modification (null = ajout)
const monForm = () => $("#mon-form");

function formValues() {
  const f = monForm().elements;
  const num = (el) => (el.value.trim() === "" ? undefined : Number(el.value));
  return {
    name: f.name.value.trim(), url: f.url.value.trim(), group: f.group.value.trim(),
    interval: num(f.interval), timeout: num(f.timeout), retries: num(f.retries),
    expect: f.expect.value.trim() || null, keyword: f.keyword.value.trim() || null,
    follow_redirects: f.follow_redirects.checked, paused: f.paused.checked,
  };
}

async function openMonitorForm(name = null) {
  const f = monForm().elements;
  monForm().reset();
  monEditing = name;
  setRes("#mon-res", "");
  $("#mon-delete").hidden = !name;
  $("#mon-title").textContent = name ? `Modifier « ${name} »` : "Ajouter un site";
  $(".adv").open = false;
  if (name) {
    let m;
    try { m = (await api("/api/monitors")).find((x) => x.name === name); } catch (e) { toast(e.message, "err"); return; }
    if (!m) { toast("Sonde introuvable", "err"); return; }
    f.name.value = m.name; f.url.value = m.url; f.group.value = m.group || "";
    f.interval.value = m.interval; f.timeout.value = m.timeout; f.retries.value = m.retries;
    f.expect.value = (m.expect || []).join(", "); f.keyword.value = m.keyword || "";
    f.follow_redirects.checked = !!m.follow_redirects; f.paused.checked = !!m.paused;
    $(".adv").open = !!(m.expect || m.keyword || m.follow_redirects || m.interval !== 60 || m.timeout !== 10 || m.retries !== 2);
  }
  f.name.dataset.auto = name ? "" : "1";
  $("#mon-dlg").showModal();
  (name ? f.name : f.url).focus();
}

// Nom proposé automatiquement à partir de l'URL tant que l'utilisateur ne l'a pas saisi.
monForm().elements.url.addEventListener("input", (e) => {
  const f = monForm().elements;
  if (!f.name.dataset.auto) return;
  try { const u = new URL(e.target.value.trim()); f.name.value = u.hostname.replace(/^www\./, "") + (u.pathname.length > 1 ? u.pathname.replace(/\/$/, "") : ""); } catch { /* URL incomplète */ }
});
monForm().elements.name.addEventListener("input", (e) => { e.target.dataset.auto = ""; });

$("#mon-test").onclick = (e) => withBusy(e.target, async () => {
  const v = formValues();
  if (!v.url) { setRes("#mon-res", "Saisissez d'abord une URL.", "warn"); return; }
  setRes("#mon-res", "Test en cours…");
  try {
    const r = await api("/api/monitors/test", { method: "POST", json: v });
    setRes("#mon-res", r.up ? `✓ En ligne — HTTP ${r.code} en ${Math.round(r.ms)} ms` : `✗ Échec — ${esc(r.err || "HTTP " + r.code)} (${Math.round(r.ms)} ms)`, r.up ? "ok" : "bad");
  } catch (err) { setRes("#mon-res", `✗ ${esc(err.message)}`, "bad"); }
});

monForm().addEventListener("submit", (e) => {
  e.preventDefault();
  const btn = $("#mon-save");
  withBusy(btn, async () => {
    const v = formValues();
    if (!v.url || !v.name) { setRes("#mon-res", "L'URL et le nom sont obligatoires.", "bad"); return; }
    try {
      if (monEditing) await api(`/api/monitors/${encodeURIComponent(monEditing)}`, { method: "PUT", json: v });
      else await api("/api/monitors", { method: "POST", json: v });
      $("#mon-dlg").close();
      toast(monEditing ? `« ${v.name} » modifié` : `« ${v.name} » ajouté — premier test en cours`);
      await refresh(); setTimeout(refresh, 4000);
    } catch (err) { setRes("#mon-res", `✗ ${esc(err.message)}`, "bad"); }
  });
});

$("#mon-delete").onclick = async () => {
  if (!monEditing) return;
  if (!confirm(`Supprimer la surveillance de « ${monEditing} » ?\n\nSon historique (disponibilité, temps de réponse) sera effacé.`)) return;
  try {
    await api(`/api/monitors/${encodeURIComponent(monEditing)}`, { method: "DELETE" });
    $("#mon-dlg").close(); toast(`« ${monEditing} » supprimé`); refresh();
  } catch (err) { setRes("#mon-res", `✗ ${esc(err.message)}`, "bad"); }
};
$("#add-site").onclick = () => openMonitorForm();
$("#mon-close").onclick = () => $("#mon-dlg").close();

// ---------------------------------------------------------------- vidéos dailyshorts
let DS = null;
const dsUrl = (area, path, download = true) => `/api/dailyshorts/file?area=${area}&path=${encodeURIComponent(path)}${download ? "" : "&download=false"}`;

function renderDailyshorts() {
  const d = DS;
  $("#ds-card").hidden = !d?.available;
  if (!d?.available) return;
  const finished = d.days.filter((x) => !x.active);
  $("#ds-count").textContent = `${d.days.length} journées`;
  $("#ds-summary").innerHTML = `Dossier <code>output/</code> : <b>${fmtBytes(d.output_size)}</b>, dont <b>${fmtBytes(d.intermediate_size)}</b> de fichiers intermédiaires
    (images, sous-titres, voix, vidéos sans son) supprimables sans perdre les vidéos finales · <code>public/</code> : ${fmtBytes(d.public_size)}.
    dailyshorts supprime lui-même les journées de plus de 30 jours.`;
  $("#ds-clean-all").disabled = !finished.some((x) => x.intermediate_size > 1048576 && x.videos.length);
  const state = (x) => x.active ? '<span class="badge starting">en cours</span>'
    : x.failed ? '<span class="badge exited">échec</span>'
    : x.done ? '<span class="badge running">terminée</span>' : '<span class="badge">incomplète</span>';
  $("#ds-days tbody").innerHTML = d.days.map((x) => {
    const vids = x.videos.map((v) => `<div class="vid"><span class="vlabel">${esc(v.label)} <span class="muted">${fmtBytes(v.size)}</span></span>
        <button class="ic" type="button" data-play="${esc(v.path)}" data-title="${esc(x.day + " — " + v.label)}" title="Aperçu">▶</button>
        <a class="ic" href="${dsUrl("output", v.path)}" title="Télécharger">⬇</a>
        <button class="ic del" type="button" data-delfile="${esc(v.path)}" ${x.active ? "disabled" : ""} title="Supprimer cette vidéo">🗑</button></div>`).join("")
      || '<span class="muted small">aucune vidéo finale</span>';
    const dis = x.active ? 'disabled title="Génération en cours"' : "";
    return `<tr>
      <td><b>${esc(x.day)}</b><div class="muted small">${x.files} fichiers</div></td>
      <td>${state(x)}${x.published ? `<div class="muted small">${x.published} publication(s)</div>` : ""}</td>
      <td><div class="vids">${vids}</div></td>
      <td class="num">${fmtBytes(x.size)}${x.intermediate_size ? `<div class="muted small">dont ${fmtBytes(x.intermediate_size)} interm.</div>` : ""}</td>
      <td class="num"><span class="acts">
        ${x.intermediate_size > 1048576 && x.videos.length ? `<button class="act" type="button" data-clean="${x.day}" ${dis}>Nettoyer (−${fmtBytes(x.intermediate_size)})</button>` : ""}
        <button class="act stop" type="button" data-delday="${x.day}" ${dis}>Supprimer la journée</button></span></td></tr>`;
  }).join("") || '<tr><td colspan="5" class="muted">Aucune vidéo.</td></tr>';
  $("#ds-public-sum").textContent = `${d.public.length} fichiers, ${fmtBytes(d.public_size)}`;
  $("#ds-public tbody").innerHTML = d.public.map((f) => `<tr>
      <td>${esc(f.path)}</td><td class="muted small">${new Date(f.mtime * 1000).toLocaleDateString("fr-FR")}</td><td class="num">${fmtBytes(f.size)}</td>
      <td class="num"><span class="acts">${f.path.endsWith(".mp4") ? `<button class="ic" type="button" data-play-pub="${esc(f.path)}" title="Aperçu">▶</button>` : ""}
        <a class="ic" href="${dsUrl("public", f.path)}" title="Télécharger">⬇</a>
        <button class="ic del" type="button" data-delpub="${esc(f.path)}" title="Supprimer">🗑</button></span></td></tr>`).join("")
    || '<tr><td class="muted">Aucun fichier.</td></tr>';
}

async function loadDailyshorts(force = false) {
  try { DS = await api(`/api/dailyshorts${force ? "?refresh=true" : ""}`); renderDailyshorts(); }
  catch (e) { /* section masquée si indisponible */ }
}

async function dsAction(label, confirmMsg, req) {
  if (confirmMsg && !confirm(confirmMsg)) return false;
  try {
    const r = await api(req.url, { method: req.method });
    DS = r.data; renderDailyshorts();
    toast(`${label} — ${fmtBytes(r.freed)} libérés`); refresh();
    return true;
  } catch (e) { toast(e.message, "err", 8000); return false; }
}

function playVideo(area, path, title) {
  $("#video-title").textContent = title;
  $("#video-player").src = dsUrl(area, path, false);
  $("#video-dl").href = dsUrl(area, path);
  $("#video-dlg").showModal();
}
$("#video-close").onclick = () => $("#video-dlg").close();
$("#video-dlg").addEventListener("close", () => { const v = $("#video-player"); v.pause(); v.removeAttribute("src"); v.load(); });

$("#ds-days").addEventListener("click", async (e) => {
  const b = e.target.closest("button"); if (!b || b.disabled) return;
  if (b.dataset.play) return playVideo("output", b.dataset.play, b.dataset.title);
  b.disabled = true;
  try {
    if (b.dataset.delfile) await dsAction("Vidéo supprimée", `Supprimer définitivement ${b.dataset.delfile} ?`,
      { url: `/api/dailyshorts/file?area=output&path=${encodeURIComponent(b.dataset.delfile)}`, method: "DELETE" });
    else if (b.dataset.clean) await dsAction(`${b.dataset.clean} nettoyée`, null,
      { url: `/api/dailyshorts/day/${b.dataset.clean}/clean`, method: "POST" });
    else if (b.dataset.delday) await dsAction(`Journée ${b.dataset.delday} supprimée`,
      `Supprimer toute la journée ${b.dataset.delday} (vidéos finales comprises) ?\n\nPensez à télécharger les vidéos à garder avant.`,
      { url: `/api/dailyshorts/day/${b.dataset.delday}`, method: "DELETE" });
  } finally { b.disabled = false; }
});

$("#ds-public").addEventListener("click", async (e) => {
  const b = e.target.closest("button"); if (!b) return;
  if (b.dataset.playPub) return playVideo("public", b.dataset.playPub, b.dataset.playPub);
  if (b.dataset.delpub) await dsAction("Fichier publié supprimé",
    `Supprimer ${b.dataset.delpub} du dossier public ?\n\nS'il n'a pas encore été publié sur les réseaux, la publication échouera.`,
    { url: `/api/dailyshorts/file?area=public&path=${encodeURIComponent(b.dataset.delpub)}`, method: "DELETE" });
});

$("#ds-clean-all").onclick = (e) => withBusy(e.target, async () => {
  const days = DS.days.filter((x) => !x.active && x.videos.length && x.intermediate_size > 1048576);
  const total = days.reduce((a, x) => a + x.intermediate_size, 0);
  if (!confirm(`Supprimer les fichiers intermédiaires de ${days.length} journées (${fmtBytes(total)}) ?\n\nLes vidéos finales sont conservées.`)) return;
  let freed = 0, errors = 0;
  for (const x of days) {
    try { const r = await api(`/api/dailyshorts/day/${x.day}/clean`, { method: "POST" }); freed += r.freed; DS = r.data; }
    catch { errors++; }
  }
  renderDailyshorts(); refresh();
  toast(`${fmtBytes(freed)} libérés${errors ? ` — ${errors} journée(s) ignorée(s)` : ""}`, errors ? "err" : "ok", 6000);
});
$("#ds-refresh").onclick = () => loadDailyshorts(true);

loadDailyshorts();
setInterval(loadDailyshorts, 60000);
