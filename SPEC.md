# SPEC — Arquitectura Anti-Alucinación de Basket Scout

**Basket Scout** analiza partidos de básquet juvenil/amateur y verifica las atribuciones con evidencia del video. La app es la vía principal; el [skill de Basket Scout](skills/basket-scout/SKILL.md) consulta el servicio por MCP y solo asume trabajo manual si un fallo técnico impide entregar el resultado.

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
| **Detección de jugadas candidatas** | El escaneo señala cambios de marcador, posibles canastas y acciones de los jugadores seguidos. Una señal localiza una jugada; no demuestra quién anotó. |
| **Localización sobre el aro ofensivo** | Para cada candidata se recorta el 65 % del ancho hacia el aro atacado (`LEFT` o `RIGHT`) y se generan 12 muestras en una grilla `4x3` (12 s). |
| **Puntos y asistencias por separado** | La atribución requiere fotogramas consecutivos del pase o lanzamiento y de la canasta. Si no se puede identificar un rol, no se acredita ese rol. |
| **Separación de escaneo y auditoría** | El modelo de escaneo busca jugadas en los storyboards. El de auditoría localiza la acción en el mosaico y verifica las posibles anotaciones en fotogramas consecutivos. |
| **Cero imágenes/videos en el chat MCP** | Las tools MCP (`get_job_status`, `get_game_summary`) devuelven únicamente texto/JSON estructurado y la URL de FastAPI para reproducir los MP4 en navegador. |

---

## 3. Pipeline Verificado en 6 Fases

### Fase 1 — Perfil del Partido y Roster Multi-Jugador
- Entrada vía MCP (`analyze_game`), API REST (`POST /api/games`) o formulario web (`/`).
- Parámetros clave: `source` (URL de YouTube o MP4 local), `title`, `team_name_on_scoreboard`, lista `players` (uno o varios jugadores con colores de flecha distintos) y `periods` opcionales (`start_sec`, `end_sec`).

### Fase 2 — Descarga Paralela HLS (Sin Throttling)
- YouTube limita descargas progresivas/DASH (`format 136`/`137`) tras ~20 MB.
- El pipeline prioriza video HLS a 1080p y usa 720p si no hay 1080p. Selecciona el audio por separado y descarga en paralelo los segmentos que se solapan con `[inicio, fin)`. Remuxea con `ffmpeg -c copy` conservando el inicio del primer segmento de video (`yt_offset`). Si la caché no usa las políticas actuales de calidad, audio e intervalo, ese período se vuelve a descargar cuando se solicita.

### Fase 3 — Storyboards de 3 Segundos (`GEMINI_SCAN_MODEL`)
- `OpenCV` extrae 1 frame cada `3.0 s`. Se guarda una hoja `4x5` a la vez: 20 miniaturas de `480x270` por hoja de `1920x1350`, rotuladas con `YT MM:SS | +MM:SS`.
- `GEMINI_SCAN_MODEL` devuelve JSON estricto con:
  - `attack_direction`: `"LEFT"` o `"RIGHT"` por período.
  - `scoreboard_increments_yt_sec`: segundos exactos donde sube el marcador del club.
  - `notable_hustle_yt_sec`: jugadas clave de rebote, defensa o errores corregibles.

### Fase 4 — Localización y verificación
- La grilla `4x3` (`1920x810`) localiza la acción en los 12 segundos anteriores. Un incremento del marcador o una posible canasta/asistencia requiere revisar secuencias consecutivas al FPS de la fuente; para jugadas no anotadoras basta con la grilla. Si el marcador es tardío se puede ampliar la búsqueda una vez dentro del período.
- Se verifican por separado el tirador que suelta el balón que entra y el autor del pase que conduce a la canasta. Un rol dudoso queda sin atribuir aunque solo haya un jugador seguido. La jugada conserva su categoría, jugadores, título, consejo y coordenadas para las anotaciones.
- Coordenadas de las flechas: cada cuadro de la grilla lleva su número (`0`–`11`) y el localizador devuelve `keyframes` con `tile_idx` y `x`, `head_y`, `feet_y` en píxeles dentro de ese cuadro de `480x270`. El código toma el tiempo del fotograma exacto de ese cuadro y convierte la posición a un marco de referencia de `1280x720` del video completo (`x = x0 + x·ancho_recorte/480`, `y = y·alto/270`). Los keyframes incompletos, fuera de la grilla o con valores no numéricos se descartan sin detener el análisis.
- `summary.candidate_audit` guarda cada momento revisado, haya clip o no: una fila por canasta (las candidatas que llegan al mismo fotograma de canasta se cuentan una vez), con origen (`MARCADOR` o `JUGADA`), si se verificó cuadro a cuadro, puntos, anotador, asistente, fotograma de la canasta y clip. Así quedan visibles las canastas de compañeros y las subidas del marcador sin canasta verificable.

### Resumen por jugador
- Tras la auditoría, una sola llamada de texto al modelo de auditoría redacta para cada jugador configurado un resumen (`summary`, 2 a 4 oraciones sobre los períodos analizados) y hasta tres `strengths` e `improvements`, frases generales sobre patrones de juego, no sobre un fotograma.
- El modelo recibe solo los períodos con sus minutos, las estadísticas y las jugadas verificadas de cada jugador. Cada fortaleza o aspecto a mejorar debe apoyarse en `play_id` de jugadas verificadas de ese jugador; esa evidencia no se muestra, pero lo que no la tiene se descarta. Un jugador sin jugadas verificadas queda sin resumen.
- Si la llamada falla, el análisis termina igual y queda una nota de auditoría; la cancelación del trabajo no se ignora.

### Fase 5 — Corte, Anotación Visual y Master MP4
- `FFmpeg` corta cada jugada conservando la ventana auditada y tres segundos posteriores, dentro del material disponible. Para YouTube se conserva la fuente de mayor calidad para el análisis y se dibujan las anotaciones en la salida de 720p.
- `OpenCV + Pillow` dibuja por frame:
  - Banner superior estilo TV sin solapamientos (badge de categoría, título, tip `Entrenador:`, período y `YT MM:SS`).
  - Flecha pulsante con dorsal (`#XX`) y elipse en el piso interpolada linealmente entre keyframes para cada jugador presente en la jugada; las coordenadas de referencia (`1280x720`) se escalan al tamaño real del clip.
- Se codifica con `libx264` + audio original `aac` y se concatena `Resumen_Anotado.mp4`.
- Una hoja `preview_clips_annotated.jpg` reúne fotogramas de hasta cuatro clips terminados para revisar sus anotaciones. Aparece en el dashboard y como enlace en el resumen MCP si la web está habilitada; no se genera sin clips.

### Fase 6 — Entrega Desacoplada (MCP + FastAPI)
- **FastAPI (`/games/{job_id}`):** Dashboard interactivo con selector multi-jugador (`Todos`, `#10 ...`), KPIs, reproductor HTML5 con soporte de seeking (`FileResponse`) y descarga directa de MP4.
- **Distancia estimada:** `minutes_played` es la duración real de los períodos pedidos, recortada a lo que el video cubre (incluye las pausas dentro del período). La distancia es `minutes_played × 112–118 m/min` (`estimated_distance_low_m` / `_high_m`, con 115 m/min en `estimated_distance_m`), el mismo ritmo del análisis manual original. Sin períodos (video completo) no hay minutos jugados conocidos: `minutes_played` queda `null`, la distancia en 0 y el dashboard no la muestra. Todos los jugadores seguidos comparten los mismos períodos, así que con varios jugadores se muestra la estimación por jugador, nunca una suma.
- **Historial persistente:** El estado y el resumen automático se guardan en `data/jobs/<job_id>/status.json`. Los clips y la vista previa son archivos separados.

### Recuperación manual por el skill

El skill no ejecuta un análisis en paralelo. Si se pierde la respuesta de `analyze_game`, comprueba el `job_id` con `get_job_status` o busca el partido con `list_games` antes de asumir que falló. Un trabajo en cola o en curso, una cola llena, un acceso denegado o una cancelación no activan la recuperación manual.

Si el servicio no está disponible antes del envío o un trabajo falla y no puede terminar, el skill reutiliza lo ya verificado y completa **solo la parte pendiente** con material autorizado. Si falta la grabación, el intervalo o el resumen necesario, pide ese insumo concreto.

| Si falló… | Qué hace el skill |
|---|---|
| La auditoría visual | Revisa los períodos solicitados y registra los tiempos y la evidencia. Aplica la misma regla de atribución que la app: verifica tirador y pasador por separado en fotogramas consecutivos, deja sin atribuir los roles dudosos y cuenta cada canasta una sola vez. |
| La exportación de medios | Usa los tiempos verificados para producir solo el clip, resumen de video o JPG faltante. Comprueba que se pueda abrir y que las marcas correspondan al jugador. Si no puede exportarlo, entrega los tiempos útiles, no un enlace ficticio. |

El skill entrega el resultado como **manual** o **manual parcial**, indicando qué pudo revisar y qué quedó pendiente. No sobrescribe el resultado automático, no marca el trabajo como completado en MCP ni lanza uno de reemplazo sin confirmación del usuario.

---

## 4. Portabilidad y Despliegue (Windows / Linux ARM64)

- **Agnóstico al SO:** Rutas manejadas con `pathlib.Path`, detección automática de `ffmpeg` (`shutil.which` con fallback a `imageio-ffmpeg`), fuentes TrueType multiplataforma (`Arial`/`Segoe UI` en Windows, `DejaVuSans`/`LiberationSans` en Linux), e imports pesados (`cv2`, `numpy`, `PIL`, `yt_dlp`) cargados de forma diferida.
- **Cola segura en Raspberry Pi 5:** `ThreadPoolExecutor(max_workers=1)` serializa trabajos pesados para evitar contención de CPU/RAM.
- **Publicación vía Tailscale:** Funnel en HTTPS `:443` reenvía `/basket-scout` al servicio en loopback. `PUBLIC_BASE_URL` incluye el prefijo; API/MCP requieren Bearer por cliente. El acceso web es opcional, con `WEB_BASE_URL` de confianza, llave por persona y sesión de ocho horas. Véase el README para permisos y publicación.
