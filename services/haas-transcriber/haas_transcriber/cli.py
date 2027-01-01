"""Transcribe one recording from the command line (evaluation and smoke tests).

python -m haas_transcriber.cli meeting.webm out.json [--word "カボス=かぼす"]
"""
from __future__ import annotations

import argparse
import json
import os
import tempfile
import time
from pathlib import Path

from . import diarizer as diarizer_mod
from .pipeline import HaasGguf, decode_audio, transcribe_file


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("audio")
    ap.add_argument("out")
    ap.add_argument("--word", action="append", default=[])
    ap.add_argument("--binary", default=os.getenv("HAAS_GGUF_BIN"))
    ap.add_argument("--model", default=os.getenv("HAAS_GGUF_MODEL"))
    ap.add_argument("--device", default=os.getenv("HAAS_DIARIZER_DEVICE", "cpu"))
    a = ap.parse_args()
    if not a.binary or not a.model:
        ap.error("--binary/--model (or HAAS_GGUF_BIN/HAAS_GGUF_MODEL) are required")
    diarize = diarizer_mod.NemotronDiarizer(device=a.device)
    t0 = time.time()
    diarize.warm_up()
    t1 = time.time()
    with tempfile.TemporaryDirectory(prefix="haas-cli-") as tmp:
        wav = Path(tmp) / "audio.wav"
        decode_audio(Path(a.audio), wav)
        result = transcribe_file(wav, diarize=diarize, asr=HaasGguf(a.binary, a.model), words=a.word)
    t2 = time.time()
    result["timing"] = {"model_load_seconds": round(t1 - t0, 1), "transcribe_seconds": round(t2 - t1, 1)}
    Path(a.out).write_text(json.dumps(result, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"duration={result['duration']:.0f}s segments={len(result['segments'])} "
          f"speakers={len({s['speaker'] for s in result['segments']})} "
          f"load={t1 - t0:.1f}s transcribe={t2 - t1:.1f}s")


if __name__ == "__main__":
    main()
