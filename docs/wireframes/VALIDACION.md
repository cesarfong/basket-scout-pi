# Validación: ¿el backend genera lo que muestra el wireframe?

Revisión de cada elemento de los [wireframes](README.md) contra lo que hoy producen
`app/models.py`, `app/jobs.py` y `app/pipeline.py`.

**Leyenda:**
- ✅ **Disponible:** el dato ya existe en `JobState` / `GameSummary`.
- 🟡 **Derivable:** se puede calcular en la plantilla o en el navegador, sin tocar el backend.
- ⚠️ **Existe pero está mal calculado:** ver [Problemas encontrados](#problemas-encontrados).
- ❌ **Falta:** el backend no lo genera; hay que agregarlo.

## 1. Inicio (`/`)

| Elemento del wireframe | Estado | De dónde sale |
|---|---|---|
| Link de YouTube / MP4, título, sigla del marcador | ✅ | `AnalyzeGameRequest.source`, `title`, `team_name_on_scoreboard` |
| Editor visual de jugadores (nombre, dorsal, posición, equipo, camiseta, zapatillas, medias, color de flecha) | ✅ | `PlayerProfile`: todos los campos existen; hoy solo se cargan como JSON |
| Bloquear colores de flecha ya usados | 🟡 | `arrow_color` de los otros jugadores |
| Períodos en mm:ss | 🟡 | `PeriodRange.start_sec` / `end_sec`; la conversión mm:ss → segundos va en el navegador |
| Miniatura del video | 🟡 | El ID de YouTube se extrae del link (igual que `extract_youtube_id`) |
| Título y duración del video al pegar el link | ❌ | Requiere un endpoint nuevo con `yt_dlp.extract_info` |
| Historial: título, estado, %, club, jugadores, fecha | ✅ | `JobState.title`, `stage`, `progress_pct`, `request`, `created_at` |
| “14 jugadas” en partidos listos | ✅ | `len(summary.plays)` |
| Duración exacta del resumen MP4 | ❌ | No se guarda; solo se puede aproximar con clips × 12 s |
| Mensaje de error | ✅ | `JobState.error` |
| Botón “Reintentar” | 🟡 | Reenviar `JobState.request` a `POST /api/games` (crea un job nuevo) |
| “En cola · posición N” | 🟡 | Orden por `created_at`; la cola procesa de a uno (`max_workers=1`) |
| Buscador de partidos | 🟡 | Filtro en el navegador |
| Endpoint MCP | ✅ | `Settings.public_base_url` |

## 2. Progreso (`/games/{id}` mientras corre)

| Elemento del wireframe | Estado | De dónde sale |
|---|---|---|
| Porcentaje y barra | ✅ | `progress_pct` |
| Etapas del pipeline (descarga, storyboards, auditoría, render, listo) | ✅ | `JobStage` |
| Mensaje actual | ✅ | `message` (solo el último) |
| “Subida del marcador 9 de 14” y avance dentro de la auditoría | ❌ | El bucle de la fase 2 (`pipeline.py`, `_audit_with_gemini`) no llama a `on_progress`, así que el % queda congelado mientras se auditan todas las jugadas de un período |
| Dirección de ataque por período mientras corre | ❌ | Solo aparece al final, en `summary.scoring_audit_notes` |
| Jugadas verificadas / descartadas | ❌ | Cuando `include_clip` es `false` la jugada se descarta sin dejar rastro |
| Registro de eventos | ❌ | `message` se sobrescribe en cada paso; no hay historial |
| Duración de cada etapa | ❌ | Solo existen `created_at` / `updated_at` del job |
| Etapa en la que falló un job | 🟡 | Al fallar, `stage` pasa a `failed`; se infiere por `progress_pct` |
| Refresco automático | ✅ | Recarga cada 4 s |

## 3. Dashboard (`/games/{id}` completado)

| Elemento del wireframe | Estado | De dónde sale |
|---|---|---|
| Título, períodos, fecha, link a YouTube | ✅ | `summary.title`, `periods_analyzed`, `created_at`, `youtube_id` |
| Descargar resumen MP4 | ✅ | `summary.master_video_filename` |
| Selector de jugadores con su color | ✅ | `summary.player_stats` + `request.players[].arrow_color` (unidos por dorsal) |
| KPI Puntos directos | ⚠️ | `points` (problema 1) |
| KPI Asistencias | ⚠️ | `assists` (problema 1) |
| KPI Puntos creados | ⚠️ | `points_created` (problema 2) |
| KPI Rebotes, Robos y tapones | ✅ | `rebounds`, `steals_blocks` (se cuentan por categoría de jugada) |
| KPI Distancia estimada | 🟡 | `minutes_played` × 112–118 m/min; solo con períodos (problema 3, resuelto) |
| Reproductor del clip anotado, “Descargar clip”, “YouTube 12:34” | ✅ | `clip_filename`, `yt_sec`, `yt_timestamp` |
| Lista de jugadas: categoría, período, tiempo, título, consejo, dorsales | ✅ | `PlayEvent` |
| Filtro por tipo de jugada | 🟡 | `PlayEvent.category` |
| “Pase de #10 para la bandeja de #7” (quién asistió y quién anotó) | ❌ | `player_numbers` no distingue roles (problema 1) |
| Resumen, Fortalezas / A mejorar por jugador | ✅ | `summary`, `strengths` e `improvements` de `PlayerSummaryStats`, redactados desde las jugadas verificadas |
| Notas de auditoría: dirección de ataque | ✅ | `scoring_audit_notes` (“P2: equipo ataca aro RIGHT”) |
| Notas de auditoría: jugadas descartadas y motivo | ❌ | No se registran |

## Problemas encontrados

Estos problemas afectan los números que muestra el dashboard, no solo la interfaz.

1. **Atribución de puntos y asistencias** (`pipeline.py`, bucle `for num in play.player_numbers`):
   `is_direct_points` e `is_assist` se suman a **todos** los dorsales de la jugada. En una
   asistencia de #10 a #7 con `player_numbers = ["10", "7"]`, ambos reciben la asistencia y,
   si `is_direct_points = 2`, ambos reciben 2 puntos.
   **Propuesta:** agregar `scorer_number` y `assist_number` a `PlayEvent` y pedirlos en el
   prompt de auditoría.
2. **Puntos creados** (`st.points_created += 2`): siempre suma 2, aunque la asistencia sea
   para un triple. Se resuelve con el punto anterior: sumar el valor del tiro asistido.
3. **Distancia estimada** (`estimated_distance_m = len(period_videos) * 1150`): es un valor
   fijo por período, no una medición. Mostrarlo choca con el principio anti-alucinación del
   [SPEC](../../SPEC.md).
   **Propuesta:** ocultarlo hasta que se calcule de verdad (por ejemplo, desde los keyframes).
   **Estado:** resuelto. La distancia se calcula con los minutos reales de los períodos pedidos
   (`minutes_played`) a 112–118 m/min y se muestra como rango estimado. Sin períodos no se
   calcula ni se muestra. Sigue siendo una estimación por ritmo, no una medición del recorrido.
4. **Cobertura de la fase 3** (`stage1` recibe `sheets[:6]`): solo se envían las primeras 6
   hojas de storyboard (6 × 20 frames × 3 s = **6 minutos por período**).
   - Un período de 8:17 (ej. 609–1106 s) pierde sus últimos 2 minutos.
   - Con “todo el video” (período `FULL` de 0 a 7200 s) solo se analizan los primeros 6 minutos del partido.

   **Propuesta:** enviar las hojas en lotes de 6 y unir los resultados.
5. **Video completo sin períodos:** se detecta una sola dirección de ataque para todo el
   partido, aunque los equipos cambian de aro en el entretiempo (SPEC §1.2).
   **Propuesta:** pedir siempre los períodos, o detectar la dirección por bloques.

## Cambios propuestos en el backend (por prioridad)

1. Cobertura completa de storyboards (problema 4).
2. Roles en `PlayEvent`: `scorer_number`, `assist_number` y valor del tiro (problemas 1 y 2).
3. Progreso fino durante la auditoría:
   - llamar a `on_progress` dentro del bucle;
   - agregar a `JobState` los contadores `candidates_total`, `verified` y `discarded`;
   - agregar a `JobState` una lista `events` con `{at, stage, text}` para el registro y la duración de cada etapa.
4. Motivo del descarte: agregar `reason` a la respuesta de la fase 2 y guardarlo en
   `scoring_audit_notes`.
5. ~~`strengths` / `improvements`: una llamada final al modelo de auditoría, solo con texto, a
   partir de las jugadas ya verificadas.~~ Hecho, con un resumen por jugador (`summary`).
6. ~~Distancia: quitarla del modelo o calcularla de verdad (problema 3).~~ Hecho con minutos de período.
7. Opcional: endpoint de metadatos del video (título y duración) para la vista previa.

## Qué implementa hoy `app/templates.py`

La plantilla nueva implementa todo lo marcado ✅ y 🟡. Los elementos ❌ **no se muestran**, para
no presentar datos inventados. La distancia estimada aparece solo cuando hay períodos, como
rango y con su base (minutos × m/min) a la vista. El panel de cada jugador muestra su resumen
y las secciones *Fortalezas / A mejorar* cuando el modelo pudo redactarlos con evidencia.
