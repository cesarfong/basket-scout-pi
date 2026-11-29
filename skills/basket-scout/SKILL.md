---
name: basket-scout
description: Analyze youth or amateur basketball game videos from YouTube or local MP4 files to evaluate one or more players' performance (points, assists/playmaking, rebounds, defense, distance covered, and areas to improve), audit every basket frame-by-frame with 2.5x zoom so assists are never confused with points, cut individual MP4 highlight/improvement clips with burned-in coaching titles, tracking arrows, and floor rings, and generate an interactive coaching dashboard. Use when the user shares a basketball game link or video and asks how a player played.
---

# Basket Scout — Frame-Verified Basketball Player Video Analysis & Highlight Builder

This skill implements a **100% frame-verified computer-vision workflow** (OpenCV + FFmpeg + parallel HLS segment downloading) to analyze specific basketball players in a game video without suffering from the 1-FPS / low-resolution hallucinations of standard web video LLMs.

## Why This Workflow Is Required (Never Skip)

Standard web video uploads (e.g., uploading a 15-minute period directly to an LLM at 1 FPS) routinely hallucinate basketball stats from wide-angle sideline cameras:
1. **Assists vs. Points confusion:** When a player pushes the ball in transition and passes to a cutting teammate who scores 1 second later, 1-FPS models attribute the basket to the ball-handler.
2. **Half-time basket switch:** Teams switch offensive baskets at halftime (between Period 2 and Period 3). Without verifying which basket the team attacks in each period, defensive rebounds under the opponent's rim get misclassified as offensive shots.
3. **Low-contrast jersey numbers:** Light-on-light jersey numbers blur at >10 meters. Tracking the player reliably requires combining **jersey number + shoe color/model + sock height + period play intervals**.

Always follow the 6 phases below in order.

## Context & Speed Rule (Keep Main Chat Fast)

Reading 30–50+ storyboard and 2.5x zoom JPGs directly in the main conversation bloats the context window and slows down every subsequent turn.
- **Delegate bulk visual inspection to a subagent:** Invoke a `research` (or `self`) subagent (or parallel subagents, e.g. one per period) to read the Phase 3 storyboards (`storyboards/*.jpg`) and Phase 4 zoomed basket grids (`scoring_plays/*.jpg`) and return **only structured text/JSON** (offensive basket direction, scoreboard timestamps, scorer/assister identification, and exact play timestamps/coordinates).
- Keep the main conversation clean with only scripts, structured play logs, `preview_clips_annotated.jpg` (1 single preview image), and the final dashboard (or use the `basket-scout-pi` MCP + FastAPI server).

---

## Phase 1: Collect Player Profile & Playing Intervals

Before running scripts, confirm:
1. **Video source:** YouTube URL (or local `.mp4` path).
2. **Player identity (Single-Player or Multi-Player Roster):**
   - Example profile: **Club Atlético Norte**, blue uniform with white numbers, **Jersey `#10`**, **Small Forward (`Alero`)**, wearing **white basketball sneakers** and white mid-calf socks.
   - **Multi-Player Mode:** Maintain a `players` roster list where each player has `{name, number, team, position, uniform, shoes, socks, arrow_color, periods_played}`.
   - Audit all tracked players simultaneously from the same zoomed basket sheets, and render either per-player reels or a combined multi-player reel with color-coded tracking arrows + floor rings.
3. **Periods / time ranges played:** If the user provides timestamp ranges when the players are on the court, download **only those ranges**.

---

## Phase 2: Fast Parallel HLS Segment Download (Bypass YouTube Throttling)

YouTube throttles single-stream progressive/DASH downloads (`format 136`/`137`) after ~20 MB. Always download using the **MPEG-TS HLS manifest (`format 232` for 720p video + `format 234-1` for audio)** with a 24-thread `ThreadPoolExecutor`, binary-concatenating `.ts` segments and remuxing with `ffmpeg -c copy`.
- Reference script: `skills/basket-scout/scripts/pipeline_template.py` (or `app/pipeline.py` in `basket-scout-pi`).

---

## Phase 3: 3-Second Storyboard Contact Sheets & Basket Direction Check

Run an OpenCV pass sampling 1 frame every `3.0` seconds across each period MP4 and assembling `4x5` contact sheets (`1920x1350` JPGs) labeled with both **YouTube timestamp (`YT MM:SS`)** and **period file offset (`+MM:SS`)**.

Delegate reading the contact sheets (`storyboards/*.jpg`) to a subagent (e.g., one per period) to log without loading the images into the main chat:
1. **Offensive basket direction per period:** Which rim (`LEFT` or `RIGHT`) the team attacks in the 1st half vs. 2nd half/OT.
2. **Every scoreboard increment for the team:** Exact YouTube second (`yt_sec`) whenever the scoreboard ticks up by `+1`, `+2`, or `+3`.

---

## Phase 4: 2.5x Zoom Frame-by-Frame Basket Audit

For **every** scoreboard increment while the tracked players are on the court:
1. Extract a `9-frame` overview covering `8 seconds` leading up to the scoreboard change to locate the play, then inspect consecutive frames at the source frame rate around the pass, shot release, and basket; expand the window if the scoring action is not visible.
2. Crop tightly (`2.5x` zoom) onto the **offensive half-court and rim** (`LEFT` or `RIGHT`).
3. **Delegate visual inspection to a subagent** to verify only what the footage supports, marking the attribution **unverified** if the decisive action or player identity remains unclear:
   - Who shot the ball (check shoe color, sock height, and jersey number).
   - Who drove, drew defenders, or delivered the assist / entry pass.
   - Where each tracked player was positioned.

Never guess or attribute a basket unless the zoomed frames show that player releasing the shot that goes in.

---

## Phase 5: Cut & Annotate MP4 Clips (Titles + Player Arrow + Floor Ring)

Using `FFmpeg` and `OpenCV + Pillow`:
1. Cut key plays (`10–15 clips`, 12–18 seconds each) covering baskets, assists, key rebounds/defense, and 2–3 constructive areas to improve (`MEJORAR`).
2. Burn non-overlapping TV-style coaching banners, pulsing downward `#XX` arrows, and glowing floor ellipses around the player(s)' sneakers.
3. Render a single 4-panel preview JPG (`preview_clips_annotated.jpg`) to verify alignment, and concatenate all clips into `Resumen_Anotado.mp4`.

---

## Phase 6: Interactive Coaching Dashboard (`FastAPI` or `generative_ui`)

Serve the interactive dashboard with Player Selector (`Todos`, `#10`, etc.), KPI strip, frame-by-frame audit, YouTube timestamp jump buttons, and HTML5 MP4 playback/download.
