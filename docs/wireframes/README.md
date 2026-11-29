# Wireframes de la interfaz web

Wireframes de las pantallas del dashboard FastAPI de Basket Scout, en escritorio y móvil.

- **Lienzo interactivo (privado del dueño):** https://claude.ai/artifact/PCApHKd5BZAvv4fsH1oUti
- **Validación contra el código actual:** [VALIDACION.md](VALIDACION.md)

## Pantallas

| Archivo | Pantalla | Ruta actual en la app |
|---|---|---|
| `Main.dc.html` | Inicio: nuevo análisis (video → jugadores → períodos) + historial | `/` |
| `Progreso.dc.html` | Progreso del job con las etapas del pipeline | `/games/{job_id}` (sin `summary`) |
| `Dashboard.dc.html` | Dashboard del partido (interactivo: filtro por jugador y tipo, selección de jugada) | `/games/{job_id}` (con `summary`) |
| `Movil-Inicio.dc.html` | Inicio en móvil (390 px) | `/` |
| `Movil-Progreso.dc.html` | Progreso en móvil | `/games/{job_id}` |
| `Movil-Dashboard.dc.html` | Dashboard en móvil, con botón fijo "Descargar resumen para WhatsApp" | `/games/{job_id}` |

`canvas.json` guarda la posición de cada pantalla en el lienzo.

## Sobre los archivos

Los `.dc.html` son el formato de componentes del lienzo de diseño de Claude: dependen de su
runtime (`support.js`), así que **no se abren directamente en el navegador**. Sirven como
referencia de estructura, textos y estilos al implementar `app/templates.py`. Para verlos
renderizados, abre el lienzo.

## Estilo

Se toma la paleta que ya usa la app (`app/templates.py`):

| Uso | Color |
|---|---|
| Fondo | `#0b1120` |
| Paneles | `#111a2e` / `#0f172a` |
| Bordes | `#1e293b` / `#334155` |
| Texto / secundario | `#f1f5f9` / `#94a3b8` |
| Acento (acciones, en curso) | `#38bdf8` |
| Dorado (cifras, tiempos) | `#ffd23c` |

Tipografía: Inter para el texto y Barlow Condensed para títulos y cifras.

Los datos que aparecen (nombres, estadísticas, jugadas) son de ejemplo.
