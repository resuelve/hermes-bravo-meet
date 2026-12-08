"""Subprocess lifecycle manager for the google_meet bot.

One active meeting at a time, recorded in ``$HERMES_HOME/workspace/meetings/.active.json``
(``pid, meeting_id, out_dir, url, started_at, session_id, log_path, mode``) so tool calls
across turns can find the bot. The bot is a detached subprocess reached via files only
(``<meeting-id>/status.json``, ``<meeting-id>/transcript.txt``), so the agent loop can't block.
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import time
import uuid
from pathlib import Path
from typing import Any, Dict, Optional

from hermes_constants import get_hermes_home
from ._jsonfile import read_json, say_queue_lock

from utils import atomic_json_write


def _root() -> Path:
    return Path(get_hermes_home()) / "workspace" / "meetings"


def _active_file() -> Path:
    return _root() / ".active.json"


def _read_active() -> Optional[dict[str, Any]]:
    p = _active_file()
    if not p.is_file():
        return None
    try:
        return json.loads(p.read_text(encoding="utf-8-sig"))
    except Exception:
        return None


def _write_active(data: dict[str, Any]) -> None:
    atomic_json_write(_active_file(), data)


def _pid_alive(pid: int) -> bool:
    # Not ``os.kill(pid, 0)``: on Windows that can kill the target (bpo-14484).
    from gateway.status import _pid_exists
    return bool(pid) and _pid_exists(pid)


def _kill(pid: int, sig) -> None:
    with contextlib.suppress(ProcessLookupError):
        os.kill(pid, sig)


_NO_ACTIVE = {"ok": False, "reason": "no active meeting"}

# The bot runs as its own interpreter. An installed plugin is not an importable top-level package there, so
# the child mounts this directory as the package ``google_meet_plugin`` (its ``__init__`` is not run: the bot
# needs none of the tool or CLI registration) and runs ``meet_bot`` as ``__main__``.
_BOT_BOOTSTRAP = (
    "import runpy, sys, types; pkg = types.ModuleType('google_meet_plugin'); pkg.__path__ = [sys.argv[1]]; "
    "sys.modules['google_meet_plugin'] = pkg; runpy.run_module('google_meet_plugin.meet_bot', run_name='__main__')"
)
_PYTHON_RE = re.compile(r"python(?:\d+(?:\.\d+)*)?w?(?:\.exe)?")


def _bot_argv() -> list[str]:
    return [sys.executable, "-P", "-c", _BOT_BOOTSTRAP, str(Path(__file__).resolve().parent)]


def _pid_is_recorded_bot(pid: int, record: dict[str, Any]) -> bool:
    """Whether *pid* is still the bot *record* started, so a pid the OS reused is never signalled.
    Start fingerprints are opaque host-native values, not wall-clock seconds; a record with one fails
    closed when the live value differs or cannot be read."""
    if not _pid_alive(pid):
        return False
    from gateway.status import get_process_start_time

    recorded_start = record.get("pid_start_time")
    if recorded_start is not None:
        return type(recorded_start) is int and get_process_start_time(pid) == recorded_start
    # A record from before the fingerprint: match the exact bot argv, this plugin's bootstrap or core's
    # bundled ``-m plugins.google_meet.meet_bot``. Another process merely mentioning meet_bot is left alone.
    import psutil

    try:
        argv = psutil.Process(pid).cmdline()
    except psutil.Error:
        return False
    if not argv or _PYTHON_RE.fullmatch(Path(argv[0]).name.lower()) is None:
        return False
    return argv[1:] in (_bot_argv()[1:], ["-m", "plugins.google_meet.meet_bot"])


def start(url: str, *, out_dir: Optional[Path] = None, headed: bool = False,
          auth_state: Optional[str] = None, guest_name: str = "Hermes Agent", duration: Optional[str] = None,
          session_id: Optional[str] = None, mode: str = "transcribe", realtime_model: Optional[str] = None,
          realtime_voice: Optional[str] = None, realtime_instructions: Optional[str] = None,
          realtime_api_key: Optional[str] = None, greeting: Optional[str] = None) -> dict[str, Any]:
    """Spawn the meet_bot subprocess for *url*, stopping any running bot first (one active meeting)."""
    from .meet_bot import _is_safe_meet_url, _meeting_id_from_url
    if not _is_safe_meet_url(url):
        return {"ok": False, "error": "refusing: only https://meet.google.com/ URLs are allowed. got: " + repr(url)}
    if _pid_alive(int((_read_active() or {}).get("pid", 0))):
        stop(reason="replaced by new meet_join")
    meeting_id = _meeting_id_from_url(url)
    out = out_dir or (_root() / meeting_id)
    out.mkdir(parents=True, exist_ok=True)
    # Wipe stale files from a previous run of this meeting id.
    for name in ("transcript.txt", "transcript.jsonl", "status.json"):
        with contextlib.suppress(OSError):
            (out / name).unlink()
    # The bot acts for the served profile: its home, none of the launch profile's .env residue, no
    # inherited provider credentials (only the key resolved below). It runs this same interpreter,
    # so it keeps the launcher-composed PYTHONPATH (Hermes tree + deps) the sanitizer strips.
    from tools.environments.local import served_profile_child_env
    env = {**served_profile_child_env(), "HERMES_MEET_URL": url, "HERMES_MEET_OUT_DIR": str(out),
           "HERMES_MEET_GUEST_NAME": guest_name}
    if os.environ.get("PYTHONPATH"):
        env["PYTHONPATH"] = os.environ["PYTHONPATH"]
    for value, var in (
        (headed and "1", "HERMES_MEET_HEADED"),
        (auth_state, "HERMES_MEET_AUTH_STATE"),
        (duration, "HERMES_MEET_DURATION"),
        (mode, "HERMES_MEET_MODE"),  # bot defaults to transcribe when unset (v1 behavior)
        (realtime_model, "HERMES_MEET_REALTIME_MODEL"),
        (realtime_voice, "HERMES_MEET_REALTIME_VOICE"),
        (realtime_instructions, "HERMES_MEET_REALTIME_INSTRUCTIONS"),
        (greeting, "HERMES_MEET_GREETING")):
        if value:
            env[var] = value
    # Resolve the realtime key at SPAWN time in the parent, where the profile secret scope
    # (a contextvar) is installed; the detached child inherits env, not scope.
    if not realtime_api_key:
        from agent.secret_scope import get_secret
        realtime_api_key = get_secret("HERMES_MEET_REALTIME_KEY") or get_secret("OPENAI_API_KEY")
    if realtime_api_key:
        env["HERMES_MEET_REALTIME_KEY"] = realtime_api_key
    # Voice + system instructions are not join params on the CLI/MCP surface; resolve them from the
    # profile .env (same scope as the key) so they can be set once and persist. A miss or a scope
    # error must never break the spawn — the bot falls back to alloy / empty instructions.
    try:
        from agent.secret_scope import get_secret
        if "HERMES_MEET_REALTIME_VOICE" not in env:
            _v = get_secret("HERMES_MEET_REALTIME_VOICE")
            if _v:
                env["HERMES_MEET_REALTIME_VOICE"] = _v
        if "HERMES_MEET_REALTIME_INSTRUCTIONS" not in env:
            _v = get_secret("HERMES_MEET_REALTIME_INSTRUCTIONS")
            if _v:
                env["HERMES_MEET_REALTIME_INSTRUCTIONS"] = _v
        if "HERMES_MEET_GREETING" not in env and mode == "realtime":
            _v = get_secret("HERMES_MEET_GREETING")
            if _v:
                env["HERMES_MEET_GREETING"] = _v
        # Quién puede despertar al bot con la wake word (vacío = cualquiera). Mismo camino que la voz
        # y las instrucciones: se resuelve una vez desde el .env del perfil y persiste entre joins.
        if "HERMES_MEET_WAKE_SPEAKER" not in env:
            _v = get_secret("HERMES_MEET_WAKE_SPEAKER")
            if _v:
                env["HERMES_MEET_WAKE_SPEAKER"] = _v
    except Exception:
        pass
    log_path = out / "bot.log"
    # Detach: stdout/stderr → log file, new session so parent signals don't propagate.
    with open(log_path, "ab", buffering=0) as log_fh:
        proc = subprocess.Popen(_bot_argv(),
                                stdin=subprocess.DEVNULL,
                                # detached-spawn: ok — reached via files across turns, stopped by meet_leave (pid in .active.json)
                                stdout=log_fh, stderr=subprocess.STDOUT, env=env, start_new_session=True,
                                close_fds=True)
    from gateway.status import get_process_start_time
    record = {"pid": proc.pid, "pid_start_time": get_process_start_time(proc.pid),
              "meeting_id": meeting_id, "out_dir": str(out), "url": url,
              "started_at": time.time(), "session_id": session_id, "log_path": str(log_path), "mode": mode}
    _write_active(record)
    return {"ok": True, **record}


def status() -> dict[str, Any]:
    """Return the current meeting state, or ``{"ok": False, "reason": ...}``."""
    active = _read_active()
    if not active:
        return dict(_NO_ACTIVE)
    pid = int(active.get("pid", 0))
    alive = _pid_is_recorded_bot(pid, active) if pid else False

    status_path = Path(active.get("out_dir", "")) / "status.json"
    bot_status: dict[str, Any] = {}
    if status_path.is_file():
        try:
            bot_status = json.loads(status_path.read_text(encoding="utf-8-sig"))
        except Exception:
            pass

    # Monitor default del bot: quiénes están, qué se dijo y en qué fase va. Se publica aparte de
    # status.json para que el resumen no tenga que reconstruirlo desde el transcript.
    activity = read_json(Path(active.get("out_dir", "")) / "activity.json")

    return {
        "ok": True,
        "alive": alive,
        "pid": pid,
        "meetingId": active.get("meeting_id"),
        "url": active.get("url"),
        "startedAt": active.get("started_at"),
        "outDir": active.get("out_dir"),
        "sessionId": active.get("session_id"),
        **bot_status,
        **({"activity": activity} if isinstance(activity, dict) else {}),
    }


def transcript(last: Optional[int] = None) -> dict[str, Any]:
    """Read the current transcript file (empty result if the bot hasn't written one yet)."""
    active = _read_active()
    if not active:
        return dict(_NO_ACTIVE)
    tp = Path(active.get("out_dir", "")) / "transcript.txt"
    if not tp.is_file():
        return {
            "ok": True,
            "meetingId": active.get("meeting_id"),
            "lines": [],
            "total": 0,
            "path": str(tp),
        }
    text = tp.read_text(encoding="utf-8-sig", errors="replace")
    all_lines = [ln for ln in text.splitlines() if ln.strip()]
    return {"ok": True, "meetingId": active.get("meeting_id"),
            "lines": all_lines[-last:] if last else all_lines, "total": len(all_lines), "path": str(tp)}


def enqueue_say(text: str) -> dict[str, Any]:
    """Append a ``say`` request to ``<out_dir>/say_queue.jsonl``.
    Refused when no meeting is active or the active bot is transcribe-only."""
    text = (text or "").strip()
    if not text:
        return {"ok": False, "reason": "text is required"}
    active = _read_active()
    if not active:
        return dict(_NO_ACTIVE)
    if active.get("mode") != "realtime":
        return {"ok": False, "reason": ("active meeting is in transcribe mode — pass mode='realtime' "
                                        "to meet_join to enable agent speech")}
    out_dir = Path(active.get("out_dir", ""))
    if not out_dir.is_dir():
        return {"ok": False, "reason": f"out_dir missing: {out_dir}"}
    queue_path = out_dir / "say_queue.jsonl"
    entry = {"id": uuid.uuid4().hex[:12], "text": text}
    with say_queue_lock(queue_path), queue_path.open("a", encoding="utf-8") as f:
        f.write(json.dumps(entry) + "\n")
    return {"ok": True, "meetingId": active.get("meeting_id"), "enqueued_id": entry["id"],
            "queue_path": str(queue_path)}


def stop(*, reason: str = "requested") -> dict[str, Any]:
    """SIGTERM the active bot (SIGKILL after 10s), then clear the active pointer."""
    active = _read_active()
    if not active:
        return dict(_NO_ACTIVE)
    pid = int(active.get("pid", 0))
    out_dir = active.get("out_dir")
    if _pid_is_recorded_bot(pid, active):
        _kill(pid, signal.SIGTERM)
        for _ in range(20):
            if not _pid_is_recorded_bot(pid, active):
                break
            time.sleep(0.5)
        else:
            if _pid_is_recorded_bot(pid, active):
                _kill(pid, signal.SIGKILL)  # windows-footgun: ok — POSIX-only plugin (google_meet registers no-op on Windows; see __init__.py)
    _active_file().unlink(missing_ok=True)
    return {"ok": True, "reason": reason, "meetingId": active.get("meeting_id"),
            "transcriptPath": str(Path(out_dir) / "transcript.txt") if out_dir else None}


_AGE_RE = re.compile(r"^\s*(\d+(?:\.\d+)?)\s*([smhdw])\s*$", re.IGNORECASE)
_AGE_UNITS = {"s": 1, "m": 60, "h": 3600, "d": 86400, "w": 604800}
# Restos del enfoque viejo de cámara (y4m suelto en la raíz): no son de ninguna reunión.
_STRAY_FILES = ("avatar.gif", "avatar.y4m")


def parse_age(text: str) -> float:
    """``7d`` / ``24h`` / ``30m`` / ``2w`` / ``90s`` → segundos."""
    m = _AGE_RE.match(text or "")
    if not m:
        raise ValueError(f"periodo inválido: {text!r} (usa 7d, 24h, 30m, 2w o 90s)")
    return float(m.group(1)) * _AGE_UNITS[m.group(2).lower()]


def _dir_bytes(path: Path) -> int:
    total = 0
    for p in path.rglob("*"):
        with contextlib.suppress(OSError):
            if p.is_file():
                total += p.stat().st_size
    return total


def _dir_newest_mtime(path: Path) -> float:
    """La edad de una carpeta es la de su archivo más nuevo (no la del directorio, que cambia al
    listarlo o al escribir temporales). Sin archivos, vale la del propio directorio."""
    newest = None
    for p in path.rglob("*"):
        with contextlib.suppress(OSError):
            if p.is_file():
                newest = p.stat().st_mtime if newest is None else max(newest, p.stat().st_mtime)
    return newest if newest is not None else path.stat().st_mtime


def clean(*, older_than: str = "7d", dry_run: bool = False, everything: bool = False) -> dict[str, Any]:
    """Delete meeting folders (transcripts included) older than a period.

    A folder's age is its newest file, so a long call is never cut in half; the active meeting is
    never touched. ``everything=True`` ignores the age. ``dry_run`` only reports. Also sweeps the
    stray avatar files an older camera approach left at the root of ``workspace/meetings``.
    """
    root = _root()
    if not root.is_dir():
        return {"ok": True, "root": str(root), "removed": [], "freedBytes": 0, "dryRun": dry_run}
    cutoff = parse_age(older_than) if not everything else None
    now = time.time()
    active = _read_active() or {}
    active_dir = Path(active["out_dir"]).resolve() if active.get("out_dir") else None
    removed, kept = [], []
    for entry in sorted(root.iterdir()):
        if entry.name.startswith("."):
            continue
        is_stray = entry.is_file() and entry.name in _STRAY_FILES
        if entry.is_dir():
            newest = _dir_newest_mtime(entry)
        elif is_stray:
            newest = entry.stat().st_mtime
        else:
            continue  # auth.json y demás: nunca se tocan
        if entry.resolve() == active_dir:
            kept.append({"path": str(entry), "reason": "reunión activa"})
            continue
        age = now - newest
        if cutoff is not None and age < cutoff:
            kept.append({"path": str(entry), "reason": f"más reciente que {older_than}", "ageSeconds": int(age)})
            continue
        size = entry.stat().st_size if entry.is_file() else _dir_bytes(entry)
        removed.append({"path": str(entry), "bytes": size, "ageSeconds": int(age)})
        if not dry_run:
            if entry.is_dir():
                shutil.rmtree(entry, ignore_errors=True)
            else:
                with contextlib.suppress(OSError):
                    entry.unlink()
    return {"ok": True, "root": str(root), "dryRun": dry_run, "period": "all" if everything else older_than,
            "removed": removed, "kept": kept, "freedBytes": sum(r["bytes"] for r in removed)}
