#!/usr/bin/env python3
"""Destila un transcript crudo de Google Meet en turnos limpios.

Uso: distill_transcript.py <transcript_crudo.txt> [salida.txt]

El transcript del bot acumula un snapshot por mutación del DOM (mismo texto repetido,
creciendo palabra a palabra). Este script agrupa las líneas del mismo hablante con un
hueco <=4 s en un turno y conserva la versión más larga (el snapshot completo) de cada
turno, descartando rellenos trivial. Imprime a stdout o escribe en <salida> si se pasa.
"""
import re
import sys
from datetime import datetime

LINE = re.compile(r"^\[(\d{2}:\d{2}:\d{2})\]\s+(.+?)\s+\(id=([0-9a-f]+)\):\s*(.*)$")

FILLERS = {"si", "no", "ok", "vale", "yes", "eh", "mhm", "gracias", "ya", "bueno"}


def distill(path):
    rows = []
    with open(path, encoding="utf-8", errors="replace") as f:
        for raw in f:
            m = LINE.match(raw.rstrip("\n"))
            if not m:
                continue
            ts, speaker, _pid, text = m.groups()
            rows.append((datetime.strptime(ts, "%H:%M:%S"), speaker.strip(), text.strip()))

    turns, cur, prev = [], None, None
    for t, speaker, text in rows:
        if cur and speaker == cur["speaker"] and (t - prev).total_seconds() <= 4:
            if len(text) > len(cur["text"]):
                cur["text"] = text
            cur["t"] = t
        else:
            if cur:
                turns.append(cur)
            cur = {"speaker": speaker, "text": text, "t": t}
        prev = t
    if cur:
        turns.append(cur)
    return rows, turns


def useful(txt):
    t = txt.lower().strip(" .,!?")
    return len(t) >= 12 and t not in FILLERS


def main():
    if len(sys.argv) < 2:
        print(__doc__)
        sys.exit(1)
    src = sys.argv[1]
    out = sys.argv[2] if len(sys.argv) > 2 else None
    rows, turns = distill(src)
    turns = [x for x in turns if useful(x["text"])]
    lines = [f"# transcript destilado — {len(turns)} turnos (de {len(rows)} lineas crudas)", ""]
    for b in turns:
        lines.append(f"[{b['t'].strftime('%H:%M:%S')}] {b['speaker']}: {b['text']}")
    text = "\n".join(lines)
    if out:
        with open(out, "w", encoding="utf-8") as f:
            f.write(text + "\n")
        print(f"escrito {out}: {len(turns)} turnos de {len(rows)} lineas")
    else:
        print(text)


if __name__ == "__main__":
    main()
