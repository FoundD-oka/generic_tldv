"""Haas-ja (GGUF) transcription with speaker turns from a diarization model.

Haas-ja v1.5 returns text only: no timestamps and no speaker labels. A meeting
transcript therefore takes two steps, as in the upstream example
(Haas-ASR/examples/speakers/transcribe_with_speakers.py):

1. a diarizer (NVIDIA Nemotron-3-Diarization) finds who speaks when;
2. haas-gguf transcribes each speaker turn as its own clip.

The functions here are pure where possible so that tests can run without the
model files; the two model-backed steps are injected as callables.
"""
from __future__ import annotations

import json
import re
import subprocess
import tempfile
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Iterable, Optional, Sequence

import numpy as np
import soundfile as sf

SAMPLE_RATE = 16_000
# A speaker's segments closer than this are one turn (upstream example: 1.0 s).
MAX_PAUSE_SECONDS = 1.0
# Diarizer boundaries are frame-quantised (80 ms); a little context keeps the
# first and last mora of a turn without reaching far into the next speaker.
TURN_PADDING_SECONDS = 0.12
# Turns shorter than this rarely hold a word; they are kept only when they
# carry text after padding (haas-gguf returns "" for silence).
MIN_TURN_SECONDS = 0.25
# haas-gguf loads every file of one call into memory before decoding.
FILES_PER_CALL = 256
_LEXICAL_HINTS_RE = re.compile(r"<lexical_hints_json>(.*?)</lexical_hints_json>", re.S)
_WORD_FORBIDDEN = ("=", "＝")
# Haas-ja v1.5 sometimes opens a turn with a subtitle-style speaker tag that
# nobody said ("関/そうですね", "青木/...", or a bare "/"). Observed on real
# meetings (2026-12-26: 82 of 1,621 turns, names 関/青木/下山), never mid-text
# and never on read speech (FLEURS). Only a short leading tag is removed.
_SPEAKER_TAG_RE = re.compile(r"^\s*(?:[一-龯々ぁ-んァ-ヶー]{1,4})?[/／]\s*")


@dataclass(frozen=True)
class Turn:
    start: float
    end: float
    speaker: int


class HaasError(RuntimeError):
    def __init__(self, code: str, message: str, *, status_code: int = 422):
        super().__init__(message)
        self.code = code
        self.status_code = status_code


def merge_turns(raw: Iterable[Turn], max_pause: float = MAX_PAUSE_SECONDS) -> list[Turn]:
    """Join a speaker's consecutive segments across short pauses, in time order.

    Overlapping speech stays as two turns (one per speaker); each is
    transcribed from the same mixed audio, as the upstream example does.
    """
    turns: list[Turn] = []
    for item in sorted(raw, key=lambda t: (t.start, t.end, t.speaker)):
        if item.end <= item.start:
            continue
        last = turns[-1] if turns else None
        if last and last.speaker == item.speaker and item.start - last.end < max_pause:
            turns[-1] = Turn(last.start, max(last.end, item.end), last.speaker)
        else:
            turns.append(item)
    return turns


def vocabulary_from_prompt(prompt: Optional[str]) -> list[str]:
    """Convert meeting-api's dictionary prompt to haas-gguf ``--word`` specs.

    meeting-api sends ``<lexical_hints_json>[{"term": .., "reading": ..}]``
    (transcription_dictionary.build_dictionary_prompt). Haas boosts those
    spellings directly, so no free-form prompt text reaches the model.
    """
    if not prompt:
        return []
    match = _LEXICAL_HINTS_RE.search(prompt)
    if not match:
        return []
    try:
        entries = json.loads(match.group(1))
    except json.JSONDecodeError:
        return []
    specs: list[str] = []
    seen: set[str] = set()
    for entry in entries if isinstance(entries, list) else []:
        if not isinstance(entry, dict):
            continue
        term = str(entry.get("term") or "").strip()
        if not term or any(ch in term for ch in _WORD_FORBIDDEN) or term in seen:
            continue
        seen.add(term)
        reading = str(entry.get("reading") or "").strip()
        readings = [r.strip() for r in re.split(r"[,、，]", reading) if r.strip()] if reading else []
        specs.append(term + ("=" + ",".join(readings) if readings else ""))
    return specs


def decode_audio(src: Path, dst: Path, *, timeout: float = 600.0) -> None:
    """Any container ffmpeg reads -> 16 kHz mono 16-bit WAV."""
    proc = subprocess.run(
        ["ffmpeg", "-nostdin", "-loglevel", "error", "-y", "-i", str(src),
         "-ac", "1", "-ar", str(SAMPLE_RATE), "-c:a", "pcm_s16le", str(dst)],
        capture_output=True, timeout=timeout,
    )
    if proc.returncode != 0 or not dst.exists():
        raise HaasError("audio_decode_failed", "ffmpeg could not decode the uploaded audio")


def turn_clips(audio: np.ndarray, turns: Sequence[Turn], *, padding: float = TURN_PADDING_SECONDS,
               rate: int = SAMPLE_RATE) -> list[np.ndarray]:
    total = len(audio)
    clips = []
    for turn in turns:
        a = max(0, int((turn.start - padding) * rate))
        b = min(total, int((turn.end + padding) * rate))
        clips.append(audio[a:b])
    return clips


def parse_haas_output(stdout: str, files: Sequence[str]) -> dict[str, str]:
    """haas-gguf prints ``path<TAB>text`` per file when given several files."""
    texts: dict[str, str] = {}
    wanted = set(files)
    for line in stdout.splitlines():
        path, sep, text = line.partition("\t")
        if sep and path in wanted:
            texts[path] = text.strip()
    missing = wanted - texts.keys()
    if missing:
        raise HaasError("asr_output_incomplete", f"haas-gguf returned no text for {len(missing)} clip(s)",
                        status_code=502)
    return texts


class HaasGguf:
    """Runs the haas-gguf binary on many clips per process (one model load)."""

    def __init__(self, binary: Path, model: Path, *, threads: Optional[int] = None,
                 mode: Optional[str] = None, timeout_per_audio_second: float = 0.5,
                 min_timeout: float = 120.0):
        self.binary, self.model = Path(binary), Path(model)
        self.threads, self.mode = threads, mode
        self.timeout_per_audio_second, self.min_timeout = timeout_per_audio_second, min_timeout

    def __call__(self, clips: Sequence[np.ndarray], words: Sequence[str]) -> list[str]:
        texts: list[str] = []
        with tempfile.TemporaryDirectory(prefix="haas-clips-") as tmp:
            for offset in range(0, len(clips), FILES_PER_CALL):
                batch = clips[offset:offset + FILES_PER_CALL]
                files = []
                for i, clip in enumerate(batch):
                    path = str(Path(tmp) / f"clip_{offset + i:06d}.wav")
                    sf.write(path, clip, SAMPLE_RATE, subtype="PCM_16")
                    files.append(path)
                if len(files) == 1:  # one file prints bare text; pad so output is always tabbed
                    pad = str(Path(tmp) / "pad.wav")
                    sf.write(pad, np.zeros(SAMPLE_RATE // 2, dtype=np.float32), SAMPLE_RATE, subtype="PCM_16")
                    run_files = files + [pad]
                else:
                    run_files = files
                cmd = [str(self.binary), "-m", str(self.model)]
                if self.threads:
                    cmd += ["-t", str(self.threads)]
                if self.mode:
                    cmd += ["--mode", self.mode]
                for word in words:
                    cmd += ["--word", word]
                for path in run_files:
                    cmd += ["-f", path]
                seconds = sum(len(c) for c in batch) / SAMPLE_RATE
                timeout = max(self.min_timeout, seconds * self.timeout_per_audio_second)
                try:
                    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
                except subprocess.TimeoutExpired as exc:
                    raise HaasError("asr_timeout", "haas-gguf timed out", status_code=504) from exc
                if proc.returncode != 0:
                    tail = (proc.stderr or "").strip().splitlines()[-1:] or ["no stderr"]
                    raise HaasError("asr_failed", f"haas-gguf failed: {tail[0][:300]}", status_code=502)
                parsed = parse_haas_output(proc.stdout, run_files)
                texts.extend(parsed[path] for path in files)
        return texts


def clean_text(text: str) -> str:
    """Drop a hallucinated leading speaker tag; keep everything else verbatim."""
    return _SPEAKER_TAG_RE.sub("", (text or "").strip(), count=1).strip()


def build_segments(turns: Sequence[Turn], texts: Sequence[str], *, salt: Optional[str] = None) -> list[dict]:
    """stt.v1 segments: one per non-empty turn, anonymous per-call speaker ids.

    The ids mirror the Gemini adapter's ``g:<salt>:sN`` shape with an ``h``
    prefix, so downstream code can tell Haas clusters apart. Unlike Gemini's
    per-5-minute-chunk labels, one diarizer pass covers the whole recording,
    so an id names the same voice for the whole meeting.
    """
    if len(turns) != len(texts):
        raise HaasError("asr_output_incomplete", "turn and text counts differ", status_code=502)
    salt = salt or uuid.uuid4().hex[:8]
    order: dict[int, int] = {}
    segments: list[dict] = []
    for turn, text in zip(turns, texts):
        text = clean_text(text)
        if not text:
            continue
        label = order.setdefault(turn.speaker, len(order) + 1)
        segments.append({
            "id": len(segments),
            "start": round(turn.start, 3),
            "end": round(turn.end, 3),
            "text": text,
            "speaker": f"h:{salt}:s{label}",
        })
    return segments


def transcribe_file(
    wav_path: Path,
    *,
    diarize: Callable[[np.ndarray], list[Turn]],
    asr: Callable[[Sequence[np.ndarray], Sequence[str]], list[str]],
    words: Sequence[str] = (),
    language: str = "ja",
) -> dict:
    audio, rate = sf.read(str(wav_path), dtype="float32")
    if audio.ndim > 1:
        audio = audio.mean(axis=1)
    if rate != SAMPLE_RATE:
        raise HaasError("audio_format_unsupported", "expected 16 kHz audio after decoding")
    duration = len(audio) / SAMPLE_RATE
    if duration == 0 or not np.any(audio):
        return {"text": "", "language": language, "language_probability": 1.0,
                "duration": duration, "segments": []}
    # Merge, drop slivers, merge again: a dropped sliver of another voice must
    # not keep one speaker's turn split in two.
    turns = merge_turns(t for t in merge_turns(diarize(audio)) if t.end - t.start >= MIN_TURN_SECONDS)
    texts = asr(turn_clips(audio, turns), words) if turns else []
    segments = build_segments(turns, texts)
    return {
        "text": " ".join(s["text"] for s in segments),
        "language": language,
        "language_probability": 1.0,
        "duration": duration,
        "segments": segments,
    }
