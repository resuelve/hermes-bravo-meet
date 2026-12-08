---
name: google-meet-ops
description: "Use when operating the Meet bot: auth, stuck, voice, avatar."
version: 1.0.0
author: Bravo CTO
license: MIT
metadata:
  hermes:
    tags: [meet, google-meet, bot, transcripcion, realtime, diagnostico]
    related_skills: [google_meet, bravo-meet-close]
---

# Operar el bot de Meet: autenticar, diagnosticar, voz y cámara

Complementa la skill general `google_meet` (uso de la herramienta). Esta cubre el
operario robusto del plugin Bravo (`bravo-meet`, fork de google-meet 0.4.0): sesión
autenticada, bot stuck, monitor en vivo, voz/realtime y cámara avatar.

## Cuándo usar

- Hay que entrar a una reunión (transcribir o hablar en vivo) con la cuenta del dueño.
- El bot queda stuck (`inCall=false` sin error), se niega la admisión, o hay que (re)crear la sesión.
- Hay que monitorizar la llamada en vivo (esperar a que entre alguien, resumir lo que se platica).
- Falla la voz (realtime), el wake word, o la cámara avatar.

## Sesión autenticada (entrar como el dueño, no como invitado)

- La sesión vive en `~/.hermes/workspace/meetings/auth.json`. **Solo la CLI `hermes meet join <url>`
  la pasa al Chromium**; la herramienta del agente `meet_join` entra como invitado (sin auth_state).
- Se crea con `hermes meet auth` (Chromium headed en la pantalla del bot); guarda al detectar la cookie
  `SID`. Verificación: `auth.json` existe y trae `SID`/`SSID`/`LSID`.
- **Pitfall X**: lanzarlo desde wrapper background+pty pierde `XAUTHORITY`. Fixe `DISPLAY=:20` y
  `XAUTHORITY=/home/bravo/.hermes/bot-desktop/Xauthority` en el entorno.
- **Proceso en background**: el pid real del bot está en `status.json` (campo `pid`), no en el pid del
  CLI padre. Para detenerlo: `kill <bot_pid>` o `meet_leave`.

## Bot stuck: diagnóstico rápido

Síntoma: bot vivo (pid existe), `joinAttemptedAt` puesto, pero `inCall=false`, sin `error`, sin lobby.

- **Ruta autenticada (CLI)**: la cuenta ya tiene sesión activa en esa reunión (otra pestaña/dispositivo).
  Aparece "Ya puedes unirte" + botón **"Unirse también"** (segunda sesión, no traslada la llamada).
  Verifica `status.joinAction` = `Unirse también`; nunca se pulsa **"Cambiar aquí"** (traslada la
  llamada del dueño).
- **Ruta invitado (herramienta `meet_join`)**: la reunión está cerrada ("No puedes unirte"). Fix: usar
  la ruta autenticada, o pedir admisión al organizador.
- **Regresión del probe**: si `inCall` nunca pasa a `true`, revisa `page.evaluate(_ADMISSION_PROBE_JS)`
  (un error de sintaxis en el JS hace que el probe devuelva siempre `False` → "lobby timeout").
- El Chromium del bot usa `--remote-debugging-pipe` (sin puerto TCP): no hay CDP por red. Para ver la
  pantalla, reproduce con un Chromium headed + `storage_state=auth.json`, screenshot y `vision_analyze`.

## Desconexión silenciosa: `inCall=true` con el bot ya fuera

- `status.json` puede quedar obsoleto tras una caída de Meet. **La verdad es el DOM**, y el monitor la
  publica sola: si `meet_status` trae `activity.phase` en `removed` / `call_ended` / `ended` /
  `page_closed`, el bot ya no está en la llamada aunque `inCall` siga en `true`. Para el detalle crudo:
  `touch <out_dir>/dump.request` → `dom_debug.json` con `participants: []` y `captionRegionFound: false`.
  Nunca reportes «sigo dentro» solo con `status.json`.
- **Recuperación limpia**: `hermes meet stop` → confirmar que murieron el `pid` y el Chromium del perfil
  `playwright_chromiumdev_profile-*` → relanzar `hermes meet join <url> --mode realtime --greeting ""`.
- **Watcher de subtítulos**: resetea su estado de longitud a `0 0` antes de reentrar (el transcript
  reinicia vacío y un watcher con longitud vieja nunca dispara).
- **Verificación de proceso**: `pgrep -f <patrón>` casa con el propio wrapper del agente; confirma la
  muerte con `kill -0 <pid>` o un patrón distintivo (el `--user-data-dir` del Chromium del bot).

## Monitorizar la llamada en vivo

- El estado vivo vive en `<out_dir>` = `~/.hermes/workspace/meetings/<clave-del-URL>/`: `status.json`,
  `activity.json`, `dom_debug.json`, `mic_log.jsonl`, disparadores `dump.request` / `screenshot.request`.
  No busques `status.json` en el padre de `meetings/`.
- **Monitor por defecto (no lo lances tú)**: el bot publica `activity.json` cada ~15 s mientras hay
  reunión, y `meet_status` lo devuelve en la clave `activity`. Trae `phase` (`joining`/`lobby`/`in_call`/
  `alone`/`removed`/`call_ended`/`ended`), `participants` (`count` crudo de tiles
  `[data-participant-id]`, `names`, `humans` sin los tiles `Tú`/`You`) y `activity` (`recent`: últimas
  captions, `snippet`: resumen de una línea). Un poll de `meet_status` cada ~15 s basta: no hace falta
  `dump.request` ni watcher para saber quién está ni qué se habla.
- **Detectar que entró alguien**: `activity.participants.count` (o `humans`) subiendo entre dos polls de
  `meet_status`. Con sesión autenticada el bot hereda el nombre del dueño y su tile cuenta como 1:
  «entró alguien» = tiles ≥ 2, nunca «dos tiles con el mismo nombre». `dump.request` → `dom_debug.json`
  queda solo como diagnóstico cuando el conteo no cuadre con lo que ves.
- **Actividad de plática**: `activity.activity.recent` / `snippet` / `secondsSinceCaption`; el detalle
  completo sigue en `transcript.txt`. Las filas del bot salen etiquetadas `Tú`: no las cuentes como
  plática de terceros.
- **Esperar un evento sin bloquear**: si necesitas reaccionar en el segundo, watcher con
  `terminal(background=true)` que sondea `activity.json` cada ~12 s y **sale** con una línea marcador
  (`SOMEONE_JOINED`, `MEETING_ENDED`). Dos reglas: **(1)** escribe el marcador también en
  `<out_dir>/watch_result.txt` (la notificación puede no llegar); **(2)** lee el pid del bot de
  `status.json` en cada iteración, nunca lo fijes al lanzarlo.
- **Entregable «entra y espera»**: avisar en cuanto entre alguien y mandar resúmenes breves y periódicos
  de lo que se platica; no limitarte a confirmar la entrada.
- **Resumen bajo demanda**: cierra con `hermes meet stop`, mata los watchers, destila el transcript y
  guarda `resumen.md` (ver skill `bravo-meet-close`). Entrega por temas y marca como aproximado lo
  dudoso del audio.

## Transcripción: destilar los snapshots

- La transcripción cruda acumula texto: cada línea es un **snapshot acumulativo** que crece palabra a
  palabra y atribuye a `Unknown`. Para presentar: agrupa líneas consecutivas del mismo hablante con
  hueco ≤4 s en un turno y **quédate con el snapshot MÁS LARGO de cada turno**. NO dedupes por
  `startswith` ni concatenes (los cambios de mayúscula rompen el match y generan texto repetido).
  Filtra turnos triviales (<12 caracteres o rellenos). Script: `scripts/distill_transcript.py`.

## Voz / realtime

- Requiere la llave de OpenAI (`hermes meet setup`) y `pulseaudio-utils`. Los nodos remotos soportan
  **solo transcribe**, no realtime.
- **Pitfall del `-`**: `paplay`/pacat no acepta `-` como archivo; pasa **sin FILE** (lee stdin).
  Síntoma engañoso: `speaker.pcm` crece y `audioBytesOut` sube pero no hay `paplay` y el mic está mudo.
- **Verificar que la voz entra**: grabar el device virtual y medir RMS (`parec --device=hermes_meet_src
  --rate=24000 --format=s16le --channels=1 --file-format=raw > mic.raw`, RMS por ventana de 0.5 s).
- **Saludo al entrar**: `HERMES_MEET_GREETING` o `--greeting`; se encola una sola vez ~2 s después de la
  admisión. Estado: `greetingSentAt` en `status.json`. No se saluda en modo transcribe.
- **Lectura literal vs. respuesta**: `speak(text)` exige lectura literal («Di exactamente esto…»); sin
  eso el modelo *responde* y acorta. `respond()` compone.
- **El modelo de voz no tiene reloj**: preguntado por la fecha contestó «septiembre» en diciembre.
  `_instructions_with_now()` añade a las instrucciones del día: «hoy es <día> <n> de <mes> de <año>,
  HH:MM, hora de Ciudad de México».

## Micrófono, mute y turno de voz

- **`Desactivar micrófono` contiene `activar micrófono`**: selectores por subcadena casaban el botón de
  mutear como «desmutear» y cada revisión **silenciaba** al bot. Arreglado con regex `(?<!\w)` y
  validación del `aria-label` real. Cualquier selector nuevo por subcadena necesita la doble validación.
- **Estado del micrófono en `status.json`**: `micMuted`, `micRepairs`, `micUnmuteStuck` (3 intentos sin
  efecto), `micButtons`, `mic_log.jsonl`.
- **Nunca mutearse**: en realtime `_prepare_av()` no toca el micrófono y llama a `_ensure_mic_on()`; en
  transcribe silencia ambos.
- **Permiso antes de hablar**: el speaker llama a `_request_speak_permit()` antes de cada frase y espera
  el `permit_granted` del drain loop (que lee y desmutear si hace falta). La cola no se consume sin
  permiso, así la frase no se pierde.

## Wake word («hermes») — contestar siempre

- `HERMES_MEET_WAKE_WORD` (default `hermes`). Una caption de una persona que contiene la palabra se
  encola como `{"ask": texto}` y el speaker la manda a `RealtimeSession.respond()` (compone la respuesta).
- **Pitfall**: Meet atribuye los subtítulos como `Unknown`. Filtrar `Unknown` como «eco» mata el wake
  word; el eco se descarta por tiempo (`speaking_until`), `last_audio_out_at` reciente y cooldown (8 s).
- **Pausa de asentamiento** (1.5 s): se responde a la última versión de la caption, no a cada mutación.
- **Verificar que contestó**: `lastWakeAt`/`lastBargeInAt` no prueban audio; confirma `audioBytesOut > 0`.
  Un `invalid_request_error` `response_cancel_not_active` significa que `respond()` no compuso nada —
  el wake word se detectó pero el bot no habló. Reporta el fallo en vez de dar por contestado.

## Quién habla: nombres en subtítulos y participantes

- **El nombre está en la fila del subtítulo** (DOM es-419): `div.nMcdL` → `div.adE6rb` (avatar +
  `div.KcIKyf > span.NWpY1d` con el nombre) → texto en `div.ygicle`. Sin `div.nMcdL`/`div.ygicle` el
  observer cae al respaldo y **todo sale `Unknown`**. Región: `div.vNKgIf[aria-label="Subtítulos"]`.
- **La voz propia se etiqueta `Tú`** (o `You`): eso es lo que filtra el eco, no el nombre.
- **Con sesión autenticada el bot hereda el nombre del dueño**: el nombre no distingue bot de humano;
  «Tú» sí. Los tiles salen de `[data-participant-id]`.
- **Diagnóstico sin reiniciar**: `touch <out_dir>/dump.request` → `dom_debug.json` con participantes,
  filas de subtítulos y región. Úsalo antes de adivinar selectores.

## Cámara avatar (GIF animado)

- **El avatar viaja con el plugin**: `assets/avatar.gif` dentro del paquete; la cámara es siempre ese
  archivo (fijo en código). Un `.y4m` suelto en el home no sirve (se pierde al reinstalar).
- **`--use-file-for-fake-video-capture` NO se usa sola**: Chromium solo la lee con
  `--use-fake-device-for-media-stream`, que vuelve falso el micrófono. La imagen entra por una cámara
  real: `v4l2loopback` + `ffmpeg` (`-re -stream_loop -1 -f v4l2 /dev/videoN`). Micrófono:
  `PULSE_SOURCE=hermes_meet_src`.
- **`exclusive_caps=1` es obligatorio**: con `0` el nodo se anuncia como salida y `enumerateDevices`
  devuelve cero cámaras («No se encontró una cámara»). Con `1` Chromium lista «Hermes Avatar» (640x480).
- **El alimentador corre antes de Chromium** y hay que relanzarlo si muere; si Meet cerró la pista, hay
  que apagar y encender la cámara para que reenganche.
- **Verificar**: `cameraProbe` en `status.json`, `touch <out_dir>/screenshot.request` → `screenshot.png`
  (recortar el tile propio). Trampa: el primer `<video>` del DOM puede ser de otra persona (falso OK).
- **Convertir el GIF**: `ffmpeg -i in.gif -vf "fps=20,scale=640:480:flags=lanczos,setsar=1" -pix_fmt
  yuv420p -f v4l2 ...`. 640x480 @ 20 fps es lo que Meet tolera.

## Depurarlo de verdad (lo que funcionó)

1. Reproduce la pantalla sin adivinar: Playwright (venv del plugin, el que tenga playwright) +
   `storage_state=auth.json`; volcado de `button[aria-label]`/`innerText` y screenshot.
2. Instrumenta el bot real (no una imitación): monta el paquete como `process_manager._BOT_BOOTSTRAP`,
   importa `meet_bot`, monkeypatchea `_quiet` y llama a `_join()`/`_drain_loop()`.
3. Respeta el timing: `run_bot` llama `_join` justo tras `domcontentloaded`; un harness que espera 6 s
   ve otra pantalla (el coachmark aparece después).
4. En la llamada, `get_by_role('button')` devuelve ~1 de 25 (Meet marca la barra `aria-hidden`); usa CSS
   `button[aria-label*="… " i]`. Rótulos es-419: "Desactivar micrófono", "Desactivar cámara",
   "Subtítulos y traducción", "Activar subtítulos".
5. Un diálogo/coachmark con "Entendido" intercepta clics: descártalo antes de pulsar toggles in-call.
6. Tests: `PYTHONPATH=<hermes-agent> uv run --no-project --python <venv-con-playwright> --with pytest
   --with pytest-asyncio -m pytest -q` desde el directorio del plugin.

## Lobby y timeouts

- Reunión con lobby: el bot espera hasta `lobby_timeout` (default 300 s) y sale con `leaveReason:
  "lobby_timeout"` — el host debe admitirlo. Reunión "De confianza" con cuenta de la organización:
  entrada directa, sin lobby.