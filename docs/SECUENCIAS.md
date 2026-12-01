# Diagramas de secuencia — Basket Scout Pi

Estos diagramas describen los flujos tal como están implementados en `app/`. Están escritos en [Mermaid](https://mermaid.js.org/), así que GitHub los muestra directamente.

| # | Flujo | Módulos principales |
|---|---|---|
| 1 | [Arranque del servidor](#1-arranque-del-servidor) | `main.py`, `config.py`, `auth.py`, `web.py` |
| 2 | [Encolar un análisis por MCP](#2-encolar-un-análisis-por-mcp-analyze_game) | `auth.py`, `mcp_server.py`, `jobs.py` |
| 3 | [Acceso web y envío desde el navegador](#3-acceso-web-y-envío-desde-el-navegador) | `web.py`, `operations.py` |
| 4 | [Ejecución del trabajo en segundo plano](#4-ejecución-del-trabajo-en-segundo-plano) | `jobs.py`, `pipeline.py` |
| 5 | [Fase 2: preparar los videos por período](#5-fase-2-preparar-los-videos-por-período) | `pipeline.prepare_period_videos` |
| 6 | [Fases 3 y 4: storyboards, escaneo y auditoría](#6-fases-3-y-4-storyboards-escaneo-y-auditoría) | `pipeline.build_storyboards`, `_audit_with_gemini` |
| 7 | [Fase 5: render de clips anotados](#7-fase-5-render-de-clips-anotados) | `pipeline.render_annotated_clips` |
| 8 | [Consulta de progreso y resumen](#8-consulta-de-progreso-y-resumen) | `mcp_server.py`, `web.py` |
| 9 | [Cancelar y borrar un análisis](#9-cancelar-y-borrar-un-análisis) | `operations.py`, `jobs.py`, `pipeline._ffmpeg` |
| 10 | [Gestión de credenciales (CLI)](#10-gestión-de-credenciales-cli) | `auth.main` |

---

## 1. Arranque del servidor

`python -m app.main` construye una sola aplicación FastAPI con tres superficies: la API REST en `/api`, la web (middleware `WebBoundary`) y MCP en `/mcp`.

```mermaid
sequenceDiagram
    autonumber
    actor Op as Operador
    participant Main as main.run()
    participant Cfg as Settings.from_env()
    participant Cred as Credentials
    participant JM as JobManager
    participant MCP as create_mcp_server()
    participant Web as register_web()
    participant UV as uvicorn

    Op->>Main: python -m app.main
    Main->>Cfg: carga .env y variables
    Cfg->>Cfg: valida PUBLIC_BASE_URL / WEB_BASE_URL<br/>resuelve ffmpeg (sistema o imageio-ffmpeg)
    Cfg-->>Main: Settings
    Main->>Main: create_app(settings)
    Main->>Cred: Credentials(credentials_file)
    alt registro ausente, con permisos de grupo/otros o sin tabla
        Cred-->>Main: RuntimeError (la app no arranca)
    else registro válido
        Cred-->>Main: ok
    end
    Main->>JM: JobManager(settings)
    JM->>JM: crea DATA_DIR/jobs y ThreadPoolExecutor(max_workers=1)
    Main->>MCP: create_mcp_server(manager)
    MCP-->>Main: MCPServer con tools analyze_game, get_job_status,<br/>get_game_summary, list_games
    Main->>Main: monta /api = BearerAuth(api REST)
    Main->>Web: register_web(app, cfg, manager, auth)
    Web->>Web: valida WEB_BASE_URL (HTTPS, prefijo seguro)<br/>añade middleware WebBoundary
    Main->>Main: monta / = BearerAuth(app MCP en /mcp)
    Main->>UV: uvicorn.run(app, HOST, PORT)
    UV->>MCP: lifespan: session_manager.run()
```

---

## 2. Encolar un análisis por MCP (`analyze_game`)

Un cliente MCP (Claude Desktop, gateway, etc.) llama a la tool con un token Bearer. El trabajo queda en disco y se procesa en el hilo único del `JobManager`; la respuesta vuelve de inmediato.

```mermaid
sequenceDiagram
    autonumber
    actor C as Cliente MCP
    participant WB as WebBoundary
    participant BA as BearerAuth
    participant Cred as Credentials (SQLite)
    participant T as MCP tool analyze_game
    participant JM as JobManager
    participant Val as pipeline.validate_request_source
    participant FS as DATA_DIR/jobs/<id>/status.json
    participant Ex as ThreadPoolExecutor (1 hilo)

    C->>WB: POST /mcp (Authorization: Bearer ...)
    WB->>WB: ruta no web → pasa al siguiente ASGI
    WB->>BA: request
    BA->>Cred: verify(secreto, "bearer")
    alt token ausente o inválido
        BA-->>C: 401 Bearer token requerido
    else válido
        Cred-->>BA: Principal(id, scopes, generation)
        BA->>BA: current_principal.set(principal)
        BA->>T: analyze_game(source, title, players, periods, ...)
        T->>T: require_scope("analyze")
        opt sin permiso
            T-->>C: ToolError "Se requiere el permiso: analyze"
        end
        T->>T: valida PlayerProfile / PeriodRange<br/>(sin players → jugador de ejemplo)
        T->>JM: submit(AnalyzeGameRequest)
        JM->>JM: job_id = uuid4()[:10]
        JM->>Val: validar etiquetas de período y fuente
        alt URL de YouTube
            Val-->>JM: https://www.youtube.com/watch?v=ID canónica
        else MP4 dentro de LOCAL_MEDIA_DIR
            Val-->>JM: Path resuelto
        else otra fuente
            Val-->>JM: JobSourceError
            JM-->>T: JobSourceError
            T-->>C: ToolError "Fuente de vídeo no permitida"
        end
        JM->>JM: lock: ¿1 activo + 2 en espera?
        alt cola llena
            JM-->>T: JobCapacityError
            T-->>C: ToolError "Capacidad de análisis agotada"
        else hay hueco
            JM->>FS: save_job(state QUEUED) (escritura atómica .tmp → replace)
            JM->>JM: _pending.append(job_id, request)
            opt no hay drenado programado
                JM->>Ex: submit(_drain)
            end
            JM-->>T: JobState
            T-->>C: {job_id, stage, message, dashboard_url?, api_status_url}
        end
        BA->>BA: current_principal.reset()
    end
```

La API REST (`POST /api/games`) sigue el mismo camino: `BearerAuth` → dependencia `permission("analyze")` → `operations.submit_game`, que traduce `JobCapacityError` a **429** y `JobSourceError` a **422**.

---

## 3. Acceso web y envío desde el navegador

La web solo existe si `WEB_BASE_URL` está configurada. `WebBoundary` comprueba host, origen, sesión, permiso y CSRF antes de entregar la petición a la sub-app `site`.

```mermaid
sequenceDiagram
    autonumber
    actor U as Entrenador (navegador)
    participant WB as WebBoundary
    participant S as site (FastAPI web)
    participant Cred as Credentials
    participant Ops as operations.submit_game
    participant JM as JobManager

    U->>WB: GET /games/abc (sin cookie)
    WB->>WB: quita prefijo, ¿host == WEB_BASE_URL?
    WB-->>U: 303 → /login?next=/games/abc

    U->>WB: GET /login
    WB->>S: login_page
    S-->>U: formulario + cookie __Host-scout-login (CSRF, 10 min)

    U->>WB: POST /login (secret, csrf, next)
    WB->>WB: ¿Origin permitido?
    WB->>S: login
    S->>S: CSRF del formulario == cookie
    S->>S: límite: 10 fallos por IP en 5 min
    S->>Cred: verify(secret, "web")
    alt llave inválida
        S-->>U: 401 Credencial no válida (se registra intento)
    else llave válida
        S->>S: crea _Session(principal, csrf, expira en 8 h)
        S-->>U: 303 → next + cookie __Host-scout-session
    end

    U->>WB: GET / (con sesión)
    WB->>Cred: current(principal) ¿generación vigente?
    WB->>WB: permiso "read" en scopes
    WB->>S: home
    S->>JM: list_jobs()
    S-->>U: HTML (CSP con nonce, no-store)

    U->>WB: POST /web/games (JSON, X-CSRF-Token)
    WB->>WB: Origin ok, sesión vigente,<br/>permiso "analyze", CSRF de sesión
    WB->>S: submit(AnalyzeGameRequest)
    S->>Ops: submit_game(manager, req)
    Ops->>JM: submit(req) (ver diagrama 2)
    JM-->>Ops: JobState
    Ops-->>S: {job_id, stage, dashboard_url}
    S-->>U: 200 JSON
    U->>U: location → /games/<job_id>
```

---

## 4. Ejecución del trabajo en segundo plano

El hilo único del executor drena la cola. `run_full_pipeline` encadena las fases y avisa el avance con `on_progress`, que además es el punto donde se detecta una cancelación.

```mermaid
sequenceDiagram
    autonumber
    participant Ex as Hilo "scout"
    participant JM as JobManager
    participant FS as status.json
    participant P as run_full_pipeline
    participant D as prepare_period_videos
    participant SB as build_storyboards
    participant A as _audit_with_gemini
    participant R as render_annotated_clips

    Ex->>JM: _drain()
    loop mientras _pending no esté vacía
        JM->>JM: popleft() → _active = job_id
        JM->>JM: _run_job(job_id, request)
        JM->>P: run_full_pipeline(job_id, request, settings, on_progress)<br/>dentro de cancellation_scope(check_cancelled)
        P->>D: Fase 2: descarga / recorte
        D--)JM: on_progress(DOWNLOADING, 8–25 %)
        JM->>JM: lock + check_cancelled()
        JM->>FS: guarda stage / progress_pct / message
        Note over JM,FS: Igual en cada on_progress siguiente.<br/>Si se pidió cancelar, lanza JobCancelled.
        D-->>P: period_videos [{label, path, yt_offset}]
        P->>SB: Fase 3: storyboards
        SB--)JM: on_progress(STORYBOARDS, 28–42 %)
        SB-->>P: {label: [hojas .jpg]}
        P->>A: Fases 3b y 4: escaneo + auditoría
        A--)JM: on_progress(AUDITING, 45–71 %)
        A-->>P: plays, stats, notes
        P->>R: Fase 5: clips anotados + Resumen_Anotado.mp4
        R--)JM: on_progress(RENDERING, 72–97 %)
        R-->>P: master_name | None
        P-->>JM: GameSummary

        alt terminó bien
            JM->>FS: COMPLETED, 100 %, summary
        else JobCancelled
            JM->>JM: nada (cancel() ya guardó CANCELLED)
        else otra excepción
            JM->>FS: FAILED, error, "Error: ..."
        end
        JM->>JM: _active = None, _stop.clear()
    end
    JM->>JM: _scheduled = False
```

---

## 5. Fase 2: preparar los videos por período

```mermaid
sequenceDiagram
    autonumber
    participant D as prepare_period_videos
    participant FF as ffmpeg (_ffmpeg)
    participant Cache as DATA_DIR/cache/youtube/<id>
    participant YT as yt_dlp
    participant CDN as *.googlevideo.com (_cdn_get)

    D->>D: validate_request_source()
    alt fuente = MP4 local
        D->>D: _copy_input() → input.mp4<br/>(verifica que el fd abierto es el archivo autorizado)
        loop por período
            D->>FF: -ss/-to, -c copy → downloads/<label>.mp4
        end
        D->>D: borra input.mp4
        D-->>D: outputs con yt_offset = start_sec
    else fuente = YouTube
        opt refresh_cache
            D->>Cache: borra .mp4 / .json de esos períodos
        end
        D->>Cache: _read_cached_offset() por período<br/>(tamaño mayor a 1 MB y políticas de audio/video vigentes)
        alt todos los períodos en caché
            D-->>D: reutiliza (sin tocar YouTube), 25 %
        else falta alguno
            D->>YT: extract_info(url, download=False)
            YT-->>D: formatos
            D->>D: _pick_hls_video (1080p, si no 720p)<br/>_pick_original_hls_audio (no doblado)
            D->>CDN: parse_m3u8(video) y parse_m3u8(audio)
            loop por período sin caché
                D->>CDN: _download_segments: 24 descargas en paralelo<br/>(solo hosts googlevideo.com, HTTPS)
                CDN-->>D: segmentos .ts + offset del primer segmento
                D->>FF: remux -c copy +faststart → temporal
                D->>Cache: replace → <start>_<end>.mp4
                D->>Cache: _write_cached_offset(.json con yt_offset y altura)
            end
        end
    end
```

---

## 6. Fases 3 y 4: storyboards, escaneo y auditoría

El escaneo barato (`*_SCAN_MODEL`) encuentra los segundos candidatos y el aro atacado. La auditoría (`*_AUDIT_MODEL`) mira cada candidato con zoom sobre ese aro y decide quién anotó o asistió.

```mermaid
sequenceDiagram
    autonumber
    participant A as _audit_with_gemini
    participant SB as build_storyboards (OpenCV + Pillow)
    participant Scan as _scan_period_batches
    participant V as _vision_generate_json
    participant API as Gemini o Kimi (HTTP)
    participant Z as build_zoom_grid
    participant Pool as ThreadPoolExecutor (máx. 3)
    participant Attr as resolve_attribution

    Note over SB: Fase 3 (antes de auditar)
    SB->>SB: 1 frame cada 3 s → miniaturas 480×270<br/>hojas 4×5 rotuladas "YT MM:SS | +MM:SS"

    A->>A: comprueba VISION_PROVIDER y su API key
    loop por período
        A->>Scan: hojas del período
        loop lotes de 2 hojas
            Scan->>V: stage="scan", prompt con roster y equipo
            V->>API: POST (temperature 0, JSON)
            loop hasta 3 intentos
                alt 429 / 5xx / timeout
                    API-->>V: error
                    V->>V: espera Retry-After o 2^intento<br/>(comprobando cancelación)
                else 200
                    API-->>V: JSON
                end
            end
            V-->>Scan: attack_direction, scoreboard_increments_yt_sec,<br/>notable_hustle_yt_sec
        end
        Scan->>Scan: con períodos explícitos: voto mayoritario del aro
        Scan-->>A: {yt_sec: LEFT|RIGHT}, notas
        par hasta 3 candidatos a la vez
            A->>Pool: _audit_one(yt_sec)
            Pool->>Z: 12 frames de 12 s, recorte del 65 %<br/>hacia el aro atacado → grilla 4×3
            Z-->>Pool: scoring_plays/<label>_<seg>.jpg
            Pool->>V: stage="audit", grilla + roster
            V->>API: POST
            API-->>V: include_clip, category, scorer_number,<br/>assist_number, basket_points, keyframes...
            V-->>Pool: JSON
            Pool-->>A: resultado (on_progress por cada uno)
        end
        loop candidatos con include_clip
            A->>Attr: resolve_attribution(res, dorsales seguidos)
            Attr-->>A: puntos solo al anotador,<br/>asistencia solo al pasador
            opt canasta sin anotador verificado
                A->>A: nota "no suma puntos a nadie"
            end
            A->>A: crea PlayEvent (ventana de clip y keyframes)
        end
    end
    A->>A: compute_player_stats(players, plays)
    A-->>A: plays, stats, notes
```

---

## 7. Fase 5: render de clips anotados

```mermaid
sequenceDiagram
    autonumber
    participant R as render_annotated_clips
    participant FF as ffmpeg
    participant CV as OpenCV VideoCapture / VideoWriter
    participant PIL as Pillow
    participant Dir as clips_annotated/

    loop por cada PlayEvent
        R->>FF: -ss clip_start -t duración -c copy → clips/<play_id>.mp4
        R->>CV: abrir clip crudo
        opt fuente YouTube con alto mayor a 720
            R->>R: salida reescalada a 720p
        end
        loop por frame
            R->>R: _interpolate_keyframe() por jugador
            R->>CV: elipse en el piso + flecha pulsante con dorsal
            R->>PIL: banner superior: categoría, título,<br/>"Entrenador: ...", período y YT MM:SS
            R->>CV: writer.write(frame) → _silent.mp4
        end
        R->>FF: video _silent + audio del crudo → libx264 + aac
        FF-->>Dir: <play_id>_anotado.mp4
        R->>R: play.clip_filename = ...
        R--)R: on_progress(RENDERING, 72–97 %)
    end
    alt hay clips
        R->>Dir: concat.txt
        R->>FF: concat -c copy
        FF-->>Dir: Resumen_Anotado.mp4
        R-->>R: "Resumen_Anotado.mp4"
    else ninguna jugada
        R-->>R: None
    end
```

---

## 8. Consulta de progreso y resumen

MCP devuelve solo texto/JSON con URLs; el video se ve en la web, que recarga la página de progreso cada 4 s hasta que termina.

```mermaid
sequenceDiagram
    autonumber
    actor C as Cliente MCP
    actor U as Navegador
    participant T as MCP tools
    participant WB as WebBoundary + site
    participant JM as JobManager
    participant FS as status.json
    participant M as clips_annotated/*.mp4

    C->>T: get_job_status(job_id) (Bearer, scope read)
    T->>JM: get_job(job_id)
    JM->>FS: lee y valida JobState
    FS-->>JM: estado
    JM-->>T: JobState | None
    alt no existe
        T-->>C: {error}
    else en curso
        T-->>C: {stage, progress_pct, message, dashboard_url}
    else COMPLETED
        T-->>C: + summary compacto con clip_url y master_video_url
    end

    C->>T: get_game_summary(job_id)
    T-->>C: GameSummary + URLs (/media/...) o progreso si aún no hay resumen

    U->>WB: GET /games/<job_id> (sesión, read)
    WB->>JM: get_job()
    WB-->>U: HTML de progreso o dashboard
    loop mientras no esté COMPLETED ni FAILED
        U->>U: setTimeout 4 s → reload
        U->>WB: GET /games/<job_id>
    end
    U->>WB: GET /media/<job_id>/<archivo>.mp4 (Range)
    WB->>WB: nombre .mp4 válido y ruta dentro de clips_annotated
    WB->>M: FileResponse (permite seeking)
    M-->>U: video/mp4 (attachment si ?download=true)
```

---

## 9. Cancelar y borrar un análisis

La cancelación es cooperativa: `cancel()` marca el estado y activa `_stop`; el hilo de trabajo lo detecta en el siguiente `check_cancelled()` (en `on_progress`, en el bucle de `_ffmpeg`, en las descargas, entre reintentos de la API o frame a frame).

```mermaid
sequenceDiagram
    autonumber
    actor U as Usuario (web o API, scope manage)
    participant Ops as operations
    participant JM as JobManager
    participant FS as status.json
    participant W as Hilo de trabajo
    participant FF as proceso ffmpeg

    U->>Ops: POST /games/<id>/cancel
    Ops->>JM: cancel(job_id)
    JM->>JM: lock, get_job()
    alt no existe
        JM-->>Ops: None
        Ops-->>U: 404
    else ya terminado
        JM-->>Ops: estado sin cambios
        Ops-->>U: 200 {stage}
    else en espera
        JM->>FS: CANCELLED
        JM->>JM: lo quita de _pending
        Ops-->>U: 200 {stage: cancelled}
    else activo
        JM->>FS: CANCELLED
        JM->>JM: _stop.set()
        Ops-->>U: 200 {stage: cancelled}
        W->>W: check_cancelled() (cada 0,25 s con ffmpeg)
        W->>FF: kill() si sigue vivo
        W->>W: raise JobCancelled → no sobrescribe el estado
        W->>JM: finally: _active = None, _stop.clear()
    end

    U->>Ops: DELETE /games/<id>
    Ops->>JM: delete(job_id)
    alt activo o en etapa activa
        JM-->>Ops: JobBusyError
        Ops-->>U: 409 "Cancélalo y vuelve a intentar"
    else no existe
        Ops-->>U: 404
    else terminado, fallido o cancelado
        JM->>JM: rmtree(jobs/<id>)
        Ops-->>U: 200 {deleted: true}
    end
```

---

## 10. Gestión de credenciales (CLI)

```mermaid
sequenceDiagram
    autonumber
    actor Op as Operador
    participant CLI as python -m app.auth
    participant Cred as Credentials
    participant DB as credentials.sqlite3 (0600)
    participant App as Servidor en marcha

    Op->>CLI: init
    CLI->>DB: crea archivo (O_EXCL, 0600) + tabla
    Op->>CLI: issue <id> web|bearer <scopes...>
    CLI->>Cred: issue()
    Cred->>Cred: secreto = token_urlsafe(32)<br/>generation = token_hex(16)
    Cred->>DB: INSERT (sha256 del secreto, scopes, generation)
    CLI-->>Op: muestra el secreto una sola vez
    Op->>CLI: rotate <id> ...
    CLI->>DB: UPDATE digest, scopes y generation nuevos
    Op->>CLI: revoke <id>
    CLI->>DB: DELETE
    Note over App,DB: Sin reiniciar: Bearer se verifica en cada petición y<br/>la sesión web comprueba current(principal) (misma generation)
    App->>DB: verify() / current()
    DB-->>App: sin fila → 401 o redirección a /login
```
