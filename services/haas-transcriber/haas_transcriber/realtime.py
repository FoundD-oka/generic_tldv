"""Live (during the meeting) transcription for the Bot, with Haas instead of Whisper.

The Bot sends each speaker's unconfirmed audio (up to about 15 s) once a second and
commits text that two successive results agree on. It may only cut its audio where the
result shows a pause, so a result needs times: Whisper gives one per word. Haas gives
text only, so the audio is split at pauses here and each phrase is decoded on its own;
every phrase becomes one segment with the times of its speech.

The phrases tile the request: every sample is decoded in exactly one phrase, so a pause
found in the wrong place can move a boundary but never drop audio. Pauses come from Silero
VAD (as the Bot's gate and the Whisper worker's VAD use). It reads the audio in order, so
the phrases of a buffer's beginning come out the same when the Bot sends the same audio
again with more appended; their texts then agree and the Bot can commit them. (A loudness
rule failed here: after the Bot cuts, a buffer starts inside speech, and the level of
20 ms frames varies too much within speech.)
"""

from __future__ import annotations

import collections
import hashlib
import os
import queue
import struct
import subprocess
import threading
from dataclasses import dataclass
from typing import Iterable, Optional, Sequence

import numpy as np

from .pipeline import clean_text

SAMPLE_RATE = 16_000
# A pause between phrases: this long without speech (Silero VAD, threshold VAD_THRESHOLD).
PAUSE_SECONDS = 0.3
VAD_THRESHOLD = 0.5
MIN_SPEECH_MS = 100
# Silero VAD widens each stretch of speech by this much, so reported times hold onsets.
SPEECH_PAD_MS = 50
# The VAD sees new speech late. When the last phrase's speech ends less than this before
# the end of the request, its end is reported as the request's end, so the Bot (which cuts
# up to 0.3 s into a pause it is shown) cannot cut into a word that is just starting.
TAIL_GUARD_SECONDS = 0.6
# Phrases are cut at the quietest point before this length (Haas reads up to about 30 s).
MAX_PHRASE_SECONDS = 25.0
CUT_SEARCH_SECONDS = 3.0
# Requests longer than this are refused: the Bot sends at most its buffer (15 s).
MAX_REQUEST_SECONDS = 60.0


@dataclass(frozen=True)
class Phrase:
    start: int  # first sample of the decoded audio
    end: int  # sample after the decoded audio
    speech_start: int  # first sample of its speech (start if none was found)
    speech_end: int  # sample after its speech (end if none was found)


_vad_lock = threading.Lock()
_vad_model = None


def speech_spans(audio: np.ndarray, *, rate: int = SAMPLE_RATE,
                 pause: float = PAUSE_SECONDS) -> list[tuple[int, int]]:
    """Stretches of speech, [start, end) in samples, that pauses of `pause` separate."""
    global _vad_model
    import torch

    with _vad_lock:
        if _vad_model is None:
            threads = torch.get_num_threads()
            from silero_vad import load_silero_vad  # sets torch to one thread on import

            torch.set_num_threads(threads)
            _vad_model = load_silero_vad()
        from silero_vad import get_speech_timestamps

        found = get_speech_timestamps(
            torch.from_numpy(np.ascontiguousarray(audio, dtype=np.float32)), _vad_model,
            sampling_rate=rate, threshold=VAD_THRESHOLD, min_silence_duration_ms=int(pause * 1000),
            min_speech_duration_ms=MIN_SPEECH_MS, speech_pad_ms=SPEECH_PAD_MS,
        )
    return [(int(t["start"]), int(t["end"])) for t in found]


def _quietest_cut(audio: np.ndarray, first: int, limit: int, rate: int) -> int:
    """Centre of the quietest 100 ms window of audio[first:limit]."""
    window = rate // 10
    span = np.asarray(audio[first:limit], dtype=np.float64)
    if span.size <= window:
        return limit
    energy = np.cumsum(np.concatenate([[0.0], span * span]))
    offset = int(np.argmin(energy[window:] - energy[:-window]))
    return first + offset + window // 2


def split_phrases(audio: np.ndarray, *, rate: int = SAMPLE_RATE,
                  spans: Optional[Sequence[tuple[int, int]]] = None,
                  max_phrase: float = MAX_PHRASE_SECONDS) -> list[Phrase]:
    """Phrases that tile `audio`, split in the middle of every pause between `spans` of
    speech (speech_spans when None). Audio without speech is one phrase: Haas reads
    silence as no text, and nothing the VAD missed is dropped."""
    n = len(audio)
    if n == 0:
        return []
    runs = sorted((max(0, a), min(n, b)) for a, b in (speech_spans(audio, rate=rate) if spans is None else spans))
    runs = [r for r in runs if r[1] > r[0]]
    if not runs:
        return [Phrase(0, n, 0, n)]
    bounds = [0] + [max(a[1], (a[1] + b[0]) // 2) for a, b in zip(runs, runs[1:])] + [n]
    limit, search = int(max_phrase * rate), int(CUT_SEARCH_SECONDS * rate)
    phrases = []
    for (s, e), lo, hi in zip(runs, bounds, bounds[1:]):
        while hi - lo > limit:  # continuous speech: cut at the quietest point before the limit
            cut = _quietest_cut(audio, lo + limit - search, lo + limit, rate)
            phrases.append(Phrase(lo, cut, min(max(lo, s), cut), cut))
            lo = s = cut
        phrases.append(Phrase(lo, hi, min(max(lo, s), hi), max(min(hi, e), lo)))
    return phrases


def segments_for(phrases: Sequence[Phrase], texts: Sequence[str], *, rate: int = SAMPLE_RATE,
                 duration: float) -> list[dict]:
    """Whisper-style segments: one per phrase with text, times of its speech in seconds."""
    out = []
    total = phrases[-1].end if phrases else 0
    for phrase, text in zip(phrases, texts):
        text = clean_text(text)  # drops a made-up leading speaker tag ("関/")
        if not text:
            continue
        speech_end = phrase.speech_end
        if phrase.end == total and total - speech_end < TAIL_GUARD_SECONDS * rate:
            speech_end = total
        start, end = phrase.speech_start / rate, min(speech_end / rate, duration)
        out.append({"id": len(out), "start": round(start, 3), "end": round(end, 3), "text": text})
    return out


def whisper_response(segments: list[dict], *, duration: float) -> dict:
    """The JSON the Bot reads from the Whisper worker. Haas has no confidence scores, so
    the Bot's quality checks see neutral values."""
    for s in segments:
        s.setdefault("temperature", 0.0)
        s.setdefault("avg_logprob", 0.0)
        s.setdefault("compression_ratio", 1.0)
        s.setdefault("no_speech_prob", 0.0)
    return {
        "text": "".join(s["text"] for s in segments),
        "language": "ja",
        "language_probability": 1.0,
        "duration": round(duration, 3),
        "segments": segments,
    }


class DecoderError(RuntimeError):
    pass


class ClipDecoder:
    """A haas-clipd process that keeps the model loaded and decodes one clip at a time.

    Protocol (see native/haas_clipd.cpp): after loading it prints READY. For each clip it
    reads a little-endian uint32 sample count and that many float32 samples and prints
    one line of text."""

    def __init__(self, command: Sequence[str], *, timeout: float = 20.0, start_timeout: float = 120.0,
                 cache_size: int = 512):
        self.command = list(command)
        self.timeout = timeout
        self.start_timeout = start_timeout
        self._proc: Optional[subprocess.Popen] = None
        self._lines: Optional[queue.Queue] = None
        self._lock = threading.Lock()
        self._cache: collections.OrderedDict[bytes, str] = collections.OrderedDict()
        self._cache_size = cache_size
        self.decoded_seconds = 0.0
        self.cache_hits = 0

    def _reader(self, proc: subprocess.Popen, lines: queue.Queue) -> None:
        for raw in proc.stdout:  # type: ignore[union-attr]
            lines.put(raw.decode("utf-8", "replace").rstrip("\r\n"))
        lines.put(None)

    def _start(self) -> None:
        proc = subprocess.Popen(self.command, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                stderr=subprocess.DEVNULL)
        lines: queue.Queue = queue.Queue()
        threading.Thread(target=self._reader, args=(proc, lines), daemon=True).start()
        self._proc, self._lines = proc, lines
        first = self._next(self.start_timeout)
        if first != "READY":
            self._stop()
            raise DecoderError(f"haas-clipd did not start: {first!r}")

    def _next(self, timeout: float) -> Optional[str]:
        try:
            line = self._lines.get(timeout=timeout)  # type: ignore[union-attr]
        except queue.Empty:
            self._stop()
            raise DecoderError("haas-clipd timed out") from None
        if line is None:
            self._stop()
            raise DecoderError("haas-clipd exited")
        return line

    def _stop(self) -> None:
        proc, self._proc, self._lines = self._proc, None, None
        if proc and proc.poll() is None:
            proc.kill()
            proc.wait()

    @property
    def running(self) -> bool:
        return self._proc is not None and self._proc.poll() is None

    def start(self) -> None:
        with self._lock:
            if self._proc is None or self._proc.poll() is not None:
                self._start()

    def close(self) -> None:
        with self._lock:
            if self._proc and self._proc.poll() is None:
                try:
                    self._proc.stdin.close()  # type: ignore[union-attr]
                    self._proc.wait(timeout=5)
                except Exception:
                    pass
            self._stop()

    def decode(self, clips: Iterable[np.ndarray]) -> list[str]:
        """Texts of `clips` (float32 mono at 16 kHz). Clips seen recently come from a cache:
        the Bot sends the same phrases again every second."""
        texts = []
        with self._lock:
            for clip in clips:
                data = np.ascontiguousarray(clip, dtype="<f4").tobytes()
                key = hashlib.blake2b(data, digest_size=16).digest()
                hit = self._cache.get(key)
                if hit is not None:
                    self._cache.move_to_end(key)
                    self.cache_hits += 1
                    texts.append(hit)
                    continue
                text = self._decode_one(data)
                self.decoded_seconds += len(data) / 4 / SAMPLE_RATE
                self._cache[key] = text
                if len(self._cache) > self._cache_size:
                    self._cache.popitem(last=False)
                texts.append(text)
        return texts

    def _decode_one(self, data: bytes) -> str:
        for attempt in (1, 2):
            if self._proc is None or self._proc.poll() is not None:
                self._start()
            try:
                self._proc.stdin.write(struct.pack("<I", len(data) // 4) + data)  # type: ignore[union-attr]
                self._proc.stdin.flush()  # type: ignore[union-attr]
            except (BrokenPipeError, OSError):
                self._stop()
                if attempt == 2:
                    raise DecoderError("haas-clipd exited") from None
                continue
            try:
                line = self._next(self.timeout)
            except DecoderError:
                if attempt == 2:
                    raise
                continue
            if line.startswith("ERROR\t"):
                raise DecoderError(line[6:])
            return line
        raise DecoderError("haas-clipd failed")


def transcribe(decoder: ClipDecoder, audio: np.ndarray, *, rate: int = SAMPLE_RATE) -> dict:
    """The Whisper-style result for one Bot request."""
    duration = len(audio) / rate
    phrases = split_phrases(audio, rate=rate)
    texts = decoder.decode(audio[p.start:p.end] for p in phrases)
    return whisper_response(segments_for(phrases, texts, rate=rate, duration=duration), duration=duration)


def command_from_env() -> list[str]:
    """haas-clipd's command line from HAAS_CLIPD_BIN, HAAS_GGUF_MODEL, HAAS_THREADS,
    HAAS_MODE and HAAS_LIVE_WORDS_FILE (one word per line: 表記 or 表記=読み)."""
    binary = os.getenv("HAAS_CLIPD_BIN", "").strip()
    model = os.getenv("HAAS_GGUF_MODEL", "").strip()
    if not binary or not model:
        raise DecoderError("HAAS_CLIPD_BIN and HAAS_GGUF_MODEL must be set for live transcription")
    cmd = [binary, "-m", model]
    threads = int(os.getenv("HAAS_THREADS", "0") or 0)
    if threads:
        cmd += ["-t", str(threads)]
    mode = os.getenv("HAAS_MODE", "").strip()
    if mode:
        cmd += ["--mode", mode]
    for word in read_words(os.getenv("HAAS_LIVE_WORDS_FILE", "").strip()):
        cmd += ["--word", word]
    return cmd


def read_words(path: str) -> list[str]:
    if not path:
        return []
    words = []
    with open(path, encoding="utf-8") as f:
        for line in f:
            word = line.strip()
            if word and not word.startswith("#"):
                words.append(word)
    return words
