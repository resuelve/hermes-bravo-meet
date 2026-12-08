---
name: bravo-meet-close
description: "Use when closing a Meet session: resumen + archive."
version: 1.1.0
author: Bravo CTO
license: MIT
metadata:
  hermes:
    tags: [meet, workspace, archive, transcript, meetings]
    related_skills: [google_meet, google-meet-ops, bravo-workspace-structure]
---

# Cerrar y archivar una sesión de Meet

Procedimiento para cerrar una reunión de Google Meet y archivarla en `~/Workspace/Meetings/`.
El plugin `bravo-meet` produce el transcript crudo y el estado; esta skill gobierna el cierre:
destilar, resumir, archivar e indexar. El área y sus convenciones viven en `Meetings/README.md`.

## Cuándo usar

- Una sesión de Meet terminó (`hermes meet stop`) y hay que dejar registro.
- Te piden «resume la reunión y guárdala» o «archiva la sesión».

## Flujo de cierre

1. **Cerrar:** `hermes meet stop` (deja el bot limpio; el transcript queda en
   `~/.hermes/workspace/meetings/<codigo>/transcript.txt`).
2. **Destilar:** corre `scripts/distill_transcript.py <transcript_crudo> <salida>` — convierte los
   snapshots duplicados en turnos limpios (mismo hablante, hueco ≤4 s, línea más larga).
3. **Resumir:** escribe `resumen.md` con encabezado (código Meet, horario — `joinedAt`/`lastCaptionAt`
   de `status.json` —, participantes) y por tema: qué se dijo, decisiones, pendientes **por
   responsable**. Marca como aproximado lo dudoso del audio. Al terminar, escanea el archivo en busca
   de caracteres no latinos (regex CJK): corrígelo antes de archivar.
4. **Crear carpeta:** `Meetings/<año>/<mes>/<AAAA-MM-DD>-<slug-del-tema>/` (minúsculas, sin acentos).
   El código Meet va en el encabezado del resumen, no en el nombre.
5. **Dejar los artefactos:** `resumen.md` + `transcript.txt` (destilado) dentro de la carpeta.
6. **Indexar:** fila nueva en `Meetings/INDEX.md` (fecha · carpeta · tema · participantes) en el mismo
   cambio.

## Lo que NO se archiva

`status.json`, `dom_debug.json`, `mic_log.jsonl`, audio y avatar son estado efímero del runtime del bot
(`~/.hermes/workspace/meetings/<codigo>/`); no entran al workspace ni viajan por Syncthing. El
transcript crudo tampoco: queda unos días en el runtime; para fidelidad completa se archiva en
`~/Backup/meetings/<año>/`.

## Revisión de sensibilidad

Antes de archivar, escanea el transcript por patrones (credenciales `api[_-]?key`/`sk-…`, contraseñas,
tokens/bearer, tarjetas/CVV) y reporta los conteos. Si trae credenciales, tokens o información muy
sensible (personal/legales), **avisa y decide con el dueño** si se archiva u omite — el workspace se
sincroniza a todas las máquinas. Los **términos comerciales** (precios, take rate, presupuestos) no
bloquean el archivo: se conservan y se anota su presencia en una sección «Sensibilidad» del resumen.

## Pitfalls

- **El transcript crudo acumula snapshots** (~600 KB de texto repetido por sesión de 70 min). Destilar
  antes de archivar; la comparación de extensión debe ser **case-insensitive** o los turnos se
  fragmentan.
- **La atribución cae en el nombre del dueño** (el bot hereda el nombre de la cuenta): en modo
  **transcribe** el bot no habla, así que las líneas con el nombre del dueño son su plática real —
  cuéntala como conversación; en modo **realtime** sí pueden ser eco del bot (el rótulo «Tú» lo filtra).
- **Scratch se limpia a las 24 h:** los artefactos del cierre se escriben directo en `Meetings/`, no en
  `~/.hermes/cache/scratch`.
- **Un índice que miente es peor que no tenerlo:** la fila de `INDEX.md` se agrega en el mismo cambio
  que crea la carpeta.