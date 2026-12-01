---
name: basket-scout
description: Use Basket Scout MCP first to analyze a basketball game, check progress, or discuss a player's results and clips. If the code fails, complete the missing work manually from available footage or verified results.
---

# Basket Scout

Use the app first. While it is working, the assistant submits the game and explains the result; it does not run a parallel analysis. If a technical failure prevents the app from delivering the requested result, switch to **manual recovery** for the unfinished part.

## Choose the operation

- **Existing analysis:** Use the `job_id` already in the conversation. If the user refers to a previous game without an ID, use `list_games` to find it; clarify the match if needed. Do not start another analysis to answer a follow-up.
- **New analysis:** Collect the YouTube URL or a server-accessible MP4 under `LOCAL_MEDIA_DIR`, the scoreboard team label and the tracked players' names and jersey numbers. Pass along known uniform, shoes and socks, and any supplied period ranges (`label`, `start_sec`, `end_sec`). Ask only for missing identifying details; do not substitute the demo player. Submit once with `analyze_game` and retain the returned `job_id`. Leave `refresh_cache` off unless the user requests a fresh download.
- **Progress or results:** Use `get_job_status` for progress. Use its `summary` if present; for the results of a finished job, `get_game_summary` returns the same summary. If still running, report the current stage rather than polling in a loop.

## If something fails

- If a **read** times out or the connection drops, retry that read once. If `analyze_game` times out, do **not** retry the submission: it may already be queued. Check `get_job_status` if you have the ID; otherwise use `list_games` and confirm any ambiguous match with the user.
- If the service explicitly **rejects the input**, identify the field from the error and correct it using facts already supplied, or ask for the missing value. Once corrected, submit once. If access is denied or the queue is full, explain what needs to change rather than repeating the call.
- If a job **fails after it starts**, read the status and note which output is missing. If the job cannot finish, proceed with manual recovery rather than just reporting the error or submitting a duplicate job. An unavailable service before submission also qualifies. A pending job, an uncertain submission, denied access or a user cancellation does not.

## Manual recovery

1. Reuse any available verified results or clips. Work only on the requested part that failed, using footage the user is authorized to share and tools available in the session. If a required input is missing, ask for that specific video, interval or summary; do not assume a server-local path is accessible.
2. **If the visual audit failed:** review the requested periods, note timestamps and use the scoreboard or a contact sheet only to locate plays. Inspect consecutive source frames around the pass, release and made basket. Identify the shooter and passer independently using the roster and visible uniform details. Record the time, player, action and evidence; leave unclear roles unverified. Count each verified play once, and report only the periods actually reviewed.
3. **If only a media export failed:** use the verified play timestamps to produce the missing clip, reel or preview without redoing the scoring. Check that the output opens and that any player marker follows the intended player. If export is unavailable, give the usable timestamps rather than a nonexistent file link.
4. Label the result **manual** (or **partial manual**), distinguish it from the app's outputs, and state what remains unresolved. Do not overwrite the job, mark it complete in MCP, or launch a replacement without the user's confirmation.

## Explain the result

For a successful analysis, use the returned `player_stats`, `plays` and `scoring_audit_notes` without re-auditing the video. A player's presence in a clip does not mean they scored or assisted. In either mode, distinguish estimates from measurements.

Use the service's own `dashboard_url`, `preview_url` and `clip_url` when available. Share manual artifacts separately and only if actually produced.
