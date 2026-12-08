"""Headless Google Meet bot — Playwright + live-caption scraping.

Standalone subprocess spawned by ``process_manager.py``; configured via ``HERMES_MEET_*`` env,
status + transcript written under ``$HERMES_MEET_OUT_DIR`` (filesystem is the only IPC).
No WebRTC audio parsing: Meet's live captions are watched via a MutationObserver — lossy and
English-biased, but deterministic (no STT billing) and stable thanks to the ARIA role.
Debug: ``HERMES_MEET_URL=... HERMES_MEET_OUT_DIR=./meet-out HERMES_MEET_HEADED=1 \\
    python -P -c "$(python -c 'from google_meet_plugin.process_manager import _BOT_BOOTSTRAP as b; print(b)')" <plugin dir>``
"""

from __future__ import annotations

import os
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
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
    ("leaveReason", "leave_reason", None), ("micState", "mic_state", None))


class _BotState:
    """Single-process mutable state, flushed to ``status.json`` on each change."""

    def __init__(self, out_dir: Path, meeting_id: str, url: str):
        self.__dict__.update({attr: default for _, attr, default in _STATUS_FIELDS if attr})
        self.__dict__.update(out_dir=out_dir, meeting_id=meeting_id, url=url, _seen=set(),  # seen "speaker|text"
                             transcript_path=out_dir / "transcript.txt", status_path=out_dir / "status.json")
        out_dir.mkdir(parents=True, exist_ok=True)
        self._flush()

    def record_caption(self, speaker: str, text: str) -> None:
        """Append a caption line unless this exact (speaker, text) was already seen."""
        speaker, text = (speaker or "").strip() or "Unknown", (text or "").strip()
        key = f"{speaker}|{text}"
        if not text or key in self._seen:
            return
        self._seen.add(key)
        self.transcript_lines += 1
        self.last_caption_at = time.time()
        ts = time.strftime("%H:%M:%S", time.localtime(self.last_caption_at))
        with self.transcript_path.open("a", encoding="utf-8") as f:
            f.write(f"[{ts}] {speaker}: {text}\n")
        self._flush()

    def _flush(self) -> None:
        data = {key: getattr(self, attr) if attr else None for key, attr, _ in _STATUS_FIELDS}
        data.update(transcriptPath=str(self.transcript_path), pid=os.getpid())  # keeps table key order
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

  function pushEntry(speaker, text) {
    if (!text || !text.trim()) return;
    window.__hermesMeetQueue.push({
      ts: Date.now(),
      speaker: (speaker || '').trim(),
      text: text.trim(),
    });
  }

  function scan(root) {
    // Meet captions render as rows of speaker label + text block. Selectors
    // vary across Meet rewrites; try a few shapes and fall back to raw text.
    const rows = root.querySelectorAll('div[jsname="dsyhDe"], div.CNusmb, div.TBMuR');
    if (rows.length) {
      rows.forEach((row) => {
        const spkEl = row.querySelector('div.KcIKyf, div.zs7s8d, span[jsname="YSxPC"]');
        const txtEl = row.querySelector('div.bh44bd, span[jsname="tgaKEf"], div.iTTPOb');
        pushEntry(spkEl ? spkEl.innerText : '', txtEl ? txtEl.innerText : row.innerText);
      });
      return;
    }
    // Fallback: treat the whole region's innerText as one anonymous line.
    pushEntry('', (root.innerText || '').split('\n').filter(Boolean).pop());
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


def _pcm_tail_loop(proc, pcm_path: Path, stop_flag: dict, poll_interval: float = 0.05) -> None:
    """Follow ``speaker.pcm`` as it grows and forward every appended chunk to the pump's stdin.
    The pump itself would hit EOF on the (empty) file at start-up and exit; this thread keeps
    feeding it until the stop flag is set or the pump dies."""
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


def _start_pcm_pump(rt: dict, bridge_info: dict, pcm_path: Path, state: _BotState,
                    stop_flag: dict) -> None:
    """Stream the growing ``speaker.pcm`` (24kHz s16le mono) into the device Chrome's fake mic reads.
    The pump reads raw PCM from stdin (``-``) so audio appended after start-up is still played —
    pointed at the file it would read the empty sink to EOF and exit before Realtime spoke."""
    bridge_info = bridge_info or {}
    platform_tag = bridge_info.get("platform")
    target = bridge_info.get("write_target")
    if platform_tag == "linux":
        cmd = ["paplay", "--raw", "--rate=24000", "--format=s16le", "--channels=1",
               f"--device={target or 'hermes_meet_sink'}", "-"]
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
        target=_pcm_tail_loop, args=(rt["pcm_pump"], pcm_path, stop_flag), name="meet-pcm-tail", daemon=True)
    rt["pcm_tail_thread"].start()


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
            instructions=cfg.realtime_instructions, audio_sink_path=pcm_path, sample_rate=24000)
        session.connect()
    except Exception as e:
        state.set(error=f"realtime {phase} failed: {e}")
        return
    rt["session"] = session
    speaker = RealtimeSpeaker(session=session, queue_path=queue_path,
                              processed_path=cfg.out_dir / "say_processed.jsonl")

    def _speaker_loop():
        try:
            speaker.run_until_stopped(lambda: stop_flag.get("stop", False))
        except Exception as e:
            state.set(error=f"realtime speaker crashed: {e}")

    rt["speaker_thread"] = threading.Thread(target=_speaker_loop, name="meet-speaker", daemon=True)
    rt["speaker_thread"].start()
    _start_pcm_pump(rt, rt["bridge_info"], pcm_path, state, stop_flag)
    state.set(realtime_ready=True)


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


def _config_from_env() -> _BotConfig:
    env = os.environ.get
    out_raw = env("HERMES_MEET_OUT_DIR", "").strip()
    # Avatar camera: HERMES_MEET_CAMERA_FILE (a path, or "off" to disable); unset falls back to the
    # conventional y4m above. Served to Chromium as --use-file-for-fake-video-capture.
    _cam = env("HERMES_MEET_CAMERA_FILE", "").strip()
    if _cam.lower() in {"off", "none", "no", "0"}:
        _camera_file = None  # explicitly disabled — never fall back to the conventional file
    elif _cam:
        _camera_file = _cam
    else:
        _camera_file = _avatar_camera_default() or None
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
        lobby_timeout=float(env("HERMES_MEET_LOBBY_TIMEOUT", "300")),
        camera_file=_camera_file)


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
_MIC_ON_RE = re.compile(r"Turn on microphone|Activar micrófono|Ativar microfone|"
                        r"Attiva (?:il )?microfono", re.IGNORECASE)
_MIC_ON_SELECTOR = ', '.join(f'button[aria-label*="{lb}" i]' for lb in
                            ("Turn on microphone", "Activar micrófono", "Ativar microfone",
                             "Attiva il microfono", "Attiva microfono"))


def _visible_in(page, selector: str):
    """First visible element matching a CSS ``aria-label`` selector, or None.
    CSS, not ``get_by_role``: Meet marks its in-call chrome ``aria-hidden`` while the mouse is idle and a role
    locator then sees nothing inside the call. A page double without ``locator`` simply yields None."""
    locator = getattr(page, "locator", None)
    loc = _quiet(locator, selector) if locator is not None else None
    return _visible(loc) if loc is not None else None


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
        return btn
    btn = _visible(page.get_by_role("button", name=pattern))
    if btn is not None:
        return btn
    labels = _quiet(page.evaluate, _BUTTON_LABELS_JS,
                    [pattern.pattern, "i" if pattern.flags & re.IGNORECASE else ""])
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
                _mute_local_av(page, keep_mic=keep_mic, keep_camera=bool(getattr(cfg, "camera_file", "")))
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


def _drain_loop(page, cfg: _BotConfig, state: _BotState, rt: dict, stop_flag: dict) -> None:
    """Admission + caption drain loop until SIGTERM, duration expiry, lobby timeout/denial, the call
    ending (removed, ended, or everyone else gone for ``_ALONE_GRACE_S``) or page loss.
    Sets ``leave_reason`` for every exit but SIGTERM; triggers barge-in; mirrors realtime counters.
    Once admitted it turns captions on (retrying until the toggle reads "Turn off captions"); the mic is
    unmuted only for realtime. "Alone" counts only after someone else was seen in the call, so a bot
    that joins an empty call early waits for the others."""
    deadline = (time.time() + cfg.duration_s) if cfg.duration_s else None
    lobby_deadline = time.time() + cfg.lobby_timeout
    last_admission_check = last_captions_check = last_presence_check = 0.0
    others_seen, alone_since = False, None
    realtime = bool(rt.get("enabled"))
    while not stop_flag["stop"]:
        now = time.time()
        if deadline and now > deadline:
            state.set(leave_reason="duration_expired")
            return
        if state.in_call and (now - last_presence_check) > 3.0:
            last_presence_check = now
            out = _out_of_call(page)
            if out is not None:
                state.set(leave_reason=out)
                return
            if _visible(page.get_by_text(_ALONE_TEXT_RE)) is None:
                others_seen, alone_since = True, None
            elif others_seen:
                alone_since = alone_since or now
                if now - alone_since >= _ALONE_GRACE_S:
                    state.set(leave_reason="alone")
                    return
        if not state.in_call and (now - last_admission_check) > 3.0:
            last_admission_check = now
            if not _in_lobby(page) and _probe(page, _ADMISSION_PROBE_JS):
                mic_state = _mute_local_av(page, keep_mic=realtime, keep_camera=bool(getattr(cfg, "camera_file", "")))  # again in the call: pre-join may have missed
                state.set(in_call=True, lobby_waiting=False, joined_at=now,
                          mic_state=_ensure_mic_on(page) if realtime else mic_state)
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
                state.record_caption(speaker=speaker, text=str(entry.get("text", "")))
                # Barge-in: a real human spoke while we may be generating audio.
                if (rt["session"] is not None and _looks_like_human_speaker(speaker, cfg.guest_name)
                        and _quiet(rt["session"].cancel_response)):
                    state.set(last_barge_in_at=now)
        except Exception:
            if page.is_closed():  # Meet reloaded or we got booted — exit rather than spin
                state.set(leave_reason="page_closed")
                return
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
    # SIGTERM sets a flag (not an exception) so the Playwright teardown below still runs
    # and ``meet_leave`` gets a finalized transcript.
    stop_flag = {"stop": False}
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda _sig, _frame: stop_flag.__setitem__("stop", True))
    # Realtime resources in one dict so teardown works however we exit.
    rt = dict(enabled=cfg.realtime, bridge=None, bridge_info=None, session=None, speaker_thread=None)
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
    if not rt["enabled"]:
        chrome_args.insert(1, "--use-fake-device-for-media-stream")  # silent fake mic
    elif rt["bridge_info"] and rt["bridge_info"].get("platform") == "linux":
        # Playwright's launch() takes no env: set PULSE_SOURCE on ourselves so Chrome inherits it.
        os.environ["PULSE_SOURCE"] = rt["bridge_info"].get("device_name", "")
    if getattr(cfg, "camera_file", ""):
        if Path(cfg.camera_file).is_file():
            chrome_args.append("--use-file-for-fake-video-capture=" + cfg.camera_file)  # avatar camera
        else:
            sys.stderr.write("google_meet bot: camera file not found: " + repr(cfg.camera_file) + "\n")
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
            return 0
    except Exception as e:
        state.set(error=f"unhandled: {e}", exited=True)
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
