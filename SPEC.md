# SPEC — Arquitectura Anti-Alucinación de Basket Scout

Este documento especifica el diseño técnico de **Basket Scout** para analizar partidos de básquet juvenil/amateur eliminando las alucinaciones típicas de los modelos de video estándar.

---

## 1. Por qué fallan los análisis estándar de video con LLM

Cuando se sube un período completo (10–15 min) a un LLM web convencional, ocurren cuatro fallos sistemáticos:

1. **Muestreo a 1 FPS en cámara abierta:** En tomas laterales de cancha completa (>10 m de distancia), 1 frame por segundo pierde el instante exacto del pase vs. el lanzamiento. Si el jugador `#10` conduce en transición y asiste a un compañero que define 0.7 s después, el modelo suele atribuir la canasta a `#10`.
2. **Cambio de aro en el entretiempo:** Los equipos invierten el aro que atacan entre la primera mitad (P1–P2) y la segunda mitad / tiempo extra (P3–P5). Sin verificar la dirección ofensiva por período, un rebote defensivo bajo el aro rival se clasifica erróneamente como tiro fallado o canasta.
3. **Dorsales de bajo contraste:** Camisetas claras con números claros (o movimiento rápido) se vuelven ilegibles a distancia. Confiar solo en el número produce falsos positivos.
4. **Saturación de contexto:** Cargar decenas de imágenes o frames en un mismo chat degrada la atención y ralentiza las respuestas posteriores.

---

## 2. Principios de Diseño Anti-Alucinación

| Principio | Implementación en `basket-scout-pi` |
|---|---|
| **Identidad visual compuesta** | Cada jugador en `PlayerProfile` combina `number` + `uniform` + `shoes` (clave en cámara abierta) + `socks` + `arrow_color`. |
| **Detección anclada al marcador** | Nunca se "adivinan" canastas por movimiento: primero se detecta cada incremento real del marcador (`+1`, `+2`, `+3`) en los storyboards. |
| **Zoom 2.5x sobre el aro ofensivo** | Para cada incremento del marcador, se recorta el 65 % del ancho hacia el aro atacado (`LEFT` o `RIGHT`) generando una grilla `3x3` de 9 frames (~8 s). |
| **Regla estricta Puntos vs. Asistencias** | Solo se cuentan puntos directos si el zoom 2.5x muestra al jugador rastreado soltando el balón que entra al aro; si pasa al anotador, se registra como `ASISTENCIA`. |
| **Separación de modelos (Dual-Model)** | `GEMINI_SCAN_MODEL` (`gemini-3.8-flash`) escanea storyboards de bajo costo; `GEMINI_AUDIT_MODEL` (`gemini-4-carbon`) audita las grillas con zoom 2.5x. |
| **Cero imágenes/videos en el chat MCP** | Las tools MCP (`get_job_status`, `get_game_summary`) devuelven únicamente texto/JSON estructurado y la URL de FastAPI para reproducir los MP4 en navegador. |

---

## 3. Pipeline Verificado en 6 Fases

### Fase 1 — Perfil del Partido y Roster Multi-Jugador
- Entrada vía MCP (`analyze_game`), API REST (`POST /api/games`) o formulario web (`/`).
- Parámetros clave: `source` (URL de YouTube o MP4 local), `title`, `team_name_on_scoreboard`, lista `players` (uno o varios jugadores con colores de flecha distintos) y `periods` opcionales (`start_sec`, `end_sec`).

### Fase 2 — Descarga Paralela HLS (Sin Throttling)
- YouTube limita descargas progresivas/DASH (`format 136`/`137`) tras ~20 MB.
- El pipeline prioriza video HLS de YouTube a 1080p y usa 720p si no hay 1080p. Selecciona el audio original por separado, descarga los segmentos en paralelo y remuxea con `ffmpeg -c copy` manteniendo el offset exacto de YouTube (`yt_offset`). Los períodos guardados con la política antigua de 720p se descargan de nuevo una vez.

### Fase 3 — Storyboards de 3 Segundos (`GEMINI_SCAN_MODEL`)
- `OpenCV` extrae 1 frame cada `3.0 s`. Se guarda una hoja `4x5` a la vez: 20 miniaturas de `480x270` por hoja de `1920x1350`, rotuladas con `YT MM:SS | +MM:SS`.
- `GEMINI_SCAN_MODEL` devuelve JSON estricto con:
  - `attack_direction`: `"LEFT"` o `"RIGHT"` por período.
  - `scoreboard_increments_yt_sec`: segundos exactos donde sube el marcador del club.
  - `notable_hustle_yt_sec`: jugadas clave de rebote, defensa o errores corregibles.

### Fase 4 — Auditoría Frame-a-Frame con Zoom 2.5x (`GEMINI_AUDIT_MODEL`)
- Para cada segundo candidato se genera una grilla `4x3` (`1920x810`) con los 12 s previos sobre la mitad ofensiva correspondiente (recorte del 65% del ancho, cada cuadro de `480x270`). Cada cuadro lleva su número (`0`–`11`) y su `YT MM:SS`.
- `GEMINI_AUDIT_MODEL` evalúa los 12 cuadros junto al roster multi-jugador y devuelve:
  - Categoría (`DOBLE`, `TRIPLE`, `ASISTENCIA`, `REBOTE`, `DEFENSA`, `MEJORAR`).
  - `player_numbers` involucrados, `basket_points`, `scorer_number`, `assist_number`, `title`, `coach_tip` y `keyframes`.
  - Los `keyframes` vienen en el espacio de la grilla: `tile_idx` y `x`, `head_y`, `feet_y` en píxeles dentro de ese cuadro de `480x270`. El código los convierte a tiempo del clip (`t_sec = tile_idx × span / 11`) y a un marco de referencia de `1280x720` del video completo (`x = x0 + x·crop_w/480`, `y = y·alto/270`). Se descartan los keyframes incompletos, fuera de la grilla o de jugadores no seguidos; nunca se inventa una posición por defecto.
- Todos los candidatos revisados quedan en `summary.candidate_audit` (período, `YT`, origen `MARCADOR`/`JUGADA`, puntos, anotador, asistente, si se convirtió en clip), también las canastas de compañeros que no generan clip.

### Fase 5 — Corte, Anotación Visual y Master MP4
- `FFmpeg` corta cada jugada (12 s por defecto). Para YouTube se conserva la fuente de mayor calidad para el análisis y se dibujan las anotaciones en la salida de 720p.
- `OpenCV + Pillow` dibuja por frame:
  - Banner superior estilo TV sin solapamientos (badge de categoría, título, tip `Entrenador:`, período y `YT MM:SS`).
  - Flecha pulsante con dorsal (`#XX`) y elipse en el piso interpolada linealmente entre keyframes para cada jugador presente en la jugada; las coordenadas de referencia (`1280x720`) se escalan al tamaño real del clip.
- Se codifica con `libx264` + audio original `aac` y se concatena `Resumen_Anotado.mp4`.
- `preview_alineacion.jpg`: hasta 4 cuadros (2x2) de los clips anotados en el keyframe central de cada jugada, para verificar a simple vista que la flecha cae sobre el jugador. Se muestra en el dashboard (`summary.preview_filename`) y el MCP entrega `preview_url`.

### Fase 6 — Entrega Desacoplada (MCP + FastAPI)
- **FastAPI (`/games/{job_id}`):** Dashboard interactivo con selector multi-jugador (`Todos`, `#10 ...`), KPIs, reproductor HTML5 con soporte de seeking (`FileResponse`) y descarga directa de MP4.
- **Historial persistente:** Todo se guarda en `data/jobs/<job_id>/status.json` mostrando título, club y jugadores analizados (`/` y tool `list_games`).

---

## 4. Portabilidad y Despliegue (Windows / Linux ARM64)

- **Agnóstico al SO:** Rutas manejadas con `pathlib.Path`, detección automática de `ffmpeg` (`shutil.which` con fallback a `imageio-ffmpeg`), fuentes TrueType multiplataforma (`Arial`/`Segoe UI` en Windows, `DejaVuSans`/`LiberationSans` en Linux), e imports pesados (`cv2`, `numpy`, `PIL`, `yt_dlp`) cargados de forma diferida.
- **Cola segura en Raspberry Pi 5:** `ThreadPoolExecutor(max_workers=1)` serializa trabajos pesados para evitar contención de CPU/RAM.
- **Publicación vía Tailscale:** Funnel en HTTPS `:443` reenvía `/basket-scout` al servicio en loopback. `PUBLIC_BASE_URL` incluye el prefijo; API/MCP requieren Bearer por cliente. El acceso web es opcional, con `WEB_BASE_URL` de confianza, llave por persona y sesión de ocho horas. Véase el README para permisos y publicación.
