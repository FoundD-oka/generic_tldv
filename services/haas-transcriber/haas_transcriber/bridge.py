"""Diarize first, then let Gemini transcribe only the speech, then put speakers back.

The production Gemini worker splits a recording into 5-minute clips and names
speakers per clip, so one person gets a new id every 5 minutes. It also writes
made-up conversations into long stretches where nobody talks. This bridge sits
in front of the worker:

1. the diarizer (Nemotron-3-Diarization) finds who speaks when, once for the
   whole request;
2. every stretch longer than ``MAX_GAP_SECONDS`` that is outside the speech
   turns and digitally silent is shortened to that length, so the worker
   receives the speech in its natural rhythm and no long silence;
3. the worker's segments are mapped back to the original timeline and given the
   diarizer's speaker, which names one voice for the whole request.

Everything here is pure so that it can be tested without models or network.
"""
from __future__ import annotations

import bisect
import collections
import uuid
from dataclasses import dataclass
from typing import Iterable, Optional, Sequence

import numpy as np

from .pipeline import SAMPLE_RATE, Turn

FRAMES_PER_SECOND = 10
# Context kept around every speech turn (diarizer boundaries are 80 ms frames).
SPEECH_PADDING_SECONDS = 0.3
# A frame at or below this level is digital silence, the only level meeting-api treats
# as silence between remarks (final_transcription.DIGITAL_SILENCE_MAX_LEVEL): real
# remarks were measured down to about 20.
QUIET_LEVEL = 5.0
# A pause up to this long is kept as it is; a longer one is cut to this length.
MAX_GAP_SECONDS = 2.0
# A worker segment that straddles an original pause longer than this is kept on
# one side only, so it never claims the silence in between.
LONG_GAP_SECONDS = 30.0
# A segment whose overlap with one speaker is at least this share takes that
# speaker; a less clear segment takes the speaker its worker cluster maps to.
SEGMENT_MAJORITY = 0.7


@dataclass(frozen=True)
class Piece:
    """``[orig_start, orig_end)`` of the recording, placed at ``cond_start`` in the sent audio."""

    orig_start: float
    orig_end: float
    cond_start: float

    @property
    def cond_end(self) -> float:
        return self.cond_start + (self.orig_end - self.orig_start)


def frame_levels(audio: np.ndarray, rate: int = SAMPLE_RATE) -> np.ndarray:
    """RMS of every 100 ms in 16-bit units, as meeting-api measures silence.

    Works a minute at a time: three hours of audio must not be copied whole.
    """
    step = rate // FRAMES_PER_SECOND
    scale = 32768.0 if np.issubdtype(audio.dtype, np.floating) else 1.0
    levels = []
    block = step * 600
    for first in range(0, len(audio), block):
        part = np.asarray(audio[first: first + block], dtype=np.float64) * scale
        part = np.pad(part, (0, -len(part) % step))
        levels.append(np.sqrt(np.mean(np.square(part.reshape(-1, step)), axis=1)))
    return np.concatenate(levels) if levels else np.zeros(0)


def plan_pieces(turns: Iterable[Turn], duration: float, *, level: Optional[np.ndarray] = None,
                quiet_level: float = QUIET_LEVEL, padding: float = SPEECH_PADDING_SECONDS,
                max_gap: float = MAX_GAP_SECONDS) -> list[Piece]:
    """Parts of the recording to send and where each lands in the shortened audio.

    A 100 ms frame is kept when it lies within ``padding`` of a speech turn or of
    a frame louder than ``quiet_level`` (the diarizer misses quiet or short
    remarks). Only a stretch of other frames longer than ``max_gap`` is
    shortened, to ``max_gap``.
    """
    frames = int(np.ceil(duration * FRAMES_PER_SECOND - 1e-6))
    keep = np.zeros(frames, dtype=bool)
    reach = int(np.ceil(padding * FRAMES_PER_SECOND - 1e-6))
    for t in turns:
        if t.end > t.start:
            a = max(0, int(np.floor((t.start - padding) * FRAMES_PER_SECOND + 1e-6)))
            keep[a: int(np.ceil((t.end + padding) * FRAMES_PER_SECOND - 1e-6))] = True
    if level is not None:
        loud = np.asarray(level[:frames]) > quiet_level
        if reach:
            loud = np.convolve(loud, np.ones(2 * reach + 1), mode="same") > 0
        keep[: len(loud)] |= loud
    kept = np.flatnonzero(keep)
    if not len(kept):
        return []
    # Runs of kept frames, joined across stretches no longer than max_gap.
    breaks = np.flatnonzero(np.diff(kept) - 1 > max_gap * FRAMES_PER_SECOND)
    pieces: list[Piece] = []
    cursor = 0.0
    previous_end: Optional[float] = None
    for first, last in zip(np.concatenate(([0], breaks + 1)), np.concatenate((breaks, [len(kept) - 1]))):
        start = kept[first] / FRAMES_PER_SECOND
        end = min(duration, (kept[last] + 1) / FRAMES_PER_SECOND)
        gap = start if previous_end is None else start - previous_end
        cursor += min(gap, max_gap)
        pieces.append(Piece(start, end, cursor))
        cursor += end - start
        previous_end = end
    return pieces


def speech_seconds(pieces: Sequence[Piece]) -> float:
    return sum(p.orig_end - p.orig_start for p in pieces)


def condensed_duration(pieces: Sequence[Piece], duration: float, max_gap: float = MAX_GAP_SECONDS) -> float:
    if not pieces:
        return 0.0
    return pieces[-1].cond_end + min(max(0.0, duration - pieces[-1].orig_end), max_gap)


def build_condensed(audio: np.ndarray, pieces: Sequence[Piece], *, rate: int = SAMPLE_RATE,
                    max_gap: float = MAX_GAP_SECONDS) -> np.ndarray:
    """The audio the worker receives: pieces in order, pauses shortened to ``max_gap``."""
    out: list[np.ndarray] = []
    written = 0
    for piece in pieces:
        lead = int(round(piece.cond_start * rate)) - written
        if lead > 0:
            out.append(np.zeros(lead, dtype=audio.dtype))
            written += lead
        a, b = int(round(piece.orig_start * rate)), int(round(piece.orig_end * rate))
        clip = audio[a:b]
        out.append(clip)
        written += len(clip)
    duration = len(audio) / rate
    tail = int(round(condensed_duration(pieces, duration, max_gap) * rate)) - written
    if tail > 0:
        out.append(np.zeros(tail, dtype=audio.dtype))
    return np.concatenate(out) if out else np.zeros(0, dtype=audio.dtype)


class TimeMap:
    """Shortened-audio time -> recording time."""

    def __init__(self, pieces: Sequence[Piece]):
        self.pieces = list(pieces)
        self._starts = [p.cond_start for p in self.pieces]

    def to_orig(self, t: float, *, side: str) -> float:
        """``side='start'`` snaps a time in a shortened pause forward, ``'end'`` backward."""
        if not self.pieces:
            return t
        i = bisect.bisect_right(self._starts, t) - 1
        if i >= 0 and t <= self.pieces[i].cond_end:
            p = self.pieces[i]
            return p.orig_start + (t - p.cond_start)
        if side == "start":
            nxt = self.pieces[i + 1] if i + 1 < len(self.pieces) else self.pieces[-1]
            return nxt.orig_start if i + 1 < len(self.pieces) else nxt.orig_end
        return self.pieces[i].orig_end if i >= 0 else self.pieces[0].orig_start

    def _snap(self, start: float, end: float) -> tuple[float, float]:
        """A segment lying wholly in a shortened pause goes to the edge of the nearest piece.

        The worker's times are rounded to whole seconds, so a short reply can
        land in the pause next to the speech it belongs to.
        """
        length = max(0.0, end - start)
        middle = (start + end) / 2
        piece = min(self.pieces, key=lambda p: min(abs(p.cond_start - middle), abs(p.cond_end - middle)))
        if middle < piece.cond_start:
            return piece.orig_start, min(piece.orig_end, piece.orig_start + length)
        return max(piece.orig_start, piece.orig_end - length), piece.orig_end

    def map_segment(self, start: float, end: float, long_gap: float = LONG_GAP_SECONDS) -> tuple[float, float]:
        """Recording-time span of a segment; never across a pause longer than ``long_gap``."""
        hit = [(i, min(end, p.cond_end) - max(start, p.cond_start)) for i, p in enumerate(self.pieces)
               if min(end, p.cond_end) > max(start, p.cond_start)]
        if not hit:
            return self._snap(start, end)
        # Runs of pieces joined by pauses no longer than long_gap; keep the run with most overlap.
        runs: list[list[tuple[int, float]]] = [[hit[0]]]
        for item in hit[1:]:
            prev = self.pieces[runs[-1][-1][0]]
            if self.pieces[item[0]].orig_start - prev.orig_end > long_gap:
                runs.append([item])
            else:
                runs[-1].append(item)
        run = max(runs, key=lambda r: sum(o for _, o in r))
        first, last = self.pieces[run[0][0]], self.pieces[run[-1][0]]
        s = self.to_orig(max(start, first.cond_start), side="start")
        e = self.to_orig(min(end, last.cond_end), side="end")
        return s, max(s, e)


def _overlaps(turns: Sequence[Turn], start: float, end: float) -> collections.Counter:
    found: collections.Counter = collections.Counter()
    for t in turns:
        o = min(end, t.end) - max(start, t.start)
        if o > 0:
            found[t.speaker] += o
    return found


def assign_speakers(segments: Sequence[dict], turns: Sequence[Turn], *,
                    majority: float = SEGMENT_MAJORITY) -> list[Optional[int]]:
    """Diarizer speaker of every segment (recording timeline).

    A segment mostly inside one speaker's turns takes that speaker. A short or
    mixed one (the worker's times are whole seconds) takes the speaker that its
    worker cluster overlaps most over the whole request, since the worker keeps
    one voice per cluster nearly always.
    """
    turns = sorted(turns, key=lambda t: t.start)
    per_segment = [_overlaps(turns, float(s["start"]), max(float(s["end"]), float(s["start"]) + 0.5))
                   for s in segments]
    cluster_votes: dict[str, collections.Counter] = collections.defaultdict(collections.Counter)
    for seg, votes in zip(segments, per_segment):
        if seg.get("speaker"):
            cluster_votes[str(seg["speaker"])].update(votes)
    labels: list[Optional[int]] = []
    for seg, votes in zip(segments, per_segment):
        total = sum(votes.values())
        best = votes.most_common(1)[0] if votes else None
        cluster = cluster_votes.get(str(seg.get("speaker") or ""))
        if best and best[1] / total >= majority:
            labels.append(best[0])
        elif cluster:
            labels.append(cluster.most_common(1)[0][0])
        elif best:
            labels.append(best[0])
        else:
            labels.append(None)
    return labels


def nearest_speaker(turns: Sequence[Turn], start: float, end: float) -> Optional[int]:
    if not turns:
        return None
    middle = (start + end) / 2
    return min(turns, key=lambda t: 0.0 if t.start <= middle <= t.end else min(abs(t.start - middle),
                                                                              abs(t.end - middle))).speaker


def remap_result(result: dict, pieces: Sequence[Piece], turns: Sequence[Turn], *, duration: float,
                 salt: Optional[str] = None) -> dict:
    """The worker's result on the recording timeline with meeting-wide speaker ids.

    Ids keep the Gemini adapter's ``g:<8 hex>:sN`` form, which meeting-api and
    voiceprint matching recognise as unique acoustic clusters.
    """
    tmap = TimeMap(pieces)
    mapped = []
    for seg in result.get("segments") or []:
        try:
            start, end = float(seg["start"]), float(seg["end"])
        except (KeyError, TypeError, ValueError):
            continue
        s, e = tmap.map_segment(start, end)
        mapped.append({**seg, "start": round(s, 3), "end": round(e, 3)})
    labels = assign_speakers(mapped, turns)
    salt = salt or uuid.uuid4().hex[:8]
    order: dict[int, int] = {}
    segments = []
    for seg, label in zip(mapped, labels):
        if label is None:
            label = nearest_speaker(turns, seg["start"], seg["end"])
        out = {k: v for k, v in seg.items() if k != "speaker"}
        if label is not None:
            out["speaker"] = f"g:{salt}:s{order.setdefault(label, len(order) + 1)}"
        out["id"] = len(segments)
        segments.append(out)
    remapped = {**result, "segments": segments, "duration": duration,
                "text": " ".join(str(s.get("text") or "") for s in segments)}
    return remapped
