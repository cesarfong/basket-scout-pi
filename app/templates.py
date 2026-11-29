"""HTML templates for the FastAPI web dashboard and HTML5 video player."""

from __future__ import annotations

import html
import json

from app.models import JobStage, JobState


def render_home_page(jobs: list[JobState], public_base_url: str) -> str:
    """Render the home page with job submission form and live job list."""
    rows = []
    for j in jobs:
        badge_color = {
            JobStage.COMPLETED: "#10b981",
            JobStage.FAILED: "#ef4444",
            JobStage.QUEUED: "#94a3b8",
        }.get(j.stage, "#38bdf8")
        players_text = ", ".join(
            f"#{p.number} {p.name}" for p in j.request.players
        )
        team_label = html.escape(j.request.team_name_on_scoreboard)
        rows.append(
            f"""
            <a href="/games/{html.escape(j.job_id)}" class="job-card">
              <div class="job-top">
                <strong>{html.escape(j.title)}</strong>
                <span class="badge" style="background:{badge_color}22;color:{badge_color};border:1px solid {badge_color}55;">
                  {html.escape(j.stage.value.upper())} · {j.progress_pct}%
                </span>
              </div>
              <div class="job-players">🏀 Club: <strong>{team_label}</strong> · Jugadores: <strong>{html.escape(players_text)}</strong></div>
              <div class="job-msg">{html.escape(j.message)}</div>
              <div class="job-meta">ID: {html.escape(j.job_id)} · {html.escape(j.source[:75])}</div>
            </a>
            """
        )

    jobs_html = "\n".join(rows) if rows else '<p class="muted">Aún no hay partidos analizados. Envía el primero arriba o desde tu LLM por MCP.</p>'

    return f"""<!DOCTYPE html>
<html lang="es">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>Basket Scout — Panel Multi-Jugador</title>
  <style>
    :root {{ color-scheme: dark; --bg:#0b1120; --card:#111a2e; --border:#1e293b; --text:#f1f5f9; --muted:#94a3b8; --accent:#38bdf8; --gold:#ffd23c; }}
    * {{ box-sizing: border-box; }}
    body {{ margin:0; font-family: system-ui, -apple-system, sans-serif; background:var(--bg); color:var(--text); }}
    .wrap {{ max-width: 980px; margin: 0 auto; padding: 24px 16px 48px; }}
    h1 {{ margin:0 0 6px; font-size: 26px; }}
    .sub {{ color: var(--muted); margin-bottom: 20px; font-size: 14px; }}
    .panel {{ background:var(--card); border:1px solid var(--border); border-radius:14px; padding:18px; margin-bottom:20px; }}
    label {{ display:block; font-size:13px; color:var(--muted); margin:10px 0 4px; }}
    input, textarea {{ width:100%; background:#0f172a; color:var(--text); border:1px solid #334155; border-radius:8px; padding:10px 12px; font-size:14px; }}
    button {{ margin-top:14px; background:var(--accent); color:#0b1120; font-weight:700; border:none; border-radius:8px; padding:10px 18px; cursor:pointer; font-size:14px; }}
    button:hover {{ filter: brightness(1.08); }}
    .job-card {{ display:block; text-decoration:none; color:inherit; background:#0f172a; border:1px solid var(--border); border-radius:10px; padding:14px; margin-top:10px; }}
    .job-card:hover {{ border-color: var(--accent); }}
    .job-top {{ display:flex; justify-content:space-between; align-items:center; gap:12px; }}
    .badge {{ font-size:11px; font-weight:700; padding:3px 9px; border-radius:999px; }}
    .job-msg {{ font-size:13px; color:#cbd5e1; margin-top:6px; }}
    .job-players {{ font-size:13px; color:var(--accent); margin-top:6px; }}
    .job-meta {{ font-size:12px; color:var(--muted); margin-top:4px; }}
    .muted {{ color: var(--muted); font-size: 14px; }}
    code {{ background:#0f172a; padding:2px 6px; border-radius:5px; color:var(--gold); }}
  </style>
</head>
<body>
  <div class="wrap">
    <h1>🏀 Basket Scout</h1>
    <div class="sub">Servidor agnóstico (Windows / Raspberry Pi 5) · MCP endpoint: <code>{html.escape(public_base_url)}/mcp</code></div>

    <div class="panel">
      <h2 style="margin:0 0 8px;font-size:18px;">Nuevo análisis de partido</h2>
      <form id="newGameForm">
        <label>URL de YouTube o ruta local del MP4</label>
        <input name="source" required placeholder="https://www.youtube.com/watch?v=..." />
        <label>Título del partido</label>
        <input name="title" value="Club Atlético Norte — Análisis" />
        <label>Sigla/Nombre del club en el marcador</label>
        <input name="team_name_on_scoreboard" value="NORTE" />
        <label>Jugadores (JSON)</label>
        <textarea name="players" rows="3">[{{"name":"Jugador Demo","number":"10","team":"Club Atlético Norte","position":"Alero","shoes":"Zapatillas blancas de básquet","arrow_color":"#FFD23C"}}]</textarea>
        <label>Períodos opcionales (JSON `[{{"label":"P2","start_sec":609,"end_sec":1106}}]` o vacío para todo)</label>
        <input name="periods" placeholder="[]" value="[]" />
        <button type="submit">Iniciar análisis</button>
      </form>
    </div>

    <div class="panel">
      <h2 style="margin:0 0 8px;font-size:18px;">Partidos y ejecuciones</h2>
      {jobs_html}
    </div>
  </div>
  <script>
    document.getElementById("newGameForm").addEventListener("submit", async (e) => {{
      e.preventDefault();
      const fd = new FormData(e.target);
      const payload = {{
        source: fd.get("source"),
        title: fd.get("title"),
        team_name_on_scoreboard: fd.get("team_name_on_scoreboard") || "NORTE",
        players: JSON.parse(fd.get("players") || "[]"),
        periods: JSON.parse(fd.get("periods") || "[]")
      }};
      const res = await fetch("/api/games", {{
        method: "POST",
        headers: {{ "Content-Type": "application/json" }},
        body: JSON.stringify(payload)
      }});
      const data = await res.json();
      if (data.job_id) window.location.href = "/games/" + data.job_id;
    }});
  </script>
</body>
</html>"""


def render_game_dashboard(job: JobState) -> str:
    """Render the interactive multi-player dashboard + HTML5 MP4 clip player."""
    if not job.summary:
        refresh_js = (
            "<script>setTimeout(() => location.reload(), 4000);</script>"
            if job.stage not in {JobStage.COMPLETED, JobStage.FAILED}
            else ""
        )
        err_html = (
            f'<div style="color:#f87171;margin-top:10px;">{html.escape(job.error)}</div>'
            if job.error
            else ""
        )
        return f"""<!DOCTYPE html>
<html lang="es"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>{html.escape(job.title)}</title>
<style>body{{background:#0b1120;color:#f1f5f9;font-family:system-ui,sans-serif;padding:32px;}}.box{{max-width:720px;margin:0 auto;background:#111a2e;border:1px solid #1e293b;border-radius:14px;padding:24px;}}.bar{{height:12px;background:#0f172a;border-radius:999px;overflow:hidden;margin:14px 0;}}.fill{{height:100%;background:#38bdf8;width:{job.progress_pct}%;}}</style>
</head><body><div class="box">
<a href="/" style="color:#38bdf8;text-decoration:none;font-size:13px;">← Volver al inicio</a>
<h1>{html.escape(job.title)}</h1>
<p>Estado: <strong>{html.escape(job.stage.value.upper())} ({job.progress_pct}%)</strong></p>
<div class="bar"><div class="fill"></div></div>
<p style="color:#cbd5e1;">{html.escape(job.message)}</p>
{err_html}
</div>{refresh_js}</body></html>"""

    summary_json = json.dumps(job.summary.model_dump(), ensure_ascii=False)
    return f"""<!DOCTYPE html>
<html lang="es">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>{html.escape(job.summary.title)} — Basket Scout</title>
  <style>
    :root {{ color-scheme: dark; --bg:#0b1120; --card:#111a2e; --border:#1e293b; --text:#f1f5f9; --muted:#94a3b8; --accent:#38bdf8; --gold:#ffd23c; }}
    * {{ box-sizing: border-box; }}
    body {{ margin:0; font-family: system-ui, -apple-system, sans-serif; background:var(--bg); color:var(--text); }}
    .wrap {{ max-width: 1120px; margin: 0 auto; padding: 20px 16px 48px; }}
    .top {{ display:flex; flex-wrap:wrap; justify-content:space-between; align-items:center; gap:12px; margin-bottom:16px; }}
    .btn {{ display:inline-block; background:#1e293b; color:var(--text); padding:8px 14px; border-radius:8px; text-decoration:none; font-size:13px; border:1px solid #334155; cursor:pointer; }}
    .btn-primary {{ background:var(--accent); color:#0b1120; font-weight:700; border-color:var(--accent); }}
    .kpis {{ display:grid; grid-template-columns: repeat(auto-fit, minmax(160px, 1fr)); gap:12px; margin-bottom:18px; }}
    .kpi {{ background:var(--card); border:1px solid var(--border); border-radius:12px; padding:14px; }}
    .kpi .v {{ font-size:26px; font-weight:800; color:var(--gold); }}
    .kpi .l {{ font-size:12px; color:var(--muted); margin-top:4px; }}
    .grid {{ display:grid; grid-template-columns: 1.35fr 1fr; gap:16px; }}
    @media (max-width: 860px) {{ .grid {{ grid-template-columns: 1fr; }} }}
    .panel {{ background:var(--card); border:1px solid var(--border); border-radius:14px; padding:16px; }}
    video {{ width:100%; border-radius:10px; background:#000; }}
    .play-item {{ padding:10px 12px; border:1px solid var(--border); border-radius:10px; margin-top:8px; cursor:pointer; background:#0f172a; }}
    .play-item:hover, .play-item.active {{ border-color: var(--accent); }}
    .pill {{ font-size:11px; font-weight:700; padding:2px 8px; border-radius:999px; background:#38bdf822; color:var(--accent); }}
    .filters {{ display:flex; flex-wrap:wrap; gap:8px; margin-bottom:12px; }}
  </style>
</head>
<body>
  <div class="wrap">
    <div class="top">
      <div>
        <a href="/" style="color:var(--accent);text-decoration:none;font-size:13px;">← Todos los partidos</a>
        <h1 style="margin:4px 0 0;font-size:22px;">{html.escape(job.summary.title)}</h1>
      </div>
      <div id="masterBtnWrap"></div>
    </div>

    <div class="filters" id="playerSelector"></div>
    <div class="kpis" id="kpiStrip"></div>

    <div class="grid">
      <div class="panel">
        <video id="player" controls playsinline></video>
        <div id="nowPlaying" style="margin-top:10px;"></div>
      </div>
      <div class="panel">
        <h3 style="margin:0 0 8px;">Jugadas verificadas</h3>
        <div id="playsList"></div>
      </div>
    </div>
  </div>

  <script>
    const JOB_ID = {json.dumps(job.job_id)};
    const SUMMARY = {summary_json};
    let selectedPlayer = "ALL";

    const masterWrap = document.getElementById("masterBtnWrap");
    if (SUMMARY.master_video_filename) {{
      const u = `/media/${{JOB_ID}}/${{SUMMARY.master_video_filename}}`;
      masterWrap.innerHTML = `<a class="btn btn-primary" href="${{u}}?download=1">⬇ Descargar Resumen MP4</a>`;
    }}

    function renderPlayers() {{
      const el = document.getElementById("playerSelector");
      const btns = [`<button class="btn ${{selectedPlayer==='ALL'?'btn-primary':''}}" onclick="selectPlayer('ALL')">Todos</button>`];
      for (const st of SUMMARY.player_stats) {{
        btns.push(`<button class="btn ${{selectedPlayer===st.number?'btn-primary':''}}" onclick="selectPlayer('${{st.number}}')">#${{st.number}} ${{st.name}}</button>`);
      }}
      el.innerHTML = btns.join("");
    }}

    function renderKpis() {{
      const stats = selectedPlayer === "ALL"
        ? SUMMARY.player_stats
        : SUMMARY.player_stats.filter(s => s.number === selectedPlayer);
      const pts = stats.reduce((a, s) => a + s.points, 0);
      const ast = stats.reduce((a, s) => a + s.assists, 0);
      const reb = stats.reduce((a, s) => a + s.rebounds, 0);
      const dist = stats.reduce((a, s) => a + s.estimated_distance_m, 0);
      document.getElementById("kpiStrip").innerHTML = `
        <div class="kpi"><div class="v">${{pts}}</div><div class="l">Puntos directos</div></div>
        <div class="kpi"><div class="v">${{ast}}</div><div class="l">Asistencias verificadas</div></div>
        <div class="kpi"><div class="v">${{reb}}</div><div class="l">Rebotes clave</div></div>
        <div class="kpi"><div class="v">~${{(dist/1000).toFixed(1)}} km</div><div class="l">Distancia estimada</div></div>
      `;
    }}

    function playClip(play) {{
      const video = document.getElementById("player");
      const url = play.clip_filename
        ? `/media/${{JOB_ID}}/${{play.clip_filename}}`
        : (SUMMARY.master_video_filename ? `/media/${{JOB_ID}}/${{SUMMARY.master_video_filename}}` : "");
      if (url) {{
        video.src = url;
        video.play().catch(() => {{}});
      }}
      const ytBtn = SUMMARY.youtube_id
        ? `<a class="btn" target="_blank" href="https://www.youtube.com/watch?v=${{SUMMARY.youtube_id}}&t=${{play.yt_sec}}s">▶ YouTube ${{play.yt_timestamp}}</a>`
        : "";
      const dlBtn = play.clip_filename
        ? `<a class="btn" href="/media/${{JOB_ID}}/${{play.clip_filename}}?download=1">⬇ Descargar clip</a>`
        : "";
      document.getElementById("nowPlaying").innerHTML = `
        <div style="display:flex;justify-content:space-between;align-items:center;gap:8px;flex-wrap:wrap;">
          <strong>${{play.title}}</strong>
          <div style="display:flex;gap:8px;">${{ytBtn}} ${{dlBtn}}</div>
        </div>
        <p style="color:#cbd5e1;font-size:14px;margin:8px 0 0;">Entrenador: ${{play.coach_tip}}</p>
      `;
    }}

    function renderPlays() {{
      const plays = selectedPlayer === "ALL"
        ? SUMMARY.plays
        : SUMMARY.plays.filter(p => p.player_numbers.includes(selectedPlayer));
      const list = document.getElementById("playsList");
      list.innerHTML = plays.map((p, idx) => `
        <div class="play-item" onclick='playClip(${{JSON.stringify(p)}})'>
          <div style="display:flex;justify-content:space-between;align-items:center;">
            <span class="pill">${{p.category}}</span>
            <span style="font-size:12px;color:#ffd23c;">${{p.period}} · YT ${{p.yt_timestamp}}</span>
          </div>
          <div style="font-weight:600;margin-top:6px;">${{p.title}}</div>
          <div style="font-size:12px;color:#94a3b8;margin-top:3px;">${{p.coach_tip}}</div>
        </div>
      `).join("") || '<p style="color:#94a3b8;">No hay clips para este filtro.</p>';
      if (plays.length > 0) playClip(plays[0]);
    }}

    function selectPlayer(num) {{
      selectedPlayer = num;
      renderPlayers();
      renderKpis();
      renderPlays();
    }}

    selectPlayer("ALL");
  </script>
</body>
</html>"""
