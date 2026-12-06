# Diagramas de secuencia — Basket Scout Pi

Estos diagramas describen los flujos tal como están implementados en `app/`. Están escritos en [Mermaid](https://mermaid.js.org/), así que GitHub los muestra directamente.

| # | Flujo | Módulos principales |
|---|---|---|
| 1 | [Arranque del servidor](#1-arranque-del-servidor) | `main.py`, `config.py`, `auth.py`, `version.py`, `web.py` |
| 2 | [Encolar un análisis por MCP](#2-encolar-un-análisis-por-mcp-analyze_game) | `auth.py`, `mcp_server.py`, `jobs.py` |
| 3 | [Acceso web y envío desde el navegador](#3-acceso-web-y-envío-desde-el-navegador) | `web.py`, `operations.py` |
| 4 | [Ejecución del trabajo en segundo plano](#4-ejecución-del-trabajo-en-segundo-plano) | `jobs.py`, `pipeline.run_full_pipeline` |
| 5 | [Fase 2: preparar los videos por período](#5-fase-2-preparar-los-videos-por-período) | `pipeline.prepare_period_videos` |
| 6 | [Fase 3: storyboards y escaneo](#6-fase-3-storyboards-y-escaneo) | `pipeline.build_storyboards`, `_scan_period_batches` |
| 7 | [Fase 4a: revisión de una jugada candidata](#7-fase-4a-revisión-de-una-jugada-candidata) | `pipeline._audit_candidate`, `scoring_evidence.py` |
| 8 | [Fase 4b: consolidación por período](#8-fase-4b-consolidación-por-período) | `pipeline._audit_with_gemini` |
| 9 | [Llamada al modelo de visión](#9-llamada-al-modelo-de-visión) | `pipeline._request_vision_json` |
| 10 | [Resumen por jugador](#10-resumen-por-jugador) | `pipeline.summarize_players` |
| 11 | [Fase 5: clips anotados y vista previa](#11-fase-5-clips-anotados-y-vista-previa) | `pipeline.render_annotated_clips`, `media.build_clip_preview` |
| 12 | [Consulta de progreso y resumen](#12-consulta-de-progreso-y-resumen) | `mcp_server.py`, `web.py`, `media.py` |
| 13 | [Cancelar y borrar un análisis](#13-cancelar-y-borrar-un-análisis) | `operations.py`, `jobs.py`, `pipeline._ffmpeg` |
| 14 | [Reanudar desde checkpoints y renombrar](#14-reanudar-desde-checkpoints-y-renombrar) | `web.py`, `jobs.resume`, `jobs.rename` |
| 15 | [Descargar el registro de actividad](#15-descargar-el-registro-de-actividad) | `web.py`, `pipeline.redact_activity_text` |
| 16 | [Gestión de credenciales (CLI)](#16-gestión-de-credenciales-cli) | `auth.main` |

**Checkpoints.** Cada paso costoso deja un archivo en `DATA_DIR/jobs/<job_id>/checkpoints-v1/`. Si existe, el paso se salta al reanudar (diagrama 14):

| Checkpoint | Paso que guarda |
|---|---|
| `media-<n>.json` | MP4 del período *n* y su `yt_offset` |
| `boards-<n>.json` | hojas de storyboard del período *n* |
| `scan-<p>-<lote>.json` | respuesta del escaneo de un lote de 2 hojas |
| `audit-<p>-<seg>.json` | revisión completa de una candidata |
| `analysis.json` | jugadas, estadísticas, notas y candidatas revisadas (incluye el resumen por jugador) |
| `clip-<n>.json` | clip anotado *n* |
| `master.json` | `Resumen_Anotado.mp4` |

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
    participant Ver as version.read_build_info()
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
    Main->>Ver: leer una sola vez al arrancar
    Ver->>Ver: git rev-parse HEAD y git status --porcelain
    Ver-->>Main: commit, commit_short, dirty, started_at
    Main->>Main: monta /api = BearerAuth(api REST)<br/>GET /api/health devuelve status + versión
    Main->>Web: register_web(app, cfg, manager, auth)
    Web->>Web: valida WEB_BASE_URL (HTTPS, prefijo seguro)<br/>añade middleware WebBoundary
    Main->>Main: monta / = BearerAuth(app MCP en /mcp)
    Main->>UV: uvicorn.run(app, HOST, PORT)
    UV->>MCP: lifespan: session_manager.run()
```

La versión se lee al arrancar a propósito: tras un `git pull` sin reinicio, `/api/health` sigue mostrando el commit que de verdad está corriendo.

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
        JM->>JM: job_id = uuid4()[:10], supports_resume = true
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
        JM->>JM: lock, crea jobs/<id>/, _enqueue(state)
        alt 1 activo + 2 en espera
            JM->>JM: borra jobs/<id>/
            JM-->>T: JobCapacityError
            T-->>C: ToolError "Capacidad de análisis agotada"
        else hay hueco
            opt no hay drenado programado
                JM->>Ex: submit(_drain)
            end
            JM->>FS: _save_activity: añade entrada al registro<br/>y guarda QUEUED (escritura atómica .tmp → replace)
            JM->>JM: _pending.append(job_id, request)
            JM-->>T: JobState
            T-->>C: {job_id, stage, message, dashboard_url?, api_status_url}
        end
        BA->>BA: current_principal.reset()
    end
```

El estado se persiste antes de añadir el trabajo a `_pending` y todo ocurre bajo el mismo lock, así que el hilo de trabajo nunca ve un trabajo sin `status.json`. La API REST (`POST /api/games`) sigue el mismo camino: `BearerAuth` → dependencia `permission("analyze")` → `operations.submit_game`, que traduce `JobCapacityError` a **429** y `JobSourceError` a **422**.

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
    S->>JM: list_jobs() y queue_positions()
    S-->>U: HTML con la posición real de cada trabajo en la cola<br/>(CSP con nonce, no-store)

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

Permisos que exige `WebBoundary` en las escrituras: `analyze` para `POST /web/games` y `POST /web/games/<id>/resume`; `manage` para cancelar, renombrar y borrar. Las lecturas piden `read`.

---

## 4. Ejecución del trabajo en segundo plano

El hilo único del executor drena la cola. `run_full_pipeline` encadena las fases; cada `on_progress` guarda el avance, añade una línea al registro de actividad (máximo 100) y es el punto donde se detecta una cancelación.

```mermaid
sequenceDiagram
    autonumber
    participant Ex as Hilo "scout"
    participant JM as JobManager
    participant FS as status.json
    participant P as run_full_pipeline
    participant CK as checkpoints-v1/
    participant D as prepare_period_videos
    participant A as storyboards + auditoría
    participant SP as summarize_players
    participant R as render_annotated_clips
    participant PV as media.build_clip_preview

    Ex->>JM: _drain()
    loop mientras _pending no esté vacía
        JM->>JM: popleft() → _active = job_id
        JM->>P: run_full_pipeline(job_id, request, settings, on_progress)<br/>dentro de cancellation_scope(check_cancelled)
        P->>D: Fase 2 (reutiliza media-n si existe)
        D--)JM: on_progress(DOWNLOADING, 8–25 %)
        JM->>JM: lock + check_cancelled()
        JM->>FS: guarda stage / progress_pct / message<br/>+ entrada en activity
        Note over JM,FS: Igual en cada on_progress siguiente.<br/>Si se pidió cancelar, lanza JobCancelled.
        D-->>P: period_videos [{label, path, yt_offset}]
        P->>CK: ¿existe analysis.json?
        alt sí (reanudación)
            CK-->>P: plays, stats, notes, candidatas revisadas
        else no
            P->>A: Fases 3 y 4 (diagramas 6, 7 y 8)
            A--)JM: on_progress(STORYBOARDS 28–42 %, AUDITING 45–71 %)
            A-->>P: plays, stats, notes, reviewed
            P--)JM: on_progress(AUDITING, 71 %, "Redactando el resumen...")
            P->>SP: resumen por jugador (diagrama 10)
            SP-->>P: notas (stats completadas con summary, fortalezas, mejoras)
            P->>CK: guarda analysis.json
        end
        P--)JM: on_progress(RENDERING, 72 %)
        P->>R: Fase 5 (diagrama 11)
        R--)JM: on_progress(RENDERING, 72–97 %)
        R-->>P: "Resumen_Anotado.mp4" | None
        P->>PV: mosaico de hasta 4 clips
        PV-->>P: preview_clips_annotated.jpg | None
        P-->>JM: GameSummary (incluye candidate_audit y preview_filename)

        alt terminó bien
            JM->>FS: COMPLETED, 100 %, summary (con el título actual)
        else JobCancelled
            JM->>JM: nada (cancel() ya guardó CANCELLED)
        else VisionRequestError
            JM->>FS: FAILED, error completo<br/>actividad = solo el diagnóstico exportable
        else otra excepción
            JM->>FS: FAILED, error completo<br/>actividad = "El análisis se detuvo (Tipo)"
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
    participant CK as checkpoints-v1/
    participant DL as jobs/<id>/downloads/
    participant FF as ffmpeg (_ffmpeg)
    participant Cache as DATA_DIR/cache/youtube/<id>
    participant YT as yt_dlp
    participant CDN as *.googlevideo.com (_cdn_get)

    loop por período n
        D->>CK: ¿media-n.json?
        alt existe
            CK-->>D: nombre del MP4 + yt_offset
            D->>DL: _saved_artifact() (falla si el archivo falta)
        else falta
            D->>D: lo añade a "remaining"
        end
    end
    opt nada pendiente
        D-->>D: devuelve los períodos guardados
    end

    alt fuente = MP4 local
        opt no hay input.mp4 de un intento anterior
            D->>D: _copy_input() → input.pending.mp4 → input.mp4<br/>(verifica que el fd abierto es el archivo autorizado)
        end
        loop por período pendiente
            D->>FF: -ss/-to, -c copy → downloads/<label>.mp4
            D->>CK: record(): guarda media-n
        end
        D->>D: borra input.mp4
    else fuente = YouTube
        opt refresh_cache
            D->>Cache: borra .mp4 / .json de los períodos pendientes
        end
        loop por período pendiente
            D->>Cache: _read_cached_offset() en downloads/ y en la caché<br/>(más de 1 MB y políticas de audio/video/intervalo vigentes)
            opt acierto
                D->>DL: record(): enlace duro (o copia) dentro del trabajo
                D->>CK: guarda media-n
            end
        end
        alt todos resueltos desde caché
            D-->>D: sin tocar YouTube, 25 %
        else falta alguno
            D->>YT: extract_info(url, download=False)
            YT-->>D: formatos
            D->>D: _pick_hls_video (1080p, si no 720p)<br/>_pick_original_hls_audio (no doblado)
            D->>CDN: parse_m3u8(video) y parse_m3u8(audio)
            loop por período sin caché
                D->>CDN: _download_segments: 24 descargas en paralelo<br/>(solo hosts googlevideo.com, HTTPS)
                CDN-->>D: segmentos .ts + offset del primer segmento
                D->>FF: remux -c copy +faststart → temporal
                D->>Cache: replace → <start>_<end>.mp4 + .json con yt_offset y altura
                D->>DL: record(): enlace duro dentro del trabajo
                D->>CK: guarda media-n
            end
        end
    end
```

El enlace duro en `downloads/` conserva la entrada exacta de este trabajo aunque otro análisis refresque la caché compartida.

---

## 6. Fase 3: storyboards y escaneo

El escaneo barato (`*_SCAN_MODEL`) encuentra los segundos candidatos y el aro atacado.

```mermaid
sequenceDiagram
    autonumber
    participant SB as build_storyboards (OpenCV + Pillow)
    participant CK as checkpoints-v1/
    participant A as _audit_with_gemini
    participant Scan as _scan_period_batches
    participant V as _vision_generate_json (scan)

    loop por período n
        SB->>CK: ¿boards-n.json?
        alt existe
            CK-->>SB: nombres de las hojas
        else falta
            SB->>SB: 1 frame cada 3 s → miniaturas 480×270<br/>hojas 4×5 rotuladas "YT MM:SS | +MM:SS"
            SB->>CK: guarda boards-n
        end
        SB--)SB: on_progress(STORYBOARDS, 28–42 %)
    end

    A->>A: comprueba VISION_PROVIDER y su API key
    loop por período
        A->>Scan: hojas del período
        loop lotes de 2 hojas (40 miniaturas, 2 min)
            Scan->>CK: ¿scan-p-lote.json?
            alt existe
                CK-->>Scan: respuesta guardada
            else falta
                Scan->>V: prompt con roster, equipo y rango YT
                Note right of V: Cada intento informa<br/>"Consultando ... Intento n/3" (diagrama 9)
                V-->>Scan: attack_direction, scoreboard_increments_yt_sec,<br/>notable_hustle_yt_sec
            end
            alt no trae ninguna de las dos listas
                Scan-->>A: RuntimeError "Respuesta del escaneo no válida"
            end
            Scan->>Scan: _Candidate por segundo con el aro del lote<br/>y las señales score_increment / hustle
            opt respuesta nueva
                Scan->>CK: guarda scan-p-lote
            end
        end
        Scan->>Scan: con períodos explícitos: voto mayoritario del aro
        Scan-->>A: {segundo: _Candidate}, notas "equipo ataca aro ..."
        A->>A: FramePeriod.open(): FPS, frames y límites reales<br/>descarta candidatas fuera del video
    end
```

---

## 7. Fase 4a: revisión de una jugada candidata

`_audit_candidate` trabaja en dos pasos. Un **localizador** mira una grilla 4×3 con zoom y solo dice *cuándo* hubo pase, lanzamiento y entrada del balón. Un **verificador** mira ráfagas de fotogramas consecutivos al FPS de la fuente y decide *quién* anotó o asistió, citando el número de fotograma de cada prueba.

```mermaid
sequenceDiagram
    autonumber
    participant AC as _audit_candidate
    participant Z as build_zoom_grid
    participant Loc as _locate_play (modelo de auditoría)
    participant B as scoring_evidence.build_bursts
    participant Ver as _verify_bursts (modelo de auditoría)
    participant RA as resolve_attribution

    AC->>AC: ventana = 12 s que terminan en el segundo candidato
    AC->>Z: ventana + aro atacado
    Z->>Z: 12 frames, recorte del 65 % hacia el aro,<br/>teselas 480×270 numeradas 0–11
    Z-->>AC: ZoomGrid (tiempo de cada tesela, recorte)
    AC->>Loc: grilla + roster + señales del escaneo
    Loc-->>AC: possible_scoring, pass/release/make_yt_sec, search_direction,<br/>include_clip, category, player_numbers, keyframes (en tesela)
    alt include_clip no es booleano
        Loc-->>AC: RuntimeError "Respuesta del localizador no válida"
    end

    alt subió el marcador, possible_scoring, categoría TIRO_LIBRE / DOBLE /<br/>TRIPLE / ASISTENCIA o algún momento localizado
        AC->>B: centros = pase, lanzamiento, entrada
        B->>B: por centro, ±0,8 s de frames consecutivos<br/>hojas de hasta 12 frames 640×360 rotuladas "F<índice> | YT s"
        B-->>AC: FrameSheet[] (first, stop)
        opt el localizador pide "earlier"/"later" o un momento cae fuera
            AC->>Z: ventana extra de 12 s antes o después
            AC->>Loc: localizar en la ventana extra
            AC->>B: más ráfagas
        end
        AC->>Ver: todas las hojas + roster
        Ver-->>AC: basket_points, make_frame, release_frame, scorer_number,<br/>scorer_identity_frame, pass_frame, assist_number,<br/>passer_identity_frame, pass_leads_to_made_shot, search_direction
        alt faltan basket_points y make_frame
            Ver-->>AC: RuntimeError "Respuesta de verificación visual no válida"
        end
        AC->>RA: respuesta + dorsales seguidos + hojas enviadas
        RA->>RA: solo cuentan fotogramas realmente enviados
        RA->>RA: anotador: lanzamiento antes de la entrada e identidad<br/>visible en frames continuos hasta el lanzamiento
        RA->>RA: asistente: pase antes del tiro, pass_leads_to_made_shot<br/>e identidad en frames continuos
        RA-->>AC: roles (puntos al anotador, asistencia al pasador)
        opt aún no se amplió y el verificador pide otra dirección<br/>(o subió el marcador sin canasta → "earlier")
            AC->>Z: ventana extra
            AC->>Loc: localizar
            AC->>B: más ráfagas
            AC->>Ver: verificar otra vez anclado al make_frame previo
            Ver-->>AC: segunda respuesta
            AC->>AC: _expanded_verdict: solo añade roles compatibles<br/>con la misma canasta, si chocan los anula
            AC->>RA: roles definitivos
        end
        AC->>AC: _scoring_caption → TIRO_LIBRE / DOBLE / TRIPLE /<br/>ASISTENCIA / REBOTE / DEFENSA / MEJORAR
        AC->>AC: nota con los fotogramas citados<br/>clip ampliado para cubrir todas las pruebas
    else jugada sin anotación (rebote, defensa, momento entrenable)
        AC->>AC: categoría, título y dorsales seguidos del localizador
    end
    AC->>AC: tile_keyframes(): tesela → marco de referencia 1280×720<br/>descarta puntos incompletos o fuera de la grilla
    AC-->>AC: _Audited(event, include, make_frame, note)
```

---

## 8. Fase 4b: consolidación por período

Varias candidatas del escaneo pueden ser la misma canasta (por ejemplo, el marcador sube unos segundos después). Se agrupan por `make_frame` y cada rol se conserva si los valores conocidos son compatibles: se ignoran los `None`, así que una candidata puede aportar el anotador y otra el asistente. Si dos candidatas dan valores distintos para un rol, ese rol se anula, y sin puntos válidos se anulan ambos roles.

```mermaid
sequenceDiagram
    autonumber
    participant A as _audit_with_gemini
    participant Pool as ThreadPoolExecutor (máx. 2)
    participant CK as checkpoints-v1/
    participant AC as _audit_candidate
    participant M as _merge_same_basket
    participant St as compute_player_stats

    loop por período
        A--)A: on_progress(AUDITING, "Revisando N jugadas en P...")
        par hasta 2 candidatas a la vez
            A->>Pool: audit_one(segundo)
            Pool->>CK: ¿audit-p-segundo.json?
            alt existe
                CK-->>Pool: _Audited guardado
            else falta
                Pool->>AC: revisar (diagrama 7)
                AC-->>Pool: _Audited
                Pool->>Pool: valida el evento como PlayEvent si se incluye
                Pool->>CK: guarda audit-p-segundo
            end
            Pool-->>A: resultado + on_progress("Jugada revisada k/N")
        end
        A->>A: agrupa candidatas por make_frame<br/>(sin canasta → cada una sola)
        loop por grupo
            opt más de una candidata
                A->>M: eventos del grupo
                M->>M: puntos, anotador y asistente si los valores conocidos<br/>son compatibles (ignora None, si chocan se anula el rol)<br/>sin puntos válidos se anulan ambos roles<br/>une ventanas de clip y keyframes
                M-->>A: evento combinado
                A->>A: nota "N candidatas corresponden a una sola canasta"
            end
            opt alguna se incluye
                A->>A: PlayEvent(play_id = P_01, P_02, ...)
            end
            A->>A: CandidateAudit (MARCADOR o JUGADA, verificada,<br/>puntos, anotador, asistente, incluida o descartada)
        end
    end
    A->>St: jugadores, jugadas, minutos jugados
    St->>St: minutos = duración real de los períodos pedidos<br/>(desconocidos si no se pidieron períodos)
    St->>St: distancia = minutos × 112 / 115 / 118 m
    St->>St: puntos al anotador, asistencias y puntos creados al pasador,<br/>rebotes y robos/tapones por categoría
    St-->>A: PlayerSummaryStats[]
    A-->>A: plays, stats, notes, reviewed
```

`candidate_audit` conserva también las canastas descartadas (por ejemplo, de un compañero no seguido), para que el dashboard muestre todo lo que se revisó.

---

## 9. Llamada al modelo de visión

Todas las consultas (escaneo, localizador, verificador y resumen por jugador) pasan por `_vision_generate_json`, que elige Gemini o Kimi y el modelo de escaneo o de auditoría. Cada solicitud tiene un presupuesto total de **180 s** y hasta **3 intentos**.

```mermaid
sequenceDiagram
    autonumber
    participant C as Llamador (fase 3, 4 o resumen)
    participant V as _vision_generate_json
    participant G as _gemini_generate_json / _kimi_generate_json
    participant Req as _request_vision_json
    participant Post as _post_vision (asyncio)
    participant API as Gemini o Kimi (HTTPS)

    C->>V: stage = "scan" o "audit", prompt, imágenes
    V->>V: VISION_PROVIDER → proveedor y modelo
    V->>G: prompt + imágenes JPEG en base64
    G->>G: Gemini 3+ añade thinkingLevel:<br/>LOW en escaneo, localizador y texto, MEDIUM en verificación
    G->>Req: url, cabecera con la API key, payload
    Req->>Req: deadline = ahora + 180 s
    loop hasta 3 intentos y mientras quede tiempo
        Req--)C: on_attempt(modelo, intento) (solo el escaneo lo muestra)
        Req->>Post: POST con el tiempo restante
        loop cada 0,25 s
            Post->>Post: check_cancelled() y ¿venció el deadline?
        end
        Post->>API: generateContent / chat/completions
        alt deadline agotado
            Post-->>Req: TimeoutError → sale del bucle
        else timeout de httpx
            Req->>Req: reintenta (en el último: VisionRequestError)
        else error de conexión
            Req-->>C: VisionRequestError "No se pudo consultar ..."
        else HTTP 429 / 5xx
            API-->>Req: error
            Req->>Req: espera Retry-After o 2^intento<br/>(sin pasar el deadline, comprobando cancelación)
        else otro HTTP (402, 404, ...)
            API-->>Req: error
            Req-->>C: VisionRequestError con pista y detalle del proveedor<br/>(sin API key, URLs ni el prompt)
        else 200
            API-->>Req: respuesta
            Req->>Req: extrae el texto (Gemini ignora las partes "thought")<br/>_decode_model_json: bloque cercado json o texto de { a }
            alt JSON válido
                Req-->>C: dict
            else JSON roto
                Req->>Req: añade al prompt "Return one strict JSON object only"<br/>y reintenta (en el último: VisionRequestError)
            end
        end
    end
    Req-->>C: VisionRequestError "agotó el límite de 180 s"<br/>+ último error del proveedor
```

`VisionRequestError` lleva un `diagnostic` aparte del detalle crudo: es lo que queda en el registro de actividad que se puede descargar (diagrama 15).

---

## 10. Resumen por jugador

Al final de la auditoría, una sola llamada de texto (sin imágenes) al modelo de auditoría redacta un resumen por jugador. Cada fortaleza o mejora debe citar `play_id` verificados de ese jugador; lo que no tenga respaldo se descarta.

```mermaid
sequenceDiagram
    autonumber
    participant P as run_full_pipeline
    participant SP as summarize_players
    participant V as _vision_generate_json (audit, sin imágenes)

    P->>SP: request, period_videos, plays, stats
    SP->>SP: jugadas de cada jugador (anotó, asistió o participó)
    alt ningún jugador tiene jugadas verificadas
        SP-->>P: [] (sin resumen)
    else hay evidencia
        SP->>SP: prompt con períodos y minutos, números<br/>y jugadas verificadas de cada jugador
        SP->>V: pedir JSON {players: [number, summary, strengths, improvements]}
        alt la llamada falla o no trae la lista
            V-->>SP: error
            SP-->>P: nota "No se pudo redactar el resumen por jugador"<br/>(el análisis no falla)
        else respuesta válida
            V-->>SP: JSON
            loop por jugador con evidencia
                SP->>SP: summary de hasta 600 caracteres
                SP->>SP: hasta 3 fortalezas y 3 mejoras de hasta 160 caracteres<br/>cuyos play_ids sean todos jugadas de ese jugador
            end
            SP-->>P: [] (stats actualizadas en sitio)
        end
    end
```

---

## 11. Fase 5: clips anotados y vista previa

```mermaid
sequenceDiagram
    autonumber
    participant R as render_annotated_clips
    participant CK as checkpoints-v1/
    participant FF as ffmpeg
    participant CV as OpenCV VideoCapture / VideoWriter
    participant PIL as Pillow
    participant Dir as clips_annotated/
    participant PV as media.build_clip_preview

    loop por cada PlayEvent n
        R->>CK: ¿clip-n.json?
        alt existe
            R->>Dir: _saved_artifact(<play_id>_anotado.mp4)
        else falta
            R->>FF: -ss clip_start -t duración -c copy → clips/<play_id>.mp4
            R->>CV: abrir clip crudo
            opt fuente YouTube con alto mayor a 720
                R->>R: salida reescalada a 720p
            end
            loop por frame
                R->>R: _interpolate_keyframe() por jugador<br/>y escala de 1280×720 al tamaño del clip
                R->>CV: elipse en el piso + flecha pulsante con dorsal
                R->>PIL: banner superior: categoría, título,<br/>"Entrenador: ...", período y YT MM:SS
                R->>CV: writer.write(frame) → _silent.mp4
            end
            R->>FF: video _silent + audio del crudo → libx264 + aac
            FF-->>Dir: <play_id>_anotado.mp4
            R->>CK: guarda clip-n
            R--)R: on_progress(RENDERING, 72–97 %)
        end
    end
    alt hay clips
        R->>Dir: concat.txt
        R->>CK: ¿master.json?
        opt falta
            R->>FF: concat -c copy
            FF-->>Dir: Resumen_Anotado.mp4
            R->>CK: guarda master
        end
        R-->>R: "Resumen_Anotado.mp4"
    else ninguna jugada
        R-->>R: None
    end

    R->>PV: clips_annotated/ + jugadas
    PV->>PV: hasta 4 clips distintos repartidos en el resumen
    loop por clip elegido
        PV->>CV: frame con keyframe más cercano a la mitad del clip
        alt no se puede leer
            PV-->>R: RuntimeError (nunca rellena con una tesela en blanco)
        end
    end
    PV->>Dir: mosaico 2×2 → preview_clips_annotated.jpg (escritura atómica)
```

---

## 12. Consulta de progreso y resumen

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
    participant MD as media.py
    participant M as clips_annotated/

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
        T->>MD: preview_url_path()
        T-->>C: + summary con candidate_audit, clip_url,<br/>master_video_url y preview_url
    end

    C->>T: get_game_summary(job_id)
    T-->>C: GameSummary + URLs (/media/...) o progreso si aún no hay resumen

    U->>WB: GET /games/<job_id> (sesión, read)
    WB->>JM: get_job()
    WB->>MD: preview_url_path() (solo si el JPG existe)
    WB-->>U: HTML de progreso, de error o dashboard con vista previa
    loop mientras no esté COMPLETED, FAILED ni CANCELLED
        U->>U: setTimeout 4 s → reload
        U->>WB: GET /games/<job_id>
    end
    U->>WB: GET /media/<job_id>/<archivo> (Range)
    WB->>MD: annotated_media_path()
    MD->>MD: id válido, nombre .mp4 o preview_clips_annotated.jpg,<br/>ruta real dentro de clips_annotated sin enlaces simbólicos
    MD-->>WB: Path | None (404)
    WB->>M: FileResponse (video/mp4 o image/jpeg, permite seeking)
    M-->>U: archivo (attachment si ?download=true)
```

---

## 13. Cancelar y borrar un análisis

La cancelación es cooperativa: `cancel()` marca el estado y activa `_stop`; el hilo de trabajo lo detecta en el siguiente `check_cancelled()` (en `on_progress`, en el bucle de `_ffmpeg`, en las descargas, durante y entre las llamadas al modelo, o frame a frame).

```mermaid
sequenceDiagram
    autonumber
    actor U as Usuario (web o API, scope manage)
    participant Ops as operations
    participant JM as JobManager
    participant FS as status.json
    participant W as Hilo de trabajo
    participant FF as proceso ffmpeg / petición HTTP

    U->>Ops: POST /web/games/<id>/cancel o /api/games/<id>/cancel
    Ops->>JM: cancel(job_id)
    JM->>JM: lock, get_job()
    alt no existe
        JM-->>Ops: None
        Ops-->>U: 404
    else ya terminado
        JM-->>Ops: estado sin cambios
        Ops-->>U: 200 {stage}
    else en espera
        JM->>FS: CANCELLED + entrada en activity
        JM->>JM: lo quita de _pending
        Ops-->>U: 200 {stage: cancelled}
    else activo
        JM->>FS: CANCELLED + entrada en activity
        JM->>JM: _stop.set()
        Ops-->>U: 200 {stage: cancelled}
        W->>W: check_cancelled() (cada 0,25 s en ffmpeg y en las llamadas al modelo)
        W->>FF: kill() del ffmpeg o cancelación de la petición
        W->>W: raise JobCancelled → no sobrescribe el estado
        W->>JM: finally: _active = None, _stop.clear()
    end

    U->>Ops: DELETE /web/games/<id> o /api/games/<id>
    Ops->>JM: delete(job_id)
    alt activo o en etapa activa
        JM-->>Ops: JobBusyError
        Ops-->>U: 409 "Cancélalo y vuelve a intentar"
    else no existe
        Ops-->>U: 404
    else terminado, fallido o cancelado
        JM->>JM: rmtree(jobs/<id>) (incluye checkpoints)
        Ops-->>U: 200 {deleted: true}
    end
```

Un análisis cancelado conserva sus checkpoints, así que puede reanudarse (diagrama 14).

---

## 14. Reanudar desde checkpoints y renombrar

Solo desde la web. Reanudar vuelve a poner el trabajo en cola con el mismo `job_id`; al ejecutarse, cada fase reutiliza lo que ya tiene checkpoint.

```mermaid
sequenceDiagram
    autonumber
    actor U as Entrenador (navegador)
    participant WB as WebBoundary
    participant S as site
    participant JM as JobManager
    participant FS as status.json
    participant P as run_full_pipeline
    participant CK as checkpoints-v1/

    U->>WB: POST /web/games/<id>/resume (X-CSRF-Token)
    WB->>WB: sesión vigente, permiso "analyze", CSRF
    WB->>S: resume(job_id)
    S->>JM: resume(job_id)
    JM->>JM: lock, get_job()
    alt no existe
        JM-->>S: None
        S-->>U: 404
    else creado antes de los checkpoints (supports_resume = false)
        JM-->>S: JobResumeError
        S-->>U: 409 "Inicia uno desde cero"
    else no está FAILED ni CANCELLED, o sigue activo
        JM-->>S: JobResumeError
        S-->>U: 409 "Solo puedes reanudar un análisis detenido"
    else reanudable
        JM->>JM: QUEUED, mensaje "continuar desde el último punto guardado",<br/>error = None
        JM->>JM: _enqueue(state) (mismas reglas de capacidad)
        alt cola llena
            JM-->>S: JobCapacityError
            S-->>U: 429
        else en cola
            JM->>FS: guarda + entrada en activity
            S-->>U: 200 {job_id, stage}
            U->>U: location → /games/<id>
        end
    end

    Note over JM,CK: Cuando el hilo lo toma (diagrama 4)
    JM->>P: run_full_pipeline(mismo job_id)
    P->>CK: media-n, boards-n, scan-p-lote, audit-p-seg,<br/>analysis, clip-n, master
    alt checkpoint presente
        CK-->>P: salta el paso
        opt el archivo que apunta ya no existe
            P-->>JM: RuntimeError "Falta el archivo guardado ... Inicia un análisis desde cero"
        end
    else falta
        P->>P: ejecuta el paso y guarda su checkpoint
    end

    U->>WB: PATCH /web/games/<id>/title {title} (X-CSRF-Token)
    WB->>WB: permiso "manage", CSRF
    WB->>S: rename(job_id, título de 1 a 200 caracteres)
    S->>JM: rename()
    JM->>FS: title, request.title y summary.title
    S-->>U: 200 {job_id, title} → reload
```

Si el trabajo se renombra mientras corre, al completarse el resumen toma el título actual del estado, no el de la solicitud original.

---

## 15. Descargar el registro de actividad

Cuando un análisis falla, el dashboard ofrece **Descargar registro (.txt)** con las entradas de `activity`, ya redactadas.

```mermaid
sequenceDiagram
    autonumber
    actor U as Entrenador (navegador)
    participant WB as WebBoundary
    participant S as site
    participant JM as JobManager
    participant Red as pipeline.redact_activity_text

    U->>WB: GET /web/games/<id>/activity.txt
    WB->>WB: sesión vigente, permiso "read"
    WB->>S: download_activity(job_id)
    S->>JM: get_job()
    alt no existe, no está FAILED o no hay actividad
        S-->>U: 404
    else
        loop por entrada (máx. 100)
            S->>Red: mensaje + GEMINI_API_KEY + KIMI_API_KEY
            Red->>Red: reemplaza las claves, URLs y data:, "Bearer ...",<br/>pares api_key/token/password/secret = valor,<br/>prefijos AIza / sk- y cadenas largas tipo token
            Red-->>S: texto en una línea
        end
        S-->>U: text/plain, attachment basket-scout-<id>.txt<br/>(cabecera con ID, estado y avance)
    end
```

---

## 16. Gestión de credenciales (CLI)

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
