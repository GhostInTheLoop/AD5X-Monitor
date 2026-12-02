"use strict";
// All printer-supplied text (file names, material names...) is inserted with
// textContent only, never innerHTML.

const $ = (id) => document.getElementById(id);
const state = { cfg: null, status: null, files: [], thumbFor: null, thumbOK: false, timers: [], lastStatusOk: 0,
  model: { file: "", key: "", data: null, drawn: "" }, spools: [], usage: [], lowG: 50,
  view: (() => { try { return localStorage.getItem("ffdash.view") || "3d"; } catch (_) { return "3d"; } })() };

function h(tag, props, ...kids) {
  const el = document.createElement(tag);
  for (const [k, v] of Object.entries(props || {})) {
    if (k === "class") el.className = v;
    else if (k === "text") el.textContent = v;
    else if (k.startsWith("on")) el.addEventListener(k.slice(2), v);
    else if (v !== false && v != null) el.setAttribute(k, v === true ? "" : v);
  }
  for (const kid of kids.flat()) if (kid != null) el.append(kid);
  return el;
}

class ApiError extends Error {
  constructor(status, message) { super(message); this.status = status; }
}

async function api(path, body, method) {
  // GET by default; a body means POST unless a method (PUT, DELETE, ...) is given. Every change carries the CSRF header.
  const opts = { credentials: "same-origin" };
  if (method || body !== undefined) {
    opts.method = method || "POST";
    opts.headers = { "X-FF-Request": "1" };
    if (body !== undefined) { opts.headers["Content-Type"] = "application/json"; opts.body = JSON.stringify(body); }
  }
  const res = await fetch(path, opts);
  if (res.status === 401 && path !== "api/login") { showLogin(); throw new ApiError(401, "Login required"); }
  let data = null;
  try { data = await res.json(); } catch (_) { /* non-JSON body */ }
  if (!res.ok) throw new ApiError(res.status, (data && data.detail && (typeof data.detail === "string" ? data.detail : "Invalid request")) || `HTTP ${res.status}`);
  return data;
}

function toast(msg, isErr) {
  const t = $("toast");
  t.textContent = msg; t.className = "toast" + (isErr ? " err" : ""); t.hidden = false;
  clearTimeout(toast._t); toast._t = setTimeout(() => { t.hidden = true; }, isErr ? 6000 : 2500);
}

async function act(path, body, okMsg, method) {
  try { await api(path, body, method); if (okMsg) toast(okMsg); refreshSoon(); }
  catch (e) { if (e.status !== 401) toast(e.message, true); }
}

// ------------------------------------------------------------ formatting
const fmtDur = (s) => {
  if (s == null || !isFinite(s)) return "–";
  s = Math.max(0, Math.round(s));
  const hh = Math.floor(s / 3600), mm = Math.floor((s % 3600) / 60);
  return hh ? `${hh}h ${String(mm).padStart(2, "0")}m` : `${mm}m ${String(s % 60).padStart(2, "0")}s`;
};
// A wall-clock time like "14:05", with the weekday when it is not today ("Wed 21:30") and the date when it is further away.
const fmtClock = (ts, now = new Date()) => {
  if (ts == null || !isFinite(ts)) return "–";
  const d = new Date(ts * 1000), time = d.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" });
  if (d.toDateString() === now.toDateString()) return time;
  const days = Math.round((new Date(d.getFullYear(), d.getMonth(), d.getDate()) - new Date(now.getFullYear(), now.getMonth(), now.getDate())) / 86400000);
  if (Math.abs(days) < 6) return `${d.toLocaleDateString([], { weekday: "short" })} ${time}`;
  return `${d.toLocaleDateString([], { day: "numeric", month: "short" })} ${time}`;
};

// Start = (printer time now) - elapsed, kept for the whole job so that a pause does not make it drift; end = now + remaining.
function jobTimes(st, active, prev) {
  if (!active || st.elapsed_s == null) return { start: null, end: null, keep: null };
  const now = st.updated_at || Math.floor(Date.now() / 1000);
  let keep = prev;
  if (!keep || keep.file !== st.file || st.elapsed_s + 5 < keep.elapsed) keep = { file: st.file, start: now - st.elapsed_s, elapsed: st.elapsed_s };
  else keep = { ...keep, elapsed: st.elapsed_s };
  return { start: keep.start, end: st.remaining_s != null ? now + st.remaining_s : null, keep };
}
// <ring>
// How far round the progress ring goes (0 to 100) for a status: nothing unless a print is under way or just completed.
function ringPercent(st, active) {
  const p = Number(st && st.progress);
  return (active || (st && st.state === "completed")) && Number.isFinite(p) ? Math.max(0, Math.min(100, p)) : 0;
}
// How full a spool's bar is (0 to 100): what is left of what it started with; null when that cannot be known.
function spoolPercent(sp) {
  if (!sp || !(sp.initial_g > 0) || !Number.isFinite(sp.remaining_g)) return null;
  return Math.max(0, Math.min(100, (sp.remaining_g / sp.initial_g) * 100));
}
// </ring>
// <accuracy>
// How the printer's own time estimate compares with how long your finished prints really took (`a` is the server's
// {count, ratio}). Said only when there are enough prints to mean something.
function accuracyLine(a) {
  if (!a || !(a.count >= 3) || !(a.ratio > 0)) return "";
  const pct = Math.round((a.ratio - 1) * 100), n = `${a.count} finished prints`;
  if (Math.abs(pct) < 3) return `Prints take about as long as the printer estimates (${n}).`;
  return `Your prints take about ${Math.abs(pct)}% ${pct > 0 ? "longer" : "shorter"} than the printer estimates (${n}).`;
}
// When the running print will probably end at your usual pace: now + remaining x ratio, or null if there is nothing worth saying
// (too few prints, an estimate that is usually right, or a difference of under five minutes).
function adjustedEnd(now, remaining, a) {
  if (!a || !(a.count >= 5) || !(a.ratio > 0) || !(remaining > 0)) return null;
  if (Math.abs(a.ratio - 1) < 0.05) return null;
  const end = now + remaining * a.ratio;
  return Math.abs(end - (now + remaining)) >= 300 ? end : null;
}
// </accuracy>
// An amount of money in the currency chosen in the add-on options, e.g. "£3.20".
const money = (v) => `${(state.cfg && state.cfg.currency) || ""}${Number(v).toFixed(2)}`;
const fmtTemp = (t) => (t == null ? "–" : `${t.toFixed(0)}°`);
const SAFE_COLOR = /^#[0-9a-fA-F]{3,8}$/;

// ------------------------------------------------------------ dialogs
function confirmDialog(title, bodyNode, yesLabel, danger) {
  return new Promise((resolve) => {
    const dlg = $("confirm-dlg"), yes = $("confirm-yes");
    yes.disabled = false;
    $("confirm-title").textContent = title;
    $("confirm-body").replaceChildren(bodyNode);
    yes.textContent = yesLabel || "Confirm";
    yes.className = "btn " + (danger ? "btn-danger" : "btn-primary");
    let result = false;
    const onSubmit = (e) => { e.preventDefault(); result = true; dlg.close(); };
    const onNo = () => dlg.close();
    const onClose = () => {
      $("confirm-form").removeEventListener("submit", onSubmit);
      $("confirm-no").removeEventListener("click", onNo);
      dlg.removeEventListener("close", onClose);
      resolve(result);
    };
    $("confirm-form").addEventListener("submit", onSubmit);
    $("confirm-no").addEventListener("click", onNo);
    dlg.addEventListener("close", onClose);
    dlg.showModal();
    $("confirm-no").focus();
  });
}

function showLogin() {
  const dlg = $("login-dlg");
  if (!dlg.open) { $("app").hidden = true; dlg.showModal(); $("login-pw").focus(); }
}

$("login-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  const err = $("login-err");
  try {
    await api("api/login", { password: $("login-pw").value });
    $("login-pw").value = ""; err.hidden = true; $("login-dlg").close();
    await start();
  } catch (ex) { err.textContent = ex.message; err.hidden = false; }
});
$("logout").addEventListener("click", async () => {
  try { await api("api/logout", {}); } catch (_) { /* ignore */ }
  stop(); showLogin();
});

// ------------------------------------------------------------ rendering
const STATE_CLASS = { printing: "pill-busy", heating: "pill-busy", ready: "pill-on", completed: "pill-on", paused: "pill-warn", pausing: "pill-warn", error: "pill-off", cancelled: "pill-warn" };

function renderStorage(sto) {
  // Saving must never fail silently: warn loudly if the data folder is not working, hint if there is none.
  const bad = sto && sto.mode === "broken";
  const box = $("storage-banner");
  box.hidden = !bad;
  if (bad) box.textContent = `Saving is not working (${sto.error}). Your spools, print history and drawings will be lost when the add-on restarts. Check the add-on log.`;
  $("spool-memory-note").hidden = !(sto && sto.mode === "memory");
}

function render(st) {
  state.status = st;
  syncQueueButton();
  renderStorage(st.storage);
  $("printer-name").textContent = st.name || "Printer";
  $("printer-meta").textContent = [st.model, st.firmware && `fw ${st.firmware}`].filter(Boolean).join(" · ");
  const stale = Date.now() / 1000 - st.updated_at > 30;
  const conn = $("conn");
  conn.textContent = st.connected && !stale ? "online" : st.connected ? "stale" : "offline";
  conn.className = "pill " + (st.connected && !stale ? "pill-on" : "pill-off");
  const banner = $("banner");
  banner.hidden = st.connected;
  if (!st.connected) banner.textContent = "Printer unreachable: " + (st.error || "unknown error") + ". Showing last known values.";

  const stEl = $("state");
  stEl.textContent = st.state; stEl.className = "pill " + (STATE_CLASS[st.state] || "");

  const active = ["printing", "paused", "pausing", "heating"].includes(st.state);
  $("job-file").textContent = st.file || "No active job";
  const pct = ringPercent(st, active), fill = $("ring-fill");
  fill.setAttribute("stroke-dasharray", `${pct} 100`); fill.classList.toggle("on", pct > 0);
  $("ring").setAttribute("aria-valuenow", String(Math.round(pct)));
  $("s-progress").textContent = active ? `${st.progress.toFixed(1)}%` : "–";
  const rc = runningCost(st);
  $("s-cost").textContent = rc != null ? `Est. cost ~${money(rc)}` : "";
  $("s-layer").textContent = st.total_layers ? `${st.layer} / ${st.total_layers}` : "–";
  $("s-elapsed").textContent = active ? fmtDur(st.elapsed_s) : "–";
  $("s-remaining").textContent = st.remaining_s != null ? fmtDur(st.remaining_s) : "–";
  const jt = jobTimes(st, active, state.jobStart);
  state.jobStart = jt.keep;
  $("s-start").textContent = jt.start != null ? `Started ${fmtClock(jt.start)}` : "";
  const usual = jt.end != null ? adjustedEnd(st.updated_at || Math.floor(Date.now() / 1000), st.remaining_s, state.accuracy) : null;
  $("s-end").textContent = jt.end != null ? `Ends about ${fmtClock(jt.end)}${usual != null ? ` (${fmtClock(usual)} at your usual pace)` : ""}` : "";
  $("b-pause").disabled = st.state !== "printing";
  $("b-resume").disabled = st.state !== "paused";
  $("b-cancel").disabled = !active;
  $("b-clear").disabled = !["completed", "cancelled"].includes(st.state);
  const errLine = $("error-line");
  errLine.hidden = !(st.error_code && st.error_code !== "0" && st.state === "error");
  errLine.textContent = `Printer error code: ${st.error_code}`;
  updateThumb(st.file);
  ensureModel(st);
  renderMedia(st);

  const t = st.temps;
  $("t-nozzle").textContent = fmtTemp(t.nozzle.current); $("t-nozzle-t").textContent = `/ ${fmtTemp(t.nozzle.target)}`;
  $("t-bed").textContent = fmtTemp(t.bed.current); $("t-bed-t").textContent = `/ ${fmtTemp(t.bed.target)}`;
  $("t-chamber-wrap").hidden = !t.chamber;
  $("leg-chamber").hidden = !t.chamber;
  if (t.chamber) { $("t-chamber").textContent = fmtTemp(t.chamber.current); $("t-chamber-t").textContent = `/ ${fmtTemp(t.chamber.target)}`; }

  renderSlots(st);
  renderKv(st);
  const led = $("led");
  if (document.activeElement !== led) led.checked = !!st.led;
  const live = st.state === "printing";
  const sp = $("speed");
  if (document.activeElement !== sp) { sp.value = st.speed_adjust || 100; $("speed-out").textContent = `${sp.value}%`; }
  for (const [id, val] of [["fan-cooling", st.fans.cooling], ["fan-chamber", st.fans.chamber]]) {
    const el = $(id);
    if (document.activeElement !== el) { el.value = val || 0; $(id + "-out").textContent = `${el.value}%`; }
    el.disabled = !live;
  }
  sp.disabled = !live;
  $("tune-note").hidden = live;
  const idle = ["ready", "completed", "cancelled"].includes(st.state);
  for (const b of document.querySelectorAll("#presets button, #cooldown")) b.disabled = !idle;
  // A job just ended: the server records it on its next poll, so look again shortly.
  if (state.lastState !== undefined && state.lastState !== st.state && ["completed", "cancelled", "error"].includes(st.state)) { setTimeout(loadHistory, 7000); setTimeout(loadSpools, 7000); }
  state.lastState = st.state;
  setupCamera(st);
}

function spoolBar(sp) {                         // a thin bar under a slot: how much of its spool is left
  const pct = spoolPercent(sp);
  if (pct == null) return null;
  const fill = h("div", {});
  fill.style.width = `${pct}%`;
  return h("div", { class: "slot-bar" + (state.lowG > 0 && sp.remaining_g <= state.lowG ? " low" : ""), "aria-hidden": "true" }, fill);
}

function renderSlots(st) {
  const card = $("card-fil"), box = $("slots");
  const stn = st.station;
  card.hidden = !stn && !st.filament.type;
  box.replaceChildren();
  if (stn) {
    for (const s of stn.slots) {
      const sw = h("span", { class: "swatch" + (s.has_filament ? "" : " empty"), title: s.color || "empty" });
      if (s.has_filament && SAFE_COLOR.test(s.color)) sw.style.background = s.color;
      const editable = !state.cfg.read_only;
      const sp = state.spools.find((x) => x.slot === s.id && !x.archived);
      const spoolLine = sp ? h("div", { class: "spool-line" + (state.lowG > 0 && sp.remaining_g <= state.lowG ? " low" : ""),
        title: sp.material && s.name && sp.material.toUpperCase() !== s.name.toUpperCase() ? `The spool is ${sp.material} but the slot says ${s.name}` : "Filament left on this spool (estimate)",
        text: `${Math.round(sp.remaining_g)} g left` + (sp.material && s.name && s.has_filament && sp.material.toUpperCase() !== s.name.toUpperCase() ? ` · ${sp.material} ≠ ${s.name}` : "") }) : null;
      const slotEl = h("div", { class: "slot" + (s.id === stn.current_slot ? " active" : "") + (editable ? " editable" : ""),
        title: editable ? "Edit material and color" : null, role: editable ? "button" : null, tabindex: editable ? "0" : null }, sw,
        h("div", { class: "slot-text" }, h("div", { class: "v", text: `Slot ${s.id}` }), h("div", { class: "muted", text: s.has_filament ? (s.name || "filament") : "empty" }), spoolBar(sp), spoolLine));
      if (editable) {
        const open = () => editSlot(s);
        slotEl.addEventListener("click", open);
        slotEl.addEventListener("keydown", (e) => { if (e.key === "Enter" || e.key === " ") { e.preventDefault(); open(); } });
      }
      box.append(slotEl);
    }
  }
  $("fil-line").textContent = st.filament.type && st.filament.weight_g > 0 ? `Used so far (est.): ${st.filament.type} · ${st.filament.weight_g} g` : "";
}

const MATERIALS = ["PLA", "PLA-CF", "PLA Silk", "PETG", "PETG-CF", "ABS", "ASA", "TPU", "PVA", "HIPS", "PC", "PA", "PA-CF"];

// A dropdown of common materials, with "Other..." for anything else.
function materialField(initial, id) {
  const sel = h("select", { id, "aria-label": "Material" },
    MATERIALS.map((m) => h("option", { value: m, text: m, selected: m === initial })), h("option", { value: "__other", text: "Other…" }));
  const other = h("input", { type: "text", maxlength: "16", placeholder: "material name", "aria-label": "Other material", hidden: true });
  if (initial && !MATERIALS.includes(initial)) { sel.value = "__other"; other.value = initial; other.hidden = false; }
  sel.addEventListener("change", () => { other.hidden = sel.value !== "__other"; if (!other.hidden) other.focus(); });
  return { el: h("span", { class: "mat-field" }, sel, other), get: () => (sel.value === "__other" ? other.value.trim() : sel.value) };
}

// Only plain http(s) links are ever shown as links.
function safeUrl(u) {
  try { const x = new URL(u); return (x.protocol === "https:" || x.protocol === "http:") && !x.username && !x.password ? x : null; } catch (_) { return null; }
}

async function editSlot(s) {
  const st = state.status;
  if (st && ["heating", "calibrating", "printing", "paused", "pausing"].includes(st.state)) { toast("Slots cannot be edited during a print", true); return; }
  const mat = materialField(s.name || "PLA", "slot-mat");
  const col = h("input", { type: "color", id: "slot-col", value: SAFE_COLOR.test(s.color) && s.color.length === 7 ? s.color : "#808080", "aria-label": "Color" });
  const body = h("div", {}, h("p", { class: "muted", text: "Changes the label shown on the printer and used to match colors. It does not move any filament." }),
    h("div", { class: "map" }, h("span", { text: "Material" }), mat.el, h("span", { text: "Color" }), col));
  if (!(await confirmDialog(`Edit slot ${s.id}`, body, "Save"))) return;
  await act(`api/slots/${s.id}`, { material: mat.get(), color: col.value }, `Slot ${s.id} updated`);
}

function renderKv(st) {
  const rows = [
    ["Z offset", `${Number(st.z_offset).toFixed(2)} mm`],
    ["Print speed", `${st.speed_adjust}%`],
    ["Cooling fan", `${st.fans.cooling}%`],
    ["Chamber fan", `${st.fans.chamber}%`],
    ["Free disk", `${st.disk_free} GB`],
    ["Lifetime", `${st.lifetime.print_time} · ${st.lifetime.filament_m} m`],
  ];
  if (st.door_open != null) rows.push(["Door", st.door_open ? "open" : "closed"]);
  if (st.tvoc != null) rows.push(["TVOC", String(st.tvoc)]);
  $("kv").replaceChildren(...rows.flatMap(([k, v]) => [h("dt", { text: k }), h("dd", { text: v })]));
}

function updateThumb(file) {
  const img = $("job-thumb");
  if (!file) { state.thumbOK = false; state.thumbFor = null; return; }
  if (state.thumbFor === file) return;
  state.thumbFor = file;
  state.thumbOK = false;
  if (!state.files.some((f) => f.name === file)) return;
  img.onload = () => { state.thumbOK = true; if (state.status) renderMedia(state.status); };
  img.onerror = () => { state.thumbOK = false; if (state.status) renderMedia(state.status); };
  img.src = "api/files/thumb?name=" + encodeURIComponent(file);
}

// ------------------------------------------------------------ preview: thumbnail that fills up, or a drawing of the print so far
async function ensureModel(st) {
  const file = st.file || "", key = `${file}|${st.has_model ? 1 : 0}`;
  const m = state.model;
  if (m.key === key) return;
  Object.assign(m, { file, key, data: null, drawn: "" });
  if (!file || !st.has_model) return;
  try {
    const d = await api("api/model?file=" + encodeURIComponent(file));
    if (m.key === key) { m.data = d; if (state.status) renderMedia(state.status); }
  } catch (_) { /* no drawing: the thumbnail is shown instead */ }
}

function modelUsable(st) {
  // Only trust a saved drawing if it has (about) as many layers as the printer says it is printing.
  const d = state.model.data;
  if (!d || !st.total_layers || state.model.file !== st.file) return false;
  return Math.abs(d.layer_count - st.total_layers) <= Math.max(2, Math.round(st.total_layers * 0.01));
}

function renderMedia(st) {
  const usable = modelUsable(st);
  const view = usable ? state.view : "thumb";
  const showModel = usable && view !== "thumb";
  $("job-media").hidden = !st.file || (!usable && !state.thumbOK);
  $("view-switch").hidden = !usable;
  // Explain why there is no 3D view for a print that was not sent through Upload (only while it is running).
  const running = ["heating", "calibrating", "printing", "paused", "pausing"].includes(st.state);
  const mismatch = !usable && running && state.model.file === st.file && state.model.data && st.total_layers;
  $("media-hint").textContent = mismatch
    ? `A 3D drawing exists but has ${state.model.data.layer_count} layers and the printer reports ${st.total_layers}, so it is not shown.`
    : "3D view is available for files sent with Upload.";
  $("media-hint").hidden = usable || !state.thumbOK || !running;
  for (const b of $("view-switch").querySelectorAll("button")) {
    const on = b.dataset.view === view; b.classList.toggle("active", on); b.setAttribute("aria-pressed", String(on));
  }
  $("model").hidden = !showModel;
  $("thumb-wrap").hidden = showModel || !state.thumbOK;
  // The thumbnail is dimmed above the current layer, so it "fills up" as the print grows.
  const active = ["heating", "calibrating", "printing", "paused", "pausing"].includes(st.state);
  const frac = !active ? 1 : st.total_layers ? Math.min(1, (st.layer || 0) / st.total_layers) : Math.min(1, (st.progress || 0) / 100);
  $("thumb-mask").style.height = `${Math.round((1 - frac) * 1000) / 10}%`;
  if (showModel) drawModel(st, view);
}

const HEX6 = /^#[0-9a-fA-F]{6}$/;
function drawModel(st, view) {
  const d = state.model.data, cv = $("model");
  const dpr = window.devicePixelRatio || 1, W = cv.clientWidth, H = cv.clientHeight;
  if (!W || !H) return;
  const done = st.state === "completed" ? d.layer_count : Math.min(d.layer_count, st.layer || 0);
  const key = `${st.file}|${view}|${done}|${W}x${H}|${dpr}`;
  if (state.model.drawn === key) return;           // nothing changed: do not redraw every poll
  state.model.drawn = key;
  cv.width = Math.round(W * dpr); cv.height = Math.round(H * dpr);
  const ctx = cv.getContext("2d");
  ctx.setTransform(dpr, 0, 0, dpr, 0, 0); ctx.lineJoin = "round"; ctx.lineCap = "round";
  const [x0, y0, x1, y1] = d.bbox, zmax = d.layers[d.layers.length - 1][1];
  const proj = view === "top" ? (x, y) => [x, -y] : (x, y, z) => [(x - y) * 0.866, (x + y) * 0.5 - z];
  let minX = Infinity, minY = Infinity, maxX = -Infinity, maxY = -Infinity;
  for (const x of [x0, x1]) for (const y of [y0, y1]) for (const z of [0, zmax]) {
    const [px, py] = proj(x, y, z); minX = Math.min(minX, px); maxX = Math.max(maxX, px); minY = Math.min(minY, py); maxY = Math.max(maxY, py);
  }
  const pad = 8, scale = Math.min((W - 2 * pad) / Math.max(1e-6, maxX - minX), (H - 2 * pad) / Math.max(1e-6, maxY - minY));
  const ox = (W - (maxX - minX) * scale) / 2 - minX * scale, oy = (H - (maxY - minY) * scale) / 2 - minY * scale;
  const pt = (x, y, z) => { const [px, py] = proj(x, y, z); return [px * scale + ox, py * scale + oy]; };
  const trace = (path, z) => {                    // path = [tool, x0, y0, x1, y1, ...] in 0.1 mm
    let [px, py] = pt(path[1] / 10, path[2] / 10, z); ctx.moveTo(px, py);
    for (let i = 3; i < path.length; i += 2) { [px, py] = pt(path[i] / 10, path[i + 1] / 10, z); ctx.lineTo(px, py); }
  };
  const css = getComputedStyle(document.documentElement);
  // what is still to come: one faint outline underneath
  ctx.beginPath();
  for (const [idx, z, paths] of d.layers) if (idx >= done) for (const p of paths) trace(p, z);
  ctx.strokeStyle = css.getPropertyValue("--ghost").trim() || "rgba(128,128,128,.35)"; ctx.lineWidth = 0.8; ctx.stroke();
  // what is printed: layer by layer, in the filament colours
  ctx.lineWidth = view === "top" ? 1.2 : 1;
  for (const [idx, z, paths] of d.layers) {
    if (idx >= done) break;
    const byTool = new Map();
    for (const p of paths) { if (!byTool.has(p[0])) byTool.set(p[0], []); byTool.get(p[0]).push(p); }
    for (const [tool, list] of byTool) {
      const color = d.tools[String(tool)];
      ctx.strokeStyle = HEX6.test(color || "") ? color : "#888888";
      ctx.beginPath(); for (const p of list) trace(p, z); ctx.stroke();
    }
  }
}

for (const b of document.querySelectorAll("#view-switch button")) {
  b.addEventListener("click", () => {
    state.view = b.dataset.view; try { localStorage.setItem("ffdash.view", state.view); } catch (_) { /* optional */ }
    state.model.drawn = ""; if (state.status) renderMedia(state.status);
  });
}
window.addEventListener("resize", () => { state.model.drawn = ""; if (state.status) renderMedia(state.status); });

// ------------------------------------------------------------ chart
// `opts.gap`: seconds between two samples beyond which the line is not joined; `opts.label(span)`: the text in the corner.
function drawChart(hist, cv = $("chart"), opts = {}) {
  const ctx = cv.getContext("2d"), gap = opts.gap || 45;
  const dpr = window.devicePixelRatio || 1;
  const W = Math.max(200, Math.round(cv.clientWidth)), H = Math.round(cv.clientHeight) || 170;
  if (cv.width !== W * dpr || cv.height !== H * dpr) { cv.width = W * dpr; cv.height = H * dpr; }
  ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
  const css = getComputedStyle(document.documentElement);
  const col = (n) => css.getPropertyValue(n).trim();
  ctx.clearRect(0, 0, W, H);
  const padL = 36, padB = 18, padT = 8, padR = 8;
  const series = [["nozzle", "--nozzle"], ["bed", "--bed"], ["chamber", "--chamber"]];
  const vals = hist.flatMap((p) => [p.nozzle, p.nozzle_target, p.bed, p.bed_target, p.chamber]).filter((v) => v != null);
  const hi = Math.max(60, ...vals) * 1.05;
  const t0 = hist.length ? hist[0].t : 0, t1 = hist.length ? hist[hist.length - 1].t : 1, span = Math.max(1, t1 - t0);
  const X = (t) => padL + ((t - t0) / span) * (W - padL - padR);
  const Y = (v) => H - padB - (v / hi) * (H - padB - padT);
  ctx.font = "11px system-ui, sans-serif"; ctx.fillStyle = col("--muted"); ctx.strokeStyle = col("--line"); ctx.lineWidth = 1;
  for (let i = 0; i <= 4; i++) {
    const v = (hi / 4) * i, y = Y(v);
    ctx.beginPath(); ctx.moveTo(padL, y); ctx.lineTo(W - padR, y); ctx.stroke();
    ctx.fillText(String(Math.round(v)), 4, y + 4);
  }
  if (hist.length < 2) return;
  for (const [key, cssVar] of series) {
    for (const dashed of [false, true]) {
      const field = dashed ? `${key}_target` : key;
      if (dashed && key === "chamber") continue;
      ctx.beginPath(); ctx.strokeStyle = col(cssVar); ctx.lineWidth = dashed ? 1 : 2; ctx.setLineDash(dashed ? [4, 4] : []);
      let started = false, last = null;
      for (const p of hist) {
        const v = p[field];
        if (v == null) continue;
        if (started && p.t - last > gap) started = false; // a gap (e.g. the add-on was restarted): do not join across it
        started ? ctx.lineTo(X(p.t), Y(v)) : (ctx.moveTo(X(p.t), Y(v)), (started = true));
        last = p.t;
      }
      ctx.stroke();
    }
  }
  ctx.setLineDash([]);
  const label = opts.label ? opts.label(span) : span < 120 ? `last ${Math.round(span)} s` : `last ${Math.round(span / 60)} min`;
  ctx.fillStyle = col("--muted"); ctx.textAlign = "right"; ctx.fillText(label, W - padR, H - 4); ctx.textAlign = "left";
}

// ------------------------------------------------------------ camera
const camera = { failed: false, asked: false, snapshots: false, errors: 0, timer: null, live: null };
// <livestream>
// The live video is a stream of parts, each `--ffdashframe`, a few header lines including Content-Length, a blank line, that many
// bytes of JPEG, and a line break. The page cuts the pictures out itself instead of letting the browser's own multipart reader
// do it, because Home Assistant's panel drops the `boundary=` part of the content type, which that reader cannot work without.
// Takes the bytes received so far; returns the whole pictures in them and the bytes left over. Throws if the stream is not in that form.
const LIVE_MAX_FRAME = 3 * 1024 * 1024;
function livePictures(buf) {
  const frames = [];
  let at = 0;
  for (;;) {
    while (at < buf.length && (buf[at] === 13 || buf[at] === 10)) at++;                      // the line break after the previous picture
    let end = -1;
    for (let i = at; i + 3 < buf.length; i++) if (buf[i] === 13 && buf[i + 1] === 10 && buf[i + 2] === 13 && buf[i + 3] === 10) { end = i; break; }
    if (end < 0) {
      if (buf.length - at > 2048) throw new Error("no end of the part header");               // a header is short: this is not our stream
      break;
    }
    let head = ""; for (let i = at; i < end; i++) head += String.fromCharCode(buf[i]);
    const m = /^content-length:[ \t]*(\d+)[ \t]*$/im.exec(head);
    if (!head.startsWith("--") || !m) throw new Error("not a camera part");
    const size = Number(m[1]);
    if (!(size > 0) || size > LIVE_MAX_FRAME) throw new Error("bad picture size");
    if (buf.length < end + 4 + size) break;                                                  // the picture has not all arrived yet
    frames.push(buf.slice(end + 4, end + 4 + size));
    at = end + 4 + size;
  }
  return { frames, rest: buf.slice(at) };
}
// </livestream>
function stopLive() {
  const live = camera.live;
  if (!live) return;
  camera.live = null;
  live.ctrl.abort();
  if (live.url) URL.revokeObjectURL(live.url);
  $("cam").removeAttribute("src");                // frees the camera and the proxy
}
function startLive() {
  const img = $("cam"), live = { ctrl: new AbortController(), url: null, began: Date.now(), pictures: 0 };
  camera.live = live;
  const show = (jpeg) => {
    const url = URL.createObjectURL(new Blob([jpeg], { type: "image/jpeg" }));
    const old = live.url; live.url = url; img.src = url;
    if (old) setTimeout(() => URL.revokeObjectURL(old), 1000);
    live.pictures++;
  };
  (async () => {
    const res = await fetch("api/camera", { credentials: "same-origin", signal: live.ctrl.signal });
    if (!res.ok || !res.body) throw new Error(`HTTP ${res.status}`);
    const reader = res.body.getReader();
    let buf = new Uint8Array(0);
    for (;;) {
      const { done, value } = await reader.read();
      if (done) return;
      const joined = new Uint8Array(buf.length + value.length); joined.set(buf); joined.set(value, buf.length);
      const got = livePictures(joined);
      buf = got.rest;
      if (got.frames.length) show(got.frames[got.frames.length - 1]);                       // only the newest of what arrived together
    }
  })().then(() => liveEnded(live), () => liveEnded(live));
}
function liveEnded(live) {
  if (camera.live !== live) return;               // we stopped it ourselves
  camera.live = null;
  if (live.url) URL.revokeObjectURL(live.url);
  const img = $("cam");
  img.removeAttribute("src");
  if (Date.now() - live.began > 20000 && live.pictures > 20) {   // it played for a good while and then ended: just start it again
    camera.asked = false;
    if (state.status) setupCamera(state.status);
    return;
  }
  liveFailed();
}
function setupCamera(st) {
  const card = $("card-cam");
  card.hidden = !st.caps.camera;
  const want = st.caps.camera && !document.hidden && !camera.failed && !camera.snapshots;
  if (want && !camera.live) startLive();
  if (!want && camera.live) stopLive();                                                     // frees the proxy slot
}
document.addEventListener("visibilitychange", () => { if (state.status) setupCamera(state.status); });
const pause = (ms) => new Promise((resolve) => setTimeout(resolve, ms));
async function startCamera() {                 // the printer's camera stream can be off until it is asked to start
  try { await api("api/camera/start", {}); await pause(2500); } catch (_) { /* read-only, or the printer did not answer: just try again */ }
}
function showCameraNote(text, withButtons) {       // the Try again and Run camera tests buttons only when there is no picture at all
  $("cam-msg-text").textContent = text; $("cam-msg").hidden = false;
  $("cam-test").hidden = !withButtons; $("cam-retry").hidden = !withButtons;
}
// When live video will not play (the camera works, but the video does not reach this browser), show a picture that is refreshed
// about three times a second instead. It uses the same single connection to the camera.
function startSnapshots() {
  camera.snapshots = true; camera.errors = 0;
  const img = $("cam");
  img.hidden = false;
  showCameraNote("Live video could not be played here, so this picture refreshes about three times a second. Home Assistant's panel is known to cut live video off; "
    + "the read-only view on its own port (8788) plays it live.", false);
  const GAP = 350;                              // ms between the starts of two requests; a slow answer simply delays the next one
  let began = 0;
  const tick = () => {
    if (!camera.snapshots) return;
    if (document.hidden) { camera.timer = setTimeout(tick, 1000); return; }
    began = Date.now();
    img.src = "api/camera/frame?t=" + began;
  };
  img.onload = () => { camera.errors = 0; camera.timer = setTimeout(tick, Math.max(0, GAP - (Date.now() - began))); };
  tick();
}
function stopSnapshots() {
  camera.snapshots = false; clearTimeout(camera.timer);
  $("cam").onload = null;
}
async function cameraWhy() {                  // what the server saw, in a few words
  try {
    const r = await api("api/camera/check");
    if (!r.ok) return r.reason || "";
    const v = r.last_viewer;
    return v ? `the live video ran for ${v.seconds} s and ${v.kilobytes} KB, then ${v.ended_by === "camera" ? "the camera ended it" : "the browser ended it"}` : "";
  } catch (_) { return ""; }
}
async function liveFailed() {                  // the live video ended or could not start
  const img = $("cam");
  img.hidden = true;
  if (!camera.asked && !state.cfg.read_only) {   // first failure: ask the printer to start the stream, then try once more
    camera.asked = true;
    await startCamera();
    img.hidden = false;
    if (state.status) setupCamera(state.status);
    return;
  }
  startSnapshots();                             // it failed twice: fall back to a refreshing picture
}
$("cam").addEventListener("error", async () => {   // a refreshed picture failed (a bad live frame is simply skipped)
  const img = $("cam");
  if (!camera.snapshots) return;
  camera.errors += 1;                           // try a few times, then say why
  if (camera.errors < 3) { camera.timer = setTimeout(() => { img.src = "api/camera/frame?t=" + Date.now(); }, 1500); return; }
  stopSnapshots(); img.removeAttribute("src"); img.hidden = true; camera.failed = true;
  showCameraNote((await cameraWhy()) || "The camera did not send a picture.", true);
});
$("cam-test").addEventListener("click", async () => {      // tries the usual ways to reach the camera and says what each one does
  const list = $("cam-diag"), button = $("cam-test");
  button.disabled = true; list.hidden = false; list.replaceChildren(h("li", { text: "Testing the camera (this takes a few seconds)…" }));
  try {
    const d = await api("api/camera/diagnose");
    list.replaceChildren(...d.results.map((r) => h("li", { class: r.ok ? "" : "short", text: `${r.ok ? "✓" : "✗"} ${r.test}: ${r.result}` })));
  } catch (e) { list.replaceChildren(h("li", { class: "short", text: e.message })); }
  button.disabled = false;
});
$("cam-retry").addEventListener("click", async () => {
  $("cam-msg").hidden = true;
  stopSnapshots(); $("cam").removeAttribute("src");
  if (!state.cfg.read_only) await startCamera();
  camera.failed = false; camera.asked = true; $("cam").hidden = false;
  if (state.status) setupCamera(state.status);
});

// ------------------------------------------------------------ files
// Experimental (needs the add-on option): ask the printer to delete a file, then trust only the printer's own file list.
async function deleteFileFlow(f) {
  const st = state.status;
  if (!st || !["ready", "completed", "cancelled"].includes(st.state)) return toast("Printer is busy", true);
  const body = h("div", {}, h("p", {}, h("strong", { text: f.name }), " will be removed from the printer's storage."),
    h("p", { class: "muted", text: "Experimental: no delete command is documented for this printer, so the app tries one and then checks the printer's file list. It only says \"deleted\" if the file is really gone." }));
  if (!(await confirmDialog("Delete this file?", body, "Delete", true))) return;
  try {
    const r = await api("api/files/delete", { name: f.name, confirm: true });
    toast(r.deleted ? "File deleted from the printer" : "The printer did not delete it. Delete it on the printer's screen instead.", !r.deleted);
  } catch (e) { if (e.status !== 401) toast(e.message, true); }
  loadFiles();
}

// <cost-estimate>
// A rough price for a file in the printer's list, from the spools you have: each colour uses the spool in the slot the file was
// sliced for, else the average price per gram of your priced spools of the same material. null when it cannot be worked out.
function pricePerG(sp) { return sp && sp.price > 0 && sp.initial_g > 0 ? sp.price / sp.initial_g : 0; }
function estimateCost(f) {
  const tools = (f.tools || []).filter((t) => t.weight_g > 0);
  if (!tools.length) return null;
  let total = 0;
  for (const t of tools) {
    let p = pricePerG(state.spools.find((s) => s.slot === t.slot_id && !s.archived));
    if (!p && t.material) {
      const same = state.spools.filter((s) => !s.archived && pricePerG(s) && String(s.material).toUpperCase() === String(t.material).toUpperCase());
      if (same.length) p = same.reduce((a, s) => a + pricePerG(s), 0) / same.length;
    }
    if (!p) return null;                                   // one colour without a known price: better no figure than a wrong one
    total += t.weight_g * p;
  }
  const e = (state.cfg && state.cfg.energy) || {};
  if (f.print_time_s && e.kwh_price > 0 && e.watts > 0) total += (f.print_time_s / 3600) * (e.watts / 1000) * e.kwh_price;
  return total;
}
// The estimate for the print that is running now: the slots chosen at the start when known, else the file's own slots.
function runningCost(st) {
  if (!["heating", "calibrating", "printing", "paused", "pausing"].includes(st.state)) return null;      // only while a job is running
  const f = (state.files || []).find((x) => x.name === st.file);
  if (!f) return null;
  const plan = st.plan_slots || {};
  return estimateCost({ ...f, tools: (f.tools || []).map((t) => ({ ...t, slot_id: plan[t.tool_id] ?? t.slot_id })) });
}
// </cost-estimate>
function fileMeta(f) {
  const cost = estimateCost(f);
  return [f.print_time_s ? fmtDur(f.print_time_s) : null, f.weight_g ? `${f.weight_g.toFixed(1)} g` : null, cost != null ? `~${money(cost)}` : null, f.multicolor ? "multicolor" : null].filter(Boolean).join(" · ");
}
// Spools can load after the files do, so refresh just the text (the thumbnails must not reload).
function refreshFileCosts() { for (const r of state.fileRows || []) r.el.textContent = fileMeta(r.f); }

// <thumb-retry>
// The printer sometimes refuses a picture while it is busy: try once more a few seconds later before giving up.
function onThumbError(img, url, later) {
  if (img.dataset.retried) { img.style.visibility = "hidden"; return; }
  img.dataset.retried = "1";
  later(() => { img.src = url + "&retry=1"; }, 4000);
}
// </thumb-retry>

async function loadFiles() {
  try { state.files = await api("api/files"); } catch (_) { return; }
  state.thumbFor = null; if (state.status) updateThumb(state.status.file);
  const list = $("files");
  list.replaceChildren();
  state.fileRows = [];
  if (!state.files.length) { list.append(h("li", { class: "muted", text: "No files reported by the printer." })); return; }
  for (const f of state.files) {
    const thumbUrl = "api/files/thumb?name=" + encodeURIComponent(f.name);
    const img = h("img", { alt: "", loading: "lazy", src: thumbUrl });
    img.onerror = () => onThumbError(img, thumbUrl, setTimeout);
    const metaEl = h("div", { class: "muted", text: fileMeta(f) });
    state.fileRows.push({ f, el: metaEl });
    list.append(h("li", {}, img,
      h("div", { class: "meta" }, h("div", { class: "name", text: f.name, title: f.name }), metaEl),
      h("button", { class: "btn file-start", text: "Print…", onclick: () => startPrintFlow(f) }),
      h("button", { class: "btn small control-only", type: "button", text: "Queue", title: "Add this file to the print queue", onclick: () => startPrintFlow(f, null, "queue") }),
      state.cfg && state.cfg.delete_files ? h("button", { class: "btn small btn-danger control-only", type: "button", text: "Delete", onclick: () => deleteFileFlow(f) }) : null));
  }
}

// ------------------------------------------------------------ upload and print
const IDLE = ["ready", "completed", "cancelled"];

function putFile(file, onProgress) {
  return new Promise((resolve, reject) => {
    const xhr = new XMLHttpRequest();
    xhr.open("PUT", "api/uploads?name=" + encodeURIComponent(file.name));
    xhr.setRequestHeader("X-FF-Request", "1");
    xhr.upload.onprogress = (e) => { if (e.lengthComputable) onProgress(e.loaded / e.total); };
    xhr.onerror = () => reject(new ApiError(0, "Upload failed (network error)"));
    xhr.onload = () => {
      let data = null; try { data = JSON.parse(xhr.responseText); } catch (_) { /* non-JSON */ }
      if (xhr.status === 401) { showLogin(); return reject(new ApiError(401, "Login required")); }
      if (xhr.status >= 200 && xhr.status < 300) return resolve(data);
      reject(new ApiError(xhr.status, (data && typeof data.detail === "string" && data.detail) || `HTTP ${xhr.status}`));
    };
    xhr.send(file);
  });
}

function pickSlot(tool, slots, used) {
  // Best loaded slot for a colour: exact material+colour, then same material, then any; avoid slots already taken.
  const eq = (a, b) => a && b && a.toUpperCase() === b.toUpperCase();
  const free = slots.filter((s) => s.has_filament && !used.has(s.id));
  const loaded = free.length ? free : slots.filter((s) => s.has_filament);
  const pick = loaded.find((s) => eq(s.name, tool.material) && eq(s.color, tool.color))
    || loaded.find((s) => eq(s.name, tool.material)) || loaded[0] || slots[0] || { id: 1 };
  used.add(pick.id);
  return pick.id;
}

async function uploadFlow(file) {
  const st = state.status, lim = state.cfg.limits.upload_mb;
  if (state.cfg.read_only) return toast("Dashboard is in read-only mode", true);
  if (!st) return;
  if (st.caps.creator5) return toast("Uploading is not supported for this model", true);
  if (!/\.(gcode|3mf|gx)$/i.test(file.name)) return toast("Only .gcode, .3mf and .gx files can be sent", true);
  if (file.size > lim * 1024 * 1024) return toast(`File is larger than the ${lim} MB limit`, true);
  const status = $("upload-status"); status.hidden = false; status.textContent = `Uploading ${file.name}… 0%`;
  let info;
  try { info = await putFile(file, (p) => { status.textContent = `Uploading ${file.name}… ${Math.round(p * 100)}%`; }); }
  catch (e) { status.hidden = true; if (e.status !== 401) toast(e.message, true); return; }
  status.hidden = true;
  await sendFlow(info);
}

// Review a staged file (from a browser upload or the slicer folder), map colours to slots and send it.
async function sendFlow(info) {
  const st = state.status, status = $("upload-status");
  const slots = (st.station && st.station.slots) || [];
  const body = h("div", {}, h("p", {}, h("strong", { text: info.name })));
  const forRunning = !IDLE.includes(st.state) && !!st.file && info.name === st.file;     // the very file that is printing now
  if (forRunning) body.append(h("p", { class: "muted", text: "This is the file being printed. Nothing will be sent: its drawing is saved so the Job card can show the 3D view." }));
  else if (!IDLE.includes(st.state)) body.append(h("p", { class: "muted", text: "The printer is busy, so this file can be reviewed now but not sent until the current job has finished." }));
  if (info.has_preview) body.append(h("img", { class: "upload-preview", alt: "Preview of the sliced model", src: `api/uploads/${info.id}/preview` }));
  const facts = [fmtBytes(info.size), info.estimated_time_s ? fmtDur(info.estimated_time_s) : null, info.weight_g ? `${Number(info.weight_g).toFixed(1)} g` : null, info.layers ? `${info.layers} layers` : null].filter(Boolean);
  body.append(h("div", { class: "info-line muted", text: facts.join(" · ") }));
  if (info.warnings && info.warnings.length) body.append(h("ul", { class: "warn-list" }, info.warnings.map((w) => h("li", { text: w }))));
  const picks = [];
  if (st.caps.ad5x) {
    const tools = info.tools && info.tools.length ? info.tools : [{ tool_id: 0, color: "", material: "" }];
    const grid = h("div", { class: "map" });
    const taken = new Set();
    for (const t of tools) {
      const sel = h("select", { "aria-label": `Slot for color ${t.tool_id + 1}` });
      const want = pickSlot(t, slots, taken);
      for (const s of slots) sel.append(h("option", { value: String(s.id), text: `Slot ${s.id}: ${s.has_filament ? (s.name || "filament") + " " + s.color : "empty"}`, disabled: !s.has_filament, selected: s.id === want }));
      picks.push([t.tool_id, sel]);
      grid.append(h("span", { text: `Color ${t.tool_id + 1}${t.material ? " (" + t.material + ")" : ""}` }), sel);
    }
    body.append(h("p", { class: "muted", text: "Assign each color in the file to a loaded filament slot." }), grid,
      needsBlock(picks.map(([tool, sel], i) => ({ label: `Color ${tool + 1}`, grams: tools[i].used_g || null, select: sel }))));
  }
  const level = h("input", { type: "checkbox", checked: true });
  const go = h("input", { type: "checkbox", checked: true });
  if (!forRunning) body.append(h("label", { class: "switch" }, level, h("span", { text: "Level bed before printing" })),
    h("label", { class: "switch" }, go, h("span", { text: "Start printing right after sending" })),
    h("p", { class: "muted", text: "If printing starts, make sure the build plate is clear." }));
  const sync = () => { $("confirm-yes").textContent = go.checked ? "Send and print" : "Send to printer"; };
  go.addEventListener("change", sync);
  let asked;
  if (forRunning) {
    const note = h("p", { class: "muted", text: "Building the 3D view… this can take a minute or two." });
    body.append(note);
    asked = confirmDialog("Use for the 3D view", body, "Save 3D view");
    watchDrawing(info.id, $("confirm-yes"), note);                      // the button stays greyed out until the drawing exists
  } else {
    asked = confirmDialog("Send to printer", body, go.checked ? "Send and print" : "Send to printer");
  }
  const ok = await asked;
  if (!ok) { api(`api/uploads/${info.id}`, undefined, "DELETE").catch(() => {}); return; }
  const mapping = {}; for (const [tool, sel] of picks) mapping[tool] = parseInt(sel.value, 10);
  if (forRunning) {
    try {
      const r = await api(`api/uploads/${info.id}/attach-drawing`, { mapping });
      toast(r.ready ? "3D view saved" : "Building the 3D view; it will appear in a minute");
      refreshSoon();
    } catch (e) { if (e.status !== 401) toast(e.message, true); }
    return;
  }
  status.hidden = false; status.textContent = "Sending to the printer…";
  try { await api(`api/uploads/${info.id}/send`, { start: go.checked, leveling: level.checked, confirm: true, mapping }); toast(go.checked ? "Print started" : "File sent"); refreshSoon(); loadFiles(); }
  catch (e) { if (e.status !== 401) toast(e.message, true); }
  finally { status.hidden = true; }
}

// Grey out the dialog's confirm button until the drawing of an upload has been built.
async function watchDrawing(id, button, note) {
  button.disabled = true;
  const dlg = $("confirm-dlg");
  while (dlg.open) {
    let d;
    try { d = await api(`api/uploads/${id}/drawing`); } catch (_) { return; }
    if (!dlg.open) return;
    if (d.state === "ready") { button.disabled = false; note.textContent = "The 3D view is ready."; return; }
    if (d.state === "failed") { note.textContent = "A 3D view could not be built for this file."; return; }
    await new Promise((r) => setTimeout(r, 2000));
  }
}

const fmtBytes = (n) => (n >= 1048576 ? `${(n / 1048576).toFixed(1)} MB` : `${Math.max(1, Math.round(n / 1024))} KB`);

// ------------------------------------------------------------ files exported from a slicer into the shared folder
async function loadSlicerFiles() {
  let d; try { d = await api("api/slicer-files"); } catch (_) { return; }
  const box = $("slicer-box"), list = $("slicer-files"), empty = $("slicer-empty");
  const link = $("slicer-open"), url = safeUrl(state.cfg.slicer_url || "");
  link.hidden = !url;
  if (url) link.href = url.href;
  box.hidden = !d.enabled && !url;
  if (!d.enabled) { list.replaceChildren(); empty.hidden = true; return; }
  list.replaceChildren();
  empty.hidden = d.files.length > 0;
  empty.textContent = d.available ? "Nothing exported yet. Save a sliced .3mf or .gcode into the slicer's export folder and it appears here."
    : "The slicer export folder was not found yet. It is created when the OrcaSlicer add-on starts.";
  for (const f of d.files) {
    list.append(h("li", {},
      h("div", { class: "meta" }, h("div", { class: "name", text: f.name, title: f.name }),
        h("div", { class: "muted", text: `${fmtBytes(f.size)} · ${new Date(f.mtime * 1000).toLocaleString([], { dateStyle: "medium", timeStyle: "short" })}` })),
      h("button", { class: "btn file-start", type: "button", text: "Send…", onclick: () => stageSlicerFile(f.name) })));
  }
}

async function stageSlicerFile(name) {
  const st = state.status;
  if (state.cfg.read_only) return toast("Dashboard is in read-only mode", true);
  if (!st) return;
  if (st.caps.creator5) return toast("Uploading is not supported for this model", true);
  const status = $("upload-status"); status.hidden = false; status.textContent = `Reading ${name}…`;
  let info;
  try { info = await api("api/slicer-files/stage", { name }); }
  catch (e) { status.hidden = true; if (e.status !== 401) toast(e.message, true); return; }
  status.hidden = true;
  await sendFlow(info);
}
$("slicer-refresh").addEventListener("click", loadSlicerFiles);

$("upload-btn").addEventListener("click", () => $("upload-input").click());
$("upload-input").addEventListener("change", (e) => { const f = e.target.files[0]; e.target.value = ""; if (f) uploadFlow(f); });
for (const ev of ["dragenter", "dragover"]) $("card-files").addEventListener(ev, (e) => { e.preventDefault(); e.currentTarget.classList.add("dropping"); });
for (const ev of ["dragleave", "drop"]) $("card-files").addEventListener(ev, (e) => { e.preventDefault(); e.currentTarget.classList.remove("dropping"); if (ev === "drop" && e.dataTransfer.files[0]) uploadFlow(e.dataTransfer.files[0]); });

// <preset-slot>
// The slot used for this colour last time, if it still holds filament; otherwise null (the caller falls back to the file's own slot).
function presetSlot(tool, slots, preset) {
  const id = preset && preset[tool.tool_id];
  return id && slots.some((s) => s.id === id && s.has_filament) ? id : null;
}
// </preset-slot>
async function startPrintFlow(f, preset, mode) {
  const st = state.status, queueing = mode === "queue";           // queueing: add to the print queue now, print later (the printer may be busy)
  if (!st || (!queueing && !["ready", "completed", "cancelled"].includes(st.state))) { toast("Printer is busy", true); return; }
  if (st.caps.creator5) { toast("Starting prints is not supported for this model", true); return; }
  const body = h("div", {}, h("p", {}, queueing ? "Add " : "Start ", h("strong", { text: f.name }), queueing ? " to the print queue?" : "?"));
  const level = h("input", { type: "checkbox", id: "p-level", checked: true });
  body.append(h("label", { class: "switch" }, level, h("span", { text: "Level bed before printing" })));
  const picks = [];
  if (st.caps.ad5x && f.multicolor) {
    const slots = (st.station && st.station.slots) || [];
    const grid = h("div", { class: "map" });
    for (const t of f.tools) {
      const sel = h("select", { "aria-label": `Slot for tool ${t.tool_id + 1}` });
      const want = presetSlot(t, slots, preset) ?? t.slot_id;
      for (const s of slots) sel.append(h("option", { value: String(s.id), text: `Slot ${s.id}: ${s.has_filament ? (s.name || "filament") + " " + s.color : "empty"}`, disabled: !s.has_filament, selected: s.id === want }));
      picks.push([t.tool_id, sel]);
      grid.append(h("span", { text: `Tool ${t.tool_id + 1} (${t.material || "?"})` }), sel);
    }
    body.append(h("p", { class: "muted", text: "Assign each color in the file to a loaded filament slot." }), grid,
      needsBlock(picks.map(([tool, sel], i) => ({ label: `Tool ${tool + 1}`, grams: f.tools[i].weight_g || null, select: sel }))));
  }
  body.append(h("p", { class: "muted", text: queueing ? "Nothing starts by itself: when the printer is free and the plate is clear, press Start next." : "Make sure the build plate is clear." }));
  if (!(await confirmDialog(queueing ? "Add to queue" : "Start print", body, queueing ? "Add to queue" : "Start print"))) return;
  const mapping = {};
  for (const [tool, sel] of picks) mapping[tool] = parseInt(sel.value, 10);
  if (queueing) { await act("api/queue", { file: f.name, leveling: level.checked, mapping }, "Added to the queue"); loadQueue(); return; }
  await act("api/print", { file: f.name, leveling: level.checked, confirm: true, mapping }, "Print started");
}

// ------------------------------------------------------------ presets, fans, history
function buildPresets() {
  const box = $("presets"); box.replaceChildren();
  for (const [name, t] of Object.entries(state.cfg.presets || {})) {
    box.append(h("button", { class: "btn small", type: "button", text: name, title: `Nozzle ${t.nozzle}°C, bed ${t.bed}°C`,
      onclick: () => act("api/preheat", { preset: name }, `Preheating for ${name}`) }));
  }
}

for (const [id, fan] of [["fan-cooling", "cooling"], ["fan-chamber", "chamber"]]) {
  $(id).addEventListener("input", (e) => { $(id + "-out").textContent = `${e.target.value}%`; });
  $(id).addEventListener("change", (e) => act("api/fan", { fan, percent: parseInt(e.target.value, 10) }, "Fan set"));
}
$("cooldown").addEventListener("click", () => act("api/cooldown", {}, "Cooling down"));

// ------------------------------------------------------------ spools
async function loadSpools() {
  let d; try { d = await api("api/spools"); } catch (_) { return; }
  state.spools = d.spools; state.usage = d.usage; state.lowG = d.low_g;
  const note = $("spool-notice");
  if (d.notice && state.dismissedNotice !== d.notice) {
    note.replaceChildren(d.notice + " ", h("button", { class: "linklike", type: "button", text: "Dismiss", onclick: () => { state.dismissedNotice = d.notice; note.hidden = true; } }));
    note.hidden = false;
  } else note.hidden = true;
  renderSpools(); if (state.status) renderSlots(state.status);
  refreshFileCosts();
}

function buyLink(sp) {
  const u = safeUrl(sp.purchase_url);
  if (!u) return null;
  return h("div", { class: "spool-link" }, h("a", { href: u.href, target: "_blank", rel: "noopener noreferrer", title: u.href, text: `Bought at ${u.hostname.replace(/^www\./, "")}` }));
}

function spoolLabel(sp) { return sp.name || [sp.brand, sp.material].filter(Boolean).join(" ") || "Spool"; }

function renderSpools() {
  const list = $("spools"); list.replaceChildren();
  const live = state.spools.filter((s) => !s.archived);
  const grams = live.reduce((a, s) => a + s.remaining_g, 0);
  $("spool-summary").textContent = state.spools.length ? `${live.length} spool${live.length === 1 ? "" : "s"} · about ${Math.round(grams)} g of filament left` : "No spools yet. Add your spools to track how much filament is left.";
  for (const sp of state.spools) {
    const frac = sp.initial_g > 0 ? Math.max(0, Math.min(1, sp.remaining_g / sp.initial_g)) : 0;
    const low = state.lowG > 0 && sp.remaining_g <= state.lowG && !sp.archived;
    const sw = h("span", { class: "swatch" }); if (SAFE_COLOR.test(sp.color)) sw.style.background = sp.color;
    const bar = h("div", { class: "spool-bar" + (low ? " low" : "") }, h("div", {})); bar.firstChild.style.width = `${Math.round(frac * 100)}%`;
    const sel = h("select", { "aria-label": `Slot for ${spoolLabel(sp)}`, disabled: sp.archived },
      h("option", { value: "", text: "Not loaded" }), ...[1, 2, 3, 4].map((n) => h("option", { value: String(n), text: `In slot ${n}`, selected: sp.slot === n })));
    sel.addEventListener("change", () => spoolAct(`api/spools/${sp.id}/load`, { slot: sel.value ? parseInt(sel.value, 10) : null }));
    list.append(h("li", { class: sp.archived ? "archived" : "" }, sw,
      h("div", { class: "spool-main" },
        h("div", { class: "name", text: spoolLabel(sp), title: spoolLabel(sp) }),
        h("div", { class: "muted", text: [sp.brand && sp.name ? sp.brand : "", sp.material, sp.notes, sp.price > 0 ? money(sp.price) : ""].filter(Boolean).join(" · ") }),
        buyLink(sp),
        bar, h("div", { class: low ? "short" : "muted", text: `${Math.round(sp.remaining_g)} g of ${Math.round(sp.initial_g)} g${low ? " · running low" : ""}` })),
      sp.slot ? h("span", { class: "pill pill-busy", text: `Slot ${sp.slot}` }) : null,
      sp.archived ? h("span", { class: "pill", text: "archived" }) : null,
      h("div", { class: "spool-actions control-only" }, sel,
        h("button", { class: "btn small", type: "button", text: "Edit", onclick: () => editSpool(sp) }),
        h("button", { class: "btn small btn-ghost", type: "button", text: sp.archived ? "Restore" : "Archive", onclick: () => spoolAct(`api/spools/${sp.id}`, { archived: !sp.archived }, null, "PUT") }),
        h("button", { class: "btn small btn-danger", type: "button", text: "Delete", onclick: () => deleteSpool(sp) }))));
  }
  const box = $("spool-usage-box"), ul = $("usage-list"); ul.replaceChildren();
  box.hidden = !state.usage.length;
  for (const u of state.usage.slice(0, 8)) ul.append(h("li", { text: `${new Date(u.t * 1000).toLocaleString([], { dateStyle: "medium", timeStyle: "short" })} · ${u.label}: ${u.grams} g${u.cost > 0 ? ` (${money(u.cost)})` : ""} · ${u.file || "?"} (${u.result}${u.source === "estimate" ? ", printer estimate" : ""})` }));
}

async function spoolAct(path, body, okMsg, method) {
  try { await api(path, body, method); if (okMsg) toast(okMsg); } catch (e) { if (e.status !== 401) toast(e.message, true); }
  loadSpools();
}

async function editSpool(sp) {
  const f = (id, props) => h("input", { id: `sp-${id}`, ...props });
  const name = f("name", { type: "text", maxlength: "40", value: sp ? sp.name : "", placeholder: "optional, e.g. Red PLA" });
  const brand = f("brand", { type: "text", maxlength: "40", value: sp ? sp.brand : "" });
  const mat = materialField(sp ? sp.material : "PLA", "sp-mat");
  const col = f("col", { type: "color", value: sp && SAFE_COLOR.test(sp.color) ? sp.color : "#808080" });
  const init = f("init", { type: "number", min: "0", max: "10000", step: "1", value: sp ? String(sp.initial_g) : "1000" });
  const left = f("left", { type: "number", min: "0", max: "10000", step: "1", value: sp ? String(sp.remaining_g) : "1000" });
  const notes = f("notes", { type: "text", maxlength: "200", value: sp ? sp.notes : "" });
  const price = f("price", { type: "number", min: "0", max: "100000", step: "0.01", value: sp && sp.price > 0 ? String(sp.price) : "", placeholder: "optional" });
  const url = f("url", { type: "url", maxlength: "300", value: sp ? sp.purchase_url || "" : "", placeholder: "https://… where you bought it (optional)", autocomplete: "off" });
  if (!sp) init.addEventListener("input", () => { left.value = init.value; });      // a new spool starts full
  const body = h("div", {},
    h("div", { class: "field-grid" }, h("span", { text: "Name" }), name, h("span", { text: "Brand" }), brand, h("span", { text: "Material" }), mat.el,
      h("span", { text: "Color" }), col, h("span", { text: "Full spool (g)" }), init, h("span", { text: "Left now (g)" }), left, h("span", { text: `Price paid${state.cfg && state.cfg.currency ? " (" + state.cfg.currency + ")" : ""}` }), price, h("span", { text: "Bought at" }), url, h("span", { text: "Notes" }), notes));
  if (!(await confirmDialog(sp ? "Edit spool" : "Add spool", body, "Save"))) return;
  const data = { name: name.value, brand: brand.value, material: mat.get(), color: col.value, initial_g: parseFloat(init.value), remaining_g: parseFloat(left.value), notes: notes.value, purchase_url: url.value.trim(), price: price.value === "" ? 0 : parseFloat(price.value) };
  if (Number.isNaN(data.initial_g) || Number.isNaN(data.remaining_g)) return toast("Enter the weights in grams", true);
  if (Number.isNaN(data.price)) return toast("Enter the price as a number", true);
  await spoolAct(sp ? `api/spools/${sp.id}` : "api/spools", data, sp ? "Spool updated" : "Spool added", sp ? "PUT" : undefined);
}

async function deleteSpool(sp) {
  if (await confirmDialog("Delete this spool?", h("p", {}, h("strong", { text: spoolLabel(sp) }), " will be removed from the list. Archive it instead to keep the record."), "Delete", true)) await spoolAct(`api/spools/${sp.id}`, undefined, "Spool deleted", "DELETE");
}

async function backupsDialog() {
  let data; try { data = await api("api/spools/backups"); } catch (e) { if (e.status !== 401) toast(e.message, true); return; }
  if (!data.backups.length) return toast("No backups yet. One is made automatically before spools are changed.");
  const rows = data.backups.map((b, i) => h("label", { class: "switch" }, h("input", { type: "radio", name: "bk", value: b.id, checked: i === 0 }),
    h("span", { text: `${new Date(b.t * 1000).toLocaleString([], { dateStyle: "medium", timeStyle: "short" })} · ${b.spools} spool${b.spools === 1 ? "" : "s"}` })));
  const body = h("div", {}, h("p", { class: "muted", text: "Pick a saved copy of your spool list. Your current list is backed up first, so you can undo this." }), ...rows);
  if (!(await confirmDialog("Restore a backup", body, "Restore selected"))) return;
  const chosen = body.querySelector("input[name=bk]:checked");
  if (!chosen) return;
  try { const r = await api("api/spools/restore", { id: chosen.value, confirm: true }); toast(`Restored ${r.restored} spool(s)`); }
  catch (e) { if (e.status !== 401) toast(e.message, true); }
  loadSpools();
}
$("spool-backups").addEventListener("click", backupsDialog);

$("spool-add").addEventListener("click", () => editSpool(null));
$("spool-import").addEventListener("click", () => $("spool-import-file").click());
$("spool-import-file").addEventListener("change", async (e) => {
  const file = e.target.files[0]; e.target.value = ""; if (!file) return;
  if (file.size > 1024 * 1024) return toast("That file is too large to be a spool list", true);
  let data; try { data = JSON.parse(await file.text()); } catch (_) { return toast("That file is not valid JSON", true); }
  try { const r = await api("api/spools/import", { spools: data.spools }); toast(`Imported ${r.imported} spool(s)`); } catch (er) { if (er.status !== 401) toast(er.message, true); }
  loadSpools();
});

// ------------------------------------------------------------ print queue
// <queue>
// One queue entry in words: "Level bed · colour 1 → slot 2, colour 2 → slot 3" (colours are counted from 1 on the page).
function queueLine(item) {
  const parts = [item.leveling === false ? "No bed levelling" : "Level bed"];
  const map = Object.entries(item.mapping || {}).map(([t, s]) => [Number(t), Number(s)]).filter(([t, s]) => Number.isInteger(t) && Number.isInteger(s))
    .sort((a, b) => a[0] - b[0]).map(([t, s]) => `colour ${t + 1} → slot ${s}`);
  if (map.length) parts.push(map.join(", "));
  return parts.join(" · ");
}
// The "Start next" button: which file it names, whether it can be pressed (a file is waiting AND the printer is free) and the note
// under the card. `st` is the printer status (null before the first one arrives); IDLE is the list of states in which a print may start.
function queueButton(queue, st) {
  const next = (queue || [])[0], idle = !!st && IDLE.includes(st.state);
  return { disabled: !next || !idle, label: next ? `Start next: ${next.file.length > 28 ? next.file.slice(0, 27) + "…" : next.file}` : "Start next",
    note: next && !idle ? "The printer is busy; the next file can be started when it is free." : "" };
}
// </queue>
async function loadQueue() {
  let d; try { d = await api("api/queue"); } catch (_) { return; }
  state.queue = d.items || [];
  const card = $("card-queue"), list = $("queue-list");
  card.hidden = !state.queue.length;
  list.replaceChildren(...state.queue.map((it, i) => h("li", {},
    h("span", { class: "when", text: `${i + 1}.` }),
    h("div", { class: "meta" }, h("div", { class: "name", text: it.file, title: it.file }), h("div", { class: "muted", text: queueLine(it) })),
    h("button", { class: "btn small control-only", type: "button", text: "Up", disabled: i === 0, "aria-label": `Move ${it.file} up`, onclick: () => queueAct(`api/queue/${it.id}/move`, { direction: "up" }) }),
    h("button", { class: "btn small control-only", type: "button", text: "Down", disabled: i === state.queue.length - 1, "aria-label": `Move ${it.file} down`, onclick: () => queueAct(`api/queue/${it.id}/move`, { direction: "down" }) }),
    h("button", { class: "btn small btn-danger control-only", type: "button", text: "Remove", "aria-label": `Remove ${it.file} from the queue`, onclick: () => queueAct(`api/queue/${it.id}`, undefined, "DELETE") }))));
  syncQueueButton();
}
async function queueAct(path, body, method) {
  try { await api(path, body, method); } catch (e) { if (e.status !== 401) toast(e.message, true); }
  loadQueue();
}
function syncQueueButton() {
  const b = queueButton(state.queue, state.status), btn = $("queue-start");
  btn.disabled = b.disabled; btn.textContent = b.label;
  $("queue-note").textContent = b.note;
}
$("queue-start").addEventListener("click", async () => {
  const next = (state.queue || [])[0];
  if (!next) return;
  const body = h("div", {}, h("p", {}, "Start ", h("strong", { text: next.file }), "?"), h("p", { class: "muted", text: queueLine(next) }),
    h("p", { class: "muted", text: "Make sure the build plate is clear." }));
  if (!(await confirmDialog("Start the next print", body, "Start print"))) return;
  try { await api("api/queue/start", { confirm: true }); toast("Print started"); refreshSoon(); } catch (e) { if (e.status !== 401) toast(e.message, true); }
  loadQueue();
});

// ------------------------------------------------------------ backup
$("backup-restore").addEventListener("click", () => $("backup-file").click());
$("backup-file").addEventListener("change", async (e) => {
  const file = e.target.files[0]; e.target.value = ""; if (!file) return;
  if (file.size > 4 * 1024 * 1024) return toast("That file is too large to be a backup", true);
  let backup; try { backup = JSON.parse(await file.text()); } catch (_) { return toast("That file is not valid JSON", true); }
  let found;
  try { found = await api("api/backup/check", backup); } catch (er) { if (er.status !== 401) toast(er.message, true); return; }
  const made = backup.created ? ` made ${new Date(backup.created * 1000).toLocaleString()}` : "";
  const body = h("div", {}, h("p", {}, `This backup${made} holds ${found.spools} spool(s), ${found.jobs} maintenance job(s) and ${found.prints} print(s).`),
    h("p", { class: "muted", text: "Restoring replaces your current spools, maintenance jobs and print history with these. The current spool list is backed up first (see Spools → Backups…); download a backup of everything now if you may want the current data back." }));
  if (!(await confirmDialog("Restore this backup?", body, "Restore", true))) return;
  try {
    const r = await api("api/backup/restore", { confirm: true, backup });
    toast(`Restored ${r.spools} spool(s), ${r.jobs} job(s) and ${r.prints} print(s)`);
  } catch (er) { if (er.status !== 401) toast(er.message, true); }
  loadSpools(); loadMaintenance(); loadHistory();
});

// "needs X g, spool has Y g" lines for the send / start dialogs
function needsNote(grams, slotId) {
  const sp = state.spools.find((x) => x.slot === slotId && !x.archived);
  if (!sp) return h("span", { class: "muted", text: "No spool is assigned to this slot." });
  const cost = grams && sp.price > 0 && sp.initial_g > 0 ? grams * sp.price / sp.initial_g : 0;       // about what this colour will cost
  if (grams && sp.remaining_g < grams) return h("span", { class: "short", text: `Needs about ${grams.toFixed(1)} g but ${spoolLabel(sp)} has ${Math.round(sp.remaining_g)} g.` });
  return h("span", { class: "muted", text: `${grams ? `Needs about ${grams.toFixed(1)} g${cost > 0 ? ` (${money(cost)})` : ""} · ` : ""}${spoolLabel(sp)} has ${Math.round(sp.remaining_g)} g.` });
}
// <shortfall>
// Slots whose spool cannot cover everything assigned to them. Two colours sent to the same slot are added together, so each line
// can look fine on its own while the spool still runs out. `needs` is [{ label, grams, slot }]; `spools` is the spool list.
function shortfalls(needs, spools) {
  const by = new Map();
  for (const n of needs) {
    if (!(n.grams > 0) || !Number.isFinite(n.slot)) continue;
    const e = by.get(n.slot) || { slot: n.slot, grams: 0, labels: [] };
    e.grams += n.grams; e.labels.push(n.label); by.set(n.slot, e);
  }
  const out = [];
  for (const e of by.values()) {
    const sp = (spools || []).find((x) => x.slot === e.slot && !x.archived);
    if (sp && sp.remaining_g < e.grams) out.push({ slot: e.slot, need: e.grams, have: sp.remaining_g, spool: sp, labels: e.labels });
  }
  return out;
}
// </shortfall>
function needsBlock(items) {                      // items: [{ label, grams, select }]
  const box = h("div", { class: "needs", "aria-live": "polite" });
  const paint = () => {
    const short = shortfalls(items.map((it) => ({ label: it.label, grams: it.grams, slot: parseInt(it.select.value, 10) })), state.spools);
    box.replaceChildren(
      ...short.map((x) => h("div", { class: "short" }, `Not enough filament: slot ${x.slot} needs about ${x.need.toFixed(1)} g (${x.labels.join(" + ")}) but ${spoolLabel(x.spool)} has ${Math.round(x.have)} g. The print may run out part-way.`)),
      ...items.map((it) => h("div", {}, h("span", { class: "muted", text: `${it.label}: ` }), needsNote(it.grams, parseInt(it.select.value, 10)))));
  };
  for (const it of items) it.select.addEventListener("change", paint);
  paint(); return box;
}

const RESULT_CLASS = { finished: "pill-on", cancelled: "pill-warn", failed: "pill-off" };
// ------------------------------------------------------------ maintenance reminders (print hours)
const MAINT_PILL = { ok: "pill-on", soon: "pill-warn", overdue: "pill-off" };
const MAINT_WORD = { ok: "ok", soon: "due soon", overdue: "due" };
function maintLeft(t) { return t.left_h <= 0 ? `overdue by ${Math.abs(t.left_h)} h` : `due in ${t.left_h} h`; }
async function loadMaintenance() {
  let d; try { d = await api("api/maintenance"); } catch (_) { return; }
  state.maint = d;
  $("maint-summary").textContent = `${d.total_h} print hours counted by this app` + (d.due ? ` · ${d.due} job${d.due === 1 ? "" : "s"} due` : "") + ". You mark a job done yourself.";
  const list = $("maint-list"); list.replaceChildren();
  if (!d.tasks.length) { list.append(h("li", { class: "muted", text: "No jobs yet. Add one." })); return; }
  for (const t of d.tasks) {
    list.append(h("li", {},
      h("div", { class: "meta" }, h("div", { class: "name", text: t.name, title: t.name }), h("div", { class: t.state === "overdue" ? "short" : "muted", text: `${maintLeft(t)} · every ${t.every_h} h` })),
      h("span", { class: "pill " + MAINT_PILL[t.state], text: MAINT_WORD[t.state] }),
      h("button", { class: "btn small control-only", type: "button", text: "Done", title: "Mark this job as done now", onclick: () => maintAct(`api/maintenance/tasks/${t.id}/done`, {}, "Marked done") }),
      h("button", { class: "btn small btn-ghost control-only", type: "button", text: "Edit", onclick: () => editMaint(t) }),
      h("button", { class: "btn small btn-danger control-only", type: "button", text: "Delete", onclick: () => deleteMaint(t) })));
  }
}
async function maintAct(path, body, okMsg, method) {
  try { await api(path, body, method); if (okMsg) toast(okMsg); } catch (e) { if (e.status !== 401) toast(e.message, true); }
  loadMaintenance();
}
async function editMaint(t) {
  const name = h("input", { id: "mt-name", type: "text", maxlength: "60", value: t ? t.name : "", placeholder: "e.g. Check the nozzle" });
  const every = h("input", { id: "mt-every", type: "number", min: "1", max: "100000", step: "1", value: t ? String(t.every_h) : "200" });
  const body = h("div", {}, h("div", { class: "field-grid" }, h("span", { text: "Job" }), name, h("span", { text: "Every (print hours)" }), every));
  if (!(await confirmDialog(t ? "Edit job" : "Add job", body, "Save"))) return;
  const data = { name: name.value, every_h: parseFloat(every.value) };
  if (Number.isNaN(data.every_h)) return toast("Enter the number of print hours", true);
  await maintAct(t ? `api/maintenance/tasks/${t.id}` : "api/maintenance/tasks", data, t ? "Job updated" : "Job added", t ? "PUT" : undefined);
}
async function deleteMaint(t) {
  if (await confirmDialog("Delete this job?", h("p", {}, h("strong", { text: t.name }), " will be removed from the list."), "Delete", true)) await maintAct(`api/maintenance/tasks/${t.id}`, undefined, "Job deleted", "DELETE");
}
async function setPrintHours() {
  const total = state.maint ? state.maint.total_h : 0;
  const hours = h("input", { id: "mt-hours", type: "number", min: "0", max: "100000", step: "0.1", value: String(total) });
  const body = h("div", {}, h("p", { class: "muted", text: "The app counts the print time of every print that ends while it runs. Change the total to start from the hours your printer already has." }),
    h("div", { class: "field-grid" }, h("span", { text: "Print hours" }), hours));
  if (!(await confirmDialog("Set print hours", body, "Save"))) return;
  const v = parseFloat(hours.value);
  if (Number.isNaN(v)) return toast("Enter the hours as a number", true);
  await maintAct("api/maintenance/hours", { hours: v }, "Print hours updated", "PUT");
}
$("maint-add").addEventListener("click", () => editMaint(null));
$("maint-hours").addEventListener("click", setPrintHours);

function printAgain(r) {
  const file = state.files.find((f) => f.name === r.file);
  if (!file) return toast("That file is no longer on the printer. Upload it again from the Files card.", true);
  return startPrintFlow(file, r.mapping || null);
}
// <period-summary>
// "Last 7 days: 5 prints (4 finished) · 12.4 h · 210 g · £4.10": a line for each period, nothing for an empty one.
function periodLine(label, p, fmtMoney) {
  if (!p || !p.count) return "";
  const parts = [`${p.count} print${p.count === 1 ? "" : "s"} (${p.finished} finished)`, `${p.hours} h`, `${p.filament_g} g`];
  if (p.cost > 0) parts.push(fmtMoney(p.cost));
  return `${label}: ${parts.join(" · ")}`;
}
// </period-summary>
async function loadPeriods() {
  let d; try { d = await api("api/prints/summary"); } catch (_) { return; }
  state.accuracy = d.accuracy || null;
  $("hist-periods").replaceChildren(...[periodLine("Last 7 days", d.week, money), periodLine("Last 30 days", d.month, money), accuracyLine(state.accuracy)].filter(Boolean).map((t) => h("div", { text: t })));
}
async function loadHistory() {
  loadPeriods();
  let data; try { data = await api("api/prints?limit=25"); } catch (_) { return; }
  const t = data.totals;
  $("hist-summary").textContent = t.count ? `${t.count} print${t.count === 1 ? "" : "s"} · ${t.finished} finished · ${t.hours} h · ${t.filament_g} g filament${t.cost > 0 ? ` · ${money(t.cost)}` : ""} (estimates)` : "No prints recorded yet.";
  $("hist-clear").disabled = !t.count;
  const list = $("history"); list.replaceChildren();
  for (const r of data.items) {
    list.append(h("li", {},
      r.snapshot ? h("a", { href: `api/prints/snapshot/${Number(r.ended) || 0}`, target: "_blank", rel: "noopener noreferrer", title: "How it looked when the print ended" },
        h("img", { class: "snap", alt: "Camera picture from the end of this print", loading: "lazy", src: `api/prints/snapshot/${Number(r.ended) || 0}` })) : null,
      h("span", { class: "when", text: new Date(r.ended * 1000).toLocaleString([], { dateStyle: "medium", timeStyle: "short" }) }),
      h("div", { class: "meta" }, h("div", { class: "name", text: r.file || "(unknown file)", title: r.file }),
        r.error_code ? h("div", { class: "muted", text: `error ${r.error_code}` }) : null),
      h("span", { class: "pill " + (RESULT_CLASS[r.result] || ""), text: r.result }),
      r.pictures > 1 ? h("button", { class: "btn small", type: "button", text: "Pictures", title: "Camera pictures taken during this print",
        onclick: (e) => togglePictures(e.currentTarget.closest("li"), r) }) : null,
      r.trace ? h("button", { class: "btn small", type: "button", text: "Temperatures", title: "Nozzle and bed temperature during this print",
        onclick: (e) => toggleTrace(e.currentTarget.closest("li"), r) }) : null,
      h("button", { class: "btn small control-only", type: "button", text: "Print again", title: "Start this file again with the same filament slots", onclick: () => printAgain(r) }),
      h("span", { class: "stats", text: [fmtDur(r.duration_s) + (r.estimated_s > 0 ? ` (est. ${fmtDur(r.estimated_s)})` : ""), r.filament_g ? `${Number(r.filament_g).toFixed(1)} g` : null, (r.filament_cost || 0) + (r.energy_cost || 0) > 0 ? money((r.filament_cost || 0) + (r.energy_cost || 0)) : null].filter(Boolean).join(" · ") })));
  }
}
// <trace>
// The saved samples [[t, nozzle, nozzle target, bed, bed target], ...] as the points drawChart expects.
function tracePoints(samples) {
  return (Array.isArray(samples) ? samples : []).filter((s) => Array.isArray(s) && s.length === 5)
    .map((s) => ({ t: s[0], nozzle: s[1], nozzle_target: s[2] || null, bed: s[3], bed_target: s[4] || null }));
}
function traceLabel(span) { return span < 120 ? `whole print, ${Math.round(span)} s` : `whole print, ${Math.round(span / 60)} min`; }
// </trace>
async function toggleTrace(li, r) {
  const box = li.querySelector(".trace-box");
  if (box) { box.remove(); if (!li.querySelector(".trace-box, .pics-box")) li.classList.remove("open-trace"); return; }
  let d; try { d = await api(`api/prints/trace/${Number(r.ended) || 0}`); } catch (e) { if (e.status !== 401) toast("No temperature graph for this print", true); return; }
  const cv = h("canvas", { "aria-label": "Nozzle and bed temperature during this print", width: "640", height: "150" });
  li.append(h("div", { class: "trace-box" }, cv));
  li.classList.add("open-trace");
  drawChart(tracePoints(d.samples), cv, { gap: 600, label: traceLabel });
}
// <pictures>
// "Picture 3 of 12 · 30 min into the print": `i` counts from 0, `times` are when the pictures were taken, `started` when the print began.
function pictureCaption(i, times, started) {
  const base = `Picture ${i + 1} of ${times.length}`;
  const into = typeof started === "number" ? Math.round((times[i] - started) / 60) : NaN;
  return Number.isFinite(into) && into >= 0 ? `${base} · ${into} min into the print` : base;
}
// </pictures>
async function togglePictures(li, r) {
  const box = li.querySelector(".pics-box");
  if (box) { box.remove(); if (!li.querySelector(".trace-box, .pics-box")) li.classList.remove("open-trace"); return; }
  let d; try { d = await api(`api/prints/pictures/${Number(r.ended) || 0}`); } catch (e) { if (e.status !== 401) toast("No pictures for this print", true); return; }
  const times = d.times || [];
  if (!times.length) return;
  const img = h("img", { alt: "Camera picture taken during this print", class: "pic" });
  const cap = h("div", { class: "muted" });
  const slider = h("input", { type: "range", min: "1", max: String(times.length), value: String(times.length), "aria-label": "Which picture" });
  const show = () => {
    const i = parseInt(slider.value, 10) - 1;
    img.src = `api/prints/pictures/${Number(r.ended) || 0}/${i + 1}`;
    cap.textContent = pictureCaption(i, times, r.started);
  };
  slider.addEventListener("input", show);
  li.append(h("div", { class: "pics-box" }, img, slider, cap));
  li.classList.add("open-trace");
  show();
}
$("hist-clear").addEventListener("click", async () => {
  if (await confirmDialog("Clear print history?", h("p", { text: "This removes the recorded list of past prints. It does not affect the printer." }), "Clear", true)) {
    await act("api/prints", undefined, "History cleared", "DELETE"); loadHistory();
  }
});

// ------------------------------------------------------------ polling
async function refreshStatus() {
  try { render(await api("api/status")); state.lastStatusOk = Date.now(); }
  catch (e) { if (e.status !== 401) { const c = $("conn"); c.textContent = "no link"; c.className = "pill pill-off"; } }
}
async function refreshHistory() { try { drawChart(await api("api/history")); } catch (_) { /* ignore */ } }
function refreshSoon() { setTimeout(() => { refreshStatus(); refreshHistory(); }, 800); }

function stop() { state.timers.forEach(clearInterval); state.timers = []; $("cam").removeAttribute("src"); }
async function start() {
  stop();
  state.cfg = await api("api/config");                     // the full settings, now that we are logged in (before that only the login screen's needs are sent)
  $("app").hidden = false;
  document.body.classList.toggle("readonly", state.cfg.read_only);
  $("logout").hidden = !state.cfg.auth_required;
  const temp = $("temp-value");
  $("temp-form").dataset.max = JSON.stringify(state.cfg.limits);
  const sp = $("speed"); sp.min = state.cfg.limits.speed[0]; sp.max = state.cfg.limits.speed[1];
  temp.max = state.cfg.limits.nozzle;
  buildPresets();
  await Promise.all([refreshStatus(), refreshHistory(), loadFiles(), loadHistory(), loadSpools(), loadSlicerFiles(), loadMaintenance(), loadQueue()]);
  state.timers.push(setInterval(refreshStatus, 2000), setInterval(refreshHistory, 10000), setInterval(loadHistory, 60000), setInterval(loadSpools, 60000), setInterval(loadMaintenance, 60000), setInterval(loadQueue, 15000), setInterval(() => { if (!document.hidden) loadSlicerFiles(); }, 15000));
}

// ------------------------------------------------------------ controls
$("b-pause").addEventListener("click", () => act("api/job/pause", {}, "Pausing"));
$("b-resume").addEventListener("click", () => act("api/job/resume", {}, "Resuming"));
$("b-clear").addEventListener("click", () => act("api/job/clear", {}, "Platform cleared"));
$("b-cancel").addEventListener("click", async () => {
  const f = state.status && state.status.file;
  const ok = await confirmDialog("Cancel this print?", h("p", {}, "The print", f ? [" ", h("strong", { text: f })] : "", " will be stopped and cannot be resumed."), "Cancel print", true);
  if (ok) await act("api/job/cancel", { confirm: true }, "Print cancelled");
});
$("led").addEventListener("change", (e) => act("api/led", { on: e.target.checked }));
$("speed").addEventListener("input", (e) => { $("speed-out").textContent = `${e.target.value}%`; });
$("speed").addEventListener("change", (e) => act("api/speed", { percent: parseInt(e.target.value, 10) }, "Speed set"));
$("temp-target").addEventListener("change", () => {
  const lim = state.cfg.limits; $("temp-value").max = $("temp-target").value === "nozzle" ? lim.nozzle : lim.bed;
});
$("temp-form").addEventListener("submit", (e) => {
  e.preventDefault();
  const v = parseInt($("temp-value").value, 10);
  if (Number.isNaN(v)) return toast("Enter a temperature", true);
  act("api/temp", { target: $("temp-target").value, value: v }, "Target set");
});
$("temp-off").addEventListener("click", () => act("api/temp", { target: $("temp-target").value, value: 0 }, "Heater off"));
$("files-refresh").addEventListener("click", loadFiles);

// ------------------------------------------------------------ boot
(async () => {
  try {
    const first = await api("api/config");
    if (first.auth_required && !first.authenticated) showLogin();
    else await start();
  } catch (e) {
    $("banner").hidden = false; $("banner").textContent = "Cannot reach the dashboard server: " + e.message;
  }
})();
window.addEventListener("resize", () => { clearTimeout(window._rz); window._rz = setTimeout(refreshHistory, 200); });
