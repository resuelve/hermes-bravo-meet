"""Headless Google Meet bot — Playwright + live-caption scraping.

Standalone subprocess spawned by ``process_manager.py``; configured via ``HERMES_MEET_*`` env,
status + transcript written under ``$HERMES_MEET_OUT_DIR`` (filesystem is the only IPC).
No WebRTC audio parsing: Meet's live captions are watched via a MutationObserver — lossy and
English-biased, but deterministic (no STT billing) and stable thanks to the ARIA role.
Debug: ``HERMES_MEET_URL=... HERMES_MEET_OUT_DIR=./meet-out HERMES_MEET_HEADED=1 \\
    python -P -c "$(python -c 'from google_meet_plugin.process_manager import _BOT_BOOTSTRAP as b; print(b)')" <plugin dir>``
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
import unicodedata
import uuid
from pathlib import Path
from types import SimpleNamespace
from typing import Optional
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from hermes_cli.browser_runtime import chromium_executable
from utils import atomic_json_write

# Short three-segment code, a lookup URL, or /new. Anything else is rejected.
MEET_URL_RE = re.compile(
    r"^https://meet\.google\.com/([a-z0-9]{3,}-[a-z0-9]{3,}-[a-z0-9]{3,}|lookup/[^/?#]+|new)"
    r"(?:[/?#].*)?$")

_FFMPEG_MISSING = "ffmpeg not found — install via `brew install ffmpeg` for realtime on macOS"


def _is_safe_meet_url(url: str) -> bool:
    """True if *url* is a Google Meet URL we're willing to navigate to."""
    return isinstance(url, str) and bool(MEET_URL_RE.match(url.strip()))


def _force_english_ui(url: str) -> str:
    """*url* con Google's ``hl=en`` para que Meet renderice su interfaz en inglés sin importar el locale
    del navegador o la cuenta. Utilidad conservada para la batería de tests; ``run_bot`` ya no la aplica al
    unirse — el bot reconoce las etiquetas de subtítulos y join en EN/ES/PT/IT de forma nativa."""
    parts = urlsplit(url)
    query = dict(parse_qsl(parts.query))
    query["hl"] = "en"
    return urlunsplit(parts._replace(query=urlencode(query)))


def _meeting_id_from_url(url: str) -> str:
    """3-segment meeting code, or a timestamped id for ``/lookup/...`` and ``/new``."""
    m = re.search(r"meet\.google\.com/([a-z0-9]{3,}-[a-z0-9]{3,}-[a-z0-9]{3,})", url or "")
    return m.group(1) if m else f"meet-{int(time.time())}"


def _quiet(fn, *args, **kwargs):
    """Call *fn*, swallowing any exception (best-effort teardown steps)."""
    try:
        return fn(*args, **kwargs)
    except Exception:
        return None


# Meet etiqueta la voz de la propia sesión con «Tú» / «You» (verificado en el DOM real, es-419).
_SELF_SPEAKER_NAMES = {"you", "tú", "tu", "você", "voce"}


def _speaker_identity(avatar: str = "", participant_id: str = "") -> str:
    """Identificador estable y corto del hablante de una fila de subtítulo.

    Meet NO expone un id de participante en la fila de subtítulos (verificado en vivo: la fila
    ``div.nMcdL`` sólo trae el nombre visible y un ``<img class="Z6byG r6DyN">`` con la foto de
    perfil). Lo que sí es único por cuenta de Google es la URL de ese avatar
    (``lh3.googleusercontent.com/a/<id>=s192-c-mo``), así que se deriva de ahí un hash corto; si
    algún día la fila trae ``data-participant-id`` se usa ese id tal cual. Sin nada, cadena vacía:
    la línea se escribe como antes, sólo con el nombre."""
    if participant_id:
        return str(participant_id).strip()
    url = (avatar or "").strip()
    if not url:
        return ""
    # La URL del avatar puede traer parámetros de tamaño que cambian (?sz=, =s192-c-mo); se
    # normaliza quedándose con el camino, que es lo que identifica la foto/cuenta.
    base = url.split("?", 1)[0].split("=", 1)[0] if "googleusercontent.com" in url else url.split("?", 1)[0]
    return hashlib.sha1(base.encode("utf-8")).hexdigest()[:10]


# status.json keys in file order → _BotState attribute + initial value.
_STATUS_FIELDS = (
    ("meetingId", "meeting_id", None), ("url", "url", None), ("inCall", "in_call", False),
    ("captioning", "captioning", False), ("captionsEnabledAttempted", "captions_enabled_attempted", False),
    ("captionsOn", "captions_on", False),
    ("lobbyWaiting", "lobby_waiting", False), ("joinAttemptedAt", "join_attempted_at", None),
    ("joinAction", "join_action", None),
    ("joinedAt", "joined_at", None), ("lastCaptionAt", "last_caption_at", None),
    ("transcriptLines", "transcript_lines", 0), ("transcriptPath", "transcript_path", None),
    ("error", "error", None), ("exited", "exited", False), ("pid", None, None),
    # realtime telemetry
    ("realtime", "realtime", False), ("realtimeReady", "realtime_ready", False),
    ("realtimeDevice", "realtime_device", None), ("audioBytesOut", "audio_bytes_out", 0),
    ("lastAudioOutAt", "last_audio_out_at", None), ("lastBargeInAt", "last_barge_in_at", None),
    ("greetingSentAt", "greeting_sent_at", None), ("greetingId", "greeting_queue_id", None),
    ("leaveReason", "leave_reason", None), ("micState", "mic_state", None),
    ("micMuted", "mic_muted", None), ("lastWakeAt", "last_wake_at", None),
    ("speakingUntil", "speaking_until", None), ("cameraFile", "camera_file_path", None),
    ("micButtons", "mic_buttons", None), ("micRepairs", "mic_repairs", None),
    ("micUnmuteStuck", "mic_unmute_stuck", False), ("participants", "participants", None),
    ("cameraOn", "camera_on", None), ("cameraState", "camera_state", None),
    ("cameraDevice", "camera_device", None),
    ("cameraProbe", "camera_probe", None),
    ("activityPath", "activity_path", None))


class _BotState:
    """Single-process mutable state, flushed to ``status.json`` on each change."""

    def __init__(self, out_dir: Path, meeting_id: str, url: str):
        self.__dict__.update({attr: default for _, attr, default in _STATUS_FIELDS if attr})
        self.__dict__.update(out_dir=out_dir, meeting_id=meeting_id, url=url, _seen=set(),  # seen "speaker|text"
                             _recent=[],  # ventana rodante de captions para activity.json (monitor default)
                             transcript_path=out_dir / "transcript.txt", status_path=out_dir / "status.json",
                             activity_path=out_dir / "activity.json")
        out_dir.mkdir(parents=True, exist_ok=True)
        self._flush()

    def record_caption(self, speaker: str, text: str, *, avatar: str = "",
                       participant_id: str = "") -> None:
        """Append a caption line unless this exact (speaker, identity, text) was already seen.

        Meet no expone identidad en la fila de subtítulo, así que ``avatar`` (URL de la foto de
        perfil, única por cuenta de Google) y ``participant_id`` (``data-participant-id`` cuando
        aparece) son lo único que permite distinguir dos hablantes con el MISMO nombre visible —
        el bot entra con la cuenta del dueño y los dos tiles dicen igual. El nombre se conserva
        tal cual; la identidad estable se añade como ``(id=…)`` y el detalle va a ``transcript.jsonl``."""
        speaker, text = (speaker or "").strip() or "Unknown", (text or "").strip()
        sid = _speaker_identity(avatar, participant_id)
        key = f"{speaker}|{sid}|{text}"
        if not text or key in self._seen:
            return
        self._seen.add(key)
        self.transcript_lines += 1
        self.last_caption_at = time.time()
        ts = time.strftime("%H:%M:%S", time.localtime(self.last_caption_at))
        tag = f" (id={sid})" if sid else ""
        with self.transcript_path.open("a", encoding="utf-8") as f:
            f.write(f"[{ts}] {speaker}{tag}: {text}\n")
        with (self.out_dir / "transcript.jsonl").open("a", encoding="utf-8") as f:
            f.write(json.dumps({"ts": ts, "speaker": speaker, "id": sid, "avatar": avatar or None,
                                "participantId": participant_id or None, "text": text,
                                "self": speaker.strip().lower() in _SELF_SPEAKER_NAMES},
                               ensure_ascii=False) + "\n")
        # Ventana rodante para el monitor: las últimas captions sin leer el transcript entero.
        self._recent.append({"at": self.last_caption_at, "clock": ts, "speaker": speaker,
                             "id": sid or None, "text": text,
                             "self": speaker.strip().lower() in _SELF_SPEAKER_NAMES})
        del self._recent[:-_ACTIVITY_RECENT_CAPTIONS]
        self._flush()

    def _flush(self) -> None:
        data = {key: getattr(self, attr) if attr else None for key, attr, _ in _STATUS_FIELDS}
        # Paths como texto: ``activityPath``/``transcriptPath`` son Path en memoria y JSON no los serializa.
        data.update(transcriptPath=str(self.transcript_path), activityPath=str(self.activity_path),
                    pid=os.getpid())  # keeps table key order
        atomic_json_write(self.status_path, data)

    def set(self, **kwargs) -> None:
        self.__dict__.update(kwargs)
        self._flush()


# JS injected into the Meet tab: MutationObserver on the caption container
# collects {speaker, text}; ``window.__hermesMeetDrain()`` pulls new entries.
_CAPTION_OBSERVER_JS = r"""
(() => {
  if (window.__hermesMeetInstalled) return;
  window.__hermesMeetInstalled = true;
  window.__hermesMeetQueue = [];

  const captionSelector = '[role="region"][aria-label*="aption" i], ' +
                          '[role="region"][aria-label*="ubtítulo" i], ' +
                          '[role="region"][aria-label*="egenda" i], ' +
                          '[role="region"][aria-label*="ottotitoli" i], ' +
                          'div[jsname="YSxPC"], ' +  // legacy
                          'div[jsname="tgaKEf"]';    // current (Apr 2026)

  function pushEntry(speaker, text, ident) {
    if (!text || !text.trim()) return;
    const id = ident || {};
    window.__hermesMeetQueue.push({
      ts: Date.now(),
      speaker: (speaker || '').trim(),
      text: text.trim(),
      avatar: id.avatar || '',
      participantId: id.participantId || '',
    });
  }

  // Identidad de la fila. Meet (es-419, 2026-12) NO pone data-participant-id ni ningún data-* de
  // identidad en la fila de subtítulos: sólo el nombre visible y un <img class="Z6byG r6DyN"> con
  // la foto de perfil, cuya URL es única por cuenta de Google. Se lee igual cualquier
  // data-participant-id que Meet llegue a exponer en la fila o en un ancestro, y los data-* de la
  // fila se mandan crudos para poder auditar qué expone Meet.
  function rowIdentity(row) {
    const out = {avatar: '', participantId: '', attrs: {}};
    try {
      const img = row.querySelector('img');
      if (img) out.avatar = img.getAttribute('src') || '';
      const direct = row.getAttribute && row.getAttribute('data-participant-id');
      const holder = direct ? row : (row.closest ? row.closest('[data-participant-id]') : null);
      if (holder) out.participantId = holder.getAttribute('data-participant-id') || '';
      if (row.attributes) {
        for (const a of row.attributes) {
          if (a && a.name && a.name.indexOf('data-') === 0) out.attrs[a.name] = a.value;
        }
      }
    } catch (e) { /* la identidad es best-effort: nunca debe tumbar la captura */ }
    return out;
  }

  function scan(root) {
    // Meet captions render as rows of speaker label + text block. Selectors
    // vary across Meet rewrites; try a few shapes and fall back to raw text.
    // Live DOM (2026-12, es-419): row div.nMcdL > div.adE6rb > div.KcIKyf span.NWpY1d (speaker)
    // and text in div.ygicle / .VbkSUe. "Tú" is this session's own audio.
    const rows = root.querySelectorAll('div.nMcdL, div[jsname="dsyhDe"], div.CNusmb, div.TBMuR');
    if (rows.length) {
      rows.forEach((row) => {
        const spkEl = row.querySelector('div.KcIKyf, span.NWpY1d, div.zs7s8d, span[jsname="YSxPC"]');
        const txtEl = row.querySelector('div.ygicle, .VbkSUe, div.bh44bd, span[jsname="tgaKEf"], div.iTTPOb');
        pushEntry(spkEl ? spkEl.innerText : '', txtEl ? txtEl.innerText : row.innerText, rowIdentity(row));
      });
      return;
    }
    // Fallback: treat the whole region's innerText as one anonymous line.
    pushEntry('', (root.innerText || '').split('\n').filter(Boolean).pop(), null);
  }

  function attach() {
    const el = document.querySelector(captionSelector);
    if (!el) return false;
    new MutationObserver(() => scan(el)).observe(el, { childList: true, subtree: true, characterData: true });
    scan(el);
    return true;
  }

  // Retry on interval — the caption region only appears after captions are
  // enabled and someone speaks.
  if (!attach()) {
    const iv = setInterval(() => { if (attach()) clearInterval(iv); }, 1500);
  }

  window.__hermesMeetDrain = () => {
    const out = window.__hermesMeetQueue.slice();
    window.__hermesMeetQueue = [];
    return out;
  };
})();
"""

# Captions are turned on after admission by a real (trusted) Playwright click on the toolbar toggle while it
# offers the positive action. A synthetic ``KeyboardEvent`` is ``isTrusted: false`` and Meet ignores it, and in
# the lobby there is no toggle yet. Its label flips to "Turn off captions" once they are on.
# EN + ES + PT + IT (Meet's locale follows the account language preference). Italian inserts an
# article ("Attiva i sottotitoli"), so an optional article is allowed between verb and noun.
_CAPTION_NOUNS = r"captions|subt[ií]tulos|legendas|sottotitoli"
_CAPTIONS_ON_RE = re.compile(
    rf"\b(Turn on|Activar|Ativar|Attiva)\s+(?:i\s+)?({_CAPTION_NOUNS})", re.IGNORECASE)
_CAPTIONS_OFF_RE = re.compile(
    rf"\b(Turn off|Desactivar|Desativar|Disattiva)\s+(?:i\s+)?({_CAPTION_NOUNS})", re.IGNORECASE)
# Botón que revela el toggle de subtítulos cuando la barra de Meet abre un menú en vez de un toggle
# directo (es-419: "Subtítulos y traducción"). EN suele usar toggle directo, ya cubierto arriba.
_CAPTIONS_MENU_RE = re.compile(
    r"subtítulos y traducción|legendas e tradução|sottotitoli e traduzione|captions and translation",
    re.IGNORECASE)

# Same labels as CSS ``aria-label`` substrings, for the in-call toolbar Meet hides from the accessibility tree.
# Italian speaks of "Attiva i sottotitoli", which is a substring of the OFF label "Disattiva i sottotitoli", so
# the ON variants match by prefix and OFF runs first.
_CAPTIONS_ON_SELECTOR = ', '.join(
    [f'button[aria-label*="{lb}" i]' for lb in ("Turn on captions", "Activar subtítulos", "Ativar legendas")]
    + ['button[aria-label^="Attiva i sottotitoli" i]', 'button[aria-label^="Attiva sottotitoli" i]'])
_CAPTIONS_OFF_SELECTOR = ', '.join(
    f'button[aria-label*="{lb}" i]' for lb in
    ("Turn off captions", "Desactivar subtítulos", "Desativar legendas",
     "Disattiva i sottotitoli", "Disattiva sottotitoli"))
_CAPTIONS_MENU_SELECTOR = ', '.join(
    f'button[aria-label*="{lb}" i]' for lb in
    ("Subtítulos y traducción", "Captions and translation", "Legendas e tradução", "Sottotitoli e traduzione"))

# The waiting room also has a "Leave call" button, so the admission probe alone reported ``inCall`` while the
# bot still waited for the host. English only, like ``_DENIED_PROBE_JS``.
_LOBBY_TEXT_RE = re.compile(
    r"Asking to join|when someone lets you in|until a meeting host brings you into the call", re.IGNORECASE)

_LEAVE_CALL_JS = (
    "() => { const b = document.querySelector('button[aria-label*=\"eave call\"]');"
    " if (b) b.click(); }")

# True once past the lobby: leave button, caption region (once our observer is installed)
# or participant list visible.
_ADMISSION_PROBE_JS = r"""
    (() => {
      // "Leave call" — EN/ES/PT/IT. El caller además chequea _in_lobby para no confundir
      // la sala de espera (que también tiene botón de salir) con estar dentro de la llamada.
      if (document.querySelector(
          'button[aria-label*="eave call" i], button[aria-label*="bandonar la llamada" i], ' +
          'button[aria-label*="alir de la llamada" i], button[aria-label*="air da chamada" i], ' +
          'button[aria-label*="sci dalla chiamata" i]')) return true;
      // Caption region (once our observer is installed) or language-independent jsname divs.
      if (window.__hermesMeetInstalled && document.querySelector(
          '[role="region"][aria-label*="aption" i], [role="region"][aria-label*="ubtítulo" i], ' +
          '[role="region"][aria-label*="egenda" i], [role="region"][aria-label*="ottotitoli" i], ' +
          'div[jsname="YSxPC"], div[jsname="tgaKEf"]')) return true;
      // "Participants" — EN/ES/PT/IT
      return !!document.querySelector(
          '[aria-label*="articipants" i], [aria-label*="articipantes" i], [aria-label*="artecipanti" i]');
    })();
    """

# English only — what Meet shows when the host denies or removes a guest.
_DENIED_PROBE_JS = r"""
    (() => {
      const text = document.body ? document.body.innerText || '' : '';
      return /You can't join this video call|You were removed from the meeting|No one responded to your request to join/i.test(text);
    })();
    """

# English only — what Meet shows once the bot is out of a call it was in: removed by a participant, or the
# call is over (the host ended it for everyone, or the tab left it). The page then offers "Return to home screen".
_REMOVED_TEXT_RE = re.compile(r"You were removed from the meeting|You[’']ve been removed from the meeting",
                              re.IGNORECASE)
_CALL_ENDED_TEXT_RE = re.compile(
    r"You left the meeting|You[’']ve left the meeting|(?:The|This) (?:call|meeting) has ended|"
    r"ended the meeting for everyone", re.IGNORECASE)
# Meet's own line on the stage while nobody else is in the call. Meet may print a typographic apostrophe.
_ALONE_TEXT_RE = re.compile(r"You[’']re the only one here", re.IGNORECASE)
# Everyone else gone this long → the meeting is over for the bot; a brief drop-out and rejoin stays in.
_ALONE_GRACE_S = 120.0


def _out_of_call(page) -> str | None:
    """``removed`` / ``call_ended`` once Meet shows the bot is out of the call it was in, else None."""
    if _visible(page.get_by_text(_REMOVED_TEXT_RE)) is not None:
        return "removed"
    if (_visible(page.get_by_text(_CALL_ENDED_TEXT_RE)) is not None
            or _visible(page.get_by_role("button", name="Return to home screen")) is not None):
        return "call_ended"
    return None


def _probe(page, js: str) -> bool:
    """Evaluate a boolean JS probe; conservative — False on any error."""
    return bool(_quiet(page.evaluate, js))


def _visible(locator):
    """``locator.first`` if it exists and is visible, else None (swallows Playwright errors)."""
    return _quiet(lambda: locator.first if locator.first.count() and locator.first.is_visible() else None)


def _pcm_tail_loop(proc, pcm_path: Path, stop_flag: dict, poll_interval: float = 0.05,
                   state: Optional["_BotState"] = None) -> None:
    """Follow ``speaker.pcm`` as it grows and forward every appended chunk to the pump's stdin.
    The pump itself would hit EOF on the (empty) file at start-up and exit; this thread keeps
    feeding it until the stop flag is set or the pump dies. A pump that dies on its own means
    nothing reached the virtual mic, so the exit code is surfaced in ``status.error``."""
    try:
        with open(pcm_path, "rb") as f:
            while not stop_flag.get("stop") and proc.poll() is None:
                chunk = f.read(65536)
                if not chunk:
                    time.sleep(poll_interval)
                    continue
                proc.stdin.write(chunk)
                proc.stdin.flush()
    except (OSError, ValueError):
        pass  # pump exited / pipe closed (BrokenPipeError, write on closed stdin): nothing left to stream to
    finally:
        _quiet(proc.stdin.close)
        rc = _quiet(proc.wait, timeout=2) if hasattr(proc, "wait") else None
        if state is not None and not stop_flag.get("stop") and rc not in (None, 0):
            state.set(error=f"audio pump exited (rc={rc}) — speech never reached the virtual mic")


def _start_pcm_pump(rt: dict, bridge_info: dict, pcm_path: Path, state: _BotState,
                    stop_flag: dict) -> None:
    """Stream the growing ``speaker.pcm`` (24kHz s16le mono) into the device Chrome's fake mic reads.
    The pump reads raw PCM from stdin (``-``) so audio appended after start-up is still played —
    pointed at the file it would read the empty sink to EOF and exit before Realtime spoke."""
    bridge_info = bridge_info or {}
    platform_tag = bridge_info.get("platform")
    target = bridge_info.get("write_target")
    if platform_tag == "linux":
        # No FILE argument: pacat/paplay reads stdin. A literal "-" is not a file for pacat 17
        # ("open(): No such file or directory") and the pump would die before the first word.
        cmd = ["paplay", "--raw", "--rate=24000", "--format=s16le", "--channels=1",
               f"--device={target or 'hermes_meet_sink'}"]
        missing = "paplay not found — install pulseaudio-utils for realtime on Linux"
    elif platform_tag == "darwin":
        # User must have BlackHole as default input; ffmpeg targets it by audiotoolbox index.
        if not shutil.which("ffmpeg"):
            state.set(error=_FFMPEG_MISSING)
            return
        cmd = ["ffmpeg", "-hide_banner", "-loglevel", "error",
               "-f", "s16le", "-ar", "24000", "-ac", "1", "-i", "-", "-f", "audiotoolbox",
               "-audio_device_index", _mac_audio_device_index(target or "BlackHole 2ch"), "-"]
        missing = _FFMPEG_MISSING
    else:
        return
    try:
        rt["pcm_pump"] = subprocess.Popen(
            cmd, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except FileNotFoundError:
        state.set(error=missing)
        return
    except Exception as e:
        if platform_tag != "darwin":
            raise
        state.set(error=f"macOS pcm pump failed to start: {e}")
        return
    rt["pcm_tail_thread"] = threading.Thread(
        target=_pcm_tail_loop, args=(rt["pcm_pump"], pcm_path, stop_flag, 0.05, state),
        name="meet-pcm-tail", daemon=True)
    rt["pcm_tail_thread"].start()


_ES_DAYS = ("lunes", "martes", "miércoles", "jueves", "viernes", "sábado", "domingo")
_ES_MONTHS = ("enero", "febrero", "marzo", "abril", "mayo", "junio", "julio", "agosto",
              "septiembre", "octubre", "noviembre", "diciembre")


def _spanish_datetime(now) -> str:
    """'lunes 7 de diciembre de 2026, 19:30' — no locale tables needed."""
    return (f"{_ES_DAYS[now.weekday()]} {now.day} de {_ES_MONTHS[now.month - 1]} de {now.year}, "
            f"{now.hour:02d}:{now.minute:02d}")


def _instructions_with_now(instructions: str) -> str:
    """Append the current Mexico City date/time to the session instructions. The voice model has no
    clock and no tools, so without this it guesses: asked for the date it once answered 'septiembre'
    on a December day. Nothing else is added — the declared scope stays as configured."""
    try:
        from datetime import datetime
        from zoneinfo import ZoneInfo
        stamp = _spanish_datetime(datetime.now(ZoneInfo("America/Mexico_City")))
    except Exception:
        return instructions
    return (f"{instructions}\n\nDato de contexto (verificado, úsalo si te preguntan la fecha o la hora): "
            f"hoy es {stamp}, hora de Ciudad de México.").strip()


def _request_speak_permit(rt: dict, state: _BotState, timeout: float = 6.0) -> bool:
    """Called by the speaker thread BEFORE every utterance: ask the drain loop (the only thread that may
    touch the page) to check the mic and unmute if needed. Returns True only once that check has passed,
    so nothing is spoken into a muted microphone. Falls back to the last known state if the loop is busy."""
    token = int(rt.get("permit_token", 0)) + 1
    rt["permit_token"] = token
    deadline = time.time() + timeout
    while time.time() < deadline:
        if rt.get("permit_granted") == token:
            return True
        time.sleep(0.1)
    _log_mic_event(state.out_dir, "permit_timeout", state.mic_muted)
    return state.mic_muted is not True


def _start_realtime_speaker(rt: dict, cfg: _BotConfig, stop_flag: dict, state: _BotState) -> None:
    """Wire up the OpenAI Realtime session, the say-queue speaker thread and the PCM pump."""
    pcm_path, queue_path = cfg.out_dir / "speaker.pcm", cfg.out_dir / "say_queue.jsonl"
    pcm_path.write_bytes(b"")  # clean sink file per session
    queue_path.touch()  # so the speaker poller doesn't error on first iteration
    phase = "import"
    try:
        from .realtime.openai_client import RealtimeSession, RealtimeSpeaker
        phase = "connect"
        session = RealtimeSession(
            api_key=cfg.realtime_api_key, model=cfg.realtime_model, voice=cfg.realtime_voice,
            instructions=_instructions_with_now(cfg.realtime_instructions), audio_sink_path=pcm_path,
            sample_rate=24000)
        session.connect()
    except Exception as e:
        state.set(error=f"realtime {phase} failed: {e}")
        return
    rt["session"] = session
    def _note_spoken(dur: float, entry: dict) -> None:
        """Our own voice comes back as a caption: remember when playback ends and what we said, so the
        wake-word detector cannot answer the bot's own words."""
        rt["speaking_until"] = time.time() + dur + 2.0
        spoken = (entry.get("text") or "").strip()
        if spoken:
            rt["last_spoken_text"] = spoken
        state.set(speaking_until=rt["speaking_until"])
        _log_mic_event(cfg.out_dir, "spoken", None, {"dur": round(dur, 1), "asked": bool(entry.get("ask"))})

    speaker = RealtimeSpeaker(session=session, queue_path=queue_path,
                              processed_path=cfg.out_dir / "say_processed.jsonl",
                              can_speak=lambda: _request_speak_permit(rt, state),
                              on_spoken=_note_spoken)

    def _speaker_loop():
        try:
            speaker.run_until_stopped(lambda: stop_flag.get("stop", False))
        except Exception as e:
            state.set(error=f"realtime speaker crashed: {e}")

    rt["speaker_thread"] = threading.Thread(target=_speaker_loop, name="meet-speaker", daemon=True)
    rt["speaker_thread"].start()
    _start_pcm_pump(rt, rt["bridge_info"], pcm_path, state, stop_flag)
    state.set(realtime_ready=True)


_GREETING_DELAY_S = 2.0  # let the in-call mic switch and audio device settle before the first word


def _enqueue_say(out_dir: Path, text: str) -> str:
    """Append one say request to ``<out_dir>/say_queue.jsonl`` from inside the bot.

    Same entry shape as ``process_manager.enqueue_say`` and the same cross-process lock, so the
    speaker thread picks it up exactly like an agent-issued ``meet_say``. Returns the queued id."""
    from ._jsonfile import say_queue_lock
    qid = uuid.uuid4().hex[:12]
    queue_path = out_dir / "say_queue.jsonl"
    with say_queue_lock(queue_path), queue_path.open("a", encoding="utf-8") as f:
        f.write(json.dumps({"id": qid, "text": text}, ensure_ascii=False) + "\n")
    return qid


def _expand_greeting(template: str, now=None) -> str:
    """Fill the placeholders of a greeting template so it can be personalised from the env var alone:
    ``{saludo}`` (buenos días/tardes/noches), ``{dia}``, ``{fecha}``, ``{hora}``. An unknown placeholder
    is left untouched; there is no built-in default text — an empty variable means "join silently"."""
    if not template:
        return ""
    try:
        from datetime import datetime
        from zoneinfo import ZoneInfo
        now = now or datetime.now(ZoneInfo("America/Mexico_City"))
        saludo = ("buenos días" if now.hour < 12 else
                  "buenas tardes" if now.hour < 19 else "buenas noches")
        values = {"saludo": saludo, "dia": _ES_DAYS[now.weekday()],
                  "fecha": f"{now.day} de {_ES_MONTHS[now.month - 1]} de {now.year}",
                  "hora": f"{now.hour:02d}:{now.minute:02d}"}
        for key, value in values.items():
            template = template.replace("{" + key + "}", value)
    except Exception:
        pass
    return template


def _send_greeting(out_dir: Path, text: str, state: _BotState) -> None:
    """Queue the join greeting once, shortly after admission (realtime mode only)."""
    try:
        if _GREETING_DELAY_S:
            time.sleep(_GREETING_DELAY_S)
        state.set(greeting_queue_id=_enqueue_say(out_dir, _expand_greeting(text)))
    except Exception as e:
        state.set(error=f"greeting failed: {e}")


_WAKE_SETTLE_S = 1.5    # wait this long without new caption growth before answering a wake word
_WAKE_COOLDOWN_S = 8.0  # minimum gap between two wake-word answers


def _mentions_wake(text: str, wake: str) -> bool:
    """True when the caption calls the bot by its wake word (word boundary, case-insensitive)."""
    return bool(wake) and re.search(rf"(?<!\w){re.escape(wake)}(?!\w)", text or "", re.IGNORECASE) is not None


def _is_own_echo(speaker: str, bot_guest_name: str) -> bool:
    """Whether a caption is the bot hearing itself. Meet attributes our own fake-mic audio to the bot's
    display name (or "You"), while it falls back to "Unknown" for real people — so "Unknown" must NOT
    be filtered here or the wake word never fires."""
    s = (speaker or "").strip().lower()
    return s in {bot_guest_name.strip().lower(), "you", "tú"}


def _wake_speaker_allowed(speaker: str, cfg) -> bool:
    """Whether *speaker* may wake the bot with the wake word.

    ``HERMES_MEET_WAKE_SPEAKER`` names the ONE person whose wake word the bot obeys; unset or empty
    (the default) means anybody in the call can wake it. The comparison is on the visible caption
    name, case- and accent-insensitive, because that is the only name Meet puts on the caption row;
    ``Tú``/``You`` (the bot's own voice) is already filtered by ``_is_own_echo`` before this runs.
    A speaker Meet could not attribute (empty/unknown) never matches a configured name, so a
    configured speaker that is silent/unrecognised simply does not wake the bot."""
    allowed = (getattr(cfg, "wake_speaker", "") or "").strip()
    if not allowed:
        return True
    return _fold(speaker) == _fold(allowed)


def _fold(value: str) -> str:
    """Case- and accent-insensitive key for a display name (``Álvaro`` → ``alvaro``)."""
    stripped = "".join(ch for ch in unicodedata.normalize("NFD", (value or "").strip().lower())
                       if unicodedata.category(ch) != "Mn")
    return re.sub(r"\s+", " ", stripped)


def _enqueue_ask(out_dir: Path, question: str) -> str:
    """Queue a wake-word turn: the model answers ``question`` out loud instead of reading a script."""
    from ._jsonfile import say_queue_lock
    qid = uuid.uuid4().hex[:12]
    queue_path = out_dir / "say_queue.jsonl"
    with say_queue_lock(queue_path), queue_path.open("a", encoding="utf-8") as f:
        f.write(json.dumps({"id": qid, "ask": question}, ensure_ascii=False) + "\n")
    return qid


def _send_ask(out_dir: Path, question: str, state: Optional["_BotState"] = None) -> None:
    """Enqueue a wake-word answer off the drain loop (never raise into it)."""
    try:
        _enqueue_ask(out_dir, question)
    except Exception as e:
        if state is not None:
            state.set(error=f"wake answer failed: {e}")


def _mac_audio_device_index(device_name: str) -> str:
    """ffmpeg ``-audio_device_index`` for *device_name* (case-insensitive; ``"0"`` if not found).
    ffmpeg prints the avfoundation device table on stderr as ``[N] Name``."""
    out = _quiet(subprocess.run, ["ffmpeg", "-f", "avfoundation", "-list_devices", "true", "-i", ""],
                 capture_output=True, text=True, encoding='utf-8', errors='replace', timeout=10)
    needle = device_name.strip().lower()
    for line in (out.stderr if out else "").splitlines():
        m = re.search(r"\[(\d+)\]\s+(.+)$", line)
        if m and m.group(2).strip().lower() == needle:
            return m.group(1)
    return "0"


def _setup_realtime(rt: dict, api_key: str, state: _BotState) -> None:
    """Provision the virtual audio bridge; on any failure fall back to transcribe mode."""
    if not api_key:
        state.set(error="realtime mode requested but no API key in HERMES_MEET_REALTIME_KEY/OPENAI_API_KEY — falling back to transcribe")
        rt["enabled"] = False
        return
    try:
        from .audio_bridge import AudioBridge
        rt["bridge"] = AudioBridge()
        rt["bridge_info"] = rt["bridge"].setup()
        state.set(realtime=True, realtime_device=rt["bridge_info"].get("device_name"))
    except Exception as e:
        state.set(error=f"audio bridge setup failed: {e} — falling back to transcribe")
        rt["enabled"] = False


def _teardown_realtime(rt: dict) -> None:
    if rt.get("pcm_pump"):
        _quiet(rt["pcm_pump"].terminate)
        _quiet(rt["pcm_pump"].wait, timeout=3)
    for key, method, kw in (("pcm_tail_thread", "join", {"timeout": 1.0}),
                            ("speaker_thread", "join", {"timeout": 5.0}), ("session", "close", {}),
                            ("bridge", "teardown", {})):
        if rt.get(key) is not None:
            _quiet(getattr(rt[key], method), **kw)


_BotConfig = SimpleNamespace  # everything the bot reads from ``HERMES_MEET_*`` env vars


def _avatar_camera_default() -> str:
    """Conventional avatar camera: ``$HERMES_HOME/workspace/meetings/avatar.y4m``. Chromium loops the
    file forever, so one pass of a GIF is enough. Empty string when the file is absent."""
    home = Path(os.environ.get("HERMES_HOME", "").strip() or (Path.home() / ".hermes"))
    p = home / "workspace" / "meetings" / "avatar.y4m"
    return str(p) if p.is_file() else ""


_AVATAR_GIF_NAME = "avatar.gif"
_PLUGIN_DIR = Path(__file__).resolve().parent
# La cámara del bot es el avatar y Meet la ve como una cámara REAL: v4l2loopback alimentado por ffmpeg.
# `--use-file-for-fake-video-capture` no sirve aquí porque exige `--use-fake-device-for-media-stream`,
# que también vuelve falso el micrófono y dejaría al bot mudo.
_VCAM_LABEL = "Hermes Avatar"
_VCAM_MODULE = "v4l2loopback"
_VCAM_VF = "fps=20,scale=640:480"  # 640x480@20 es lo que Meet traga sin regatear


def _avatar_camera_path() -> Path:
    """El avatar viaja CON el plugin: `assets/avatar.gif` dentro del paquete, sin variable de entorno
    ni ruta del home que lo sustituya ni lo apague."""
    return _PLUGIN_DIR / "assets" / _AVATAR_GIF_NAME


def _virtual_camera_device() -> Optional[Path]:
    """El /dev/videoN que corresponde a nuestra etiqueta de cámara virtual (None si no está cargada)."""
    for name in sorted(Path("/sys/class/video4linux").glob("*/name")):
        try:
            label = name.read_text(encoding="utf-8").strip()
        except OSError:
            continue
        if label == _VCAM_LABEL:
            return Path("/dev") / name.parent.name
    return None


def _module_exclusive_caps() -> Optional[bool]:
    """v4l2loopback necesita exclusive_caps=1: con 0 el nodo se anuncia también como salida y
    Chromium no lo lista como cámara (Meet decía «No se encontró una cámara»)."""
    try:
        raw = Path("/sys/module/v4l2loopback/parameters/exclusive_caps").read_text(encoding="utf-8")
    except OSError:
        return None
    return raw.split(",")[0].strip().upper() == "Y"


def _ensure_virtual_camera() -> Path:
    """Deja lista la cámara virtual: carga v4l2loopback si hace falta, arregla el dueño del nodo y
    devuelve /dev/videoN. Es un dispositivo real para Chromium, así que el micrófono sigue siendo el
    de PulseAudio (la voz del bot) y la imagen entra como video."""
    dev = _virtual_camera_device()
    if dev is not None and _module_exclusive_caps() is False:
        for pid in _pids_writing(dev):
            _quiet(os.kill, pid, signal.SIGTERM)
        time.sleep(0.5)
        subprocess.run(["sudo", "-n", "modprobe", "-r", _VCAM_MODULE], check=False, timeout=60)
        dev = None
    if dev is None:
        subprocess.run(["sudo", "-n", "modprobe", _VCAM_MODULE, "exclusive_caps=1",
                        f"card_label={_VCAM_LABEL}"], check=True, timeout=60)
        for _ in range(60):
            dev = _virtual_camera_device()
            if dev is not None:
                break
            time.sleep(0.25)
    if dev is None:
        raise RuntimeError("v4l2loopback no creó la cámara virtual (¿módulo no disponible?)")
    if not os.access(dev, os.R_OK | os.W_OK):  # root:video 660 → el bot necesita ser dueño
        subprocess.run(["sudo", "-n", "chown", f"{os.getuid()}:{os.getgid()}", str(dev)],
                       check=False, timeout=20)
        subprocess.run(["sudo", "-n", "chmod", "660", str(dev)], check=False, timeout=20)
    if not os.access(dev, os.R_OK | os.W_OK):
        raise PermissionError(f"sin permiso sobre la cámara virtual {dev}")
    return dev


def _pids_writing(dev: Path) -> list:
    """PIDs del alimentador ffmpeg de esa cámara (nunca al shell que invoca: el patrón lleva 'ffmpeg')."""
    try:
        out = subprocess.run(["pgrep", "-f", f"ffmpeg.*v4l2 {dev}"], capture_output=True, timeout=10)
        return [int(x) for x in out.stdout.decode().split()]
    except Exception:
        return []


def _avatar_feeder_running(dev: Path) -> bool:
    try:
        out = subprocess.run(["pgrep", "-f", f"v4l2 {dev}"], capture_output=True, timeout=10)
        return out.returncode == 0
    except Exception:
        return False


def _start_avatar_feeder(dev: Path) -> None:
    """Alimenta la cámara virtual con el GIF del avatar en bucle, una sola vez por máquina."""
    if _avatar_feeder_running(dev):
        return
    gif = _avatar_camera_path()
    if not gif.is_file():
        raise FileNotFoundError(f"avatar GIF missing from the plugin package: {gif}")
    subprocess.Popen(["ffmpeg", "-v", "error", "-re", "-stream_loop", "-1", "-i", str(gif),
                      "-vf", _VCAM_VF, "-pix_fmt", "yuv420p", "-f", "v4l2", str(dev)],
                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)


def _config_from_env() -> _BotConfig:
    env = os.environ.get
    out_raw = env("HERMES_MEET_OUT_DIR", "").strip()
    # La cámara ES el avatar, siempre y sin excepción: no hay variable que la apague ni camino
    # alternativo a la cámara real. Si el archivo falta, `_require_avatar_camera` aborta el arranque
    # con un error explícito en vez de entrar sin cámara.
    camera_file = str(_avatar_camera_path())
    return _BotConfig(
        url=env("HERMES_MEET_URL", "").strip(),
        out_dir=Path(out_raw) if out_raw else None,
        headed=env("HERMES_MEET_HEADED", "").lower() in {"1", "true", "yes"},
        auth_state=env("HERMES_MEET_AUTH_STATE", "").strip(),
        guest_name=env("HERMES_MEET_GUEST_NAME", "Hermes Agent"),
        duration_s=_parse_duration(env("HERMES_MEET_DURATION", "")),
        realtime=env("HERMES_MEET_MODE", "transcribe").strip().lower() == "realtime",
        # HERMES_MEET_REALTIME_KEY is resolved by process_manager.start() via the parent's
        # profile secret scope; OPENAI_API_KEY only serves standalone `python -m` runs.
        realtime_api_key=env("HERMES_MEET_REALTIME_KEY") or env("OPENAI_API_KEY", ""),
        realtime_model=env("HERMES_MEET_REALTIME_MODEL", "gpt-realtime"),
        realtime_voice=env("HERMES_MEET_REALTIME_VOICE", "alloy"),
        realtime_instructions=env("HERMES_MEET_REALTIME_INSTRUCTIONS", ""),
        greeting=env("HERMES_MEET_GREETING", "").strip(),
        wake_word=env("HERMES_MEET_WAKE_WORD", "hermes").strip().lower(),
        # Nombre de la ÚNICA persona cuya wake word despierta al bot; vacío = cualquiera en la llamada.
        wake_speaker=env("HERMES_MEET_WAKE_SPEAKER", "").strip(),
        lobby_timeout=float(env("HERMES_MEET_LOBBY_TIMEOUT", "300")),
        camera_file=camera_file)


# "Turn off …" toggles in EN + ES + PT + IT. Meet's UI follows the account language and this bot's account is
# es-419, where they read "Desactivar micrófono/cámara": the English-only labels left Chromium's fake camera and
# microphone live, so the meeting saw a test pattern and heard its test tone.
_DEVICE_OFF_RE = {
    "camera": re.compile(r"Turn off camera|Desactivar cámara|Desativar câmera|"
                         r"Disattiva (?:la )?fotocamera", re.IGNORECASE),
    "microphone": re.compile(r"Turn off microphone|Desactivar micrófono|Desativar microfone|"
                             r"Disattiva (?:il )?microfono", re.IGNORECASE)}
_DEVICE_OFF_SELECTOR = {
    "camera": ', '.join(f'button[aria-label*="{lb}" i]' for lb in
                        ("Turn off camera", "Desactivar cámara", "Desativar câmera", "Disattiva la fotocamera",
                         "Disattiva fotocamera")),
    "microphone": ', '.join(f'button[aria-label*="{lb}" i]' for lb in
                            ("Turn off microphone", "Desactivar micrófono", "Desativar microfone",
                             "Disattiva il microfono", "Disattiva microfono"))}
_MIC_ON_RE = re.compile(r"(?<!\w)(?:Turn on microphone|Activar micrófono|Ativar microfone|"
                        r"Attiva (?:il )?microfono)", re.IGNORECASE)  # (?<!\w): NOT "Desactivar micrófono"
_MIC_ON_SELECTOR = ', '.join(f'button[aria-label*="{lb}" i]' for lb in
                            ("Turn on microphone", "Activar micrófono", "Ativar microfone",
                             "Attiva il microfono", "Attiva microfono"))
_CAMERA_ON_RE = re.compile(r"(?<!\w)(?:Turn on camera|Activar cámara|Ativar câmera|"
                           r"Attiva (?:la )?fotocamera)", re.IGNORECASE)  # (?<!\w): NOT "Desactivar cámara"
_CAMERA_ON_SELECTOR = ', '.join(f'button[aria-label*="{lb}" i]' for lb in
                               ("Turn on camera", "Activar cámara", "Ativar câmera",
                                "Attiva la fotocamera", "Attiva fotocamera"))


def _visible_in(page, selector: str):
    """First visible element matching a CSS ``aria-label`` selector, or None.
    CSS, not ``get_by_role``: Meet marks its in-call chrome ``aria-hidden`` while the mouse is idle and a role
    locator then sees nothing inside the call. A page double without ``locator`` simply yields None."""
    locator = getattr(page, "locator", None)
    loc = _quiet(locator, selector) if locator is not None else None
    return _visible(loc) if loc is not None else None


def _prepare_av(page, *, realtime: bool, keep_camera: bool = False) -> str:
    """Audio/video setup at join, per mode.

    ``realtime`` must be able to talk, so it NEVER mutes the microphone and unmutes right away —
    entering muted is the one failure nobody notices from the outside. ``transcribe`` silences both
    devices so Chromium's fake capture never leaks a test pattern or tone into the call."""
    av = _mute_local_av(page, keep_mic=realtime, keep_camera=keep_camera)
    if keep_camera:  # el avatar debe quedar ENCENDIDO, no solo no apagado
        _ensure_camera_on(page)
    if realtime:
        mic = _ensure_mic_on(page)
        if mic != "unknown":
            av = mic
    return av


def _mute_local_av(page, *, keep_mic: bool, keep_camera: bool = False) -> str:
    """Turn the camera off, and the microphone too unless realtime needs it. Chromium's fake capture
    device (``--use-fake-device-for-media-stream``) shows everyone a green test pattern and its
    microphone plays a test tone. Clicks a toggle only while it offers "Turn off …", so it never turns
    a device on; Meet uses the same labels on the pre-join screen and in the call. With *keep_camera*
    (an avatar camera file is configured) the camera toggle is never clicked — the avatar stays on
    screen. Returns the mic state for status: ``muted`` / ``live`` / ``unknown`` (toggle not found or
    localized)."""
    if keep_camera:
        devices = () if keep_mic else ("microphone",)
    else:
        devices = ("camera",) if keep_mic else ("camera", "microphone")
    for device in devices:
        live = _label_btn(page, _DEVICE_OFF_SELECTOR[device], _DEVICE_OFF_RE[device])
        if live is not None:
            _press(page, live, timeout=2_000)
    if keep_mic:
        return "live"
    if _label_btn(page, _MIC_ON_SELECTOR, _MIC_ON_RE) is not None:
        return "muted"
    return "unknown"


def _in_lobby(page) -> bool:
    """True while Meet shows the waiting-room text (the bot asked to join and nobody let it in yet)."""
    return _visible(page.get_by_text(_LOBBY_TEXT_RE)) is not None


def _enable_captions(page) -> bool | None:
    """Turn live captions on. Two shapes across Meet locales: a direct toolbar toggle, or a
    "Subtítulos y traducción" menu button that reveals the "Activar subtítulos" toggle.
    True: on (toggle offers the negative action); False: clicked, re-check later; None: nothing
    actionable yet. Never clicks when it would turn captions off.
    Meet hides its in-call chrome from the accessibility tree while the mouse is idle, so every lookup goes
    through ``_label_btn``; a coachmark dialog covering the toolbar is dismissed first."""
    _dismiss_coachmarks(page)
    # Captions already on?
    if _label_btn(page, _CAPTIONS_OFF_SELECTOR, _CAPTIONS_OFF_RE) is not None:
        return True
    # Direct toolbar toggle?
    toggle = _label_btn(page, _CAPTIONS_ON_SELECTOR, _CAPTIONS_ON_RE)
    if toggle is not None and _press(page, toggle, timeout=3_000):
        return False
    # Menu-based (es-419 and similar): open the captions menu, then act on the toggle inside.
    menu = _label_btn(page, _CAPTIONS_MENU_SELECTOR, _CAPTIONS_MENU_RE)
    if menu is not None and _press(page, menu, timeout=3_000):
        time.sleep(0.6)
        if _label_btn(page, _CAPTIONS_OFF_SELECTOR, _CAPTIONS_OFF_RE) is not None:
            return True  # the menu revealed captions are already on
        toggle = _label_btn(page, _CAPTIONS_ON_SELECTOR, _CAPTIONS_ON_RE)
        if toggle is not None and _press(page, toggle, timeout=3_000):
            return False
    return None


# Pre-join buttons in EN + ES + PT + IT. Second element: True when the button admits the bot to a
# locked meeting (it lands in the lobby) instead of joining directly. "Switch here" is deliberately
# absent — clicking it displaces the user's active session.
_JOIN_LABELS = (
    ("Join now", False), ("Ask to join", True),
    ("Unirse ahora", False), ("Solicitar unirse", True),
    ("Entrar agora", False), ("Pedir para entrar", True),
    ("Partecipa ora", False), ("Chiedi di partecipare", True),
    ("Join here too", False), ("Unirse también", False),
    ("Entrar também", False), ("Partecipa anche", False),
    ("Rejoin", False), ("Volver a unirse", False),
    ("Entrar novamente", False), ("Rientra", False),
)

# Meet's pre-join coachmark ("Cambia la llamada aquí / Traslada la llamada aquí…") floats on top of the
# buttons and intercepts their pointer events: Playwright's click times out, ``_quiet`` swallows it and the
# bot never expands "Other ways to join" — it sits silently on the pre-join screen. Dismiss it first.
_COACHMARK_DISMISS_LABELS = ("Entendido", "Got it", "Entendi", "Ho capito", "Dismiss")

# This account is already in the call from another device, so Meet offers "Switch here" — pressing it
# transfers (displaces) that session, so it is never clicked. "Join here too" is the safe second session.
_SWITCH_HERE_RE = re.compile(r"cambiar aquí|switch here|mudar para c[áa]|passa qui", re.IGNORECASE)

# Dispatch the click on the element itself (by aria-label), bypassing whatever overlay is on top of it.
_DOM_CLICK_BY_LABEL_JS = r"""
    (label) => {
      const el = [...document.querySelectorAll('button,[role="button"],[role="menuitem"]')]
        .find((b) => ((b.getAttribute('aria-label') || '') + ' ' + (b.innerText || '')).includes(label));
      if (!el) return false;
      el.click();
      return true;
    }
    """


def _press(page, loc, *, timeout: int = 3_000, dismiss: bool = True) -> bool:
    """Click *loc* even when Meet's coachmark overlay swallows the pointer events.
    The pre-join coachmark ("Cambia la llamada aquí…") renders late and floats on top of "Other ways to
    join" and of the menu it reveals; Playwright's click then times out, ``_quiet`` swallowed it and the bot
    sat on the pre-join screen reporting nothing. Order: trusted click → dismiss the coachmark and retry →
    DOM click on the element itself (menu items carry no aria-label, so the needle falls back to its text).
    *dismiss* is False from inside ``_dismiss_coachmarks`` so the two never call each other in a loop.
    True when a click was delivered."""
    if _quiet(lambda: (loc.click(timeout=timeout), True)):
        return True
    if dismiss and _dismiss_coachmarks(page) and _quiet(lambda: (loc.click(timeout=2_000), True)):
        return True
    needle = (_quiet(loc.get_attribute, "aria-label") or "").strip()
    if not needle:
        lines = [ln.strip() for ln in (_quiet(loc.inner_text, timeout=1_000) or "").splitlines() if ln.strip()]
        needle = lines[-1] if lines else ""  # drop the Material icon ligature in the first line
    return bool(needle) and bool(_quiet(page.evaluate, _DOM_CLICK_BY_LABEL_JS, needle[:60]))


def _dismiss_coachmarks(page) -> bool:
    """Click Meet's coachmark/dialog away ("Entendido"/"Got it"). True when one was dismissed.
    Text selector, not a role locator: Meet marks its in-call chrome ``aria-hidden`` while the mouse is
    idle, and ``get_by_role`` then finds nothing inside the call (its pre-join dialogs cover the toolbar)."""
    for label in _COACHMARK_DISMISS_LABELS:
        locator = getattr(page, "locator", None)  # fakes in the test suite need not implement it
        loc = _quiet(locator, f'button:has-text("{label}")') if locator is not None else None
        btn = _visible(loc) if loc is not None else None
        inner = getattr(btn, "inner_text", None) if btn is not None else None
        # Only a real dismiss button (its whole label), never a button that merely contains the word.
        text = (_quiet(inner, timeout=1_000) or "").strip().lower() if inner is not None else ""
        if btn is not None and text.startswith(label.lower()) and _press(page, btn, timeout=2_000, dismiss=False):
            return True
    return False


# Resolve the aria-labels of every button matching a pattern, in the page (word-boundary semantics intact).
_BUTTON_LABELS_JS = r"""
    ([source, flags]) => {
      const rx = new RegExp(source, flags);
      return [...document.querySelectorAll('button[aria-label],[role="button"][aria-label]')]
        .map((b) => b.getAttribute('aria-label') || '')
        .filter((label) => label && rx.test(label));
    }
    """


def _label_btn(page, selector: str, pattern: re.Pattern):
    """Locator for the first visible button matching *selector* (CSS ``aria-label`` substrings), else the one
    whose aria-label matches *pattern*, else None.
    Meet marks its in-call chrome ``aria-hidden`` while the mouse is idle, so a role locator sees no button in
    the call even though the DOM has it; the regex pass covers labels the CSS selector missed and resolves the
    exact aria-label in the DOM to click through a precise attribute selector (a trusted click)."""
    btn = _visible_in(page, selector)
    if btn is not None:
        # The CSS passes only filter on a substring, so "Desactivar micrófono" also matched the
        # "Activar micrófono" selector — and clicking it muted the bot. The regex has the final say.
        getter = getattr(btn, "get_attribute", None)  # page doubles in tests need not implement it
        label = ((_quiet(getter, "aria-label") or "") if getter is not None else "").strip()
        if not label or pattern.search(label):
            return btn
    try:
        btn = _visible(page.get_by_role("button", name=pattern))
    except Exception:  # un doble de página sin árbol de accesibilidad
        btn = None
    if btn is not None:
        return btn
    evaluator = getattr(page, "evaluate", None)  # dobles de página en pruebas no lo implementan
    labels = _quiet(evaluator, _BUTTON_LABELS_JS,
                    [pattern.pattern, "i" if pattern.flags & re.IGNORECASE else ""]) if evaluator else None
    for label in (labels if isinstance(labels, list) else []):
        loc = _quiet(page.locator, 'button[aria-label="%s"]' % str(label).replace('"', '\\"'))
        btn = _visible(loc) if loc is not None else None
        if btn is not None:
            return btn
    return None


def _join(page, cfg: _BotConfig, state: _BotState, timeout: float = 30.0, *, keep_mic: bool = False) -> None:
    """Fill the guest-name field, turn the camera (and, unless *keep_mic*, the mic) off — the camera
    stays on when an avatar camera file is configured — and click 'Join now' / 'Ask to join' /
    'Join here too' (the latter two without displacing another session).
    Meet renders the pre-join buttons asynchronously after ``domcontentloaded``, so poll for up to
    *timeout* seconds instead of checking once — a single miss leaves the bot silently in the lobby.
    'Switch here' is never clicked: on that screen the only safe join is 'Other ways to join → Join here too',
    which Meet hides behind a coachmark that swallows pointer events (dismissed below)."""
    deadline = time.time() + timeout
    expanded = False
    while True:
        name_box = _visible(page.locator('input[aria-label*="name" i]'))
        if name_box is not None:
            _quiet(name_box.fill, cfg.guest_name, timeout=2_000)
        # Meet's coachmark renders late (after the buttons) and covers them: clear it every pass so neither
        # the expand click nor the join item underneath it is left un-clickable.
        _dismiss_coachmarks(page)
        # "Join here too" (join WITHOUT displacing the active session) is collapsed behind
        # "Other ways to join"; expand it once so Meet offers the non-switching join option.
        # EN + ES + PT + IT.
        if not expanded:
            more = None
            for phrase in ("Other ways to join", "Otras formas de unirte",
                           "Outras formas de entrar", "Altri modi per partecipare"):
                more = _visible(page.get_by_role("button", name=phrase, exact=False))
                if more is not None:
                    break
            if more is not None and _press(page, more, timeout=2_500):
                expanded = True
                state.set(join_action="expanded_other_ways")
                time.sleep(1.5)
        for label, is_ask in _JOIN_LABELS:
            btn = _visible(page.get_by_role("button", name=label, exact=False))
            if btn is not None:
                _prepare_av(page, realtime=keep_mic, keep_camera=bool(getattr(cfg, "camera_file", "")))
            if btn is not None and _press(page, btn, timeout=2_500):
                if is_ask:
                    state.set(lobby_waiting=True)
                state.set(join_action=label)
                return
        if time.time() >= deadline:
            # Only "Switch here" on offer: the account is already in the call from another device and Meet
            # will not present a join button. Say so instead of stalling silently until the lobby timeout.
            switch = _visible(page.get_by_text(_SWITCH_HERE_RE))
            state.set(join_action=("switch_here_only" if switch is not None else "no_join_button"))
            if switch is not None:
                state.set(error="pre-join offers only 'Switch here' — this Google account is already in the "
                                 "call from another device; refusing to transfer it. Close that session or "
                                 "use 'Other ways to join → Join here too'")
            return
        time.sleep(0.5)


def _ensure_mic_on(page) -> str:
    """Unmute the bot once admitted — Meet may seat an authenticated bot muted, and a muted mic makes
    realtime speech inaudible. The in-call toggle's label is "Turn on microphone" while muted /
    "Turn off microphone" while live (EN/ES/PT/IT); returns ``unmuted_clicked`` / ``unmuted`` / ``unknown``
    (toggle not found: Meet variant changed or the label is localized).
    Meet marks the in-call toolbar ``aria-hidden`` while the mouse is idle, so ``_label_btn`` also resolves
    the label through the DOM instead of relying on the accessibility tree alone."""
    muted = _label_btn(page, _MIC_ON_SELECTOR, _MIC_ON_RE)
    if muted is not None and _press(page, muted, timeout=3_000):
        return "unmuted_clicked"
    if _label_btn(page, _DEVICE_OFF_SELECTOR["microphone"], _DEVICE_OFF_RE["microphone"]) is not None:
        return "unmuted"
    return "unknown"


def _ensure_camera_on(page) -> str:
    """La cámara del bot ES el avatar y tiene que estar ENCENDIDA: Meet arranca con la cámara apagada,
    así que solo evitar apagarla dejaba al bot sin imagen en la llamada. Clic únicamente mientras el
    botón ofrezca «Activar cámara»/«Turn on camera» (el `(?<!\\\\w)` impide casar «Desactivar cámara»).
    Devuelve ``on_clicked`` / ``on`` / ``unknown``."""
    off = _label_btn(page, _CAMERA_ON_SELECTOR, _CAMERA_ON_RE)
    if off is not None and _press(page, off, timeout=3_000):
        return "on_clicked"
    if _label_btn(page, _DEVICE_OFF_SELECTOR["camera"], _DEVICE_OFF_RE["camera"]) is not None:
        return "on"
    return "unknown"


def _read_camera_on(page) -> Optional[bool]:
    """True si el toggle ofrece «Desactivar cámara» (o sea, la cámara está transmitiendo)."""
    if _label_btn(page, _CAMERA_ON_SELECTOR, _CAMERA_ON_RE) is not None:
        return False
    if _label_btn(page, _DEVICE_OFF_SELECTOR["camera"], _DEVICE_OFF_RE["camera"]) is not None:
        return True
    return None


_CAMERA_PROBE_JS = r"""
(() => {
  // El bot tiene su propio tile: se busca el video del tile propio (data-self-name) para no
  // confundirlo con la cámara de la otra persona, que es la que se veía antes.
  const vids = [...document.querySelectorAll('video')].map(v => {
    const tile = v.closest('[data-participant-id]');
    return {w: v.videoWidth, h: v.videoHeight, readyState: v.readyState, paused: v.paused,
            self: tile ? tile.getAttribute('data-self-name') === 'true' : null,
            tile: tile ? tile.getAttribute('data-participant-id') : null};
  });
  const mine = vids.find(v => v.self === true);
  return mine || (vids.length ? vids[0] : null);
})()
"""


def _camera_probe(page):
    """¿Llegan cuadros de verdad? videoWidth > 0 significa que el decodificador tiene imagen."""
    return _quiet(page.evaluate, _CAMERA_PROBE_JS)


_VIDEO_STATS_JS = r"""
(() => {
  const vs = [...document.querySelectorAll('video')];
  return {videos: vs.length, live: vs.filter(v => v.videoWidth > 0 && !v.paused).length};
})()
"""


def _reacquire_camera(page) -> str:
    """Apaga y vuelve a encender la cámara: si el alimentador murió, Meet cerró la pista aunque el
    toggle siga ofreciendo «Desactivar cámara», y solo un ciclo apagar/encender la vuelve a enganchar."""
    off = _label_btn(page, _DEVICE_OFF_SELECTOR["camera"], _DEVICE_OFF_RE["camera"])
    if off is None or not _press(page, off, timeout=2_000):
        return "reacquire_failed"
    time.sleep(0.8)
    return _ensure_camera_on(page)


def _log_mic_event(out_dir: Path, event: str, muted, extra: Optional[dict] = None) -> None:
    """Append one line per mic observation/repair so a voice cut can be traced to the mute state."""
    try:
        rec = {"t": round(time.time(), 3), "event": event, "muted": muted}
        if extra:
            rec.update(extra)
        with (out_dir / "mic_log.jsonl").open("a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    except Exception:
        pass


_DOM_DEBUG_JS = r"""
(() => {
  const out = {participants: [], captionRows: [], captionText: null, captionRegionFound: false};
  // Participant tiles carry data-participant-id (Meet) — names live inside, often as aria-label.
  const tiles = [...document.querySelectorAll('[data-participant-id]')].slice(0, 25);
  out.participants = tiles.map(t => ({
    id: t.getAttribute('data-participant-id'),
    aria: t.getAttribute('aria-label'),
    self: t.getAttribute('data-self-name'),
    hasVideo: !!t.querySelector('video'),
    video: (() => { const v = t.querySelector('video');
                    return v ? {w: v.videoWidth, h: v.videoHeight, rs: v.readyState} : null; })(),
    text: (t.innerText || '').replace(/\s+/g, ' ').slice(0, 140),
    // ¿El tile expone la MISMA foto de perfil que la fila de subtítulo? Es lo que permitiría mapear
    // fila → tile (y de ahí a spaces/…/devices/N) sin adivinar por nombre.
    avatars: [...t.querySelectorAll('img')].map(i => i.getAttribute('src') || '').slice(0, 5),
    dataAttrs: Object.fromEntries([...t.attributes].filter(a => a.name.startsWith('data-'))
                                   .map(a => [a.name, a.value])),
  }));
  const region = document.querySelector(
    '[role="region"][aria-label*="aption" i], [role="region"][aria-label*="ubtítulo" i], ' +
    '[role="region"][aria-label*="egenda" i], [role="region"][aria-label*="ottotitoli" i], ' +
    'div[jsname="YSxPC"]');
  if (region) {
    out.captionRegionFound = true;
    out.captionRegionTag = region.tagName + '.' + (region.className || '') +
                          ' aria=' + (region.getAttribute('aria-label') || '');
    out.captionText = (region.innerText || '').slice(0, 800);
    const rows = [...region.querySelectorAll('div')]
      .filter(d => d.children.length && (d.innerText || '').trim().length < 300)
      .slice(0, 6);
    out.captionRows = rows.map(r => ({
      cls: r.className || '',
      html: r.outerHTML.slice(0, 1200),
      // Identidad que la fila expone: avatar (URL única por cuenta) + cualquier data-* de la fila.
      avatar: (r.querySelector('img') ? (r.querySelector('img').getAttribute('src') || '') : ''),
      dataAttrs: Object.fromEntries([...r.attributes].filter(a => a.name.startsWith('data-'))
                                     .map(a => [a.name, a.value])),
      // ¿Hay un data-participant-id en la fila o en algún ancestro? (Meet no lo pone hoy.)
      participantId: (() => { const h = r.closest('[data-participant-id]');
                              return h ? h.getAttribute('data-participant-id') : null; })(),
    }));
  }
  return out;
})()
"""


_PARTICIPANTS_JS = r"""
(() => {
  const names = [...document.querySelectorAll('[data-participant-id]')].map(t => {
    const aria = (t.getAttribute('aria-label') || '').trim();
    if (aria) return aria.split(',')[0].trim();          // "Álvaro Lizama, silenciado" → nombre
    const first = (t.innerText || '').split('\n').map(s => s.trim()).filter(Boolean)[0] || '';
    return first;
  }).filter(Boolean);
  return [...new Set(names)];
})()
"""


def _participant_names(page) -> list:
    """Display names of the people tiles in the call (Meet: one tile per participant)."""
    return _quiet(page.evaluate, _PARTICIPANTS_JS) or []


def _dump_dom_debug(page, out_dir: Path) -> None:
    """Write what the page really renders (participant tiles + caption rows) to ``dom_debug.json``.
    Triggered by ``<out_dir>/dump.request`` so the live bot can be inspected without a restart and
    without guessing Meet's class names."""
    data = _quiet(page.evaluate, _DOM_DEBUG_JS) or {}
    try:
        (out_dir / "dom_debug.json").write_text(
            json.dumps(data, ensure_ascii=False, indent=1)[:400000], encoding="utf-8")
    except Exception as e:
        _log_mic_event(out_dir, "dump_failed", None, {"error": str(e)})


# ---------------------------------------------------------------------------
# Monitor por defecto de la reunión (activity.json)
# ---------------------------------------------------------------------------
# No lo dispara el agente: mientras hay reunión, el drain loop escribe un estado vivo cada
# ``_ACTIVITY_INTERVAL_S`` con quién está, qué se está diciendo y en qué fase va la llamada. El
# filesystem sigue siendo el único IPC (activity.json en $HERMES_MEET_OUT_DIR); ``meet_status`` lo lee.
_ACTIVITY_INTERVAL_S = 15.0
_ACTIVITY_RECENT_CAPTIONS = 8      # ventana rodante que cabe en activity.json
_ACTIVITY_SNIPPET_CAPTIONS = 3     # cuántas captions se condensan en el resumen de una línea

# leaveReason → fase terminal del monitor (mismos valores que ya publica status.json).
_PHASE_BY_LEAVE_REASON = {
    "removed": "removed", "call_ended": "call_ended", "alone": "alone",
    "lobby_timeout": "lobby_timeout", "denied": "denied", "duration_expired": "ended",
    "page_closed": "page_closed",
}


def _meeting_phase(state: "_BotState") -> str:
    """Fase viva de la reunión: ``joining`` → ``lobby`` → ``in_call`` y, al salir, la razón
    (``removed`` / ``call_ended`` / ``alone`` / ``ended`` …). ``leave_reason`` manda sobre ``in_call``
    porque puede haber quedado True cuando Meet ya sacó al bot."""
    if state.leave_reason:
        return _PHASE_BY_LEAVE_REASON.get(state.leave_reason, "ended")
    if state.exited:
        return "exited"
    if state.in_call:
        return "in_call"
    if state.lobby_waiting:
        return "lobby"
    return "joining"


def _is_self_tile(name: str) -> bool:
    """El tile/la caption de la propia sesión: Meet la etiqueta «Tú» / «You» / «Você»."""
    return (name or "").strip().lower() in _SELF_SPEAKER_NAMES


def _activity_snapshot(state: "_BotState", *, phase: Optional[str] = None, participants=None,
                       alone: bool = False, now: Optional[float] = None) -> dict:
    """Estado vivo de la reunión listo para ``activity.json``: participantes, actividad reciente
    y fase. Puro (no toca la página) para poder probarlo y para reusarlo al cerrar la reunión."""
    now = time.time() if now is None else now
    raw = participants if participants is not None else (state.participants or [])
    names: list[str] = []
    for n in raw if isinstance(raw, (list, tuple)) else ():
        n = str(n).strip()
        if n and n not in names:
            names.append(n)  # Meet puede repetir el nombre visible de dos cuentas distintas
    self_names = [n for n in names if _is_self_tile(n)]
    humans = [n for n in names if n not in self_names]
    recent = [dict(r) for r in getattr(state, "_recent", [])][-_ACTIVITY_RECENT_CAPTIONS:]
    snippet = " | ".join(f"{r.get('speaker') or 'Unknown'}: {r.get('text') or ''}".strip()
                         for r in recent[-_ACTIVITY_SNIPPET_CAPTIONS:])
    phase = phase or _meeting_phase(state)
    since = round(now - state.last_caption_at, 1) if state.last_caption_at else None
    summary = f"{phase}: {len(names)} tile(s) en la sala"
    if self_names:
        summary += f" ({len(humans)} humano(s) + {len(self_names)} propio)"
    if since is not None:
        summary += f"; última caption hace {int(since)}s"
        if snippet:
            summary += f" — {snippet[:180]}"
    return {
        "meetingId": state.meeting_id,
        "url": state.url,
        "updatedAt": now,
        "updatedAtLocal": time.strftime("%H:%M:%S", time.localtime(now)),
        "phase": phase,
        "inCall": bool(state.in_call),
        "lobbyWaiting": bool(state.lobby_waiting),
        "alone": bool(alone),
        "leaveReason": state.leave_reason,
        "participants": {
            "count": len(names),          # crudo: todos los tiles [data-participant-id]
            "names": names,
            "selfDetected": self_names,   # tiles/captions marcados «Tú» / «You»
            "humans": len(humans),
            "humanNames": humans,
            "note": ("count es el crudo de tiles [data-participant-id]; humans descuenta los "
                     "marcados Tú/You. Con sesión autenticada el tile del bot puede salir con el "
                     "nombre del dueño y contarse como humano."),
        },
        "activity": {
            "transcriptLines": state.transcript_lines,
            "lastCaptionAt": state.last_caption_at,
            "secondsSinceCaption": since,
            "recent": recent,
            "snippet": snippet or None,
        },
        "summary": summary,
    }


def _write_activity(state: "_BotState", page=None, *, phase: Optional[str] = None,
                    now: Optional[float] = None) -> dict:
    """Publica el estado vivo en ``activity.json`` (best-effort: un fallo de disco no tumba la reunión).

    Los participantes salen de ``state.participants`` — la sonda DOM que el drain loop ya corre cada
    3 s sobre ``[data-participant-id]`` —, así que este tick no añade otra evaluación de página: solo
    mira si Meet dice «sos el único aquí» para marcar ``alone``. El escaneo pesado sigue siendo uno solo.
    ``phase``/``now`` se pueden forzar (cierre de la reunión, pruebas)."""
    alone = False
    if page is not None and state.in_call:
        alone = _visible(page.get_by_text(_ALONE_TEXT_RE)) is not None
    snap = _activity_snapshot(state, phase=phase, alone=alone, now=now)
    _quiet(atomic_json_write, state.activity_path, snap)
    return snap


def _mic_button_labels(page) -> list:
    """Every aria-label on the page that mentions the microphone, with its visibility — diagnostics for
    "the bot says it is muted and clicking does not help" (hidden panels also carry such buttons)."""
    return _quiet(page.evaluate, """(() => {
        return [...document.querySelectorAll('button[aria-label]')]
            .filter(el => /micr[oó]fono|microphone/i.test(el.getAttribute('aria-label')))
            .map(el => {
                const r = el.getBoundingClientRect();
                const vis = !!(r.width && r.height) && getComputedStyle(el).visibility !== 'hidden'
                            && el.closest('[aria-hidden="true"]') === null;
                return { label: el.getAttribute('aria-label'), visible: vis, ariaPressed: el.getAttribute('aria-pressed') };
            });
    })()""") or []


def _read_mic_muted(page) -> Optional[bool]:
    """Whether Meet itself has the bot muted, read from the live toggle: the toolbar shows
    "Turn on microphone" while muted and "Turn off microphone" while live. ``None`` when neither
    button is visible (chrome hidden) — callers keep the previous value instead of guessing."""
    if _label_btn(page, _MIC_ON_SELECTOR, _MIC_ON_RE) is not None:
        return True
    if _label_btn(page, _DEVICE_OFF_SELECTOR["microphone"], _DEVICE_OFF_RE["microphone"]) is not None:
        return False
    return None


def _drain_loop(page, cfg: _BotConfig, state: _BotState, rt: dict, stop_flag: dict) -> None:
    """Admission + caption drain loop until SIGTERM, duration expiry, lobby timeout/denial, the call
    ending (removed, ended, or everyone else gone for ``_ALONE_GRACE_S``) or page loss.
    Sets ``leave_reason`` for every exit but SIGTERM; triggers barge-in; mirrors realtime counters.
    Once admitted it turns captions on (retrying until the toggle reads "Turn off captions"); the mic is
    unmuted only for realtime. "Alone" counts only after someone else was seen in the call, so a bot
    that joins an empty call early waits for the others."""
    deadline = (time.time() + cfg.duration_s) if cfg.duration_s else None
    lobby_deadline = time.time() + cfg.lobby_timeout
    last_admission_check = last_captions_check = last_presence_check = last_mic_check = 0.0
    last_activity = -float("inf")  # monitor default: primer tick inmediato, luego cada _ACTIVITY_INTERVAL_S
    others_seen, alone_since = False, None
    realtime = bool(rt.get("enabled"))
    wake = (getattr(cfg, "wake_word", "") or "").strip()
    pending_wake, last_wake_answer = None, 0.0
    while not stop_flag["stop"]:
        now = time.time()
        if deadline and now > deadline:
            state.set(leave_reason="duration_expired")
            return
        if (state.out_dir / "dump.request").exists():
            _quiet((state.out_dir / "dump.request").unlink)
            _dump_dom_debug(page, state.out_dir)
        if (state.out_dir / "screenshot.request").exists():  # evidencia visual sin abrir el navegador
            _quiet((state.out_dir / "screenshot.request").unlink)
            _quiet(lambda: page.screenshot(path=str(state.out_dir / "screenshot.png")))
        if state.in_call and (now - last_presence_check) > 3.0:
            last_presence_check = now
            out = _out_of_call(page)
            if out is not None:
                state.set(leave_reason=out)
                return
            names = _participant_names(page)
            if names:
                state.set(participants=names)
            # el avatar es la cámara: si Meet la apaga, se vuelve a encender (solo con avatar configurado;
            # en modo transcribe la cámara va apagada a propósito)
            if getattr(cfg, "camera_file", ""):
                dev = Path(state.camera_device) if state.camera_device else None
                if dev is not None and not _avatar_feeder_running(dev):  # si ffmpeg muere, se relanza
                    _quiet(_start_avatar_feeder, dev)
                cam = _read_camera_on(page)
                if cam is False:
                    state.set(camera_state=_ensure_camera_on(page))
                    cam = _read_camera_on(page)
                elif cam and _quiet(page.evaluate, _VIDEO_STATS_JS):
                    stats = _quiet(page.evaluate, _VIDEO_STATS_JS) or {}
                    if stats.get("live", 0) == 0:  # nadie tiene imagen: la pista del avatar murió
                        _quiet(_start_avatar_feeder, dev)
                        state.set(camera_state=_reacquire_camera(page))
                        cam = _read_camera_on(page)
                state.set(camera_on=cam, camera_probe=_camera_probe(page))
            if _visible(page.get_by_text(_ALONE_TEXT_RE)) is None:
                others_seen, alone_since = True, None
            elif others_seen:
                alone_since = alone_since or now
                if now - alone_since >= _ALONE_GRACE_S:
                    state.set(leave_reason="alone")
                    return
        # Monitor por defecto: quién está, qué se dijo y en qué fase va, cada ~15 s y sin que el
        # agente dispare nada (activity.json). Va tras la sonda de presencia para publicar los
        # participantes recién escaneados; existe desde el lobby y sigue tras entrar a la llamada.
        if (now - last_activity) >= _ACTIVITY_INTERVAL_S:
            last_activity = now
            _write_activity(state, page if state.in_call else None, now=now)
        # Mic guard, every tick (not only with presence): the speaker asks for a permit before each
        # utterance, and a muted mic swallows the audio silently — so the state is read and repaired
        # right before speaking, and mirrored in status as ``micMuted``.
        if state.in_call and realtime and (rt.get("permit_granted", 0) != rt.get("permit_token", 0)
                                           or (now - last_mic_check) > 1.5):
            last_mic_check = now
            pending_permit = rt.get("permit_granted", 0) != rt.get("permit_token", 0)
            mic_muted = _read_mic_muted(page)
            if mic_muted is True:
                _log_mic_event(cfg.out_dir, "muted_before_speak", True)
                repair = _ensure_mic_on(page)
                mic_muted = _read_mic_muted(page)
                if repair != "unknown":
                    state.set(mic_state=repair)
                _log_mic_event(cfg.out_dir, "repaired", mic_muted, {"action": repair})
            if mic_muted is not None:
                if mic_muted != state.mic_muted:
                    _log_mic_event(cfg.out_dir, "observed", mic_muted)
                state.set(mic_muted=mic_muted)
            if mic_muted is True:
                tries = int(rt.get("unmute_tries", 0)) + 1
                rt["unmute_tries"] = tries
                state.set(mic_buttons=_mic_button_labels(page), mic_repairs=tries)
                if tries >= 3:
                    # Clicking "Activar micrófono" does not change the read-back (host mute, or a hidden
                    # duplicate button): stop blocking the voice on a state we cannot trust.
                    _log_mic_event(cfg.out_dir, "unmute_stuck", True, {"tries": tries})
                    state.set(mic_unmute_stuck=True)
            else:
                rt["unmute_tries"] = 0
                if state.mic_unmute_stuck:
                    state.set(mic_unmute_stuck=False)
            # Grant only when the mic is confirmed open, unreadable, or stuck after retries (nothing
            # better can be done, and the speaker must not stall forever).
            if pending_permit and (mic_muted is not True or state.mic_unmute_stuck):
                rt["permit_granted"] = rt.get("permit_token", 0)
            # Presentación: only once the mic is confirmed open — never introduce itself muted.
            greeting = (getattr(cfg, "greeting", "") or "").strip()
            if (greeting and not state.greeting_sent_at and rt.get("session") is not None
                    and (state.mic_muted is False or state.mic_unmute_stuck)):
                state.set(greeting_sent_at=now)  # set before the thread: one greeting per join
                threading.Thread(target=_send_greeting, args=(cfg.out_dir, greeting, state),
                                 name="meet-greeting", daemon=True).start()
        if not state.in_call and (now - last_admission_check) > 3.0:
            last_admission_check = now
            if not _in_lobby(page) and _probe(page, _ADMISSION_PROBE_JS):
                mic_state = _prepare_av(page, realtime=realtime, keep_camera=bool(getattr(cfg, "camera_file", "")))  # again in the call: pre-join may have missed
                state.set(in_call=True, lobby_waiting=False, joined_at=now,
                          mic_state=_ensure_mic_on(page) if realtime else mic_state,
                          camera_state=_ensure_camera_on(page) if getattr(cfg, "camera_file", "") else None,
                          camera_on=_read_camera_on(page) if getattr(cfg, "camera_file", "") else None,
                          camera_probe=_camera_probe(page) if getattr(cfg, "camera_file", "") else None,
                          mic_muted=False if realtime else state.mic_muted)
                last_activity = -float("inf")  # entró a la llamada: el monitor publica el nuevo estado ya
            elif now > lobby_deadline:
                waited = int(lobby_deadline - state.join_attempted_at) if state.join_attempted_at else 0
                state.set(error=f"lobby timeout — host never admitted the bot within {waited}s",
                          leave_reason="lobby_timeout")
                return
            elif _probe(page, _DENIED_PROBE_JS):
                state.set(error="host denied admission", leave_reason="denied")
                return
        if state.in_call and not state.captions_on and (now - last_captions_check) > 5.0:
            last_captions_check = now
            captions = _enable_captions(page)
            if captions is not None:
                state.set(captions_on=captions, captions_enabled_attempted=True)
        try:
            queued = page.evaluate("window.__hermesMeetDrain && window.__hermesMeetDrain()")
            for entry in (e for e in (queued if isinstance(queued, list) else ()) if isinstance(e, dict)):
                speaker = str(entry.get("speaker", ""))
                text = str(entry.get("text", ""))
                avatar = str(entry.get("avatar", "") or "")
                participant_id = str(entry.get("participantId", "") or "")
                state.record_caption(speaker=speaker, text=text, avatar=avatar,
                                     participant_id=participant_id)
                # Wake word: a human called the bot by name — it must always answer. Captions grow as
                # the person speaks, so the pending text keeps updating and is answered once it settles.
                # Meet attributes our own fake-mic audio to our display name (or "You"); everything else,
                # "Unknown" included, is somebody in the room. The echo window covers our own playback.
                # HERMES_MEET_WAKE_SPEAKER restricts who may wake the bot: empty (default) = anyone.
                if (realtime and wake and _mentions_wake(text, wake)
                        and not _is_own_echo(speaker, cfg.guest_name)
                        and _wake_speaker_allowed(speaker, cfg)
                        and now >= (state.speaking_until or 0.0)):
                    pending_wake = {"text": text, "at": now}
                # Barge-in: a real human spoke while we may be generating audio.
                if (rt["session"] is not None and _looks_like_human_speaker(speaker, cfg.guest_name)
                        and _quiet(rt["session"].cancel_response)):
                    state.set(last_barge_in_at=now)
        except Exception:
            if page.is_closed():  # Meet reloaded or we got booted — exit rather than spin
                state.set(leave_reason="page_closed")
                return
        pw = pending_wake
        if (pw is not None and realtime and now - pw["at"] >= _WAKE_SETTLE_S
                and now - last_wake_answer >= _WAKE_COOLDOWN_S):
            question, pending_wake = pw["text"], None
            last_wake_answer = now
            state.set(last_wake_at=now)
            threading.Thread(target=_send_ask, args=(cfg.out_dir, question), daemon=True).start()
        if rt["session"] is not None:
            state.set(audio_bytes_out=rt["session"].audio_bytes_out,
                      last_audio_out_at=rt["session"].last_audio_out_at)
        time.sleep(1.0)


_CONTEXT_ARGS = {
    "viewport": {"width": 1280, "height": 800},
    "user_agent": ("Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
                   "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"),
    "permissions": ["microphone", "camera"]}


def run_bot() -> int:
    cfg = _config_from_env()
    if not _is_safe_meet_url(cfg.url):
        sys.stderr.write("google_meet bot: refusing to launch — HERMES_MEET_URL must be a "
                         f"meet.google.com URL. got: {cfg.url!r}\n")
        return 2
    if cfg.out_dir is None:
        sys.stderr.write("google_meet bot: HERMES_MEET_OUT_DIR is required\n")
        return 2
    state = _BotState(out_dir=cfg.out_dir, meeting_id=_meeting_id_from_url(cfg.url), url=cfg.url)
    state.set(camera_file_path=(getattr(cfg, "camera_file", "") or None))  # the GIF avatar, when configured
    # SIGTERM sets a flag (not an exception) so the Playwright teardown below still runs
    # and ``meet_leave`` gets a finalized transcript.
    stop_flag = {"stop": False}
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda _sig, _frame: stop_flag.__setitem__("stop", True))
    # Realtime resources in one dict so teardown works however we exit.
    rt = dict(enabled=cfg.realtime, bridge=None, bridge_info=None, session=None, speaker_thread=None,
              speaking_until=0.0, last_spoken_text="", permit_token=0, permit_granted=0)
    if rt["enabled"]:
        _setup_realtime(rt, cfg.realtime_api_key, state)
    try:
        from playwright.sync_api import sync_playwright
    except ImportError as e:
        state.set(error=f"playwright not installed: {e}", exited=True)
        sys.stderr.write("google_meet bot: playwright is not installed. Run "
                         "`hermes meet install`\n")
        if rt["bridge"]:
            rt["bridge"].teardown()
        return 3
    chrome_args = ["--use-fake-ui-for-media-stream", "--disable-blink-features=AutomationControlled"]
    if rt["bridge_info"] and rt["bridge_info"].get("platform") == "linux":
        # Playwright's launch() takes no env: set PULSE_SOURCE on ourselves so Chrome inherits it.
        os.environ["PULSE_SOURCE"] = rt["bridge_info"].get("device_name", "")
    try:  # la cámara del bot es el avatar, servida como cámara real del sistema
        vcam = _ensure_virtual_camera()
        _start_avatar_feeder(vcam)
        state.set(camera_device=str(vcam))
    except Exception as e:
        state.set(error=f"avatar camera unavailable: {e}", exited=True)
        sys.stderr.write("google_meet bot: avatar camera unavailable: " + str(e) + "\n")
        if rt["bridge"]:
            rt["bridge"].teardown()
        return 4
    context_args = dict(_CONTEXT_ARGS)
    if cfg.auth_state and Path(cfg.auth_state).is_file():
        context_args["storage_state"] = cfg.auth_state
    try:
        with sync_playwright() as pw:
            browser = pw.chromium.launch(
                channel="chromium", executable_path=chromium_executable(),
                headless=not cfg.headed, args=chrome_args,
            )
            context = browser.new_context(**context_args)
            page = context.new_page()
            try:
                page.goto(cfg.url, wait_until="domcontentloaded", timeout=30_000)
            except Exception as e:
                state.set(error=f"navigate failed: {e}", exited=True)
                return 4
            _join(page, cfg, state, keep_mic=rt["enabled"])
            try:
                page.evaluate(_CAPTION_OBSERVER_JS)
            except Exception as e:
                state.set(error=f"caption observer install failed: {e}")
            # in_call stays False until admission is confirmed by the drain loop.
            state.set(captioning=True, join_attempted_at=time.time())
            if rt["enabled"]:
                _start_realtime_speaker(rt, cfg, stop_flag, state)
            _drain_loop(page, cfg, state, rt, stop_flag)
            _quiet(page.evaluate, _LEAVE_CALL_JS)
            context.close()
            browser.close()
            _teardown_realtime(rt)
            state.set(in_call=False, captioning=False, exited=True)
            # Cierre: el monitor deja escrita la fase terminal (call_ended / removed / alone / ended),
            # coherente con inCall ya en False y sin depender de otro escaneo del DOM.
            _write_activity(state)
            return 0
    except Exception as e:
        state.set(error=f"unhandled: {e}", exited=True)
        _write_activity(state)  # el monitor también refleja una caída no controlada
        return 1


def _looks_like_human_speaker(speaker: str, bot_guest_name: str) -> bool:
    """Whether a caption's speaker is probably a human rather than our own echo (Meet attributes
    our fake-mic audio to the bot's name; blank/unknown speakers are ambiguous — no barge-in)."""
    return bool(speaker and speaker.strip()) and (
        speaker.strip().lower() not in {"unknown", "you", bot_guest_name.strip().lower()})


_DURATION_UNITS = {"h": 3600.0, "m": 60.0, "s": 1.0}


def _parse_duration(raw: str) -> Optional[float]:
    """Parse ``30m`` / ``2h`` / ``90`` (seconds) → float seconds, or None."""
    if not raw:
        return None
    raw = raw.strip().lower()
    mult = _DURATION_UNITS.get(raw[-1:])
    try:
        return float(raw[:-1]) * mult if mult else float(raw)
    except ValueError:
        return None


if __name__ == "__main__":  # pragma: no cover — subprocess entry point
    sys.exit(run_bot())
