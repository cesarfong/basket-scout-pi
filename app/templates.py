"""HTML templates for the FastAPI web dashboard and HTML5 video player.

Layout and styles follow the wireframes in ``docs/wireframes/``. Only data that the
backend actually produces is shown (see ``docs/wireframes/VALIDACION.md``).
"""

from __future__ import annotations

import html
import json
from datetime import datetime
from typing import Any
from urllib.parse import quote

from app.models import JobStage, JobState, default_sample_player

# --------------------------------------------------------------------------- shared

_FONTS = (
    '<link rel="preconnect" href="https://fonts.googleapis.com">'
    '<link rel="stylesheet" href="https://fonts.googleapis.com/css2?'
    "family=Barlow+Condensed:wght@600;700&amp;family=Inter:wght@400;500;600;700&amp;display=swap\">"
)

_BASE_CSS = """
:root { color-scheme: dark; --bg:#0b1120; --head:#0d1527; --card:#111a2e; --inner:#0f172a;
  --border:#1e293b; --line:#334155; --text:#f1f5f9; --soft:#cbd5e1; --muted:#94a3b8;
  --accent:#38bdf8; --gold:#ffd23c; --ok:#34d399; --err:#f87171; --sel:#13203a; }
* { box-sizing: border-box; }
body { margin:0; background:var(--bg); color:var(--text); font: 14px/1.45 Inter, system-ui, -apple-system, sans-serif; }
a { color:var(--accent); } a:hover { color:#7dd3fc; }
button, input { font: inherit; }
code { color:var(--gold); font-size:12px; }
.display { font-family:'Barlow Condensed', sans-serif; font-weight:700; letter-spacing:.3px; }
.muted { color:var(--muted); } .soft { color:var(--soft); } .small { font-size:12px; }
.sr-only { position:absolute; width:1px; height:1px; overflow:hidden; clip:rect(0 0 0 0); white-space:nowrap; }
.hidden { display:none !important; }

.topbar { border-bottom:1px solid var(--border); background:var(--head); }
.topbar-in { max-width:1240px; margin:0 auto; padding:12px 24px; display:flex; flex-wrap:wrap; align-items:center; gap:12px 16px; }
.brand { display:flex; align-items:center; gap:10px; text-decoration:none; color:var(--text); font-size:24px; }
.brand:hover { color:var(--text); }
.nav { display:flex; gap:4px; flex-grow:1; }
.nav a { padding:8px 12px; border-radius:8px; color:var(--soft); text-decoration:none; }
.nav a.on { background:var(--border); color:var(--text); font-weight:600; }
.mcp { display:flex; align-items:center; gap:8px; background:var(--inner); border:1px solid var(--border); border-radius:999px; padding:4px 4px 4px 12px; max-width:100%; }
.mcp code { overflow:hidden; text-overflow:ellipsis; white-space:nowrap; }
.dot { width:8px; height:8px; border-radius:999px; flex-shrink:0; display:inline-block; }

.wrap { max-width:1240px; margin:0 auto; padding:24px 24px 64px; }
.row { display:flex; flex-wrap:wrap; gap:20px; align-items:flex-start; }
.main-col { flex:999 1 580px; min-width:0; }
.side-col { flex:1 1 340px; min-width:0; }
.panel { background:var(--card); border:1px solid var(--border); border-radius:14px; padding:20px; }
.panel h2 { margin:0; font-size:17px; }
.stack { display:flex; flex-direction:column; gap:12px; }
h1.display { margin:0; font-size:40px; line-height:1.1; }

.btn { display:inline-flex; align-items:center; justify-content:center; gap:8px; border:1px solid var(--line); background:var(--border);
  color:var(--text); border-radius:10px; padding:10px 14px; text-decoration:none; font-size:13px; cursor:pointer; min-height:40px; }
.btn:hover { color:var(--text); border-color:var(--muted); }
.btn-primary { background:var(--accent); border-color:var(--accent); color:#0b1120; font-weight:700; }
.btn-primary:hover { color:#0b1120; filter:brightness(1.08); }
.btn-ghost { background:transparent; }
.btn-link { background:transparent; border:none; color:var(--accent); font-weight:600; padding:6px 0; min-height:0; }
.btn-dashed { width:100%; background:transparent; border:1px dashed var(--line); color:var(--accent); font-weight:600; border-radius:12px; padding:12px; }
.btn-icon { width:40px; padding:0; }

.badge { font-size:11px; font-weight:700; padding:3px 9px; border-radius:999px; white-space:nowrap; }
.b-run { background:rgba(56,189,248,.14); color:var(--accent); }
.b-ok { background:rgba(16,185,129,.14); color:var(--ok); }
.b-err { background:rgba(248,113,113,.14); color:var(--err); }
.b-queue { background:rgba(148,163,184,.14); color:var(--muted); }
.bar { height:8px; background:var(--inner); border-radius:999px; overflow:hidden; }
.bar > div { height:100%; background:var(--accent); border-radius:999px; }

label.field { display:flex; flex-direction:column; gap:6px; font-size:13px; color:var(--soft); }
input[type=text], input[type=search], select { width:100%; min-width:0; background:var(--inner); color:var(--text); border:1px solid var(--line); border-radius:8px; padding:10px 12px; font-size:14px; font-family:inherit; }
input::placeholder { color:#7c8ba1; }
input:focus-visible, select:focus-visible, button:focus-visible, a:focus-visible { outline:2px solid var(--accent); outline-offset:2px; }

@media (max-width: 640px) {
  .topbar-in { padding:10px 16px; }
  .wrap { padding:18px 16px 110px; }
  h1.display { font-size:32px; }
  .mcp code { max-width:150px; }
  input[type=text], input[type=search], select { font-size:16px; padding:12px; }
}
"""

_BALL_SVG = (
    '<svg width="28" height="28" viewBox="0 0 24 24" fill="none" stroke="#ffd23c" '
    'stroke-width="1.6" aria-hidden="true"><circle cx="12" cy="12" r="10"></circle>'
    '<path d="M2 12h20M12 2v20M5 5c3 3 3 11 0 14M19 5c-3 3-3 11 0 14"></path></svg>'
)
_ICON_DOWNLOAD = (
    '<svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" '
    'stroke-width="2.2" aria-hidden="true"><path d="M12 4v11M7 10l5 5 5-5M5 20h14"></path></svg>'
)
_ICON_LINK = (
    '<svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" '
    'aria-hidden="true"><path d="M10 14a5 5 0 0 0 7 0l3-3a5 5 0 0 0-7-7l-1 1M14 10a5 5 0 0 0-7 0l-3 3'
    'a5 5 0 0 0 7 7l1-1"></path></svg>'
)
_ICON_CHECK = (
    '<svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="3" '
    'aria-hidden="true"><path d="M5 12l5 5 9-10"></path></svg>'
)

# Shared JS helpers: HTML-escaping for any text coming from users or the LLM.
_JS_HELPERS = r"""
const esc = (s) => String(s == null ? "" : s).replace(/[&<>"']/g, (c) => (
  {"&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;"}[c]));
const safeColor = (s) => /^#[0-9a-f]{6}$/i.test(s) ? s : "#ffd23c";
const webFetch = (url, options) => fetch(WEB_PREFIX + url, {
  ...options, headers: {...options.headers, "X-CSRF-Token": document.querySelector('meta[name="csrf-token"]').content}
});
document.querySelectorAll("[data-resume], [data-rename]").forEach((btn) => btn.addEventListener("click", async () => {
  const resume = btn.hasAttribute("data-resume");
  const id = resume ? btn.dataset.resume : btn.dataset.rename;
  const options = {method: resume ? "POST" : "PATCH"};
  if (!resume) {
    const title = window.prompt("Nuevo título del análisis:", btn.dataset.title);
    if (title === null) return;
    if (!title.trim() || title.trim().length > 200) {
      alert("Escribe un título de entre 1 y 200 caracteres."); return;
    }
    options.headers = {"Content-Type": "application/json"};
    options.body = JSON.stringify({title: title.trim()});
  }
  btn.disabled = true;
  try {
    const res = await webFetch("/web/games/" + encodeURIComponent(id) + (resume ? "/resume" : "/title"), options);
    if (res.ok) {
      if (resume) window.location.href = WEB_PREFIX + "/games/" + encodeURIComponent(id);
      else location.reload();
      return;
    }
    const data = await res.json().catch(() => ({}));
    alert(typeof data.detail === "string" ? data.detail : "No se pudo actualizar el análisis.");
  } catch (e) { alert("No hay conexión con el servidor de Basket Scout."); }
  btn.disabled = false;
}));
function relTime(iso) {
  const d = new Date(iso);
  if (isNaN(d)) return "";
  const mins = Math.round((Date.now() - d.getTime()) / 60000);
  if (mins < 1) return "recién";
  if (mins < 60) return "hace " + mins + " min";
  if (mins < 60 * 24) return "hace " + Math.round(mins / 60) + " h";
  if (mins < 60 * 48) return "ayer";
  return d.toLocaleDateString("es", {day: "numeric", month: "short", year: "numeric"});
}
document.querySelectorAll("time[data-rel]").forEach((el) => {
  const t = relTime(el.getAttribute("datetime"));
  if (t) el.textContent = t;
});
async function copyText(text, btn) {
  try {
    await navigator.clipboard.writeText(text);
    const old = btn.textContent;
    btn.textContent = "Copiado";
    setTimeout(() => { btn.textContent = old; }, 1500);
  } catch (e) { window.prompt("Copia este texto:", text); }
}
"""


def _e(value: Any) -> str:
    return html.escape(str(value), quote=True)


def _script_json(data: Any) -> str:
    """Serialize data for an inline <script> without allowing tag breakouts."""
    return (
        json.dumps(data, ensure_ascii=False)
        .replace("<", "\\u003c")
        .replace(">", "\\u003e")
        .replace("&", "\\u0026")
    )


def _fmt_date(iso: str) -> str:
    try:
        return datetime.fromisoformat(iso).strftime("%d/%m/%Y %H:%M UTC")
    except ValueError:
        return iso


def _page(title: str, body: str, *, nav: str, script: str = "", head_extra: str = "",
          mcp_url: str = "", prefix: str = "", csrf: str = "", nonce: str = "") -> str:
    mcp_html = ""
    if mcp_url:
        mcp_html = (
            '<div class="mcp"><span class="dot" style="background:#10b981" aria-hidden="true"></span>'
            '<span class="small muted">MCP</span>'
            f"<code>{_e(mcp_url)}</code>"
            f'<button type="button" class="btn btn-ghost small" style="min-height:30px;padding:4px 10px;border-radius:999px" '
            f'data-copy="{_e(mcp_url)}" aria-label="Copiar endpoint MCP">Copiar</button></div>'
        )
    nav_new = ' class="on"' if nav == "new" else ""
    nav_games = ' class="on"' if nav == "games" else ""
    root = _e(prefix) + "/"
    logout = (
        f'<form method="post" action="{root}logout">'
        f'<input type="hidden" name="csrf" value="{_e(csrf)}">'
        '<button class="btn" type="submit">Cerrar sesión</button></form>'
        if csrf else ""
    )
    return f"""<!DOCTYPE html>
<html lang="es">
<head>
  <meta charset="utf-8" />
  <meta name="csrf-token" content="{_e(csrf)}">
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>{_e(title)}</title>
  {_FONTS}
  <style>{_BASE_CSS}</style>
  {head_extra}
</head>
<body>
  <header class="topbar">
    <div class="topbar-in">
      <a class="brand display" href="{root}">{_BALL_SVG}<span>BASKET SCOUT</span></a>
      <nav class="nav" aria-label="Principal">
        <a href="{root}"{nav_new}>Nuevo análisis</a>
        <a href="{root}#partidos"{nav_games}>Partidos</a>
      </nav>
      {mcp_html}
      {logout}
    </div>
  </header>
  {body}
  <script nonce="{_e(nonce)}">
const WEB_PREFIX = {_script_json(prefix)};
{_JS_HELPERS}
document.querySelectorAll("[data-copy]").forEach((b) => b.addEventListener("click", () => copyText(b.dataset.copy, b)));
{script}
  </script>
</body>
</html>"""


def render_login(prefix: str, csrf: str, next_page: str = "/") -> str:
    return f"""<!doctype html><html lang="es"><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Iniciar sesión — Basket Scout</title><style>{_BASE_CSS}</style>
<main class="wrap"><form class="panel stack" method="post" action="{_e(prefix)}/login">
<h1>Basket Scout</h1><label>Credencial web
<input type="password" name="secret" autocomplete="current-password" required></label>
<input type="hidden" name="csrf" value="{_e(csrf)}">
<input type="hidden" name="next" value="{_e(next_page)}">
<button type="submit" class="btn btn-primary">Entrar</button></form></main></html>"""


# --------------------------------------------------------------------------- home

_HOME_CSS = """
<style>
.step-head { display:flex; align-items:center; gap:10px; margin-bottom:14px; }
.step-num { width:26px; height:26px; border-radius:999px; background:var(--accent); color:#0b1120; font-weight:700;
  display:flex; align-items:center; justify-content:center; font-size:13px; flex-shrink:0; }
.grid3 { display:grid; grid-template-columns:repeat(3, minmax(0,1fr)); gap:12px; }
.grid4 { display:grid; grid-template-columns:repeat(4, minmax(0,1fr)); gap:10px; }
.span2 { grid-column:span 2; }
.preview { display:flex; align-items:center; gap:12px; margin-top:10px; padding:10px 12px; background:var(--inner); border:1px dashed var(--line); border-radius:10px; }
.preview img { width:96px; height:54px; object-fit:cover; border-radius:6px; background:var(--border); }
.player-card { display:flex; align-items:center; gap:14px; background:var(--inner); border:1px solid var(--border); border-radius:12px; padding:12px 14px; }
.jersey { width:46px; height:46px; border-radius:10px; border:2px solid; display:flex; align-items:center; justify-content:center; font-size:22px; flex-shrink:0; }
.chips { display:flex; flex-wrap:wrap; gap:6px; margin-top:4px; }
.chip { font-size:11px; padding:3px 8px; border-radius:999px; background:var(--border); color:var(--soft); }
.editor { background:var(--inner); border:1px solid var(--accent); border-radius:12px; padding:14px; }
.editor input[type=text] { background:var(--card); }
.editor label.field { font-size:12px; }
.swatches { display:flex; gap:8px; }
.swatch { width:32px; height:32px; border-radius:8px; border:2px solid var(--inner); cursor:pointer; padding:0; }
.swatch[aria-checked=true] { border-color:var(--text); box-shadow:0 0 0 2px var(--inner) inset; }
.swatch:disabled { opacity:.3; cursor:not-allowed; }
.seg { display:inline-flex; background:var(--inner); border:1px solid var(--border); border-radius:10px; padding:4px; gap:4px; }
.seg button { border:none; background:transparent; color:var(--soft); border-radius:7px; padding:8px 14px; font-size:13px; cursor:pointer; }
.seg button[aria-checked=true] { background:var(--border); color:var(--text); font-weight:600; }
.period-row { display:grid; grid-template-columns:90px minmax(0,1fr) minmax(0,1fr) 130px 40px; gap:10px; align-items:center; }
.submit-bar { display:flex; flex-wrap:wrap; align-items:center; gap:14px; }
.form-error { color:#fca5a5; background:rgba(248,113,113,.1); border:1px solid rgba(248,113,113,.35); border-radius:10px; padding:10px 12px; }
.job-card { display:flex; flex-direction:column; gap:8px; text-decoration:none; color:var(--text); background:var(--inner); border:1px solid var(--border); border-radius:12px; padding:14px; }
.job-card:hover { color:var(--text); border-color:var(--accent); }
.job-card.running { border-color:var(--accent); }
.job-top { display:flex; justify-content:space-between; align-items:center; gap:8px; }
.job-err { display:-webkit-box; -webkit-box-orient:vertical; -webkit-line-clamp:3; overflow:hidden; overflow-wrap:anywhere; }
.job-actions { display:flex; flex-wrap:wrap; align-items:center; gap:4px 16px; border-top:1px solid var(--border); padding-top:8px; }
@media (max-width: 640px) {
  .grid3, .grid4 { grid-template-columns:repeat(2, minmax(0,1fr)); }
  .grid3 .span2 { grid-column:span 2; }
  .period-row { grid-template-columns:64px minmax(0,1fr) minmax(0,1fr) 110px 40px; gap:6px; }
  .player-card { flex-wrap:wrap; }
  .seg { display:flex; } .seg button { flex:1 1 0; }
  .swatch { width:44px; height:44px; }
  .submit-bar .btn-primary { width:100%; padding:15px; font-size:16px; }
}
</style>
"""

_HOME_JS = r"""
const DATA = __DATA__;
const COLORS = [["#FFD23C", "Amarillo"], ["#38BDF8", "Celeste"], ["#34D399", "Verde"], ["#FB923C", "Naranja"], ["#F472B6", "Rosa"]];
const PLAYER_FIELDS = ["name", "number", "team", "position", "uniform", "shoes", "socks", "arrow_color"];
let players = [Object.assign({}, DATA.defaultPlayer)];
let editing = null;          // null = closed, -1 = new player, n = editing players[n]
let editColor = null;
let periodMode = "full";
let periods = [{label: "P1", start: "", end: "", direction: "AUTO"}];

const $ = (id) => document.getElementById(id);

function usedColors(exceptIdx) {
  return players.filter((_, i) => i !== exceptIdx).map((p) => String(p.arrow_color).toUpperCase());
}

function renderPlayers() {
  $("playerCount").textContent = players.length + (players.length === 1 ? " jugador" : " jugadores");
  $("playerList").innerHTML = players.map((p, i) => `
    <div class="player-card">
      <div class="jersey display" style="border-color:${safeColor(p.arrow_color)};color:${safeColor(p.arrow_color)}">#${esc(p.number)}</div>
      <div style="flex-grow:1;min-width:0">
        <div style="font-weight:600">${esc(p.name)} <span class="muted" style="font-weight:400">· ${esc(p.position)} · ${esc(p.team)}</span></div>
        <div class="chips">
          ${[p.uniform, p.shoes, p.socks].filter(Boolean).map((t) => `<span class="chip">${esc(t)}</span>`).join("")}
        </div>
      </div>
      <button type="button" class="btn btn-ghost" data-act="edit" data-idx="${i}">Editar</button>
      <button type="button" class="btn btn-ghost btn-icon" data-act="remove" data-idx="${i}" aria-label="Quitar a ${esc(p.name)}"
        ${players.length === 1 ? "disabled" : ""}>×</button>
    </div>`).join("");

  const ed = $("playerEditor");
  ed.classList.toggle("hidden", editing === null);
  $("addPlayer").classList.toggle("hidden", editing !== null);
  if (editing === null) return;
  const p = editing === -1 ? {name: "", number: "", team: players[0] ? players[0].team : "", position: "", uniform: "", shoes: "", socks: ""} : players[editing];
  $("editorTitle").textContent = editing === -1 ? "Nuevo jugador" : "Editar #" + p.number;
  for (const f of ["name", "number", "team", "position", "uniform", "shoes", "socks"]) $("f_" + f).value = p[f] || "";
  const used = usedColors(editing);
  if (!editColor) editColor = (COLORS.find(([c]) => !used.includes(c)) || COLORS[0])[0];
  $("swatches").innerHTML = COLORS.map(([c, n]) => {
    const taken = used.includes(c);
    return `<button type="button" class="swatch" role="radio" data-color="${c}" style="background:${c}"
      aria-checked="${c === editColor}" aria-label="${n}${taken ? " (en uso)" : ""}" ${taken ? "disabled" : ""}></button>`;
  }).join("");
  $("editorError").classList.add("hidden");
}

function openEditor(idx) {
  editing = idx;
  editColor = idx >= 0 ? String(players[idx].arrow_color).toUpperCase() : null;
  renderPlayers();
  $("f_name").focus();
}

function saveEditor() {
  const p = {};
  for (const f of ["name", "number", "team", "position", "uniform", "shoes", "socks"]) p[f] = $("f_" + f).value.trim();
  p.number = p.number.replace(/^#/, "");
  p.arrow_color = editColor;
  let err = "";
  if (!p.name || !p.number) err = "Nombre y dorsal son obligatorios.";
  else if (players.some((o, i) => i !== editing && o.number === p.number)) err = "Ya hay un jugador con el dorsal #" + p.number + ".";
  if (err) { $("editorError").textContent = err; $("editorError").classList.remove("hidden"); return; }
  const base = editing >= 0 ? players[editing] : DATA.defaultPlayer;
  for (const f of ["team", "position", "uniform", "shoes", "socks"]) if (!p[f]) p[f] = base[f];
  if (editing === -1) players.push(p); else players[editing] = p;
  editing = null; editColor = null;
  renderPlayers();
}

$("playerList").addEventListener("click", (e) => {
  const b = e.target.closest("button[data-act]");
  if (!b) return;
  const i = Number(b.dataset.idx);
  if (b.dataset.act === "edit") openEditor(i);
  if (b.dataset.act === "remove" && players.length > 1) { players.splice(i, 1); editing = null; renderPlayers(); }
});
$("swatches").addEventListener("click", (e) => {
  const b = e.target.closest("button[data-color]");
  if (!b || b.disabled) return;
  editColor = b.dataset.color;
  document.querySelectorAll("#swatches .swatch").forEach((s) => s.setAttribute("aria-checked", String(s === b)));
});
$("addPlayer").addEventListener("click", () => openEditor(-1));
$("saveEditor").addEventListener("click", saveEditor);
$("cancelEditor").addEventListener("click", () => { editing = null; editColor = null; renderPlayers(); });

// ---- periods
function parseTime(s) {
  s = String(s).trim();
  if (!s) return NaN;
  if (/^\d+$/.test(s)) return Number(s);
  const parts = s.split(":").map(Number);
  if (parts.some((n) => isNaN(n) || n < 0) || parts.length > 3) return NaN;
  return parts.reduce((acc, n) => acc * 60 + n, 0);
}
function renderPeriods() {
  document.querySelectorAll("#periodMode button").forEach((b) => b.setAttribute("aria-checked", String(b.dataset.mode === periodMode)));
  $("periodRows").classList.toggle("hidden", periodMode === "full");
  $("periodList").innerHTML = periods.map((p, i) => `
    <div class="period-row">
      <input type="text" aria-label="Nombre del período ${i + 1}" placeholder="P${i + 1}" value="${esc(p.label)}" data-pi="${i}" data-pf="label">
      <input type="text" aria-label="Empieza (mm:ss)" placeholder="10:09" value="${esc(p.start)}" data-pi="${i}" data-pf="start" inputmode="numeric">
      <input type="text" aria-label="Termina (mm:ss)" placeholder="18:26" value="${esc(p.end)}" data-pi="${i}" data-pf="end" inputmode="numeric">
      <select aria-label="Aro atacado del período ${i + 1}" data-pi="${i}" data-pf="direction">
        <option value="AUTO"${(p.direction || "AUTO") === "AUTO" ? " selected" : ""}>Auto</option>
        <option value="LEFT"${p.direction === "LEFT" ? " selected" : ""}>Izquierdo</option>
        <option value="RIGHT"${p.direction === "RIGHT" ? " selected" : ""}>Derecho</option>
      </select>
      <button type="button" class="btn btn-ghost btn-icon" data-premove="${i}" aria-label="Quitar período ${i + 1}" ${periods.length === 1 ? "disabled" : ""}>×</button>
    </div>`).join("");
}
$("periodMode").addEventListener("click", (e) => {
  const b = e.target.closest("button[data-mode]");
  if (b) { periodMode = b.dataset.mode; renderPeriods(); }
});
const onPeriodField = (e) => {
  const t = e.target;
  if (t.dataset.pi !== undefined) periods[Number(t.dataset.pi)][t.dataset.pf] = t.value;
};
$("periodList").addEventListener("input", onPeriodField);
$("periodList").addEventListener("change", onPeriodField);
$("periodList").addEventListener("click", (e) => {
  const b = e.target.closest("button[data-premove]");
  if (b && periods.length > 1) { periods.splice(Number(b.dataset.premove), 1); renderPeriods(); }
});
$("addPeriod").addEventListener("click", () => {
  periods.push({label: "P" + (periods.length + 1), start: "", end: "", direction: "AUTO"});
  renderPeriods();
});

// ---- source preview
const YT_RE = /(?:v=|youtu\.be\/|shorts\/|embed\/|live\/)([A-Za-z0-9_-]{11})/;
$("previewImg").addEventListener("load", (e) => { e.target.style.visibility = "visible"; });
$("previewImg").addEventListener("error", (e) => { e.target.style.visibility = "hidden"; });
function updatePreview() {
  const m = $("source").value.match(YT_RE);
  $("preview").classList.toggle("hidden", !m);
  if (m) {
    $("previewImg").src = "https://i.ytimg.com/vi/" + m[1] + "/hqdefault.jpg";
    $("previewId").textContent = "ID " + m[1];
  }
}
$("source").addEventListener("input", updatePreview);
$("pasteSource").addEventListener("click", async () => {
  try { $("source").value = (await navigator.clipboard.readText()).trim(); updatePreview(); } catch (e) { $("source").focus(); }
});

// ---- submit
function showError(msg) { $("formError").textContent = msg; $("formError").classList.remove("hidden"); }
async function postGame(payload, btn) {
  btn.disabled = true;
  try {
    const res = await webFetch("/web/games", {method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify(payload)});
    const data = await res.json().catch(() => ({}));
    if (res.ok && data.job_id) { window.location.href = WEB_PREFIX + "/games/" + encodeURIComponent(data.job_id); return; }
    showError("No se pudo iniciar el análisis. Revisa los datos e inténtalo de nuevo.");
  } catch (e) {
    showError("No hay conexión con el servidor de Basket Scout.");
  }
  btn.disabled = false;
}
$("newGameForm").addEventListener("submit", (e) => {
  e.preventDefault();
  $("formError").classList.add("hidden");
  const source = $("source").value.trim();
  if (!source) return showError("Pega el link de YouTube o la ruta del MP4.");
  if (editing !== null) return showError("Guarda o cancela el jugador que estás editando.");
  let outPeriods = [];
  if (periodMode === "some") {
    for (const p of periods) {
      const s = parseTime(p.start), en = parseTime(p.end);
      if (!p.label.trim() || isNaN(s) || isNaN(en)) return showError("Completa nombre, inicio y fin de cada período (mm:ss).");
      if (en <= s) return showError("En " + p.label + " el fin debe ser posterior al inicio.");
      outPeriods.push({
        label: p.label.trim().toUpperCase(),
        start_sec: s,
        end_sec: en,
        attack_direction: p.direction || "AUTO",
      });
    }
  }
  const payload = {
    source,
    title: $("title").value.trim() || "Partido de Basketball",
    team_name_on_scoreboard: $("scoreboard").value.trim().toUpperCase() || "NORTE",
    players: players.map((p) => Object.fromEntries(PLAYER_FIELDS.map((f) => [f, p[f]]))),
    periods: outPeriods,
    refresh_cache: $("refreshCache").checked,
  };
  postGame(payload, $("submitBtn"));
});

// ---- history
async function jobAction(btn, url, method, failMsg) {
  btn.disabled = true;
  try {
    const res = await webFetch(url, {method});
    if (res.ok) { window.location.href = WEB_PREFIX + "/#partidos"; window.location.reload(); return; }
    const data = await res.json().catch(() => ({}));
    alert(data.detail || failMsg);
  } catch (e) {
    alert("No hay conexión con el servidor de Basket Scout.");
  }
  btn.disabled = false;
}
document.querySelectorAll("[data-cancel]").forEach((b) => b.addEventListener("click", () => {
  if (confirm("¿Cancelar el análisis de «" + b.dataset.title + "»?"))
    jobAction(b, "/web/games/" + encodeURIComponent(b.dataset.cancel) + "/cancel", "POST", "No se pudo cancelar el análisis.");
}));
document.querySelectorAll("[data-delete]").forEach((b) => b.addEventListener("click", () => {
  if (confirm("¿Eliminar «" + b.dataset.title + "» con sus clips? No se puede deshacer."))
    jobAction(b, "/web/games/" + encodeURIComponent(b.dataset.delete), "DELETE", "No se pudo eliminar el partido.");
}));
$("jobSearch") && $("jobSearch").addEventListener("input", (e) => {
  const q = e.target.value.trim().toLowerCase();
  document.querySelectorAll(".job-card").forEach((c) => c.classList.toggle("hidden", q && !c.dataset.search.includes(q)));
});

// ---- re-analysis: load a previous game's data into the form
function fmtTime(sec) { return Math.floor(sec / 60) + ":" + String(sec % 60).padStart(2, "0"); }
if (DATA.prefill) {
  const r = DATA.prefill;
  $("source").value = r.source;
  $("title").value = r.title;
  $("scoreboard").value = r.team_name_on_scoreboard;
  players = r.players.map((p) => Object.assign({}, p));
  if (r.periods.length) {
    periodMode = "some";
    periods = r.periods.map((p) => ({
      label: p.label, start: fmtTime(p.start_sec), end: fmtTime(p.end_sec), direction: p.attack_direction || "AUTO",
    }));
  }
  updatePreview();
}

renderPlayers();
renderPeriods();
"""

_RUNNING_STAGES = {JobStage.DOWNLOADING, JobStage.STORYBOARDS, JobStage.AUDITING, JobStage.RENDERING}

_STAGE_LABELS = {
    JobStage.QUEUED: "EN COLA",
    JobStage.DOWNLOADING: "DESCARGANDO",
    JobStage.STORYBOARDS: "STORYBOARDS",
    JobStage.AUDITING: "AUDITANDO",
    JobStage.RENDERING: "RENDERIZANDO",
    JobStage.COMPLETED: "LISTO",
    JobStage.FAILED: "ERROR",
    JobStage.CANCELLED: "CANCELADO",
}
_STOPPED_STAGES = {JobStage.FAILED, JobStage.CANCELLED}


def _job_card(job: JobState, queue_pos: int | None, prefix: str) -> str:
    players_text = ", ".join(f"#{p.number} {p.name}" for p in job.request.players)
    team = job.request.team_name_on_scoreboard
    search = f"{job.title} {team} {players_text}".lower()
    when = f'<time data-rel datetime="{_e(job.created_at)}">{_e(_fmt_date(job.created_at))}</time>'
    meta = f'<span class="small muted">{_e(team)} · {_e(players_text)} · {when}</span>'
    jid = _e(job.job_id)
    url_id = quote(job.job_id, safe="")
    label = _STAGE_LABELS.get(job.stage, job.stage.value.upper())

    def action(attr: str, text: str, style: str = "") -> str:
        return (
            f'<button type="button" class="btn-link small" style="cursor:pointer;{style}" '
            f'{attr}="{jid}" data-title="{_e(job.title)}">{text}</button>'
        )

    edit = f'<a class="small" style="font-weight:600;text-decoration:none" href="{_e(prefix)}/?from={url_id}">Reanalizar</a>'
    delete = action("data-delete", "Eliminar", "color:var(--err)")
    card_class = "job-card"

    if job.stage == JobStage.COMPLETED:
        n_plays = len(job.summary.plays) if job.summary else 0
        detail = f'<span class="small soft">{n_plays} {"jugada" if n_plays == 1 else "jugadas"} verificadas'
        if job.summary and job.summary.master_video_filename:
            detail += " · resumen MP4 listo"
        detail += "</span>"
        badge, actions = "b-ok", [edit, delete]
    elif job.stage in _STOPPED_STAGES:
        err = job.error or job.message
        color = "#fca5a5" if job.stage == JobStage.FAILED else "var(--muted)"
        detail = f'<span class="small job-err" style="color:{color}" title="{_e(err)}">{_e(err)}</span>'
        badge = "b-err" if job.stage == JobStage.FAILED else "b-queue"
        actions = [edit, delete]
    elif job.stage == JobStage.QUEUED:
        pos = f"Posición {queue_pos} en la cola" if queue_pos else "En cola"
        detail = f'<span class="small muted">{_e(pos)}</span>'
        badge, actions = "b-queue", [edit, action("data-cancel", "Cancelar", "color:var(--err)")]
    else:
        card_class += " running"
        label = f"{label} · {job.progress_pct}%"
        detail = (
            f'<div class="bar" style="height:6px"><div style="width:{job.progress_pct}%"></div></div>'
            f'<span class="small soft">{_e(job.message)}</span>'
        )
        badge, actions = "b-run", [edit, action("data-cancel", "Cancelar", "color:var(--err)")]

    actions.insert(1, action("data-rename", "Editar título"))
    return (
        f'<div class="{card_class}" data-search="{_e(search)}"><div class="job-top">'
        f'<a href="{_e(prefix)}/games/{url_id}" style="color:var(--text);font-weight:700;text-decoration:none">{_e(job.title)}</a>'
        f'<span class="badge {badge}">{label}</span></div>{detail}{meta}'
        f'<div class="job-actions">{"".join(actions)}</div></div>'
    )


def render_home_page(
    jobs: list[JobState], public_base_url: str, prefill: JobState | None = None,
    *, queue_positions: dict[str, int], prefix: str = "", csrf: str = "", nonce: str = ""
) -> str:
    """Render the home page with the game form (optionally pre-filled from a past job) and history."""
    cards = "\n".join(_job_card(j, queue_positions.get(j.job_id), prefix) for j in jobs)
    if not cards:
        cards = '<p class="muted" style="margin:0">Aún no hay partidos. Envía el primero aquí o desde Claude con <code>analyze_game</code>.</p>'
    search_html = (
        '<label class="sr-only" for="jobSearch">Buscar partido</label>'
        '<input id="jobSearch" type="search" placeholder="Buscar por título, club o jugador">'
        if len(jobs) > 3
        else ""
    )

    data = {
        "defaultPlayer": default_sample_player().model_dump(),
        "prefill": prefill.request.model_dump() if prefill else None,
    }
    prefill_note = (
        f'<p class="small soft" style="margin:0 0 14px;padding:10px 14px;border:1px solid var(--accent);border-radius:10px">'
        f"Datos cargados de <strong>{_e(prefill.title)}</strong>. Revísalos y vuelve a analizar. "
        f'<a href="{_e(prefix)}/">Empezar en blanco</a></p>'
        if prefill
        else ""
    )
    if prefill and prefill.stage in _STOPPED_STAGES:
        prefill_note = _resume_control(prefill) + (
            '<p class="small soft">Para empezar desde cero, revisa los datos y envía el formulario. '
            'Se creará otro análisis.</p>'
        )

    body = f"""
<main class="wrap">
  <div style="margin-bottom:22px">
    <h1 class="display">Analizar un partido</h1>
    <p class="muted" style="margin:6px 0 0;font-size:15px">Pega el link del partido, elige a quién seguir y recibe los clips anotados listos para WhatsApp.</p>
  </div>
  <div class="row">
    <form id="newGameForm" class="main-col stack" novalidate>
      {prefill_note}
      <section class="panel">
        <div class="step-head"><span class="step-num">1</span><h2>Video del partido</h2></div>
        <label class="field" for="source">Link de YouTube o ruta del MP4</label>
        <div style="display:flex;gap:8px;margin-top:6px">
          <input id="source" name="source" type="text" required placeholder="https://www.youtube.com/watch?v=…" autocomplete="off">
          <button type="button" id="pasteSource" class="btn">Pegar</button>
        </div>
        <div id="preview" class="preview hidden">
          <img id="previewImg" alt="" src="data:," width="96" height="54">
          <div style="display:flex;flex-direction:column;gap:2px"><span style="font-weight:600">Video de YouTube</span><span id="previewId" class="small muted"></span></div>
        </div>
        <div class="grid3" style="margin-top:14px">
          <label class="field span2">Título del partido<input id="title" type="text" placeholder="Club Atlético Norte vs. Sur — Fecha 3"></label>
          <label class="field">Sigla en el marcador<input id="scoreboard" type="text" placeholder="NORTE" style="text-transform:uppercase"></label>
        </div>
        <p class="small muted" style="margin:8px 0 0">La sigla se usa para detectar cada subida real del marcador de tu club.</p>
        <label style="display:flex;align-items:center;gap:8px;margin-top:12px;font-size:13px;cursor:pointer;color:var(--soft)">
          <input id="refreshCache" type="checkbox" style="width:auto;margin:0">
          Si ya existe en caché, eliminar y volver a descargar desde YouTube
        </label>
      </section>

      <section class="panel">
        <div class="step-head"><span class="step-num">2</span><h2 style="flex-grow:1">Jugadores a seguir</h2><span id="playerCount" class="small muted"></span></div>
        <div class="stack" style="gap:10px">
          <div id="playerList" class="stack" style="gap:10px"></div>
          <div id="playerEditor" class="editor hidden">
            <div style="display:flex;flex-wrap:wrap;justify-content:space-between;gap:6px;margin-bottom:12px">
              <span id="editorTitle" style="font-weight:600">Nuevo jugador</span>
              <span class="small muted">Zapatillas y medias ayudan a reconocerlo en cámara abierta</span>
            </div>
            <div class="grid4">
              <label class="field span2">Nombre<input id="f_name" type="text" placeholder="Nombre del jugador"></label>
              <label class="field">Dorsal<input id="f_number" type="text" placeholder="7" inputmode="numeric"></label>
              <label class="field">Posición<input id="f_position" type="text" placeholder="Base"></label>
              <label class="field span2">Equipo<input id="f_team" type="text" placeholder="Club Atlético Norte"></label>
              <label class="field span2">Camiseta<input id="f_uniform" type="text" placeholder="Camiseta azul con números blancos"></label>
              <label class="field span2">Zapatillas<input id="f_shoes" type="text" placeholder="Zapatillas negras"></label>
              <label class="field span2">Medias<input id="f_socks" type="text" placeholder="Medias blancas"></label>
            </div>
            <div style="display:flex;flex-wrap:wrap;align-items:center;gap:10px;margin-top:12px">
              <span class="small soft">Color de flecha</span>
              <div id="swatches" class="swatches" role="radiogroup" aria-label="Color de flecha"></div>
              <span style="flex-grow:1"></span>
              <button type="button" id="cancelEditor" class="btn btn-ghost">Cancelar</button>
              <button type="button" id="saveEditor" class="btn" style="background:var(--text);color:#0b1120;font-weight:600;border-color:var(--text)">Guardar jugador</button>
            </div>
            <p id="editorError" class="form-error small hidden" style="margin:10px 0 0" role="alert"></p>
          </div>
          <button type="button" id="addPlayer" class="btn btn-dashed">+ Agregar otro jugador</button>
        </div>
      </section>

      <section class="panel">
        <div class="step-head"><span class="step-num">3</span><h2 style="flex-grow:1">Períodos a analizar</h2><span class="small muted">Opcional</span></div>
        <div id="periodMode" class="seg" role="radiogroup" aria-label="Alcance del análisis">
          <button type="button" role="radio" data-mode="full">Todo el video</button>
          <button type="button" role="radio" data-mode="some">Solo algunos períodos</button>
        </div>
        <div id="periodRows" class="stack hidden" style="gap:8px;margin-top:14px">
          <div class="period-row small muted" aria-hidden="true"><span>Período</span><span>Empieza (mm:ss)</span><span>Termina (mm:ss)</span><span>Aro atacado</span><span></span></div>
          <div id="periodList" class="stack" style="gap:8px"></div>
          <button type="button" id="addPeriod" class="btn-link small" style="align-self:flex-start;cursor:pointer">+ Agregar período</button>
        </div>
        <p class="small muted" style="margin:10px 0 0">Los equipos cambian de aro en el entretiempo: separar los períodos mejora la precisión.</p>
      </section>

      <p id="formError" class="form-error hidden" style="margin:0" role="alert"></p>
      <div class="panel submit-bar" style="padding:16px 20px">
        <div style="flex-grow:1;display:flex;flex-direction:column;gap:2px">
          <span style="font-weight:600">Listo para analizar</span>
          <span class="small muted">Los partidos se procesan de a uno. Puedes cerrar esta página: el análisis sigue.</span>
        </div>
        <button type="submit" id="submitBtn" class="btn btn-primary" style="padding:13px 22px;font-size:15px">Iniciar análisis →</button>
      </div>
    </form>

    <aside id="partidos" class="panel side-col stack">
      <div style="display:flex;align-items:center;justify-content:space-between">
        <h2>Partidos</h2><span class="small muted">{len(jobs)} en total</span>
      </div>
      {search_html}
      {cards}
      <div class="small muted" style="border-top:1px solid var(--border);padding-top:12px">También puedes lanzar análisis desde Claude con la tool <code>analyze_game</code>.</div>
    </aside>
  </div>
</main>"""

    return _page(
        "Basket Scout — Nuevo análisis",
        body,
        nav="new",
        head_extra=_HOME_CSS,
        prefix=prefix, csrf=csrf, nonce=nonce,
        mcp_url=f"{public_base_url}/mcp",
        script=_HOME_JS.replace("__DATA__", _script_json(data)),
    )


# --------------------------------------------------------------------------- progress

_STEPS = [
    (JobStage.DOWNLOADING, "Descarga del video", "HLS 720p en paralelo, o recorte del MP4 local"),
    (JobStage.STORYBOARDS, "Storyboards cada 3 s", "Detección de las subidas del marcador y del aro atacado"),
    (JobStage.AUDITING, "Auditoría con zoom 2.5×", "Separa puntos directos de asistencias, jugada por jugada"),
    (JobStage.RENDERING, "Render de clips anotados", "Banner, flecha con dorsal, aro en el piso y resumen MP4"),
    (JobStage.COMPLETED, "Listo", "El dashboard del partido se abre solo"),
]
_STAGE_ORDER = {stage: i for i, (stage, _, _) in enumerate(_STEPS)}

_PROGRESS_CSS = """
<style>
.progress-grid { display:grid; grid-template-columns:minmax(0, 2fr) minmax(245px, 1fr); gap:20px; align-items:start; }
.activity-list { display:grid; gap:0; max-height:420px; overflow:auto; list-style:none; margin:0; padding:0; }
.activity-list li { padding:8px 0; border-top:1px solid var(--border); overflow-wrap:anywhere; }
.activity-list time { display:block; font-variant-numeric:tabular-nums; }
@media (max-width: 720px) { .progress-grid { grid-template-columns:minmax(0, 1fr); } }
.steps { list-style:none; margin:0; padding:0; }
.steps li { display:flex; gap:14px; }
.rail { display:flex; flex-direction:column; align-items:center; }
.node { width:30px; height:30px; border-radius:999px; display:flex; align-items:center; justify-content:center; font-size:12px; font-weight:700; flex-shrink:0; }
.n-done { background:#10b981; color:#0b1120; }
.n-now { border:3px solid var(--accent); }
.n-now::after { content:""; width:10px; height:10px; border-radius:999px; background:var(--accent); }
.n-fail { background:var(--err); color:#0b1120; }
.n-todo { border:2px solid var(--line); color:var(--muted); }
.wire { width:2px; flex-grow:1; min-height:22px; background:var(--line); }
.wire.done { background:#10b981; }
.step-txt { padding-bottom:18px; }
</style>
"""


def _failed_step_index(pct: int) -> int:
    """Infer the step a failed job was in from the pipeline's progress ranges."""
    if pct < 28:
        return 0
    if pct < 45:
        return 1
    if pct < 72:
        return 2
    return 3


def _resume_control(job: JobState) -> str:
    if not job.supports_resume:
        return '<span class="small soft">Este análisis anterior no tiene puntos de guardado.</span>'
    return (f'<button type="button" class="btn btn-primary" data-resume="{_e(job.job_id)}">'
            'Reanudar con los datos originales</button>')


def _rename_control(job: JobState) -> str:
    return (f'<button type="button" class="btn" data-rename="{_e(job.job_id)}" '
            f'data-title="{_e(job.title)}">Editar título</button>')


def _render_activity(job: JobState) -> str:
    if not job.activity:
        return '<p class="small soft" style="margin:0">Todavía no hay actividad registrada.</p>'
    entries = "".join(
        f'<li><time class="muted" datetime="{_e(entry.timestamp.isoformat())}">'
        f'{entry.timestamp:%H:%M:%S} UTC</time>{_e(entry.message)}</li>'
        for entry in reversed(job.activity)
    )
    return f'<ol class="activity-list small" aria-label="Actividad reciente">{entries}</ol>'


def _render_progress_page(job: JobState, prefix: str, csrf: str, nonce: str) -> str:
    failed = job.stage in _STOPPED_STAGES
    if failed:
        current = _failed_step_index(job.progress_pct)
    elif job.stage == JobStage.QUEUED:
        current = -1
    else:
        current = _STAGE_ORDER.get(job.stage, 0)

    items = []
    for i, (_, label, desc) in enumerate(_STEPS):
        last = i == len(_STEPS) - 1
        if i < current or (job.stage == JobStage.COMPLETED):
            node, title_style = f'<span class="node n-done">{_ICON_CHECK}</span>', ""
        elif i == current and failed:
            node, title_style = '<span class="node n-fail" aria-hidden="true">!</span>', "color:var(--err)"
        elif i == current:
            node, title_style = '<span class="node n-now" aria-hidden="true"></span>', "color:var(--accent)"
        else:
            node, title_style = f'<span class="node n-todo">{i + 1}</span>', "color:var(--soft)"
        wire = "" if last else f'<span class="wire{" done" if i < current else ""}"></span>'
        state = " · en curso" if i == current and not failed else (" · falló aquí" if i == current else "")
        items.append(
            f'<li><div class="rail">{node}{wire}</div><div class="step-txt">'
            f'<div style="font-weight:600;{title_style}">{_e(label)}{state}</div>'
            f'<div class="small muted">{_e(desc)}</div></div></li>'
        )

    players_text = ", ".join(f"#{p.number} {p.name}" for p in job.request.players)
    periods_text = ", ".join(p.label for p in job.request.periods) or "todo el video"
    stage_title = {
        JobStage.QUEUED: "En cola: empieza cuando termine el análisis actual",
        JobStage.FAILED: "El análisis se detuvo",
        JobStage.CANCELLED: "Análisis cancelado",
        JobStage.COMPLETED: "Análisis completado",
    }.get(job.stage, _STEPS[current][1] if current >= 0 else "")
    pct_color = "var(--err)" if failed else "var(--gold)"

    error_html = ""
    if failed:
        error_html = (
            f'<div class="form-error" role="alert"><strong>Error:</strong> {_e(job.error or job.message)}</div>'
            '<div style="display:flex;gap:8px;flex-wrap:wrap">'
            f'{_resume_control(job)}'
            f'<a class="btn" href="{_e(prefix)}/?from={quote(job.job_id, safe="")}">Empezar desde cero</a>'
            f'<a class="btn" href="{_e(prefix)}/">Volver al inicio</a></div>'
        )
    download_activity = ""
    if job.stage == JobStage.FAILED and job.activity:
        activity_url = f'{_e(prefix)}/web/games/{quote(job.job_id, safe="")}/activity.txt'
        download_activity = f'<a class="btn" href="{activity_url}">Descargar registro (.txt)</a>'
    live = "" if failed or job.stage == JobStage.COMPLETED else (
        '<div style="display:flex;align-items:center;gap:10px;flex-wrap:wrap">'
        '<span class="small muted" style="display:inline-flex;align-items:center;gap:8px;background:var(--card);'
        'border:1px solid var(--border);border-radius:999px;padding:6px 12px">'
        '<span class="dot" style="background:var(--accent)" aria-hidden="true"></span>Se actualiza solo cada 4 s</span>'
        '<button type="button" id="cancelBtn" class="btn btn-danger" style="padding:7px 14px;font-size:13px">Detener análisis</button>'
        '</div>'
    )

    body = f"""
<main class="wrap">
  <a href="{_e(prefix)}/" class="small" style="text-decoration:none">← Todos los partidos</a>
  <div style="display:flex;flex-wrap:wrap;align-items:flex-end;gap:12px;margin:8px 0 22px">
    <div style="flex-grow:1;min-width:0">
      <h1 class="display">{_e(job.title)}</h1>
      <p class="muted" style="margin:4px 0 0">{_e(job.request.team_name_on_scoreboard)} · {_e(players_text)} · {_e(periods_text)} ·
        iniciado <time data-rel datetime="{_e(job.created_at)}">{_e(_fmt_date(job.created_at))}</time></p>
    </div>
    {_rename_control(job)} {live}
  </div>
  <div class="progress-grid">
    <section class="panel stack" style="gap:20px;padding:24px">
      <div style="display:flex;align-items:baseline;flex-wrap:wrap;gap:6px 14px">
        <span class="display" style="font-size:64px;line-height:1;color:{pct_color}">{job.progress_pct}%</span>
        <div style="display:flex;flex-direction:column;gap:4px;min-width:0">
          <span style="font-weight:600;font-size:17px">{_e(stage_title)}</span>
          <span class="soft">{"" if failed else _e(job.message)}</span>
        </div>
      </div>
      <div class="bar" style="height:12px" role="progressbar" aria-label="Avance del análisis" aria-valuenow="{job.progress_pct}" aria-valuemin="0" aria-valuemax="100">
        <div style="width:{job.progress_pct}%;{"background:var(--err)" if failed else ""}"></div>
      </div>
      {error_html}
      <ol class="steps">{"".join(items)}</ol>
    </section>
    <aside class="stack" style="gap:16px">
      <section class="panel stack" style="gap:8px" aria-labelledby="activity-title">
        <h2 id="activity-title" style="font-size:16px">Actividad del análisis</h2>
        <p class="small muted" style="margin:0">Lo más reciente primero</p>
        {_render_activity(job)}
        {download_activity}
      </section>
      <section class="panel stack" style="gap:8px">
        <h2 style="font-size:16px">Cómo evitamos errores</h2>
        <p class="small soft" style="margin:0">Las canastas nunca se adivinan: primero se detecta cada subida real del marcador y luego se verifica con zoom 2.5× sobre el aro atacado quién soltó el balón.</p>
      </section>
      <section class="panel small soft" style="background:var(--inner);border-style:dashed">
        Desde Claude: pregunta por <code>get_job_status</code> con el ID <code>{_e(job.job_id)}</code>.
      </section>
    </aside>
  </div>
</main>"""

    script = ""
    if not failed and job.stage != JobStage.COMPLETED:
        script = (
            f"const JOB_ID = {_script_json(job.job_id)};\n"
            'document.getElementById("cancelBtn").addEventListener("click", async (e) => {\n'
            "  e.target.disabled = true;\n"
            '  e.target.textContent = "Deteniendo...";\n'
            "  try {\n"
            '    const res = await webFetch("/web/games/" + encodeURIComponent(JOB_ID) + "/cancel", {method: "POST"});\n'
            "    if (res.ok) { location.reload(); return; }\n"
            "    const data = await res.json().catch(() => ({}));\n"
            '    alert(data.detail || "No se pudo cancelar el análisis.");\n'
            "  } catch (error) {\n"
            '    alert("No hay conexión con el servidor de Basket Scout.");\n'
            "  }\n"
            "  e.target.disabled = false;\n"
            '  e.target.textContent = "Detener análisis";\n'
            "});\n"
            "setTimeout(() => location.reload(), 4000);"
        )

    return _page(f"{job.title} — Progreso", body, nav="games", head_extra=_PROGRESS_CSS,
                 script=script, prefix=prefix, csrf=csrf, nonce=nonce)


# --------------------------------------------------------------------------- dashboard

_DASH_CSS = """
<style>
.pchips { display:flex; flex-wrap:wrap; gap:8px; }
.pchip { display:inline-flex; align-items:center; gap:8px; border-radius:999px; padding:9px 16px; font-size:14px; font-weight:600;
  cursor:pointer; background:var(--border); color:var(--text); border:1px solid var(--line); flex-shrink:0; }
.pchip[aria-pressed=true] { background:var(--accent); color:#0b1120; border-color:var(--accent); }
.kpis { display:grid; grid-template-columns:repeat(auto-fit, minmax(150px, 1fr)); gap:12px; }
.kpi { background:var(--card); border:1px solid var(--border); border-radius:12px; padding:14px 16px; }
.kpi .v { font-size:34px; line-height:1.1; color:var(--gold); }
.kpi .l { font-size:12px; color:var(--muted); margin-top:2px; }
video { width:100%; aspect-ratio:16/9; border-radius:10px; background:#000; display:block; }
.tip { background:var(--inner); border:1px solid var(--border); border-radius:10px; padding:12px 14px; display:flex; gap:10px; align-items:flex-start; }
.cchips { display:flex; flex-wrap:wrap; gap:6px; }
.cchip { border-radius:999px; padding:6px 11px; font-size:12px; font-weight:600; cursor:pointer; background:transparent; color:var(--soft); border:1px solid var(--line); flex-shrink:0; }
.cchip[aria-pressed=true] { background:var(--text); color:#0b1120; border-color:var(--text); }
.plays { display:flex; flex-direction:column; gap:8px; max-height:560px; overflow-y:auto; }
.play { text-align:left; color:var(--text); cursor:pointer; border-radius:10px; padding:11px 12px; display:flex; flex-direction:column; gap:5px;
  background:var(--inner); border:1px solid var(--border); width:100%; }
.play:hover { border-color:var(--muted); }
.play[aria-current=true] { background:var(--sel); border-color:var(--accent); }
.pill { font-size:11px; font-weight:700; padding:2px 8px; border-radius:999px; }
.mobile-dl { display:none; }
.audit-wrap { max-height:420px; overflow:auto; }
.audit { width:100%; border-collapse:collapse; font-size:13px; }
.audit th { text-align:left; font-weight:600; color:var(--muted); font-size:12px; padding:6px 8px; position:sticky; top:0; background:var(--card); }
.audit td { padding:7px 8px; border-top:1px solid var(--border); vertical-align:middle; }
.audit tr.r-skip td { color:var(--muted); }
.audit tr td.r-ok { color:var(--ok); font-weight:600; } .audit tr td.r-assist { color:#c4b5fd; font-weight:600; } .audit tr td.r-warn { color:#fb923c; }
.linkbtn { background:none; border:0; padding:0; color:var(--accent); cursor:pointer; font:inherit; text-decoration:underline; }
@media (max-width: 640px) {
  .pchips, .cchips { flex-wrap:nowrap; overflow-x:auto; padding-bottom:4px; }
  .kpis { grid-template-columns:repeat(3, minmax(0,1fr)); gap:8px; }
  .kpi { padding:10px; } .kpi .v { font-size:28px; } .kpi .l { font-size:11px; }
  .plays { max-height:none; }
  .head-actions .btn-primary { display:none; }
  .mobile-dl { display:block; position:fixed; left:0; right:0; bottom:0; padding:12px 16px 20px; background:var(--head); border-top:1px solid var(--border); }
  .mobile-dl .btn { width:100%; padding:15px; font-size:15px; }
}
</style>
"""

_DASH_JS = r"""
const D = __DATA__;
const S = D.summary;
const CAT = {
  TIRO_LIBRE: ["rgba(56,189,248,.16)", "#38bdf8"],
  DOBLE: ["rgba(56,189,248,.16)", "#38bdf8"],
  TRIPLE: ["rgba(255,210,60,.16)", "#ffd23c"],
  ASISTENCIA: ["rgba(167,139,250,.18)", "#c4b5fd"],
  REBOTE: ["rgba(52,211,153,.16)", "#34d399"],
  DEFENSA: ["rgba(251,146,60,.16)", "#fb923c"],
  MEJORAR: ["rgba(248,113,113,.16)", "#fca5a5"],
};
const CAT_FILTERS = [["ALL", "Todas"], ["PTS", "Puntos"], ["ASISTENCIA", "Asistencias"], ["REBOTE", "Rebotes"], ["DEFENSA", "Defensa"], ["MEJORAR", "A mejorar"]];
const media = (f, dl) => WEB_PREFIX + "/media/" + encodeURIComponent(D.jobId) + "/" + encodeURIComponent(f) + (dl ? "?download=1" : "");
const $ = (id) => document.getElementById(id);
let selPlayer = "ALL", selCat = "ALL", currentId = null;

function catOk(p) {
  if (selCat === "ALL") return true;
  if (selCat === "PTS") return ["TIRO_LIBRE", "DOBLE", "TRIPLE"].includes(p.category);
  if (selCat === "ASISTENCIA") return p.category === selCat || p.is_assist === true || !!p.assist_number;
  return p.category === selCat;
}
function filteredPlays() {
  return S.plays.filter((p) => (selPlayer === "ALL" || p.player_numbers.includes(selPlayer)) && catOk(p));
}
function playersLabel(p) { return p.player_numbers.map((n) => "#" + n).join(" · "); }

function renderChips() {
  const chips = [["ALL", "Todos", null]].concat(S.player_stats.map((s) => [s.number, "#" + s.number + " " + s.name, D.colors[s.number] || "#ffd23c"]));
  $("playerChips").innerHTML = chips.map(([k, label, color]) =>
    `<button type="button" class="pchip" data-player="${esc(k)}" aria-pressed="${selPlayer === k}">` +
    (color ? `<span class="dot" style="width:10px;height:10px;background:${safeColor(color)}" aria-hidden="true"></span>` : "") +
    `${esc(label)}</button>`).join("");
  $("playerChips").classList.toggle("hidden", S.player_stats.length < 2);
}
function renderKpis() {
  const st = selPlayer === "ALL" ? S.player_stats : S.player_stats.filter((s) => s.number === selPlayer);
  const sum = (k) => st.reduce((a, s) => a + (s[k] || 0), 0);
  const kpis = [["Puntos directos", sum("points")], ["Asistencias verificadas", sum("assists")], ["Puntos creados", sum("points_created")],
    ["Rebotes clave", sum("rebounds")], ["Robos y tapones", sum("steals_blocks")]];
  // Same periods for every tracked player: show one player's estimate, never a sum.
  const d = st.find((s) => s.minutes_played);
  if (d) {
    const km = (m) => (m / 1000).toFixed(1).replace(".", ",");
    const range = km(d.estimated_distance_low_m) === km(d.estimated_distance_high_m)
      ? km(d.estimated_distance_m) : km(d.estimated_distance_low_m) + "–" + km(d.estimated_distance_high_m);
    kpis.push(["Distancia estimada" + (st.length > 1 ? " por jugador" : ""), range,
      `${String(d.minutes_played).replace(".", ",")} min × 112–118 m/min`, "km"]);
  }
  $("kpis").innerHTML = kpis.map(([l, v, hint, unit]) => `<div class="kpi"${hint ? ` title="${esc(hint)}"` : ""}>` +
    `<div class="v display" style="white-space:nowrap">${esc(v)}${unit ? `<span style="font-size:.5em"> ${esc(unit)}</span>` : ""}</div>` +
    `<div class="l">${esc(l)}</div>${hint ? `<div class="l" style="font-size:11px">${esc(hint)}</div>` : ""}</div>`).join("");
}
function renderCats() {
  $("catChips").innerHTML = CAT_FILTERS.map(([k, l]) => `<button type="button" class="cchip" data-cat="${k}" aria-pressed="${selCat === k}">${l}</button>`).join("");
}
function renderPlays() {
  const plays = filteredPlays();
  if (!plays.some((p) => p.play_id === currentId)) currentId = plays.length ? plays[0].play_id : null;
  $("playCount").textContent = plays.length + (plays.length === 1 ? " jugada" : " jugadas");
  $("plays").innerHTML = plays.map((p) => {
    const c = CAT[p.category] || CAT.DOBLE;
    return `<button type="button" class="play" data-play="${esc(p.play_id)}" aria-current="${p.play_id === currentId}">
      <span style="display:flex;justify-content:space-between;align-items:center;gap:8px;width:100%">
        <span class="pill" style="background:${c[0]};color:${c[1]}">${esc(p.category.replace("_", " "))}</span>
        <span class="small" style="color:var(--gold)">${esc(p.period)} · YT ${esc(p.yt_timestamp)}</span>
      </span>
      <span style="font-weight:600">${esc(p.title)}</span>
      <span class="small muted">${esc(playersLabel(p))}</span>
    </button>`;
  }).join("") || '<p class="muted" style="margin:0">No hay jugadas para este filtro.</p>';
  showCurrent(false);
}
function showCurrent(autoplay) {
  const p = S.plays.find((x) => x.play_id === currentId);
  $("emptyPlayer").classList.toggle("hidden", !!p);
  $("playerBox").classList.toggle("hidden", !p);
  if (!p) return;
  const v = $("video");
  const src = p.clip_filename ? media(p.clip_filename) : (S.master_video_filename ? media(S.master_video_filename) : "");
  if (src && v.getAttribute("src") !== src) v.setAttribute("src", src);
  if (autoplay && src) v.play().catch(() => {});
  const c = CAT[p.category] || CAT.DOBLE;
  const yt = S.youtube_id
    ? `<a class="btn" target="_blank" rel="noopener" href="https://www.youtube.com/watch?v=${encodeURIComponent(S.youtube_id)}&t=${Number(p.yt_sec)}s">▶ YouTube ${esc(p.yt_timestamp)}</a>` : "";
  const dl = p.clip_filename ? `<a class="btn" href="${esc(media(p.clip_filename, true))}">Descargar clip</a>` : "";
  $("nowPlaying").innerHTML = `
    <div style="display:flex;flex-wrap:wrap;align-items:center;gap:10px">
      <div style="flex-grow:1;min-width:0;display:flex;flex-direction:column;gap:4px">
        <span><span class="pill" style="background:${c[0]};color:${c[1]}">${esc(p.category.replace("_", " "))}</span></span>
        <strong style="font-size:16px">${esc(p.title)}</strong>
        <span class="small muted">${esc(p.period)} · YT ${esc(p.yt_timestamp)} · ${esc(playersLabel(p))}</span>
      </div>
      <div style="display:flex;gap:8px;flex-wrap:wrap">${yt}${dl}</div>
    </div>
    <div class="tip">
      <svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="#ffd23c" stroke-width="2" aria-hidden="true" style="flex-shrink:0;margin-top:2px"><path d="M9 18h6M10 22h4M12 2a7 7 0 0 0-4 12.7V16h8v-1.3A7 7 0 0 0 12 2z"></path></svg>
      <div><div class="small muted">Consejo del entrenador</div><div style="color:#e2e8f0">${esc(p.coach_tip)}</div></div>
    </div>`;
}
function renderProfiles() {
  const st = (selPlayer === "ALL" ? S.player_stats : S.player_stats.filter((s) => s.number === selPlayer))
    .filter((s) => s.summary || (s.strengths && s.strengths.length) || (s.improvements && s.improvements.length));
  const list = (items) => items && items.length
    ? `<ul style="margin:0;padding-left:18px;display:flex;flex-direction:column;gap:4px" class="soft">${items.map((t) => `<li>${esc(t)}</li>`).join("")}</ul>`
    : '<p class="small muted" style="margin:0">Sin datos.</p>';
  $("profiles").innerHTML = st.map((s) => `
    <section class="panel stack" style="flex:1 1 340px;min-width:0">
      <div style="display:flex;align-items:center;gap:10px"><span class="dot" style="width:12px;height:12px;background:${safeColor(D.colors[s.number])}"></span><h2 style="font-size:16px">#${esc(s.number)} ${esc(s.name)}</h2></div>
      ${s.summary ? `<p class="soft" style="margin:0;line-height:1.5">${esc(s.summary)}</p>` : ""}
      <div style="display:grid;grid-template-columns:repeat(auto-fit,minmax(150px,1fr));gap:14px">
        <div><div class="small" style="font-weight:700;color:var(--ok);margin-bottom:6px">FORTALEZAS</div>${list(s.strengths)}</div>
        <div><div class="small" style="font-weight:700;color:#fb923c;margin-bottom:6px">A MEJORAR</div>${list(s.improvements)}</div>
      </div>
    </section>`).join("");
}
function renderNotes() {
  const notes = (S.scoring_audit_notes || []).map((n) => String(n).replace(/aro LEFT/g, "hacia el aro izquierdo").replace(/aro RIGHT/g, "hacia el aro derecho"));
  $("notesBox").classList.toggle("hidden", !notes.length);
  $("notes").innerHTML = notes.map((n) => `<li>${esc(n)}</li>`).join("");
}
function candidateResult(c, tracked) {
  if (!c.basket_points) {
    if (!c.verified) return ["Jugada sin canasta", ""];
    return [c.origin === "MARCADOR" ? "Canasta no verificable en los cuadros" : "Sin canasta", c.origin === "MARCADOR" ? "r-warn" : ""];
  }
  const pts = c.basket_points + (c.basket_points === 1 ? " pt" : " pts");
  const ast = c.assist_number ? " · asist. #" + c.assist_number : "";
  if (!c.scorer_number) return ["Anotador no verificado (" + pts + ")" + ast,
    c.assist_number && tracked.has(c.assist_number) ? "r-assist" : "r-warn"];
  if (tracked.has(c.scorer_number)) return ["Anotó #" + c.scorer_number + " (" + pts + ")" + ast, "r-ok"];
  if (c.assist_number && tracked.has(c.assist_number))
    return ["Asistió #" + c.assist_number + " → anotó #" + c.scorer_number + " (" + pts + ")", "r-assist"];
  return ["Canasta de #" + c.scorer_number + " (" + pts + ")" + ast, ""];
}
function renderCandidates() {
  const all = S.candidate_audit || [];
  $("auditBox").classList.toggle("hidden", !all.length);
  if (!all.length) return;
  const tracked = new Set(selPlayer === "ALL" ? S.player_stats.map((s) => s.number) : [selPlayer]);
  const baskets = all.filter((c) => c.basket_points > 0);
  const n = (f) => baskets.filter(f).length;
  const scored = n((c) => tracked.has(c.scorer_number));
  const assisted = n((c) => tracked.has(c.assist_number));
  const unknown = n((c) => !c.scorer_number);
  const others = n((c) => !!c.scorer_number && !tracked.has(c.scorer_number) && !tracked.has(c.assist_number));
  const unverifiable = all.filter((c) => !c.basket_points && c.origin === "MARCADOR").length;
  const nums = [...tracked];
  const one = nums.length === 1;
  const who = one ? "#" + nums[0] : "Los jugadores seguidos";
  const plural = (k, s, p) => k + " " + (k === 1 ? s : p);
  $("auditSummary").textContent = `${plural(baskets.length, "canasta verificada del equipo", "canastas verificadas del equipo")}. ` +
    `${who} ${one ? "anotó" : "anotaron"} ${scored} y ${one ? "asistió" : "asistieron"} ${assisted}; ` +
    `${others} de compañeros` + (unknown ? `, ${unknown} sin anotador verificado` : "") + "." +
    (unverifiable ? ` ${plural(unverifiable, "subida del marcador sin canasta verificable", "subidas del marcador sin canasta verificable")}.` : "");
  $("auditRows").innerHTML = all.map((c) => {
    const [text, cls] = candidateResult(c, tracked);
    const yt = S.youtube_id
      ? `<a target="_blank" rel="noopener" href="https://www.youtube.com/watch?v=${encodeURIComponent(S.youtube_id)}&t=${Number(c.yt_sec)}s">${esc(c.yt_timestamp)}</a>`
      : esc(c.yt_timestamp);
    const clip = c.included && c.play_id
      ? `<button type="button" class="linkbtn" data-goto="${esc(c.play_id)}">Ver clip</button>` : '<span class="muted">Descartada</span>';
    const files = c.evidence_filenames || [];
    const evidence = files.length
      ? `<details><summary>Ver fotogramas (${files.length})</summary>` +
        (c.make_frame != null ? `<div class="small soft">Canasta: F${esc(c.make_frame)}</div>` : "") +
        files.map((f, i) => {
          const href = WEB_PREFIX + "/media/" + encodeURIComponent(D.jobId) + "/evidence/" + encodeURIComponent(f);
          const frames = /_F(\d+)-(\d+)\.jpg$/.exec(f);
          const label = frames ? "Fotogramas F" + frames[1] + "–F" + frames[2] : "Vista general";
          return `<div><a target="_blank" rel="noopener" href="${esc(href)}" title="${esc(f)}">${i + 1}. ${esc(label)}</a></div>`;
        }).join("") + "</details>"
      : '<span class="muted">Sin evidencia guardada</span>';
    return `<tr class="${c.included ? "" : "r-skip"}"><td>${esc(c.period)}</td><td>${yt}</td>
      <td>${c.origin === "MARCADOR" ? "Marcador" : "Jugada"}</td><td class="${cls}">${esc(text)}</td><td>${evidence}</td><td>${clip}</td></tr>`;
  }).join("");
}
function renderAll() { renderChips(); renderKpis(); renderCats(); renderPlays(); renderProfiles(); renderCandidates(); }

$("playerChips").addEventListener("click", (e) => {
  const b = e.target.closest("[data-player]");
  if (b) { selPlayer = b.dataset.player; renderAll(); }
});
$("catChips").addEventListener("click", (e) => {
  const b = e.target.closest("[data-cat]");
  if (b) { selCat = b.dataset.cat; renderCats(); renderPlays(); }
});
$("plays").addEventListener("click", (e) => {
  const b = e.target.closest("[data-play]");
  if (!b) return;
  currentId = b.dataset.play;
  document.querySelectorAll("#plays .play").forEach((x) => x.setAttribute("aria-current", String(x === b)));
  showCurrent(true);
});
$("auditRows").addEventListener("click", (e) => {
  const b = e.target.closest("[data-goto]");
  if (!b) return;
  currentId = b.dataset.goto;
  selCat = "ALL";
  if (!filteredPlays().some((p) => p.play_id === currentId)) selPlayer = "ALL";
  renderAll();
  showCurrent(true);
  $("video").scrollIntoView({behavior: "smooth", block: "center"});
});
$("copyLink").addEventListener("click", (e) => copyText(window.location.href, e.currentTarget));
renderAll();
renderNotes();
"""


def render_game_dashboard(job: JobState, *, prefix: str = "", csrf: str = "", nonce: str = "",
                          preview_path: str | None = None) -> str:
    """Render the progress page, or the interactive multi-player dashboard once completed."""
    if not job.summary:
        return _render_progress_page(job, prefix, csrf, nonce)

    summary = job.summary
    colors = {p.number: p.arrow_color for p in job.request.players}
    data = {"jobId": job.job_id, "summary": summary.model_dump(), "colors": colors}
    periods = ", ".join(summary.periods_analyzed) or "todo el video"
    source = "YouTube" if summary.youtube_id else "MP4 local"
    preview = ""
    if preview_path:
        src = _e(prefix + preview_path)
        preview = (
            '<figure class="panel stack" style="margin:0;padding:16px">'
            '<figcaption>Vista previa de los clips anotados</figcaption>'
            f'<a href="{src}"><img src="{src}" alt="Fotogramas de las jugadas anotadas" '
            'loading="lazy" width="1280" height="720" style="display:block;width:100%;height:auto"></a></figure>'
        )
    master_btn = ""
    mobile_dl = ""
    if summary.master_video_filename:
        href = f"{_e(prefix)}/media/{quote(job.job_id, safe='')}/{quote(summary.master_video_filename, safe='')}?download=1"
        master_btn = f'<a class="btn btn-primary" href="{href}">{_ICON_DOWNLOAD}Descargar resumen MP4</a>'
        mobile_dl = (
            f'<div class="mobile-dl"><a class="btn btn-primary" href="{href}">{_ICON_DOWNLOAD}'
            "Descargar resumen para WhatsApp</a></div>"
        )

    body = f"""
<main class="wrap stack" style="gap:18px">
  <div>
    <a href="{_e(prefix)}/" class="small" style="text-decoration:none">← Todos los partidos</a>
    <div style="display:flex;flex-wrap:wrap;align-items:flex-end;gap:12px;margin-top:6px">
      <div style="flex-grow:1;min-width:0">
        <h1 class="display">{_e(summary.title)}</h1>
        <p class="muted" style="margin:4px 0 0">{_e(job.request.team_name_on_scoreboard)} · Períodos {_e(periods)} · {source} ·
          analizado <time data-rel datetime="{_e(job.updated_at)}">{_e(_fmt_date(job.updated_at))}</time></p>
      </div>
      <div class="head-actions" style="display:flex;flex-wrap:wrap;gap:8px">
        {_rename_control(job)}
        <button type="button" id="copyLink" class="btn">{_ICON_LINK}Copiar link</button>
        <a class="btn" href="{_e(prefix)}/?from={quote(job.job_id, safe="")}">Reanalizar</a>
        {master_btn}
      </div>
    </div>
  </div>

  <div id="playerChips" class="pchips" role="group" aria-label="Filtrar por jugador"></div>
  <div id="kpis" class="kpis"></div>

  <div class="row" style="gap:18px">
    <section class="panel main-col stack" style="padding:16px;gap:14px">
      <div id="playerBox" class="stack" style="gap:14px">
        <video id="video" controls playsinline preload="metadata"></video>
        <div id="nowPlaying" class="stack" style="gap:12px"></div>
      </div>
      <div id="emptyPlayer" class="hidden muted" style="aspect-ratio:16/9;border-radius:10px;background:var(--inner);border:1px dashed var(--line);display:flex;align-items:center;justify-content:center">No hay clips para este filtro.</div>
    </section>
    <section class="panel side-col stack" style="padding:16px">
      <div style="display:flex;align-items:center;justify-content:space-between">
        <h2 style="font-size:16px">Jugadas verificadas</h2><span id="playCount" class="small muted"></span>
      </div>
      <div id="catChips" class="cchips" role="group" aria-label="Filtrar por tipo de jugada"></div>
      <div id="plays" class="plays"></div>
    </section>
  </div>

  <section id="auditBox" class="panel stack hidden" style="padding:16px">
    <h2 style="font-size:16px">Canastas y momentos revisados</h2>
    <p id="auditSummary" class="small soft" style="margin:0"></p>
    <div class="audit-wrap">
      <table class="audit">
        <thead><tr><th>Período</th><th>YT</th><th>Origen</th><th>Resultado</th><th>Evidencia</th><th>Clip</th></tr></thead>
        <tbody id="auditRows"></tbody>
      </table>
    </div>
  </section>

  {preview}
  <div class="row" style="gap:18px;align-items:stretch">
    <div id="profiles" class="row" style="gap:18px;flex:999 1 580px;min-width:0;align-items:stretch"></div>
    <section id="notesBox" class="panel stack side-col" style="background:var(--inner);border-style:dashed">
      <div style="display:flex;align-items:center;gap:8px">
        <svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="#38bdf8" stroke-width="2" aria-hidden="true"><path d="M12 3l8 4v5c0 5-3.5 8-8 9-4.5-1-8-4-8-9V7z"></path><path d="M9 12l2 2 4-4"></path></svg>
        <h2 style="font-size:16px">Notas de auditoría</h2>
      </div>
      <p class="small muted" style="margin:0">Solo se cuentan puntos si el zoom 2.5× muestra al jugador soltando el balón.</p>
      <ul id="notes" class="soft small" style="margin:0;padding-left:18px;display:flex;flex-direction:column;gap:6px"></ul>
    </section>
  </div>
</main>
{mobile_dl}"""

    return _page(
        f"{summary.title} — Basket Scout",
        body,
        nav="games",
        head_extra=_DASH_CSS,
        prefix=prefix, csrf=csrf, nonce=nonce,
        script=_DASH_JS.replace("__DATA__", _script_json(data)),
    )
