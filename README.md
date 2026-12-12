# Basket Scout Pi

Servidor agnóstico (funciona igual en **Windows** y **Linux / Raspberry Pi 5 ARM64**) para analizar partidos de básquet juvenil/amateur:

- **MCP Server (`/mcp`)**: Recibe el link de YouTube + jugadores por analizar (`analyze_game`), reporta el progreso en vivo (`get_job_status`) y entrega el resumen verificado sin cargar videos ni imágenes en el chat (`get_game_summary`).
- **FastAPI Web Dashboard (`/games/{job_id}`)**: Interfaz web con reproductor HTML5 para ver cada clip MP4 anotado (títulos, flecha de seguimiento, aro en el piso), filtro multi-jugador y descarga directa para WhatsApp.

Si un análisis falla o se cancela, **Reanudar con los datos originales** conserva el mismo enlace y reutiliza los períodos preparados, los storyboards por período, los lotes escaneados, las jugadas auditadas y los clips terminados. La unidad interrumpida se vuelve a procesar. **Empezar desde cero** permite editar los datos y crea otro análisis sin modificar el anterior. Los análisis anteriores a esta función no tienen puntos de guardado. **Editar título** cambia el nombre en el historial y el resumen sin volver a procesar el video.

---

## 1. Configuración rápida (Windows y Linux / Raspberry Pi 5)

Copia `.env.example` a `.env` y coloca tu API key de Gemini:

```bash
cp .env.example .env
```

Edita `.env`:
```env
GEMINI_API_KEY=tu_api_key_aqui
GEMINI_SCAN_MODEL=gemini-3.8-flash
GEMINI_AUDIT_MODEL=gemini-4-carbon
HOST=127.0.0.1
PORT=8080
PUBLIC_BASE_URL=https://mi-pi.mi-tailnet.ts.net/basket-scout
WEB_BASE_URL=
```
Sustituye el host por el de tu Funnel. El prefijo `/basket-scout` forma parte de la URL pública; el proxy debe quitarlo **una sola vez** al reenviar a `http://127.0.0.1:8080` y conservar el encabezado `Host` público. No abras 8080 en el router. Para pruebas de la API local sin Funnel puedes usar `PUBLIC_BASE_URL=http://localhost:8080`.

Para usar Kimi en lugar de Gemini, configura `VISION_PROVIDER=kimi` y `KIMI_API_KEY` en el `.env` del servidor y reinicia el servicio. Las variables del proceso tienen prioridad sobre `.env`.

Con cualquier proveedor de visión, el progreso del escaneo muestra el proveedor, el modelo y el número de intento. Cada consulta de visión dispone de hasta 180 segundos en total, incluidos los reintentos. **Detener análisis** interrumpe también las consultas en curso. Si se agota el plazo, puedes reanudar el análisis sin repetir los lotes ya guardados.

La pantalla web de progreso muestra **Actividad del análisis** a la derecha (debajo del avance en pantallas estrechas). Guarda las últimas 100 actualizaciones con hora UTC y conserva el historial al reanudar. Si el análisis falla, **Descargar registro (.txt)** exporta esa actividad y un diagnóstico. Para errores del proveedor incluye el estado HTTP y, si están disponibles, el código, tipo y mensaje de error con credenciales y enlaces ocultos. No adjunta el cuerpo completo de la respuesta.

**La web viene deshabilitada.** Si confías en **todas** las aplicaciones del mismo origen HTTPS (incluida la que atiende `/` en 8002), establece `WEB_BASE_URL` igual a `PUBLIC_BASE_URL`. Una ruta no aísla aplicaciones en el navegador. Si 8002 no es de confianza, deja la web deshabilitada en ese nombre: configura otro nombre HTTPS de confianza en 443 que apunte al mismo backend, y usa su URL como `WEB_BASE_URL`. Claude conserva su endpoint actual en ambos casos.

---

## 2. Instalación y ejecución

Para analizar YouTube, Basket Scout prefiere video HLS de **1080p** y usa **720p** si no hay una pista de 1080p. El progreso de descarga indica la resolución elegida; también queda en el campo `height` del JSON junto al MP4 en `DATA_DIR/cache/youtube/`. Al reanalizar por primera vez tras esta actualización, se reemplaza la caché antigua de ese período sin tener que borrarla. El escaneo usa miniaturas de 480×270 cada tres segundos; el resumen anotado de YouTube sigue en 720p.

Al pedir un período se descargan los segmentos que se solapan con `[inicio, fin)`. Por ejemplo, si los segmentos duran cinco segundos, pedir del segundo 5 al 10 no descarga los segmentos 0–5 ni 10–15. Si un límite cae dentro de un segmento, se conserva entero y se usa su inicio real para calcular los tiempos de YouTube.

Para acreditar puntos y asistencias, el mosaico de 12 segundos solo sirve para localizar la jugada. El análisis revisa fotogramas consecutivos del video original en torno al pase, al lanzamiento y a la canasta. Si no se distingue quién tiró, no se suman puntos a ningún jugador; una asistencia visible se puede acreditar por separado. Los rebotes y las jugadas defensivas sin indicios de canasta no requieren esa segunda revisión.

En **Canastas y momentos revisados**, la columna **Evidencia → Ver fotogramas** enlaza los mosaicos JPEG enviados al modelo para cada momento, incluso si se descartó el clip. Las secuencias muestran los índices `F` y los tiempos del video; si se verificó una canasta, se indica su fotograma `F`. Estos enlaces requieren iniciar sesión en la web. Los análisis anteriores sin referencias guardadas muestran **Sin evidencia guardada**; hay que iniciar un análisis nuevo para registrar los enlaces.

### En Windows (PowerShell)
```powershell
python -m venv .venv
.venv\Scripts\Activate.ps1
pip install -r requirements.txt
```

### En Raspberry Pi 5 / Linux
```bash
sudo apt update && sudo apt install -y ffmpeg python3-venv
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
```

### Preparar accesos antes de arrancar

Ejecuta estos comandos desde el directorio del proyecto con la cuenta del servicio. En Linux usa una cuenta dedicada sin privilegios y un directorio privado; en Windows restringe el acceso del directorio a esa cuenta con las ACL del sistema.

```bash
python -m app.auth init
python -m app.auth issue entrenador web read analyze manage
python -m app.auth issue claude bearer read analyze
python -m app.auth issue estadisticas bearer read
python -m app.main
```

`init` no sobrescribe un registro existente. Sin registro válido, la aplicación no arranca. `issue` muestra **una sola vez** el secreto generado: entrégalo por un canal privado, no en la URL, repositorio, historial de comandos ni logs. El registro local almacena hashes, no secretos recuperables. Configura `CREDENTIALS_FILE` para otra ubicación. Los permisos son independientes: `read` para consultar partidos y clips en la web, `analyze` para encolar, `manage` para cancelar o borrar mediante web/API. Da `read` a quienes necesitan navegar por el sitio. No hay separación por equipo o partido; quien tenga lectura puede ver todos los partidos.

**Entrada de usuarios web:** abren la dirección `WEB_BASE_URL` en su móvil o PC, pegan su llave personal en el formulario y pulsan **Entrar**. No necesitan Tailscale ni un token de API. Tras el acceso vuelven al partido solicitado o al inicio. La sesión dura como máximo 8 horas; al salir hay que volver a introducir la llave. La sesión no autoriza la API pública ni `/mcp`.

```bash
python -m app.auth rotate entrenador web read analyze
python -m app.auth revoke claude
```

Rotar emite una nueva llave con los permisos indicados e invalida la anterior. Revocar quita el acceso sin reiniciar la Pi; las sesiones del titular dejan de servir. Usa un único proceso de servidor: las sesiones de navegador y la admisión de trabajos son locales al proceso.

---

## 3. Conectar por MCP (Claude Desktop / Antigravity / Gateway)

El [skill de Basket Scout](skills/basket-scout/SKILL.md) usa primero el servicio MCP: la app analiza el video y genera los clips, y el asistente explica el resultado. La [especificación](SPEC.md) describe el proceso automático.

Si el código falla, el asistente **resuelve manualmente la parte pendiente** con el material disponible. Por ejemplo, si falló la exportación de un clip, usa los tiempos ya verificados sin volver a contar las canastas. Entrega el resultado como manual, sin alterar el trabajo original. Si solo se perdió la respuesta al enviar el partido, primero comprueba si el trabajo sigue en curso para no duplicarlo.

Configura MCP Streamable HTTP en `https://mi-pi.mi-tailnet.ts.net/basket-scout/mcp` (443), con `Authorization: Bearer <secreto-del-cliente>` en **cada** petición. Usa el almacenamiento de secretos del cliente/gateway que configura el encabezado, no una llave web. Si tu conector no permite enviarlo, no publiques un endpoint anónimo como alternativa. La API en `/basket-scout/api/*` exige el mismo tipo de encabezado.

Tools disponibles:
- `analyze_game`: Encola un partido de YouTube y devuelve `job_id` y, si la web está habilitada, `dashboard_url`. Para permitir MP4 locales configura `LOCAL_MEDIA_DIR` en un directorio dedicado de grabaciones, sin secretos ni permisos de escritura para clientes. Máximo un análisis activo y dos en espera, compartidos entre las tres interfaces.
- `get_job_status`: Consulta el avance (`downloading`, `storyboards`, `auditing`, `rendering`, `completed`).
- `get_game_summary`: Devuelve puntos, asistencias, jugadas y consejos. Si la web está habilitada, incluye los enlaces a los MP4 y, cuando existe, `preview_url`: un JPG de hasta cuatro clips ya anotados para revisar flechas y anillos. También se muestra en el dashboard. Los análisis anteriores y los partidos sin clips no necesitan una vista previa.
- `list_games`: Lista todos los partidos procesados.

---

## 4. Publicación por etapas

1. Antes de actualizar, restringe **solo** el montaje público de Basket Scout o detén su proceso en 8080. No desactives todo el Funnel en 443 si `/` presta otro servicio. No reutilices una configuración previa con `HOST=0.0.0.0`.
2. Inicializa las credenciales y arranca en loopback. `GET /api/health` debe devolver `401` sin token y `200` con un Bearer de lectura. La respuesta incluye `commit` (el commit con el que arrancó el servidor), `dirty` (`true` si había cambios locales sin commit) y `started_at`. Compara `commit` con `git rev-parse HEAD` para saber si falta reiniciar tras un `git pull`. Revisa los trabajos previos y logs existentes por actividad inesperada.
3. Restaura el montaje y comprueba desde fuera de tu LAN: Claude inicializa y lista con `read`, no puede lanzar análisis sin `analyze`; sin Bearer, `/basket-scout/mcp` responde `401`. Un visitante sin sesión no puede leer un partido ni descargar un clip; con llave, navegación, reproducción y descargas permanecen bajo la URL web. Verifica que `:8080` no sea accesible por Internet y que `/` siga sirviendo 8002.
4. Si algo falla, retira **solo** el montaje de Basket Scout o detén 8080 hasta corregirlo. No regreses a la versión sin autenticación mientras siga publicada.

## 5. Pruebas automáticas

```bash
pytest -v
```

## Licencia

El código de Basket Scout Pi se distribuye bajo la [licencia MIT](LICENSE).
Esta licencia no otorga derechos sobre las grabaciones de los partidos.
