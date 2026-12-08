"""Monitor por defecto de la reunión (``activity.json``).

El plugin publica solo —sin que el agente dispare ni un watcher— un estado vivo cada ~15 s:
quiénes están (conteo crudo + nombres), actividad reciente (últimas captions + resumen de una
línea) y fase de la reunión. Estos tests cubren el tick del drain loop, el contenido del snapshot
y que ``meet_status`` (``process_manager.status``) lo devuelva.
"""

from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import patch

from google_meet_plugin.meet_bot import (
    _ACTIVITY_INTERVAL_S, _ACTIVITY_RECENT_CAPTIONS, _ALONE_TEXT_RE, _BotConfig, _BotState,
    _PARTICIPANTS_JS, _activity_snapshot, _drain_loop, _meeting_phase, _write_activity)


class _El:
    """Locator de Playwright de mentira: visible solo si *present* lo dice."""

    def __init__(self, page, present, label):
        self.page, self._present, self.label = page, present, label

    first = property(lambda self: self)
    def count(self): return 1 if self._present() else 0
    def is_visible(self): return self._present()
    def click(self, timeout=None): self.page.clicked.append(self.label)


class _MonitorPage:
    """Pestaña de Meet con tiles de participantes en ``evaluate(_PARTICIPANTS_JS)`` y reloj falso."""

    def __init__(self, participants, stop, end_at, *, alone_at=None):
        self.participants, self.stop, self.end_at, self.clock = list(participants), stop, end_at, 0.0
        self.alone_at = alone_at
        self.captions: list[dict] = []
        self.clicked: list[str] = []

    def get_by_text(self, pattern):
        if pattern is _ALONE_TEXT_RE:
            return _El(self, lambda: self.alone_at is not None and self.clock >= self.alone_at, pattern)
        return _El(self, lambda: False, pattern)

    def get_by_role(self, role, name=None, exact=False):
        return _El(self, lambda: False, name)

    def locator(self, selector):
        return _El(self, lambda: False, selector)

    def evaluate(self, js):
        if js is _PARTICIPANTS_JS:
            return list(self.participants)
        if self.captions:  # el MutationObserver del bot sólo entrega cada caption una vez
            out, self.captions = self.captions, []
            return out
        return []

    def is_closed(self): return False

    def sleep(self, seconds):
        self.clock += seconds
        if self.clock >= self.end_at:
            self.stop["stop"] = True


def _state(tmp_path, **kw):
    state = _BotState(tmp_path / "out", "abc-defg-hij", "https://meet.google.com/abc-defg-hij")
    if kw:
        state.set(**kw)
    return state


def _run_loop(tmp_path, page, state, end_at):
    """Corre el drain loop con reloj falso y devuelve los activity.json publicados, en orden."""
    import time as _time

    from google_meet_plugin import meet_bot

    stop = {"stop": False}
    page.stop = stop
    page.end_at = end_at
    published: list[dict] = []
    real_write = meet_bot.atomic_json_write

    def spy(path, data):
        if str(path).endswith("activity.json"):
            published.append(json.loads(json.dumps(data, ensure_ascii=False)))
        return real_write(path, data)

    clock = SimpleNamespace(time=lambda: page.clock, sleep=page.sleep, strftime=_time.strftime,
                            localtime=_time.localtime)
    with patch.object(meet_bot, "atomic_json_write", spy), patch.object(meet_bot, "time", clock):
        _drain_loop(page, _BotConfig(guest_name="Bot", duration_s=0, lobby_timeout=300), state,
                    {"session": None, "enabled": False}, stop)
    return published


# ---------------------------------------------------------------------------
# El tick existe por DEFAULT y respeta el intervalo
# ---------------------------------------------------------------------------

def test_activity_is_published_by_default_every_interval(tmp_path):
    """Nadie llama a nada: el drain loop publica activity.json solo, cada ~15 s."""
    page = _MonitorPage(["Álvaro Lizama", "Tú", "Ana"], stop=None, end_at=0)
    state = _state(tmp_path, in_call=True)

    published = _run_loop(tmp_path, page, state, end_at=int(_ACTIVITY_INTERVAL_S * 2) + 10)

    assert published, "el monitor no publicó activity.json sin que el agente lo disparara"
    # 0 s, 15 s, 30 s sobre 40 s simulados: un tick por intervalo, ni uno más.
    assert len(published) == 3
    ticks = [p["updatedAt"] for p in published]
    assert ticks == [0.0, 15.0, 30.0]
    assert (tmp_path / "out" / "activity.json").is_file()

    last = json.loads((tmp_path / "out" / "activity.json").read_text(encoding="utf-8"))
    assert last["phase"] == "in_call" and last["inCall"] is True
    # El primer tick pudo adelantarse al escaneo de participantes; el último ya los trae.
    assert last["participants"]["count"] == 3
    assert last["participants"]["names"] == ["Álvaro Lizama", "Tú", "Ana"]
    assert last["participants"]["selfDetected"] == ["Tú"]
    assert last["participants"]["humans"] == 2
    assert "3 tile(s)" in last["summary"]
    # status.json sigue siendo JSON válido y apunta al archivo del monitor.
    status = json.loads(state.status_path.read_text(encoding="utf-8"))
    assert status["activityPath"].endswith("activity.json")
    assert status["participants"] == ["Álvaro Lizama", "Tú", "Ana"]


def test_activity_picks_up_the_captions_the_loop_drains(tmp_path):
    """La ventana rodante se llena con lo que el drain loop saca del MutationObserver."""
    page = _MonitorPage(["Ana"], stop=None, end_at=0)
    page.captions = [{"speaker": "Ana", "text": "hola a todos"}, {"speaker": "You", "text": "aquí el bot"}]
    state = _state(tmp_path, in_call=True)

    published = _run_loop(tmp_path, page, state, end_at=int(_ACTIVITY_INTERVAL_S) + 2)

    queued = [r for p in published for r in p["activity"]["recent"]]
    assert [r["text"] for r in queued] == ["hola a todos", "aquí el bot"]
    assert queued[1]["self"] is True  # el eco del propio bot no se cuenta como plática de terceros
    assert published[-1]["activity"]["snippet"] == "Ana: hola a todos | You: aquí el bot"
    assert published[-1]["activity"]["transcriptLines"] == 2


def test_activity_reports_lobby_before_admission(tmp_path):
    """En sala de espera el monitor ya existe (fase lobby), aunque no haya tiles que contar."""
    page = _MonitorPage([], stop=None, end_at=0)
    state = _state(tmp_path, lobby_waiting=True)

    published = _run_loop(tmp_path, page, state, end_at=3)

    assert published and published[0]["phase"] == "lobby"
    assert published[0]["participants"]["count"] == 0


def test_activity_flags_alone_while_sitting_in_the_call(tmp_path):
    page = _MonitorPage(["Bot"], stop=None, end_at=0, alone_at=0)
    state = _state(tmp_path, in_call=True)

    published = _run_loop(tmp_path, page, state, end_at=3)

    assert published[0]["alone"] is True


# ---------------------------------------------------------------------------
# Contenido del snapshot: actividad reciente, resumen y fases
# ---------------------------------------------------------------------------

def test_snapshot_keeps_a_rolling_window_of_captions(tmp_path):
    state = _state(tmp_path, in_call=True, participants=["Ana", "Tú"])
    for i in range(_ACTIVITY_RECENT_CAPTIONS + 4):
        state.record_caption("Ana", f"punto {i}")

    snap = _activity_snapshot(state, now=state.last_caption_at + 12.0)

    recent = snap["activity"]["recent"]
    assert len(recent) == _ACTIVITY_RECENT_CAPTIONS
    assert recent[-1]["text"] == f"punto {_ACTIVITY_RECENT_CAPTIONS + 3}"
    assert recent[0]["text"] == f"punto {(_ACTIVITY_RECENT_CAPTIONS + 4) - _ACTIVITY_RECENT_CAPTIONS}"
    assert snap["activity"]["transcriptLines"] == _ACTIVITY_RECENT_CAPTIONS + 4
    assert snap["activity"]["secondsSinceCaption"] == 12.0
    # El resumen de una línea condensa las últimas captions, no las 8 de la ventana.
    assert snap["activity"]["snippet"].count("Ana:") == 3
    assert snap["activity"]["snippet"].endswith(f"punto {_ACTIVITY_RECENT_CAPTIONS + 3}")
    assert "última caption hace 12s" in snap["summary"]


def test_snapshot_marks_the_bot_own_tile_as_self(tmp_path):
    state = _state(tmp_path, in_call=True, participants=["Álvaro", "You"])

    snap = _activity_snapshot(state, now=1.0)

    assert snap["participants"]["count"] == 2      # conteo crudo, tal como lo ve el DOM
    assert snap["participants"]["humans"] == 1     # el tile propio no se cuenta como humano
    assert snap["participants"]["selfDetected"] == ["You"]
    assert "1 humano(s)" in snap["summary"]


def test_phase_covers_every_way_the_meeting_ends(tmp_path):
    state = _state(tmp_path)
    assert _meeting_phase(state) == "joining"
    state.set(lobby_waiting=True)
    assert _meeting_phase(state) == "lobby"
    state.set(lobby_waiting=False, in_call=True)
    assert _meeting_phase(state) == "in_call"
    for reason, phase in (("call_ended", "call_ended"), ("removed", "removed"), ("alone", "alone"),
                          ("duration_expired", "ended"), ("lobby_timeout", "lobby_timeout"),
                          ("denied", "denied"), ("page_closed", "page_closed")):
        state.set(leave_reason=reason)
        assert _meeting_phase(state) == phase, reason
        state.set(leave_reason=None)
    state.set(in_call=False, exited=True)
    assert _meeting_phase(state) == "exited"


def test_write_activity_leaves_the_terminal_phase_on_disk(tmp_path):
    """El cierre de run_bot publica la fase final sin depender de otro escaneo del DOM."""
    state = _state(tmp_path, in_call=True)
    _write_activity(state, now=1.0)
    state.set(in_call=False, leave_reason="call_ended")

    _write_activity(state)

    final = json.loads(state.activity_path.read_text(encoding="utf-8"))
    assert final["phase"] == "call_ended" and final["leaveReason"] == "call_ended"
    assert final["inCall"] is False


# ---------------------------------------------------------------------------
# meet_status devuelve el monitor
# ---------------------------------------------------------------------------

def test_status_returns_the_activity_monitor(tmp_path, monkeypatch):
    from google_meet_plugin import process_manager as pm

    state = _state(tmp_path, in_call=True)
    state.record_caption("Ana", "arrancamos")
    _write_activity(state, now=10.0)
    monkeypatch.setattr(pm, "_pid_is_recorded_bot", lambda pid, record: True)
    pm._write_active({
        "pid": 4242, "meeting_id": "abc-defg-hij", "out_dir": str(state.out_dir),
        "url": "https://meet.google.com/abc-defg-hij", "started_at": 0,
    })

    res = pm.status()

    assert res["ok"] is True and res["alive"] is True
    # status.json intacto (mismas claves de siempre) …
    assert res["leaveReason"] is None and res["transcriptLines"] == 1
    # … y el monitor viaja en la misma respuesta.
    assert res["activity"]["phase"] == "in_call"
    assert res["activity"]["activity"]["recent"][-1]["text"] == "arrancamos"


def test_status_without_activity_file_stays_backwards_compatible(tmp_path):
    from google_meet_plugin import process_manager as pm

    out = tmp_path / "meeting"
    out.mkdir()
    (out / "status.json").write_text(json.dumps({"inCall": True, "transcriptLines": 0}))
    pm._write_active({"pid": 0, "meeting_id": "abc-defg-hij", "out_dir": str(out),
                      "url": "https://meet.google.com/abc-defg-hij", "started_at": 0})

    res = pm.status()

    assert res["ok"] is True and res["inCall"] is True
    assert "activity" not in res
