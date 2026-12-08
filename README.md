# bravo-meet

Bot de **Google Meet** para Hermes: entra a una llamada, transcribe los subtítulos en vivo
y, si se le pide, habla dentro de la llamada con voz sintética. La cámara del bot es un GIF
animado que viaja en el propio plugin.

- Un bot por reunión, siempre con una URL explícita. Nada de escanear calendario ni marcar solo.
- La transcripción se guarda local, con **quién habla** en cada línea.
- El audio de la reunión **nunca** sale de la máquina: la entrada es la lectura de los subtítulos.
- La salida a OpenAI es sólo texto (lo que se le dicta y la frase que dispara la palabra clave).

## Qué hace

| Modo | Qué hace | Cómo se pide |
|---|---|---|
| `transcribe` (por defecto) | Entra con cámara y micrófono apagados, enciende los subtítulos y escribe `transcript.txt` | `hermes meet join <url>` |
| `realtime` | Lo anterior + hablar en la llamada: texto → OpenAI Realtime → PCM → micrófono virtual | `--mode realtime` |
| `node` | Corre el bot en otra máquina (sólo transcripción) y se le manda desde el gateway | `hermes meet node run` |

En `realtime` el bot además:

- **Nunca entra muteado**: si Meet lo sienta con el micrófono cerrado, lo abre y lo deja abierto;
  antes de cada frase valida de nuevo y sólo entonces habla.
- **Contesta a la palabra clave** cuando la dice la persona configurada. Valor por defecto: `hermes`.
- **Lee literal** lo que se le dicta: sin resúmenes, sin «entendido», sin «aquí va».
- **Se presenta** con un saludo opcional (por variable de entorno; vacío = entra callado).
- **Se ve con su avatar**: `assets/avatar.gif`, servido a Meet como cámara real del sistema.

## Dependencias

| Qué | Detalle | Obligatorio |
|---|---|---|
| Hermes Agent | `>= 0.23.3` | sí |
| Python | `>= 3.11` (el plugin instala `playwright==1.64.0` en su entorno) | sí |
| Chromium | Lo baja `hermes meet install` mediante Hermes | sí |
| PulseAudio o PipeWire | `pactl`, `paplay`, `parec` (paquete `pulseaudio-utils`) | sí, para `realtime` |
| ffmpeg | Alimenta la cámara virtual y compone el avatar | sí, para que haya cámara |
| v4l2loopback | Módulo del kernel (`v4l2loopback-dkms`) con `exclusive_caps=1` | sí, en Linux |
| sudo sin contraseña | Para `modprobe v4l2loopback` y `chown` del nodo `/dev/videoN` | sí, en Linux |
| OpenAI Realtime | `OPENAI_API_KEY` o `HERMES_MEET_REALTIME_KEY` | sólo `realtime` |
| Cuenta de Google | Sólo para entrar identificado (`hermes meet auth`); el agente entra como invitado | opcional |

En Linux, una vez:

```bash
sudo apt-get install -y v4l2loopback-dkms ffmpeg pulseaudio-utils
echo "$USER ALL=(root) NOPASSWD: /usr/sbin/modprobe, /usr/bin/chown" | sudo tee /etc/sudoers.d/hermes-meet
```

En macOS el modo `realtime` usa BlackHole 2ch (`brew install blackhole-2ch ffmpeg`) y hay que
elegir BlackHole como entrada en Ajustes → Sonido; el bot no cambia la entrada del sistema.
La cámara avatar y el micrófono virtual son sólo Linux.

## Instalación

```bash
git clone https://github.com/resuelve/hermes-bravo-meet.git ~/.hermes/plugins/bravo-meet
hermes plugins list | grep bravo-meet        # comprobar que Hermes lo ve
hermes meet install --realtime               # Chromium + herramientas de audio
hermes meet setup                            # preflight: dice qué falta
hermes meet auth                             # opcional: sesión de Google
```

`hermes meet setup` es el primer comando a correr si algo no arranca: revisa Chromium,
PulseAudio, ffmpeg, v4l2loopback y la llave de OpenAI, y dice cuál falla.

## Configuración

Todo va en el `.env` del perfil (`~/.hermes/.env`, modo `600`). Sin variable, la función está
apagada y el bot entra callado.

| Variable | Qué hace |
|---|---|
| `HERMES_MEET_GREETING` | Saludo que dice una vez admitido y con el micro abierto. Plantilla: `{saludo}`, `{dia}`, `{fecha}`, `{hora}` en hora de CDMX. Vacío = sin saludo |
| `HERMES_MEET_WAKE_WORD` | Palabra que dispara una respuesta cuando la dice una persona (por defecto `hermes`; vacío la desactiva) |
| `HERMES_MEET_WAKE_SPEAKER` | Nombre visible de la **única** persona que puede despertarlo (sin distinguir mayúsculas ni acentos). Vacío = cualquiera |
| `HERMES_MEET_REALTIME_KEY` | Llave de OpenAI para el modo realtime (si falta, usa `OPENAI_API_KEY`) |
| `HERMES_MEET_REALTIME_MODEL` | Modelo de Realtime (por defecto `gpt-realtime`) |
| `HERMES_MEET_REALTIME_VOICE` | Voz (por defecto `alloy`) |
| `HERMES_MEET_REALTIME_INSTRUCTIONS` | Instrucciones de sesión: alcance, idioma, tono y lo que nunca debe hacer |
| `HERMES_MEET_GUEST_NAME` | Nombre con el que entra como invitado (por defecto `Hermes Agent`) |

La palabra clave se compara contra el **nombre visible** que Meet pone en el subtítulo, así que
si cambias tu nombre en Meet hay que actualizar `HERMES_MEET_WAKE_SPEAKER`.

## Uso desde la terminal

```bash
hermes meet join https://meet.google.com/abc-defg-hij --mode realtime
hermes meet join <url> --greeting "Buenas tardes, ya estoy en la llamada"
hermes meet status                     # estado vivo del bot
hermes meet transcript --last 20       # últimas líneas
hermes meet say "Texto a leer tal cual en la llamada"
hermes meet stop                       # salir de la reunión
```

`say` sólo funciona en `realtime`; si no, rechaza el pedido en vez de quedarse callado.

## Uso desde el agente

| Herramienta | Para qué |
|---|---|
| `meet_join` | Entrar a la llamada (`mode`, `greeting`, `duration`, `node`) |
| `meet_status` | Estado: en llamada, micrófono, cámara, participantes, último error |
| `meet_transcript` | Leer la transcripción |
| `meet_say` | Hablar en la llamada (sólo `realtime`) |
| `meet_leave` | Salir |

## Transcripciones

Una carpeta por reunión en `$HERMES_HOME/workspace/meetings/<meeting-id>/`:

| Archivo | Contenido |
|---|---|
| `transcript.txt` | Una línea por frase: `[HH:MM:SS] Nombre (id=xxxxxxxxxx): texto` |
| `transcript.jsonl` | Lo mismo con detalle: `speaker`, `id`, `avatar`, `participantId`, `self`, `text` |
| `status.json` | Estado vivo (se sobrescribe) |
| `activity.json` | Monitor por defecto: `phase`, `participants` (conteo crudo + nombres + `humans`), últimas captions y `summary`; se reescribe cada ~15 s mientras hay reunión y `meet_status` lo devuelve en `activity` |
| `bot.log`, `say_*.jsonl`, `mic_log.jsonl` | Log, cola de voz y diagnóstico del micrófono |

Sobre el hablante: Meet no publica un id de participante en la fila de subtítulo, así que el
`id` sale de la URL del avatar —única por cuenta de Google— como hash corto. Eso separa a dos
personas con el mismo nombre visible; no separa al bot de su dueño cuando comparten cuenta, y
ahí lo que distingue al bot es la etiqueta `Tú` (`self: true`).

No hay límite de edad por defecto: se acumulan hasta que las borras. Cada reentrada a la misma
URL reinicia su `transcript.txt`.

```bash
hermes meet clean --older-than 7d --dry-run   # qué se borraría
hermes meet clean --older-than 7d             # más viejo que 7 días (30m, 24h, 2w)
hermes meet clean --all                       # todas las terminadas
```

La edad se mide por el archivo más nuevo de cada reunión (una llamada larga no se corta), la
reunión activa nunca se toca, `auth.json` tampoco, y `--dry-run` sólo informa.

## Diagnóstico

```bash
hermes meet status                                   # estado y último error
touch $OUT_DIR/dump.request && sleep 4               # vuelca el DOM: dom_debug.json
touch $OUT_DIR/screenshot.request && sleep 4         # captura: screenshot.png
```

`dom_debug.json` trae participantes (id, self, vídeo), filas de subtítulos con su HTML, avatares
y la región de subtítulos detectada: es lo que se usa cuando Meet cambia su interfaz.
Si la cámara no aparece, revisar `cameraDevice` en `status.json` y que el proceso
`ffmpeg … -f v4l2 /dev/videoN` esté vivo.

## Qué sale de la máquina

| Qué | A dónde |
|---|---|
| URL, nombre de invitado, cámara y micrófono del bot | Google Meet, vía Chromium de Playwright |
| Cookies de sesión, sólo si corriste `hermes meet auth` | Google, como la sesión del navegador |
| Subtítulos | A ningún lado por sí solos: se leen en la página y se escriben en local. Salen de la máquina sólo si el agente los lee con `meet_transcript`, y entonces van al proveedor del modelo como cualquier salida de herramienta |
| Instrucciones de sesión, nombre de la voz y cada texto de `say` | OpenAI (`wss://api.openai.com/v1/realtime`) |
| Audio de la reunión | **Nunca**: el plugin no lee audio de la llamada |
| Modo nodo | El nodo aprobado, por WebSocket con token compartido |

## Limitaciones conocidas

- **La interfaz de Meet se busca en inglés** (`hl=en`): sala de espera, subtítulos y fin de
  llamada. El idioma de los subtítulos lo decide Meet por participante.
- **Una reunión activa por bot**: un segundo `join` saca al anterior.
- **Los nodos remotos son sólo transcripción**: no hablan.
- **La cámara requiere Linux** con v4l2loopback y `sudo -n`; si no se puede montar, el bot no
  entra y lo reporta (`error`), en vez de entrar sin cámara.
- **Aviso legal**: graba y transcribe lo que se dice en la reunión; avisar a los participantes
  es responsabilidad de quien lo usa.

## Pruebas

```bash
cd ~/.hermes/plugins/bravo-meet
PYTHONPATH=$HERMES_HOME/hermes-agent python3 -m pytest -q     # 77 pruebas
```

## Estructura

| Ruta | Qué es |
|---|---|
| `plugin.yaml` | Manifiesto: nombre `bravo-meet`, herramientas y plataformas |
| `__init__.py` | `register(ctx)`: herramientas, hook de fin de sesión y CLI |
| `meet_bot.py` | Bot de Playwright: unirse, subtítulos, micrófono, cámara avatar, transcripción |
| `process_manager.py` | Ciclo de vida del proceso, cola de voz, lectura de transcripción, `clean` |
| `tools.py` | Herramientas del agente y enrutado a nodos |
| `cli.py` | `hermes meet {install,setup,auth,join,status,transcript,say,stop,clean,node}` |
| `audio_bridge.py` | Sink y source virtuales de PulseAudio (BlackHole en macOS) |
| `realtime/openai_client.py` | Sesión de OpenAI Realtime y el hilo que habla |
| `node/` | Servidor y cliente del modo nodo remoto |
| `assets/avatar.gif` | La cámara del bot |
| `tests/` | 77 pruebas con Playwright y sockets simulados |
