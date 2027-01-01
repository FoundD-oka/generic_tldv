"""Post-meeting final transcript generation.

This module owns the issue #2 flow: once a recording master is finalized,
generate a deferred transcript from that master and replace the realtime rows
only after the new transcript has succeeded.
"""
from __future__ import annotations

import array
import asyncio
import bisect
import json
import logging
import math
import os
import re
import subprocess
import sys
import tempfile
import hashlib
import uuid
import wave
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Literal, Optional

import httpx
from fastapi import HTTPException
from sqlalchemy import delete, func
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.future import select
from sqlalchemy.orm import attributes

from .media_types import is_lane_media_type
from .models import MediaFile, Meeting, Recording, Transcription
from .schemas import MeetingStatus
from .storage import create_storage_client
from .drive_export import queue_drive_export_if_needed, requeue_drive_export
from .meeting_minutes import final_package_enabled

logger = logging.getLogger("meeting_api.final_transcription")

FinalTranscriptionMode = Literal["reject_if_exists", "replace"]

FINAL_TRANSCRIPTION_STATUSES = {"queued", "running", "succeeded", "failed", "unknown_manual_reconcile", "skipped", "skipped_no_speaker_events"}
FINAL_TRANSCRIPTION_MAX_ATTEMPTS = int(os.getenv("FINAL_TRANSCRIPTION_MAX_ATTEMPTS", "24"))
FINAL_TRANSCRIPTION_SWEEP_LIMIT = int(os.getenv("FINAL_TRANSCRIPTION_SWEEP_LIMIT", "10"))
FINAL_TRANSCRIPTION_DEFAULT_LANGUAGE = os.getenv("FINAL_TRANSCRIPTION_DEFAULT_LANGUAGE", "ja")
# A meeting that ended without any recording never produces an audio master,
# so the sweep must stop waiting instead of polling it forever.
FINAL_TRANSCRIPTION_NO_RECORDING_GRACE_SECONDS = int(
    os.getenv("FINAL_TRANSCRIPTION_NO_RECORDING_GRACE_SECONDS", "900")
)
# Upper bound on waiting for the recording finalizer when recordings exist.
FINAL_TRANSCRIPTION_MASTER_WAIT_SECONDS = int(
    os.getenv("FINAL_TRANSCRIPTION_MASTER_WAIT_SECONDS", "86400")
)

# Issue #25 — per-participant lane STT (cost caps from the approved plan).
LANE_STT_CONCURRENCY = max(1, int(os.getenv("LANE_STT_CONCURRENCY", "2")))
MAX_LANE_TOTAL_DURATION_SECONDS = float(
    os.getenv("MAX_LANE_TOTAL_DURATION_SECONDS", str(4 * 3600))
)

# Issue #26 — false-split guard (AC3/AC4): a lane cluster only counts toward
# K_stable once its TOTAL duration/tokens across the lane clear these bars,
# so one stray token or a half-second interjection cannot flip a solo lane
# into a false "shared mic" split. See _stable_lane_clusters.
LANE_SHARED_MIC_MIN_CLUSTER_DURATION_S = float(
    os.getenv("LANE_SHARED_MIC_MIN_CLUSTER_DURATION_S", "2.0")
)
# BUG-004 — int(float(...)) so a decimal-looking value (e.g. "5.0", a
# plausible typo by analogy with the float-typed sibling above) is accepted
# instead of crashing the whole process at import time with ValueError.
LANE_SHARED_MIC_MIN_CLUSTER_TOKENS = int(float(
    os.getenv("LANE_SHARED_MIC_MIN_CLUSTER_TOKENS", "5")
))

# The transcription service takes at most three hours of audio per request, and a
# request must finish within DEFERRED_TRANSCRIPTION_TIMEOUT_SECONDS. Longer
# recordings are sent in parts of about FINAL_TRANSCRIPTION_PART_SECONDS: an hour of
# audio was measured to take 4 to 7 minutes.
FINAL_TRANSCRIPTION_MAX_REQUEST_SECONDS = float(
    os.getenv("FINAL_TRANSCRIPTION_MAX_REQUEST_SECONDS", str(3 * 3600))
)
FINAL_TRANSCRIPTION_PART_SECONDS = float(
    os.getenv("FINAL_TRANSCRIPTION_PART_SECONDS", str(3600))
)
# A part boundary moves to the quietest moment this close to the planned cut.
PART_CUT_SEARCH_SECONDS = 30.0
PART_CUT_WINDOW_SECONDS = 0.5
# Finished parts are kept this long so that a failed run does not resend them.
PART_RESULT_TTL_SECONDS = 7 * 86400
# One request that failed after reaching the provider is never repeated on its own: it
# may have been billed. A run in parts repeats only the failed part, so it may.
PARTS_MAX_ATTEMPTS = 5

# The provider writes made-up conversations for audio in which nobody talks: before people
# arrive, and in the ten minutes the bot waits after they have left. Such text is dropped.
# Levels are the RMS of 100 ms frames of 16-bit audio. Measured on the recordings of
# 2026-10 to 2026-12: a normal voice exceeds 1000, but real remarks go down to about 20.
SILENCE_MAX_LEVEL = 150.0
# Between remarks only digital silence counts, so that a faint voice is never taken for it.
DIGITAL_SILENCE_MAX_LEVEL = 5.0
SILENCE_MIN_SECONDS = 60.0
# At either end of a recording a short noise (somebody joins, leaves, coughs) does not end
# the silence, provided it goes on for at least SILENCE_PIECE_SECONDS.
SILENCE_NOISE_SECONDS = 2.0
SILENCE_PIECE_SECONDS = 20.0
# Provider timestamps are whole seconds and drift a little.
SILENCE_EDGE_SECONDS = 3.0
FASTEST_SPEECH_CHARS_PER_SECOND = 15.0

RUN_LEASE_SECONDS = int(os.getenv("FINAL_TRANSCRIPTION_RUN_LEASE_SECONDS", "2100"))
RUN_HEARTBEAT_SECONDS = int(os.getenv("FINAL_TRANSCRIPTION_HEARTBEAT_SECONDS", "60"))


class ProviderTranscriptionError(HTTPException):
    def __init__(self, status_code: int, detail: str, *, code: str = "provider_error"):
        super().__init__(status_code=status_code, detail=detail)
        self.code = code


def _requested_model() -> str:
    return os.getenv("DEFERRED_TRANSCRIPTION_MODEL", "large-v3-turbo")


def _is_gemini_requested() -> bool:
    return _requested_model().lower().startswith("gemini-")


def _gemini_package_requested() -> bool:
    return final_package_enabled() and _is_gemini_requested()


def _lease_expires_at() -> str:
    return (datetime.utcnow() + timedelta(seconds=RUN_LEASE_SECONDS)).isoformat()


async def _extend_run_lease(meeting_id: int, run_id: str) -> bool:
    """Extend the lease; False when this run no longer owns the meeting."""
    from .database import async_session_local

    async with async_session_local() as heartbeat_db:
        meeting = (await heartbeat_db.execute(
            select(Meeting).where(Meeting.id == meeting_id).with_for_update()
        )).scalars().first()
        if meeting is None:
            return False
        state = dict(_meeting_data(meeting).get("final_transcription") or {})
        if state.get("run_id") != run_id or state.get("status") != "running":
            return False
        _set_final_transcription_state(
            meeting,
            lease_expires_at=_lease_expires_at(),
            heartbeat_at=_utcnow_iso(),
            updated_at=_utcnow_iso(),
        )
        await heartbeat_db.commit()
        return True


async def _heartbeat_run_lease(meeting_id: int, run_id: str) -> None:
    while True:
        await asyncio.sleep(RUN_HEARTBEAT_SECONDS)
        try:
            if not await _extend_run_lease(meeting_id, run_id):
                return
        except Exception as exc:
            # One database hiccup must not end the lease of a run that takes hours:
            # the sweep would start a second one and pay for the same audio twice.
            logger.warning("Lease of the transcription run for meeting %s not extended: %s", meeting_id, exc)


def _bounded_lane_cluster(lane_key: str, cluster: Optional[str] = None) -> str:
    raw = f"lane:{lane_key}" + (f":{cluster}" if cluster else "")
    if len(raw) <= 64:
        return raw
    digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()[:40]
    return f"lane:h:{digest}"


@dataclass(frozen=True)
class FinalTranscriptionSource:
    storage_path: str
    media_format: str
    session_uid: Optional[str] = None
    storage_backend: Optional[str] = None
    source: str = "meeting.data"


@dataclass(frozen=True)
class DeferredTranscriptionResult:
    meeting_id: int
    segment_count: int
    speakers: List[str]
    source_recording_path: str
    replaced_realtime_count: int


def _utcnow_iso() -> str:
    return datetime.utcnow().isoformat()


def _meeting_data(meeting: Meeting) -> Dict[str, Any]:
    return dict(meeting.data or {}) if isinstance(meeting.data, dict) else {}


def _set_final_transcription_state(meeting: Meeting, **updates: Any) -> Dict[str, Any]:
    data = _meeting_data(meeting)
    current = dict(data.get("final_transcription") or {})
    current.update(updates)
    status = current.get("status")
    if status and status not in FINAL_TRANSCRIPTION_STATUSES:
        raise ValueError(f"Invalid final_transcription status: {status!r}")
    data["final_transcription"] = current
    if status:
        data["final_transcription_status"] = status
    meeting.data = data
    attributes.flag_modified(meeting, "data")
    return current


def queue_final_transcription(meeting: Meeting, *, triggered_by: str = "post_meeting") -> bool:
    """Queue a final transcript job in meeting.data.

    Returns True when the state changed. The caller owns commit.
    """
    data = _meeting_data(meeting)
    if data.get("transcribe_enabled") is False:
        _set_final_transcription_state(
            meeting,
            status="skipped",
            skipped_at=_utcnow_iso(),
            skipped_reason="transcription_disabled",
            triggered_by=triggered_by,
        )
        return True
    if data.get("recording_enabled") is False:
        _set_final_transcription_state(
            meeting,
            status="skipped",
            skipped_at=_utcnow_iso(),
            skipped_reason="recording_disabled",
            triggered_by=triggered_by,
        )
        return True

    current = dict(data.get("final_transcription") or {})
    if current.get("status") in {
        "queued",
        "running",
        "succeeded",
        "unknown_manual_reconcile",
    }:
        return False
    if current.get("status") == "failed" and not current.get("retryable"):
        return False

    now = _utcnow_iso()
    _set_final_transcription_state(
        meeting,
        status="queued",
        queued_at=now,
        updated_at=now,
        attempts=current.get("attempts") or 0,
        last_error=None,
        error_code=None,
        retryable=True,
        run_id=None,
        lease_expires_at=None,
        provider_started_at=None,
        heartbeat_at=None,
        started_at=None,
        failed_at=None,
        triggered_by=triggered_by,
    )
    return True


def _seconds_since_meeting_end(meeting: Meeting) -> Optional[float]:
    """Seconds since the meeting ended (falling back to the queue time)."""
    ended = getattr(meeting, "end_time", None)
    if not isinstance(ended, datetime):
        queued_at = (_meeting_data(meeting).get("final_transcription") or {}).get("queued_at")
        try:
            ended = datetime.fromisoformat(str(queued_at).replace("Z", "+00:00"))
        except (TypeError, ValueError):
            return None
    if ended.tzinfo is not None:
        ended = ended.astimezone(timezone.utc).replace(tzinfo=None)
    return (datetime.utcnow() - ended).total_seconds()


async def _has_any_recording(meeting: Meeting, db: AsyncSession) -> bool:
    """True when any recording (finished or not) exists for the meeting."""
    if _meeting_data(meeting).get("recordings"):
        return True
    count = (await db.execute(
        select(func.count(Recording.id)).where(Recording.meeting_id == meeting.id)
    )).scalar() or 0
    return count > 0


def _is_master_audio_media_file(mf: Dict[str, Any], *, require_finalizer_mark: bool = True) -> bool:
    if not isinstance(mf, dict):
        return False
    if mf.get("type") != "audio":
        return False
    if require_finalizer_mark and mf.get("finalized_by") != "recording_finalizer.master":
        return False
    storage_path = str(mf.get("storage_path") or "")
    if not storage_path:
        return False
    return _is_audio_master_path(storage_path)


def _is_audio_master_path(storage_path: str) -> bool:
    return storage_path.endswith("/master.webm") or storage_path.endswith("/master.wav")


def _source_from_meeting_data(meeting: Meeting) -> Optional[FinalTranscriptionSource]:
    data = _meeting_data(meeting)
    recordings = data.get("recordings") or []
    if isinstance(recordings, dict):
        recordings = [recordings]
    for rec in recordings:
        if not isinstance(rec, dict):
            continue
        if rec.get("status") == "failed":
            continue
        for mf in rec.get("media_files") or []:
            if _is_master_audio_media_file(mf, require_finalizer_mark=True):
                return FinalTranscriptionSource(
                    storage_path=str(mf["storage_path"]),
                    media_format=str(mf.get("format") or "webm").lower(),
                    session_uid=rec.get("session_uid"),
                    storage_backend=mf.get("storage_backend"),
                    source="meeting.data",
                )
    return None


async def find_final_transcription_source(
    meeting: Meeting,
    db: AsyncSession,
) -> Optional[FinalTranscriptionSource]:
    """Find a finalized audio master for final transcription.

    JSONB meeting.data is canonical for recording finalizer state. The table
    fallback is intentionally stricter about `master.*` paths so chunks cannot
    be accidentally used as final transcript input.
    """
    source = _source_from_meeting_data(meeting)
    if source is not None:
        return source

    recordings = (await db.execute(
        select(Recording).where(
            Recording.meeting_id == meeting.id,
            Recording.status == "completed",
        )
    )).scalars().all()

    for recording in recordings:
        media_files = (await db.execute(
            select(MediaFile).where(
                MediaFile.recording_id == recording.id,
                MediaFile.type == "audio",
            )
        )).scalars().all()
        for mf in media_files:
            storage_path = str(getattr(mf, "storage_path", "") or "")
            if not _is_audio_master_path(storage_path):
                continue
            return FinalTranscriptionSource(
                storage_path=storage_path,
                media_format=str(getattr(mf, "format", None) or "webm").lower(),
                session_uid=getattr(recording, "session_uid", None),
                storage_backend=getattr(mf, "storage_backend", None),
                source="media_files",
            )
    return None


@dataclass(frozen=True)
class LaneTranscriptionSource:
    """A finalized per-participant lane master (issue #25)."""
    storage_path: str
    media_format: str
    session_uid: Optional[str]
    storage_backend: Optional[str]
    lane_key: str
    lane_label: Optional[str]
    lane_id_source: Optional[str]
    # BUG-002 — ms between the mixed recording's start and this lane's own
    # recorder start (0.0 for lanes present from t=0). A late joiner's lane
    # otherwise has its own t=0 mid-meeting on the merged timeline.
    start_offset_seconds: float = 0.0


class LaneTranscriptionFallback(Exception):
    """Lane STT cannot be used for this meeting — fall back to the mixed
    master (all-or-nothing policy from the approved plan: one failed lane
    means the whole lane path is abandoned, so lane and mixed transcripts
    never mix)."""


def _lane_start_offset_seconds(lane: Dict[str, Any]) -> float:
    offset_ms = lane.get("lane_start_offset_ms")
    if offset_ms is None:
        return 0.0
    try:
        return float(offset_ms) / 1000.0
    except (TypeError, ValueError):
        return 0.0


def _lane_master_sources(
    meeting: Meeting,
    *,
    recording_session_uid: Optional[str] = None,
) -> List[LaneTranscriptionSource]:
    """Collect finalized per-participant lane masters (issue #25).

    All-or-nothing at the lane-set level (BUG-012): if ANY lane-* media_files
    entry (in the matched recording) is not yet finalized, the lane path as a
    whole is unavailable — silently transcribing a subset would drop that
    participant's speech from the transcript with no error. When
    `recording_session_uid` is given, only that recording's lanes are
    considered (BUG-012/BUG-023 — lanes must ride the same recording/session
    as the chosen mixed master; lanes from a different bot session must never
    merge onto one timeline).
    """
    data = _meeting_data(meeting)
    recordings = data.get("recordings") or []
    if isinstance(recordings, dict):
        recordings = [recordings]
    sources: List[LaneTranscriptionSource] = []
    for rec in recordings:
        if not isinstance(rec, dict) or rec.get("status") == "failed":
            continue
        if recording_session_uid is not None and rec.get("session_uid") != recording_session_uid:
            continue
        for mf in rec.get("media_files") or []:
            if not isinstance(mf, dict):
                continue
            mf_type = str(mf.get("type") or "")
            if not is_lane_media_type(mf_type):
                continue
            if mf.get("finalized_by") != "recording_finalizer.master":
                raise LaneTranscriptionFallback(
                    f"lane {mf_type} not finalized yet — lane path unavailable "
                    f"for recording {rec.get('id')!r} (all-or-nothing)"
                )
            storage_path = str(mf.get("storage_path") or "")
            if not storage_path or not _is_audio_master_path(storage_path):
                continue
            lane = mf.get("lane") or {}
            sources.append(LaneTranscriptionSource(
                storage_path=storage_path,
                media_format=str(mf.get("format") or "webm").lower(),
                session_uid=rec.get("session_uid"),
                storage_backend=mf.get("storage_backend"),
                lane_key=mf_type[len("lane-"):],
                lane_label=(str(lane.get("lane_label")).strip() or None) if lane.get("lane_label") else None,
                lane_id_source=lane.get("lane_id_source"),
                start_offset_seconds=_lane_start_offset_seconds(lane),
            ))
    return sources


def _lane_masters_available(meeting: Meeting) -> bool:
    """Best-effort presence check — used only to decide whether the
    no-speaker-events replace guard (BUG-011) is unnecessary. A lane path
    that would raise LaneTranscriptionFallback anyway is not "available"."""
    try:
        return bool(_lane_master_sources(meeting))
    except LaneTranscriptionFallback:
        return False


def _stable_lane_clusters(
    segments: List[Dict[str, Any]],
    min_duration_s: float,
    min_tokens: int,
) -> set:
    """Return the set of `speaker_cluster` ids whose TOTAL duration (and,
    when available, TOTAL token count) across the lane clear the false-split
    guard thresholds (issue #26 AC3/AC4, B-2).

    `token_count` is an optional additive stt.v1 field the Soniox adapter
    folds per segment; when NOT A SINGLE segment in the lane carries it, the
    backend simply doesn't emit it and the token check is skipped entirely
    — duration alone decides stability. This must NOT be confused with a
    cluster whose segments carry `token_count` but sum to 0; that cluster is
    correctly judged unstable.

    Never raises: any bad/missing field degrades toward "0" (i.e. toward
    "unstable"), never toward an exception — the caller relies on this so a
    malformed segment can never escape into LaneTranscriptionFallback
    (ARC-6: the filter must not turn a good lane into a mixed-master
    fallback).
    """
    has_token_counts = any(seg.get("token_count") is not None for seg in segments)
    duration_by_cluster: Dict[str, float] = {}
    tokens_by_cluster: Dict[str, float] = {}
    for seg in segments:
        cluster = seg.get("speaker_cluster")
        if not cluster:
            continue
        try:
            duration = max(0.0, float(seg.get("end", 0)) - float(seg.get("start", 0)))
        except (TypeError, ValueError):
            duration = 0.0
        duration_by_cluster[cluster] = duration_by_cluster.get(cluster, 0.0) + duration
        if has_token_counts:
            try:
                tokens = float(seg.get("token_count") or 0)
            except (TypeError, ValueError):
                tokens = 0.0
            tokens_by_cluster[cluster] = tokens_by_cluster.get(cluster, 0.0) + tokens
    stable = set()
    for cluster, duration in duration_by_cluster.items():
        if duration < min_duration_s:
            continue
        if has_token_counts and tokens_by_cluster.get(cluster, 0.0) < min_tokens:
            continue
        stable.add(cluster)
    return stable


def _apply_lane_identity(
    lane: LaneTranscriptionSource,
    segments: List[Dict[str, Any]],
) -> bool:
    """Post-process one lane's parsed segments. Returns True iff this lane
    was treated as shared-mic (K_stable >= 2) — callers use this to record
    `shared_mic_lanes` in the final_transcription success state.

    Stability filter (issue #26 AC3/AC4, B-2): a cluster only counts toward
    K_stable once `_stable_lane_clusters` clears it. Unstable clusters are
    NEVER absorbed into the nearest stable cluster — there is no well-
    defined "closest" cluster to absorb into (plan B-2) — so they either
    ride along with the solo lane (K_stable <= 1) or keep their own
    needs_review sub-cluster id (K_stable >= 2). They are never silently
    merged.

    K_stable <= 1 (0 or 1, including the all-unstable edge case) → SOLO
    lane, same as Phase 2: the whole lane — unstable-cluster segments
    included — becomes one speaker ("lane:{laneKey}", named by the DOM
    lane_label when present).

    K_stable >= 2 → SHARED MIC lane (issue #26 AC1/AC5): every cluster,
    stable AND unstable, keeps its OWN namespaced id
    "lane:{laneKey}:{cluster}". `seg["speaker"]` is forced to None on
    EVERY segment of the lane so the DOM vote `_parse_segments` already ran
    (name_clusters_by_dom_vote) can never resurface as a sub-speaker's
    name — AC5 requires the room's shared-mic sub-speakers to stay
    "needs_review" rather than silently wear a DOM-guessed name. This must
    happen (and does, since it runs synchronously here) before
    run_deferred_transcription captures `speaker_auto = seg.get("speaker")`
    after `_transcribe_lanes` returns, so `speaker_auto` also ends up None,
    not the discarded DOM name.
    """
    clusters = {s.get("speaker_cluster") for s in segments if s.get("speaker_cluster")}
    shared_mic = False
    if len(clusters) > 1:
        try:
            stable = _stable_lane_clusters(
                segments,
                LANE_SHARED_MIC_MIN_CLUSTER_DURATION_S,
                LANE_SHARED_MIC_MIN_CLUSTER_TOKENS,
            )
        except Exception:
            # ARC-6 — a filter bug must degrade to the safe solo treatment,
            # never propagate into LaneTranscriptionFallback.
            logger.warning(
                "lane %s stability filter raised — treating as solo",
                lane.lane_key, exc_info=True,
            )
            stable = set()
        shared_mic = len(stable) >= 2

    if shared_mic:
        for seg in segments:
            cluster = seg.get("speaker_cluster")
            if cluster:
                seg["speaker_cluster"] = _bounded_lane_cluster(lane.lane_key, str(cluster))
            else:
                # BUG-001 — a segment Soniox could not diarize (no cluster
                # tag) must not collapse into the shared meeting-wide blank
                # identity just because its lane happens to be shared-mic.
                # Namespace it too, under its own stable sub-cluster id, so
                # it keeps a distinct identity and still matches
                # _LANE_SUB_CLUSTER_RE downstream (_derive_speaker_mapping_
                # status in collector/endpoints.py), i.e. it is flagged
                # needs_review exactly like a named sub-cluster segment
                # instead of silently disappearing into "".
                seg["speaker_cluster"] = _bounded_lane_cluster(lane.lane_key, "unclustered")
            seg["speaker"] = None
    else:
        for seg in segments:
            seg["speaker_cluster"] = _bounded_lane_cluster(lane.lane_key)
            if lane.lane_label:
                seg["speaker"] = lane.lane_label
    for seg in segments:
        seg["_lane_key"] = lane.lane_key
        # BUG-023 — each lane segment carries its OWN recording's session_uid
        # so persisted Transcription rows are stamped correctly even when
        # lanes span a multi-session (bot rejoin) meeting.
        seg["_lane_session_uid"] = lane.session_uid
    return shared_mic


def _shift_speaker_events(
    speaker_events: List[Dict[str, Any]], offset_seconds: float
) -> List[Dict[str, Any]]:
    """Return a COPY of speaker_events shifted by -offset (ms).

    BUG-002: speaker_events are timestamped relative to the mixed
    recording's start, but a lane's STT segments are relative to that
    lane's OWN recorder start. Shifting a copy of the events into the
    lane's local clock (instead of mutating the shared list) is what lets
    _parse_segments' DOM cluster-naming vote line up with lane-relative
    segment times without corrupting the events for other lanes.
    """
    if not offset_seconds:
        return speaker_events
    offset_ms = offset_seconds * 1000.0
    return [
        {**event, "relative_timestamp_ms": event.get("relative_timestamp_ms", 0) - offset_ms}
        for event in speaker_events
    ]


def _shift_segment_times(segments: List[Dict[str, Any]], offset_seconds: float) -> None:
    """Shift each segment's start/end by +offset so the merged transcript
    lands on the master (mixed-recording) timeline (BUG-002)."""
    if not offset_seconds:
        return
    for seg in segments:
        seg["start"] = float(seg.get("start", 0)) + offset_seconds
        seg["end"] = float(seg.get("end", 0)) + offset_seconds


async def _transcribe_lanes(
    lane_sources: List[LaneTranscriptionSource],
    *,
    language: str,
    speaker_events: List[Dict[str, Any]],
    prompt: Optional[str] = None,
) -> tuple[List[Dict[str, Any]], str, List[str]]:
    """All-or-nothing lane STT. Returns (merged segments, detected language,
    shared-mic lane keys — issue #26: the lane_keys whose _apply_lane_identity
    call found K_stable >= 2, for the caller to record as
    `shared_mic_lanes` in the final_transcription success state).

    Raises LaneTranscriptionFallback when any lane fails or the duration
    budget is exceeded — the caller then runs the unchanged mixed-master path.

    BUG-010: lanes are downloaded/converted under a bounded semaphore and the
    running duration total is checked as each lane finishes, so a
    meeting that is already over budget aborts (and cancels any lanes not
    yet downloaded) before paying full download+ffmpeg cost for every lane.
    Lane audio lives on disk (one temp dir for the whole lane set, removed on
    every exit path including cancellation and fallback); only paths travel
    through `prepared`, and each lane's file is deleted as soon as its own
    STT call returns.
    """
    semaphore = asyncio.Semaphore(LANE_STT_CONCURRENCY)

    with tempfile.TemporaryDirectory(prefix="final-tx-lanes-") as work_dir:
        async def _prepare(index: int, lane: LaneTranscriptionSource):
            async with semaphore:
                suffix = _media_format_suffix(lane.media_format)
                dest_path = os.path.join(work_dir, f"lane-{index}.{suffix}")
                audio = await _download_recording_audio(
                    FinalTranscriptionSource(
                        storage_path=lane.storage_path,
                        media_format=lane.media_format,
                        session_uid=lane.session_uid,
                        storage_backend=lane.storage_backend,
                        source="lane",
                    ),
                    dest_path,
                )
                audio, fmt = await asyncio.to_thread(
                    _convert_audio_to_wav, audio, lane.media_format
                )
                duration = _audio_duration_seconds(audio, fmt) or 0.0
                return lane, audio, fmt, duration

        pending = {
            asyncio.ensure_future(_prepare(index, lane)): lane
            for index, lane in enumerate(lane_sources)
        }
        prepared: List[tuple] = []
        total_duration = 0.0
        budget_reason: Optional[str] = None
        try:
            for task in asyncio.as_completed(list(pending.keys())):
                try:
                    result = await task
                except Exception as exc:
                    lane = pending.get(task)
                    raise LaneTranscriptionFallback(
                        f"lane download/convert failed for {lane.lane_key if lane else '?'}: {exc}"
                    ) from exc
                prepared.append(result)
                total_duration += result[3]
                if total_duration > MAX_LANE_TOTAL_DURATION_SECONDS:
                    # Cap already breached by lanes measured so far — stop the
                    # loop immediately instead of waiting for every remaining
                    # lane to finish downloading; `finally` below cancels
                    # whatever is still in flight so we stop paying ffmpeg cost
                    # for lanes we already know we will not transcribe.
                    budget_reason = (
                        f"lane duration budget exceeded: {total_duration:.0f}s > "
                        f"{MAX_LANE_TOTAL_DURATION_SECONDS:.0f}s"
                    )
                    break
        finally:
            for task in pending:
                if not task.done():
                    task.cancel()
            # Retrieve every task's result/exception exactly once, even the ones
            # we abandoned above — otherwise asyncio logs "exception was never
            # retrieved" for a sibling lane that also failed/was cancelled.
            await asyncio.gather(*pending.keys(), return_exceptions=True)

        if budget_reason:
            raise LaneTranscriptionFallback(budget_reason)

        async def _transcribe(lane: LaneTranscriptionSource, audio: str, fmt: str, duration: float):
            async with semaphore:
                try:
                    if prompt:
                        tx = await _call_transcription_service(audio, fmt, language=language, prompt=prompt)
                    else:
                        tx = await _call_transcription_service(audio, fmt, language=language)
                finally:
                    # Release this lane's disk as soon as its own STT call is
                    # done, instead of holding every lane's audio until the
                    # whole lane set finishes.
                    _unlink_quietly(audio)
                shifted_events = _shift_speaker_events(speaker_events, lane.start_offset_seconds)
                segments, detected = _parse_segments(
                    tx,
                    language=language,
                    speaker_events=shifted_events,
                    fallback_duration=duration,
                )
                shared_mic = _apply_lane_identity(lane, segments)
                _shift_segment_times(segments, lane.start_offset_seconds)
                # NOTE: don't rely on a task-object → lane dict lookup in the
                # merge loop below — asyncio.as_completed() does not guarantee
                # yielding the identical Future/Task object that was used as a
                # dict key, so the lane_key is threaded through the return
                # value itself instead.
                # BUG-006 (monitor) — this relies on Python truthiness, so an
                # empty-string lane_key would be conflated with "no shared-mic
                # lane" (None) below and in the `if shared_mic_lane_key:` check
                # further down. lane_key is always a 10-char sha1 slug generated
                # bot-side (vexa-bot browser.ts: sha1Hex(track.id).slice(0,10))
                # and is never empty through normal bot operation, so this is
                # acceptable while the internal upload endpoint is the only
                # producer of `media_type="lane-..."` — see tribunal BUG-006.
                return segments, detected, (lane.lane_key if shared_mic else None)

        transcribe_tasks = {
            asyncio.ensure_future(_transcribe(lane, audio, fmt, duration)): lane
            for lane, audio, fmt, duration in prepared
        }
        prepared.clear()  # drop the (lane, audio_path, ...) tuples; each task
        # now owns its lane's file and unlinks it when that lane's own STT
        # call returns — not when every lane's transcription finishes.

        errors: List[BaseException] = []
        merged: List[Dict[str, Any]] = []
        shared_mic_lane_keys: List[str] = []
        # BUG-018 — duration-weighted vote across lanes instead of last-lane-wins:
        # one minority-language participant should not flip the whole meeting's
        # recorded language.
        language_durations: Dict[str, float] = {}
        for task in asyncio.as_completed(list(transcribe_tasks.keys())):
            try:
                segments, detected, shared_mic_lane_key = await task
            except Exception as exc:
                errors.append(exc)
                continue
            merged.extend(segments)
            # BUG-006 (monitor) — truthiness check paired with the one in
            # `_transcribe` above; see the comment there for the invariant this
            # relies on (lane_key is always a non-empty bot-generated slug).
            if shared_mic_lane_key:
                shared_mic_lane_keys.append(shared_mic_lane_key)
            if detected and detected != "unknown":
                lane_duration = sum(
                    max(0.0, float(seg.get("end", 0)) - float(seg.get("start", 0)))
                    for seg in segments
                )
                language_durations[detected] = language_durations.get(detected, 0.0) + lane_duration
        if errors:
            raise LaneTranscriptionFallback(
                f"lane STT failed for {len(errors)}/{len(lane_sources)} lanes: {errors[0]}"
            ) from errors[0]

        detected_language = (
            max(language_durations.items(), key=lambda kv: kv[1])[0]
            if language_durations
            else (language or "unknown")
        )
        merged.sort(key=lambda s: (float(s.get("start", 0)), str(s.get("_lane_key", ""))))
        return merged, detected_language, shared_mic_lane_keys


def _speaking_ranges(speaker_events: List[Dict[str, Any]]) -> List[tuple]:
    """Build (name, start_sec, end_sec) speaking ranges from DOM speaker events."""
    ranges: List[tuple] = []
    active: Dict[str, float] = {}
    for event in sorted(speaker_events, key=lambda e: e.get("relative_timestamp_ms", 0)):
        name = event.get("participant_name", "Unknown")
        ts_sec = event.get("relative_timestamp_ms", 0) / 1000.0
        event_type = event.get("event_type", "")
        if event_type in ("SPEAKER_START", "speaking_start"):
            active[name] = ts_sec
        elif event_type in ("SPEAKER_END", "speaking_stop") and name in active:
            ranges.append((name, active.pop(name), ts_sec))
    for name, start in active.items():
        ranges.append((name, start, float("inf")))
    return ranges


class _SpeakingRanges:
    """Speaking ranges that can be looked up by time.

    A day-long meeting has ~80,000 ranges and ~8,000 segments; comparing all of
    them with each other blocks the event loop for minutes. The ranges of one name
    never overlap each other, so both their starts and their ends are sorted.
    """

    def __init__(self, speaker_events: List[Dict[str, Any]]):
        self._by_name: Dict[str, List[tuple]] = {}
        for index, (name, start, end) in enumerate(_speaking_ranges(speaker_events)):
            self._by_name.setdefault(name, []).append((index, name, start, end))
        self._ends = {
            name: [entry[3] for entry in entries] for name, entries in self._by_name.items()
        }

    def overlapping(self, start: float, end: float) -> List[tuple]:
        """(name, start, end) of every range that overlaps, in the original order."""
        found: List[tuple] = []
        for name, entries in self._by_name.items():
            for position in range(bisect.bisect_right(self._ends[name], start), len(entries)):
                if entries[position][2] >= end:
                    break
                found.append(entries[position])
        found.sort()
        return [entry[1:] for entry in found]


def map_speakers_to_segments(
    speaker_events: List[Dict[str, Any]],
    segments: List[Dict[str, Any]],
) -> List[Dict[str, Any]]:
    """Map speaker names to transcription segments using speaking ranges."""
    ranges = _SpeakingRanges(speaker_events)

    for seg in segments:
        best_speaker = "Unknown"
        best_overlap = 0.0
        start, end = float(seg["start"]), float(seg["end"])
        for speaker, range_start, range_end in ranges.overlapping(start, end):
            overlap = max(0.0, min(end, range_end) - max(start, range_start))
            if overlap > best_overlap:
                best_overlap = overlap
                best_speaker = speaker
        seg["speaker"] = best_speaker
    return segments


# Minimum share of a cluster's speech time the winning DOM name must cover;
# below this the cluster stays "Unknown" instead of guessing.
SPEAKER_CLUSTER_MIN_OVERLAP_RATIO = float(
    os.getenv("SPEAKER_CLUSTER_MIN_OVERLAP_RATIO", "0.2")
)


def name_clusters_by_dom_vote(
    segments: List[Dict[str, Any]],
    speaker_events: List[Dict[str, Any]],
    *,
    min_overlap_ratio: Optional[float] = None,
) -> Dict[str, str]:
    """Name acoustic clusters by an overlap-seconds-weighted DOM vote.

    Unlike per-segment mapping (jittery on boundaries), the vote sums DOM
    overlap seconds across ALL segments of a cluster and names the whole
    cluster at once. A cluster falls back to "Unknown" when the best name
    covers less than min_overlap_ratio of the cluster's speech time. Ties
    resolve deterministically by name ascending.
    """
    ratio = SPEAKER_CLUSTER_MIN_OVERLAP_RATIO if min_overlap_ratio is None else min_overlap_ratio
    ranges = _SpeakingRanges(speaker_events or [])

    totals: Dict[str, float] = {}
    votes: Dict[str, Dict[str, float]] = {}
    for seg in segments:
        cluster = seg.get("speaker_cluster")
        if not cluster:
            continue
        try:
            start = float(seg["start"])
            end = float(seg["end"])
        except (KeyError, TypeError, ValueError):
            continue
        totals[cluster] = totals.get(cluster, 0.0) + max(0.0, end - start)
        for name, range_start, range_end in ranges.overlapping(start, end):
            overlap = max(0.0, min(end, range_end) - max(start, range_start))
            if overlap > 0:
                cluster_votes = votes.setdefault(cluster, {})
                cluster_votes[name] = cluster_votes.get(name, 0.0) + overlap

    names: Dict[str, str] = {}
    for cluster, total in totals.items():
        best_name = None
        best_overlap = 0.0
        for name in sorted((votes.get(cluster) or {}).keys()):
            overlap = votes[cluster][name]
            if overlap > best_overlap:
                best_name = name
                best_overlap = overlap
        if (
            best_name is None
            or best_name == "Unknown"
            or total <= 0.0
            or (best_overlap / total) < ratio
        ):
            names[cluster] = "Unknown"
        else:
            names[cluster] = best_name
    return names


def _media_format_suffix(media_format: str) -> str:
    """Filesystem-safe suffix for a media_format that comes from meeting.data."""
    safe = "".join(ch for ch in (media_format or "") if ch.isalnum()).lower()
    return safe or "bin"


def _unlink_quietly(path: Any) -> None:
    """Best-effort delete. Never raises — callers use this purely to release
    disk early, and a path that is already gone (or is not a real path at
    all, e.g. a test double's stand-in value) must not break the run."""
    try:
        os.unlink(path)
    except (OSError, TypeError, ValueError):
        pass


def _ffmpeg_timeout_seconds(input_size_bytes: int) -> float:
    """ffmpeg timeout proportional to the input size, clamped to [floor, cap].

    A fixed timeout cannot cover both a 2-minute and a 3-hour recording; the
    long one always times out. DEFERRED_TRANSCRIPTION_FFMPEG_TIMEOUT_SECONDS
    keeps its meaning as the FLOOR so environments that raised it keep
    waiting at least that long. cap < floor (misconfiguration) resolves to
    floor rather than to an unusably small timeout.
    """
    floor = float(os.getenv("DEFERRED_TRANSCRIPTION_FFMPEG_TIMEOUT_SECONDS", "120"))
    cap = float(os.getenv("DEFERRED_TRANSCRIPTION_FFMPEG_TIMEOUT_MAX_SECONDS", "1800"))
    per_mib = float(os.getenv("DEFERRED_TRANSCRIPTION_FFMPEG_SECONDS_PER_MIB", "4.0"))
    proportional = (input_size_bytes / (1024 * 1024)) * per_mib
    return min(max(proportional, floor), max(cap, floor))


async def _download_recording_audio(source: FinalTranscriptionSource, dest_path: str) -> str:
    """Stream the source object to `dest_path` and return that path.

    Deliberately avoids the read-all-bytes storage API: a multi-hour master
    must never be materialized in the API process memory.
    """
    storage = create_storage_client(source.storage_backend)
    return await asyncio.to_thread(
        storage.download_file_to_path, source.storage_path, dest_path
    )


def _convert_audio_to_wav(src_path: str, media_format: str) -> tuple[str, str]:
    """Convert an on-disk recording to 16k mono WAV, file → file.

    Returns (path, format). Formats that need no conversion pass straight
    through. The decoded WAV is never read into memory here; only its path
    travels downstream.
    """
    media_format = (media_format or "webm").lower()
    if media_format not in ("webm", "opus", "ogg", "mp4", "m4a"):
        return src_path, media_format

    dst_path = None
    try:
        dst_path = f"{os.fspath(src_path).rsplit('.', 1)[0]}.converted.wav"
        try:
            input_size = os.path.getsize(src_path)
        except OSError:
            input_size = 0
        result = subprocess.run(
            # A recording has small gaps, and a lost chunk leaves a 30 s one. Without
            # async=1 they are squeezed out: measured 1.3 s in 49 minutes, so after a day
            # the text would be far off the clock that speaker names are matched on.
            ["ffmpeg", "-i", src_path, "-af", "aresample=async=1",
             "-ar", "16000", "-ac", "1", "-f", "wav", dst_path, "-y"],
            capture_output=True,
            timeout=_ffmpeg_timeout_seconds(input_size),
        )
        if result.returncode != 0:
            logger.error("ffmpeg conversion failed: %s", result.stderr.decode(errors="ignore")[:500])
            raise HTTPException(status_code=500, detail="Audio conversion failed")
    except subprocess.TimeoutExpired as exc:
        _unlink_quietly(dst_path)
        raise HTTPException(status_code=500, detail="Audio conversion timed out") from exc
    except BaseException:
        _unlink_quietly(dst_path)
        raise
    # The source encoding is no longer needed — drop it so only one copy of
    # the audio occupies disk from here on. The caller's temp dir removes
    # whatever is left on any exit path.
    _unlink_quietly(src_path)
    return dst_path, "wav"


def _deferred_transcription_endpoint() -> tuple[str, str]:
    """Resolve the STT endpoint for the deferred (post-meeting) path.

    TRANSCRIPTION_SERVICE_URL is shared with the realtime bot pipeline, so a
    deferred-only override lets the post-meeting path use a different backend
    (e.g. the Soniox-capable transcription-service) without touching realtime.
    """
    url = (
        os.environ.get("DEFERRED_TRANSCRIPTION_SERVICE_URL", "").strip()
        or os.environ.get("TRANSCRIPTION_SERVICE_URL", "")
    )
    token = (
        os.environ.get("DEFERRED_TRANSCRIPTION_SERVICE_TOKEN", "").strip()
        or os.environ.get("TRANSCRIPTION_SERVICE_TOKEN", "")
    )
    return url, token


async def _call_transcription_service(
    audio_path: str,
    media_format: str,
    *,
    language: Optional[str],
    prompt: Optional[str] = None,
) -> Dict[str, Any]:
    tx_url, tx_token = _deferred_transcription_endpoint()
    if not tx_url:
        raise HTTPException(status_code=503, detail="TRANSCRIPTION_SERVICE_URL not configured")

    timeout = float(os.getenv("DEFERRED_TRANSCRIPTION_TIMEOUT_SECONDS", "1680"))
    # The audio is streamed from disk in 64KiB multipart chunks; opening it
    # outside the try below keeps a local file error out of the provider
    # error mapping (it is not a provider outcome).
    with open(audio_path, "rb") as audio_file:
        try:
            async with httpx.AsyncClient(timeout=timeout) as client:
                files = {"file": (f"recording.{media_format}", audio_file, f"audio/{media_format}")}
                form_data = {
                    "model": _requested_model(),
                    "transcription_tier": "deferred",
                }
                if language:
                    form_data["language"] = language
                if prompt and _is_gemini_requested():
                    form_data["prompt"] = prompt
                headers = {"X-Transcription-Tier": "deferred"}
                if tx_token:
                    headers["Authorization"] = f"Bearer {tx_token}"

                response = await client.post(
                    tx_url,
                    files=files,
                    data=form_data,
                    headers=headers,
                )
                response.raise_for_status()
                return response.json()
        except httpx.HTTPStatusError as exc:
            status_code = exc.response.status_code
            code = "provider_error"
            try:
                detail = exc.response.json().get("detail")
                if isinstance(detail, dict):
                    code = str(detail.get("code") or code)
            except Exception:
                pass
            logger.error("Transcription service error status=%s code=%s", status_code, code)
            mapped = 409 if code == "unknown_manual_reconcile" else (502 if status_code >= 500 else 422)
            raise ProviderTranscriptionError(
                mapped,
                "Transcription provider failed",
                code=code,
            ) from exc
        except HTTPException:
            raise
        except Exception as exc:
            logger.error("Transcription service request failed: %s", exc)
            raise ProviderTranscriptionError(
                409,
                "Transcription provider result is unknown",
                code="unknown_manual_reconcile",
            ) from exc


def _quietest_frame(wav_file: wave.Wave_read, target_frame: int) -> int:
    """Frame near `target_frame` in the middle of the quietest short window."""
    rate = wav_file.getframerate()
    reach = int(PART_CUT_SEARCH_SECONDS * rate)
    window = max(1, int(PART_CUT_WINDOW_SECONDS * rate))
    first = max(0, target_frame - reach)
    wav_file.setpos(first)
    samples = array.array("h")
    samples.frombytes(wav_file.readframes(2 * reach))
    if sys.byteorder == "big":
        samples.byteswap()
    best_frame, best_key = target_frame, None
    for offset in range(0, len(samples) - window + 1, max(1, window // 5)):
        # Every 16th sample is enough to tell speech from a pause.
        loudness = sum(abs(value) for value in samples[offset:offset + window:16])
        middle = first + offset + window // 2
        key = (loudness, abs(middle - target_frame))
        if best_key is None or key < best_key:
            best_frame, best_key = middle, key
    return best_frame


def _plan_audio_parts(audio_path: str, media_format: str) -> List[tuple[int, int]]:
    """Frame ranges to send separately; empty when one request is enough.

    Parts do not overlap: each boundary sits in a pause, so nothing is said twice.
    """
    duration = _audio_duration_seconds(audio_path, media_format)
    if duration is None or duration <= FINAL_TRANSCRIPTION_MAX_REQUEST_SECONDS:
        return []
    with wave.open(audio_path, "rb") as wav_file:
        if wav_file.getsampwidth() != 2 or wav_file.getnchannels() != 1:
            raise HTTPException(status_code=500, detail="Long recordings must be 16-bit mono WAV")
        total = wav_file.getnframes()
        count = math.ceil(duration / FINAL_TRANSCRIPTION_PART_SECONDS)
        cuts = [_quietest_frame(wav_file, total * number // count) for number in range(1, count)]
    return list(zip([0, *cuts], [*cuts, total]))


def _loudness(audio_path: str) -> tuple[Any, float]:
    """RMS level of every 100 ms of a 16-bit WAV, and its duration in seconds."""
    import numpy as np

    levels = [np.zeros(0)]
    with wave.open(audio_path, "rb") as wav_file:
        if wav_file.getsampwidth() != 2:
            raise ValueError("not 16-bit audio")
        step = wav_file.getframerate() // 10
        width = step * wav_file.getnchannels()
        duration = wav_file.getnframes() / wav_file.getframerate()
        # One minute at a time: a day of audio must not be held in memory.
        while raw := wav_file.readframes(step * 600):
            samples = np.frombuffer(raw, dtype="<i2").astype(np.float32)
            samples = np.pad(samples, (0, -len(samples) % width))
            levels.append(np.sqrt(np.mean(np.square(samples.reshape(-1, width)), axis=1)))
    return np.concatenate(levels), duration


def _quiet_runs(level: Any, limit: float, min_seconds: float) -> List[tuple[int, int]]:
    """Frame ranges of at least `min_seconds` in which `level` never exceeds `limit`."""
    import numpy as np

    edges = np.concatenate(([-1], np.flatnonzero(level > limit), [len(level)]))
    return [
        (int(edges[gap]) + 1, int(edges[gap + 1]))
        for gap in np.flatnonzero(np.diff(edges) - 1 >= max(1, min_seconds * 10))
    ]


def _silence_from_the_start(runs: List[tuple[int, int]]) -> List[tuple[int, int]]:
    """The first of `runs`, as long as nothing but short noises lies before and between them."""
    taken, reached = [], 0
    for first, end in runs:
        if first - reached > SILENCE_NOISE_SECONDS * 10:
            break
        taken.append((first, end))
        reached = end
    return taken if sum(end - first for first, end in taken) >= SILENCE_MIN_SECONDS * 10 else []


def _silent_ranges(audio_path: str, media_format: str) -> List[tuple[float, float]]:
    """(start, end) seconds in which nobody talks; empty when that cannot be measured.

    A recording without any audible sound is one such range, however short it is.
    """
    if (media_format or "").lower() != "wav":
        return []
    try:
        level, duration = _loudness(audio_path)
    except Exception as exc:
        logger.warning("Could not measure the loudness of a recording: %s", exc)
        return []
    total = len(level)
    if not total:
        return []
    if level.max() <= SILENCE_MAX_LEVEL:
        return [(0.0, duration)]
    runs = _quiet_runs(level, SILENCE_MAX_LEVEL, SILENCE_PIECE_SECONDS)
    mirrored = [(total - end, total - first) for first, end in reversed(runs)]
    silent = set(_silence_from_the_start(runs))
    silent.update((total - end, total - first) for first, end in _silence_from_the_start(mirrored))
    silent.update(
        (first, end)
        for first, end in _quiet_runs(level, DIGITAL_SILENCE_MAX_LEVEL, SILENCE_MIN_SECONDS)
        if not any(outer_first <= first and end <= outer_end for outer_first, outer_end in silent)
    )
    return [(first / 10, min(end / 10, duration)) for first, end in sorted(silent)]


def _is_silent(silent_ranges: List[tuple[float, float]], start: float, end: float) -> bool:
    return any(first <= start and end <= last for first, last in silent_ranges)


def _written_for_silence(
    segment: Dict[str, Any],
    silent_ranges: List[tuple[float, float]],
    duration: float,
) -> bool:
    """Whether the segment's text cannot have been said, as nothing is audible there."""
    try:
        start, end = float(segment["start"]), float(segment["end"])
    except (KeyError, TypeError, ValueError):
        return False
    for first, last in silent_ranges:
        # No speech can have drifted in from beyond either end of the recording.
        if (first <= 0 or start >= first + SILENCE_EDGE_SECONDS) and (
            last >= duration or end <= last - SILENCE_EDGE_SECONDS
        ) and start <= last and end >= first:
            return True
    silence = sum(max(0.0, min(end, last) - max(start, first)) for first, last in silent_ranges)
    if silence <= (end - start) / 2:
        return False
    # Mostly silent but reaching into something audible: keep what can be said in that time.
    audible = (end - start) - silence + SILENCE_EDGE_SECONDS
    return len(str(segment.get("text") or "").strip()) > audible * FASTEST_SPEECH_CHARS_PER_SECOND


def _drop_text_written_for_silence(
    tx_result: Dict[str, Any],
    silent_ranges: List[tuple[float, float]],
    duration: Optional[float],
) -> tuple[Dict[str, Any], int]:
    """The result without invented segments, and how many were dropped."""
    segments = tx_result.get("segments") or []
    if not silent_ranges or duration is None:
        return tx_result, 0
    kept = [seg for seg in segments if not _written_for_silence(seg, silent_ranges, duration)]
    if len(kept) == len(segments):
        return tx_result, 0
    # `text` repeats every segment and would bring the dropped ones back.
    return {**tx_result, "segments": kept, "text": ""}, len(segments) - len(kept)


def _write_audio_part(audio_path: str, dest_path: str, first_frame: int, end_frame: int) -> None:
    with wave.open(audio_path, "rb") as source, wave.open(dest_path, "wb") as target:
        target.setnchannels(source.getnchannels())
        target.setsampwidth(source.getsampwidth())
        target.setframerate(source.getframerate())
        source.setpos(first_frame)
        left = end_frame - first_frame
        while left > 0:
            frames = source.readframes(min(left, 1 << 19))
            if not frames:
                break
            target.writeframes(frames)
            left -= len(frames) // (source.getsampwidth() * source.getnchannels())


async def _load_part_result(key: str) -> Optional[Dict[str, Any]]:
    from .meetings import get_redis

    try:
        redis_client = get_redis()
        raw = await redis_client.get(key) if redis_client else None
        return json.loads(raw) if raw else None
    except Exception as exc:
        logger.warning("Could not read a finished transcription part: %s", exc)
        return None


async def _save_part_result(key: str, result: Dict[str, Any]) -> None:
    from .meetings import get_redis

    try:
        redis_client = get_redis()
        if redis_client:
            await redis_client.set(key, json.dumps(result, ensure_ascii=False), ex=PART_RESULT_TTL_SECONDS)
    except Exception as exc:
        # Only costs a resend if a later part fails.
        logger.warning("Could not keep a finished transcription part: %s", exc)


async def _delete_part_results(keys: List[str]) -> None:
    from .meetings import get_redis

    try:
        redis_client = get_redis()
        if redis_client and keys:
            await redis_client.delete(*keys)
    except Exception as exc:
        logger.warning("Could not delete finished transcription parts: %s", exc)


_UNIQUE_CLUSTER_RE = re.compile(r"[gx]:[0-9a-f]{8}:")


def _merge_part_results(
    results: List[tuple[float, float, Dict[str, Any]]],
) -> Dict[str, Any]:
    """Join (offset, duration, result) of every part into one meeting-wide result."""
    segments: List[Dict[str, Any]] = []
    language = None
    for number, (offset, duration, result) in enumerate(results, start=1):
        detected = result.get("language")
        if detected and detected != "und" and language is None:
            language = detected
        part_segments = result.get("segments") or []
        if not part_segments and str(result.get("text") or "").strip():
            part_segments = [{"start": 0.0, "end": duration, "text": result["text"]}]
        for segment in part_segments:
            if "start" not in segment or "end" not in segment:
                continue
            merged = dict(segment)
            merged["start"] = float(segment["start"]) + offset
            merged["end"] = float(segment["end"]) + offset
            # A label such as "1" is a different person in every part. Gemini labels
            # are unique already, and clients recognize them by their exact form.
            label = segment.get("speaker")
            if label not in (None, "") and not _UNIQUE_CLUSTER_RE.match(str(label)):
                merged["speaker"] = f"p{number}:{label}"
            segments.append(merged)
    return {"segments": segments, "language": language or "und"}


async def _transcribe_master(
    audio_path: str,
    media_format: str,
    parts: List[tuple[int, int]],
    *,
    meeting_id: int,
    run_id: str,
    source_path: str,
    language: Optional[str],
    prompt: Optional[str],
    silent_ranges: List[tuple[float, float]] = (),
) -> tuple[Dict[str, Any], List[str]]:
    """Transcribe the whole recording, in `parts` when it is too long for one request.

    Parts in which nobody talks are not sent. Returns the result and the keys of kept part results. The caller deletes those
    once the transcript is stored.
    """
    # Existing callers and tests rely on `prompt` being absent when there is none.
    options: Dict[str, Any] = {"language": language, **({"prompt": prompt} if prompt else {})}
    if not parts:
        return await _call_transcription_service(audio_path, media_format, **options), []

    with wave.open(audio_path, "rb") as wav_file:
        rate = float(wav_file.getframerate())
    part_path = f"{audio_path}.part.wav"
    keys: List[str] = []
    results: List[tuple[float, float, Dict[str, Any]]] = []
    for number, (first, end) in enumerate(parts, start=1):
        if _is_silent(silent_ranges, first / rate, end / rate):
            logger.info(
                "Deferred transcription part %d/%d for meeting %s is silent, not sent",
                number, len(parts), meeting_id,
            )
            continue
        identity = json.dumps([source_path, _requested_model(), language, prompt, first, end])
        key = f"final_transcription_part:{meeting_id}:{hashlib.sha256(identity.encode()).hexdigest()}"
        keys.append(key)
        result = await _load_part_result(key)
        reused = result is not None
        if result is None:
            # Another run may have taken over; do not pay for the same audio twice.
            if not await _extend_run_lease(meeting_id, run_id):
                raise HTTPException(status_code=409, detail="Deferred transcription run lost its lease")
            await asyncio.to_thread(_write_audio_part, audio_path, part_path, first, end)
            result = await _call_transcription_service(part_path, "wav", **options)
            await _save_part_result(key, result)
        logger.info(
            "Deferred transcription part %d/%d for meeting %s: %.0fs-%.0fs, segments=%d reused=%s",
            number, len(parts), meeting_id, first / rate, end / rate,
            len(result.get("segments") or []), reused,
        )
        results.append((first / rate, (end - first) / rate, result))
    return _merge_part_results(results), keys


def _parse_segments(
    tx_result: Dict[str, Any],
    *,
    language: Optional[str],
    speaker_events: List[Dict[str, Any]],
    fallback_duration: Optional[float] = None,
) -> tuple[List[Dict[str, Any]], str]:
    segments = tx_result.get("segments", [])
    segments = [
        dict(segment)
        for segment in segments
        if "start" in segment and "end" in segment and str(segment.get("text", "")).strip()
    ]
    if not segments:
        text = str(tx_result.get("text") or "").strip()
        if text:
            end = tx_result.get("duration") or fallback_duration or 0.0
            try:
                end = float(end)
            except (TypeError, ValueError):
                end = 0.0
            segments = [{"start": 0.0, "end": max(end, 0.001), "text": text}]
    detected_language = tx_result.get("language", language or "unknown")

    # stt.v1 diarization extension: when the STT already labeled segments with
    # acoustic cluster ids (`speaker`), those clusters are the source of truth.
    # DOM speaker_events then only NAME clusters (whole-cluster weighted vote)
    # and never overwrite per-segment attribution. Backends without
    # diarization fall back to the legacy per-segment DOM overlap mapping.
    has_clusters = any(seg.get("speaker") not in (None, "") for seg in segments)
    if has_clusters:
        for seg in segments:
            cluster = seg.get("speaker")
            seg["speaker_cluster"] = str(cluster) if cluster not in (None, "") else None
        cluster_names = name_clusters_by_dom_vote(segments, speaker_events or [])
        for seg in segments:
            cluster = seg.get("speaker_cluster")
            seg["speaker"] = cluster_names.get(cluster, "Unknown") if cluster else "Unknown"
    elif speaker_events:
        segments = map_speakers_to_segments(speaker_events, segments)
    return segments, detected_language


def _audio_duration_seconds(audio_path: str, media_format: str) -> Optional[float]:
    """Duration from the WAV header on disk — no audio bytes are loaded."""
    if (media_format or "").lower() != "wav":
        return None
    try:
        with wave.open(audio_path, "rb") as wav_file:
            frame_rate = wav_file.getframerate()
            if frame_rate <= 0:
                return None
            return wav_file.getnframes() / float(frame_rate)
    except Exception:
        return None


async def _clear_live_transcript_cache(meeting_id: int) -> bool:
    try:
        from .meetings import get_redis

        redis_client = get_redis()
        if not redis_client:
            return False
        await redis_client.delete(f"meeting:{meeting_id}:segments")
        return True
    except Exception as exc:
        logger.warning(
            "Failed to clear live transcript cache for meeting %s: %s",
            meeting_id,
            str(exc)[:200],
        )
        return False


def _resolve_final_transcription_language(meeting: Meeting, explicit_language: Optional[str]) -> str:
    if explicit_language:
        return explicit_language

    data = _meeting_data(meeting)
    language = data.get("language") or data.get("transcription_language")
    if isinstance(language, str) and language.strip():
        return language.strip()
    return FINAL_TRANSCRIPTION_DEFAULT_LANGUAGE or "ja"


def _saved_cluster_corrections(meeting: Meeting) -> Dict[str, str]:
    """Manual cluster→name corrections persisted by the speaker-update API.

    Stored in meeting.data["speaker_corrections"]["clusters"] so they survive
    a mode="replace" re-transcription (rows are deleted and rebuilt, but the
    cluster ids from diarization are re-derived and the names re-applied).
    """
    data = _meeting_data(meeting)
    saved = data.get("speaker_corrections")
    if not isinstance(saved, dict):
        return {}
    clusters = saved.get("clusters")
    if not isinstance(clusters, dict):
        return {}
    return {
        str(cluster): str(name).strip()
        for cluster, name in clusters.items()
        if isinstance(name, str) and name.strip()
    }


async def _has_meaningful_existing_speakers(db: AsyncSession, meeting_id: int) -> bool:
    count = (await db.execute(
        select(func.count(Transcription.id)).where(
            Transcription.meeting_id == meeting_id,
            Transcription.speaker.isnot(None),
            Transcription.speaker != "",
            func.lower(Transcription.speaker) != "unknown",
        )
    )).scalar() or 0
    return count > 0


async def _publish_transcript_finalized(
    meeting_id: int,
    *,
    segment_count: int,
    triggered_by: str,
) -> bool:
    try:
        from .meetings import get_redis

        redis_client = get_redis()
        if not redis_client:
            return False
        payload = {
            "type": "transcript.finalized",
            "meeting": {"id": meeting_id},
            "payload": {
                "segment_count": segment_count,
                "triggered_by": triggered_by,
            },
            "ts": _utcnow_iso(),
        }
        await redis_client.publish(
            f"tc:meeting:{meeting_id}:mutable",
            json.dumps(payload, ensure_ascii=False),
        )
        return True
    except Exception as exc:
        logger.warning(
            "Failed to publish transcript.finalized for meeting %s: %s",
            meeting_id,
            str(exc)[:200],
        )
        return False


def _is_retryable_http_error(exc: HTTPException) -> bool:
    return exc.status_code in {500, 502, 503, 504}


async def _skip_no_speaker_events(
    meeting: Meeting,
    db: AsyncSession,
    meeting_id: int,
    *,
    triggered_by: str,
) -> DeferredTranscriptionResult:
    """Abort mode="replace" without touching existing rows.

    Shared by the pre-flight guard and the BUG-011 post-lane-fallback guard:
    both protect the same invariant (never rewrite meaningful existing
    speaker labels to "Unknown" when no speaker_events are available to
    re-derive them, and no lane master identity will stand in for them).
    """
    _set_final_transcription_state(
        meeting,
        status="skipped_no_speaker_events",
        skipped_at=_utcnow_iso(),
        updated_at=_utcnow_iso(),
        skipped_reason="no_speaker_events",
        segment_count=0,
        replaced_realtime_count=0,
        retryable=False,
        triggered_by=triggered_by,
    )
    queue_drive_export_if_needed(meeting, triggered_by=triggered_by)
    await db.commit()
    logger.warning(
        "Deferred final transcription skipped for meeting %s: no speaker_events; existing speaker labels preserved",
        meeting_id,
    )
    return DeferredTranscriptionResult(
        meeting_id=meeting_id,
        segment_count=0,
        speakers=[],
        source_recording_path="",
        replaced_realtime_count=0,
    )


async def _reload_run(meeting: Meeting, db: AsyncSession, run_id: str) -> None:
    """Re-read the meeting before recording a failure.

    The run may have taken hours. Writing back the data read at its start would undo
    everything saved since, and a newer run must not be marked as failed.
    """
    await db.rollback()
    await db.refresh(meeting, with_for_update=True)
    if dict(_meeting_data(meeting).get("final_transcription") or {}).get("run_id") != run_id:
        await db.rollback()
        raise HTTPException(status_code=409, detail="Deferred transcription run lost its lease")


async def run_deferred_transcription(
    meeting_id: int,
    db: AsyncSession,
    *,
    mode: FinalTranscriptionMode = "reject_if_exists",
    language: Optional[str] = None,
    force: bool = False,
    triggered_by: str = "manual_api",
    expected_run_id: Optional[str] = None,
) -> DeferredTranscriptionResult:
    """Generate a deferred transcript and optionally replace existing rows."""
    if mode not in ("reject_if_exists", "replace"):
        raise HTTPException(status_code=422, detail="mode must be 'reject_if_exists' or 'replace'")

    meeting = (await db.execute(
        select(Meeting)
        .where(Meeting.id == meeting_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )).scalars().first()
    if meeting is None:
        raise HTTPException(status_code=404, detail="Meeting not found")
    if meeting.status not in (MeetingStatus.COMPLETED.value, MeetingStatus.FAILED.value):
        raise HTTPException(
            status_code=400,
            detail=f"Meeting status is '{meeting.status}', expected 'completed' or 'failed'",
        )

    current_state = dict(_meeting_data(meeting).get("final_transcription") or {})
    run_id = expected_run_id or uuid.uuid4().hex
    current_run_id = current_state.get("run_id")
    if current_state.get("status") in {"queued", "running"} and current_run_id not in {None, run_id}:
        lease_raw = current_state.get("lease_expires_at")
        try:
            lease = datetime.fromisoformat(str(lease_raw).replace("Z", "+00:00")).replace(tzinfo=None)
        except (TypeError, ValueError):
            lease = datetime.min
        if lease > datetime.utcnow():
            raise HTTPException(status_code=409, detail="Deferred transcription is already running")
        if (
            current_state.get("provider_started_at")
            and _is_gemini_requested()
            and not current_state.get("resumable")
        ):
            _set_final_transcription_state(
                meeting,
                status="unknown_manual_reconcile",
                retryable=False,
                last_error="stale Gemini run may have reached provider; automatic retry disabled",
                updated_at=_utcnow_iso(),
            )
            await db.commit()
            raise HTTPException(status_code=409, detail="Previous Gemini result requires manual reconciliation")

    existing_count = (await db.execute(
        select(func.count(Transcription.id)).where(Transcription.meeting_id == meeting_id)
    )).scalar() or 0
    if existing_count > 0 and mode == "reject_if_exists":
        raise HTTPException(
            status_code=409,
            detail=f"This meeting is already transcribed ({existing_count} segments). Use mode='replace' to regenerate the final transcript.",
        )

    data = _meeting_data(meeting)
    speaker_events = data.get("speaker_events", [])
    if not isinstance(speaker_events, list):
        speaker_events = []
    if (
        mode == "replace"
        and not force
        and not _gemini_package_requested()
        and existing_count > 0
        and not speaker_events
        # Lane masters carry their own identity (lane_label), so the
        # no-speaker-events protection is unnecessary when lanes exist AND
        # are actually usable (BUG-011/BUG-012: an unfinalized lane makes
        # the lane path unavailable too — see _lane_masters_available).
        # Gemini is canonical mixed-only, so lane availability must not affect
        # either this protection or its preflight I/O. Soniox keeps the
        # existing exception: usable lane masters preserve speaker identity.
        and (_is_gemini_requested() or not _lane_masters_available(meeting))
        and await _has_meaningful_existing_speakers(db, meeting_id)
    ):
        return await _skip_no_speaker_events(meeting, db, meeting_id, triggered_by=triggered_by)

    source = await find_final_transcription_source(meeting, db)
    if source is None:
        waited = _seconds_since_meeting_end(meeting)
        if (
            waited is not None
            and waited >= FINAL_TRANSCRIPTION_NO_RECORDING_GRACE_SECONDS
            and not await _has_any_recording(meeting, db)
        ):
            now = _utcnow_iso()
            _set_final_transcription_state(
                meeting,
                status="skipped",
                skipped_at=now,
                skipped_reason="no_recording",
                updated_at=now,
                last_error=None,
                retryable=False,
                triggered_by=triggered_by,
            )
            await db.commit()
            raise HTTPException(status_code=404, detail="No recording exists for this meeting")
        if waited is not None and waited >= FINAL_TRANSCRIPTION_MASTER_WAIT_SECONDS:
            now = _utcnow_iso()
            _set_final_transcription_state(
                meeting,
                status="failed",
                failed_at=now,
                updated_at=now,
                error_code="recording_master_timeout",
                last_error="recording_master_not_ready",
                retryable=False,
                triggered_by=triggered_by,
            )
            await db.commit()
            raise HTTPException(status_code=404, detail="Audio master was not finalized in time")
        _set_final_transcription_state(
            meeting,
            status="queued",
            updated_at=_utcnow_iso(),
            last_error="recording_master_not_ready",
            retryable=True,
            triggered_by=triggered_by,
        )
        await db.commit()
        raise HTTPException(status_code=404, detail="No finalized audio master found for this meeting")

    resolved_language = _resolve_final_transcription_language(meeting, language)
    dictionary_snapshot: list[dict[str, str]] = []
    dictionary_prompt: Optional[str] = None
    if _is_gemini_requested():
        from .transcription_dictionary import build_dictionary_prompt, load_dictionary_snapshot
        dictionary_snapshot = await load_dictionary_snapshot(db, meeting.user_id)
        dictionary_prompt = build_dictionary_prompt(dictionary_snapshot)
    data = _meeting_data(meeting)
    current_state = dict(data.get("final_transcription") or {})
    attempts = int(current_state.get("attempts") or 0) + 1
    _set_final_transcription_state(
        meeting,
        status="running",
        started_at=_utcnow_iso(),
        updated_at=_utcnow_iso(),
        attempts=attempts,
        last_error=None,
        error_code=None,
        retryable=True,
        source_recording_path=source.storage_path,
        source_recording_backend=source.storage_backend,
        language=resolved_language,
        triggered_by=triggered_by,
        run_id=run_id,
        lease_expires_at=_lease_expires_at(),
        heartbeat_at=_utcnow_iso(),
        requested_model=_requested_model(),
        provider="gemini" if _is_gemini_requested() else ("soniox" if _requested_model().startswith("stt-async-") else "whisper"),
        dictionary_term_count=len(dictionary_snapshot),
    )
    await db.commit()

    heartbeat_task = asyncio.create_task(
        _heartbeat_run_lease(meeting_id, run_id),
        name=f"final-transcription-heartbeat-{meeting_id}-{run_id[:8]}",
    )

    lane_used = False
    lane_fallback_reason: Optional[str] = None
    shared_mic_lane_keys: List[str] = []
    part_result_keys: List[str] = []
    nobody_talks = False
    silent_text_dropped = 0
    resumable = False
    sent_to_provider = False
    lane_sources: List[LaneTranscriptionSource] = []
    try:
        meeting_data = _meeting_data(meeting)
        speaker_events = meeting_data.get("speaker_events", [])
        if not isinstance(speaker_events, list):
            speaker_events = []

        segments: List[Dict[str, Any]] = []
        detected_language = resolved_language or "unknown"

        try:
            # BUG-012/BUG-023 — restrict lanes to the SAME recording/session
            # as the chosen mixed source; lanes from a different bot session
            # (rejoin) must never merge onto this transcript's timeline.
            if not _is_gemini_requested():
                lane_sources = _lane_master_sources(meeting, recording_session_uid=source.session_uid)
        except LaneTranscriptionFallback as exc:
            lane_fallback_reason = str(exc)

        # Issue #25 — lane-first: when finalized per-participant lane masters
        # exist, transcribe each lane (solo lane ⇒ auto-named). All-or-nothing:
        # any lane failure abandons the lane path entirely and the unchanged
        # mixed-master path below runs instead — lane and mixed segments are
        # never mixed in one transcript.
        if lane_sources:
            try:
                segments, detected_language, shared_mic_lane_keys = await _transcribe_lanes(
                    lane_sources,
                    language=resolved_language,
                    speaker_events=speaker_events,
                    prompt=dictionary_prompt,
                )
                lane_used = True
                logger.info(
                    "Deferred transcription used %d lane master(s) for meeting %s",
                    len(lane_sources), meeting_id,
                )
            except LaneTranscriptionFallback as exc:
                lane_fallback_reason = str(exc)
                logger.warning(
                    "Lane transcription unavailable for meeting %s — falling back "
                    "to mixed master: %s",
                    meeting_id, exc,
                )

        if not lane_used:
            if (
                # BUG-011 — the lane path was not used (whether because it
                # failed, because no lane masters exist at all, or because
                # the only finalized lane masters belong to a DIFFERENT
                # session than the chosen mixed source — see F1/Fable
                # consultation), so the same protection the pre-flight guard
                # applies must still apply here: without it, the mixed path
                # below would delete good existing speaker labels and
                # rewrite them mostly as "Unknown" (no speaker_events).
                # This must NOT require lane_fallback_reason to be set —
                # session-scoped lane lookup can leave lane_sources empty
                # (and lane_fallback_reason None) even though lanes "exist"
                # somewhere in the meeting, which is exactly the bypass the
                # pre-flight guard's meeting-wide _lane_masters_available
                # check cannot catch.
                mode == "replace"
                and not force
                and not _gemini_package_requested()
                and not speaker_events
                and await _has_meaningful_existing_speakers(db, meeting_id)
            ):
                heartbeat_task.cancel()
                await asyncio.gather(heartbeat_task, return_exceptions=True)
                return await _skip_no_speaker_events(meeting, db, meeting_id, triggered_by=triggered_by)

            # The audio only ever exists on disk inside this temp dir; the
            # dir is removed as soon as the provider responded (and on every
            # error path), since nothing below needs the audio again.
            with tempfile.TemporaryDirectory(prefix="final-tx-") as work_dir:
                download_path = os.path.join(
                    work_dir, f"master.{_media_format_suffix(source.media_format)}"
                )
                audio_path = await _download_recording_audio(source, download_path)
                audio_path, media_format = await asyncio.to_thread(
                    _convert_audio_to_wav,
                    audio_path,
                    source.media_format,
                )
                fallback_duration = _audio_duration_seconds(audio_path, media_format)
                parts = await asyncio.to_thread(_plan_audio_parts, audio_path, media_format)
                resumable = bool(parts)
                silent_ranges = await asyncio.to_thread(_silent_ranges, audio_path, media_format)
                nobody_talks = _is_silent(silent_ranges, 0.0, fallback_duration or 0.0)
                if nobody_talks:
                    logger.info(
                        "Nobody talks in the recording of meeting %s, not sent for transcription",
                        meeting_id,
                    )
                else:
                    logger.info(
                        "Calling deferred transcription service for meeting %s with language=%s",
                        meeting_id,
                        resolved_language,
                    )
                if not nobody_talks and _is_gemini_requested():
                    locked = (await db.execute(
                        select(Meeting).where(Meeting.id == meeting_id).with_for_update().execution_options(populate_existing=True)
                    )).scalars().first()
                    if locked is None or dict(_meeting_data(locked).get("final_transcription") or {}).get("run_id") != run_id:
                        raise HTTPException(status_code=409, detail="Deferred transcription run lost its lease")
                    meeting = locked
                    _set_final_transcription_state(
                        meeting,
                        provider_started_at=_utcnow_iso(),
                        updated_at=_utcnow_iso(),
                        resumable=resumable,
                    )
                    await db.commit()
                if nobody_talks:
                    tx_result = {"segments": [], "language": detected_language}
                else:
                    sent_to_provider = True
                    tx_result, part_result_keys = await _transcribe_master(
                        audio_path,
                        media_format,
                        parts,
                        meeting_id=meeting_id,
                        run_id=run_id,
                        source_path=source.storage_path,
                        language=resolved_language,
                        prompt=dictionary_prompt,
                        silent_ranges=silent_ranges,
                    )
            tx_result, silent_text_dropped = _drop_text_written_for_silence(
                tx_result, silent_ranges, fallback_duration,
            )
            if silent_text_dropped:
                logger.warning(
                    "Dropped %d segment(s) written for silent audio in meeting %s",
                    silent_text_dropped, meeting_id,
                )
            segments, detected_language = _parse_segments(
                tx_result,
                language=resolved_language,
                speaker_events=speaker_events,
                fallback_duration=fallback_duration,
            )
    except HTTPException as exc:
        # First of all: if recording the failure fails too, the lease must run out so
        # that the sweep picks the meeting up again.
        heartbeat_task.cancel()
        await asyncio.gather(heartbeat_task, return_exceptions=True)
        unknown = isinstance(exc, ProviderTranscriptionError) and exc.code == "unknown_manual_reconcile"
        gemini_admission_timeout = (
            _is_gemini_requested()
            and isinstance(exc, ProviderTranscriptionError)
            and exc.code == "admission_timeout"
        )
        # Fetching or converting the audio failed: nothing was sent, nothing was billed.
        try_again = (resumable or not (sent_to_provider or lane_sources)) and attempts < PARTS_MAX_ATTEMPTS
        await _reload_run(meeting, db, run_id)
        _set_final_transcription_state(
            meeting,
            status="unknown_manual_reconcile" if unknown and not try_again else "failed",
            failed_at=_utcnow_iso(),
            updated_at=_utcnow_iso(),
            last_error=str(exc.detail),
            retryable=(
                True
                if gemini_admission_timeout or try_again
                else False if (_is_gemini_requested() or unknown) else _is_retryable_http_error(exc)
            ),
            error_code=getattr(exc, "code", None),
            source_recording_path=source.storage_path,
            source_recording_backend=source.storage_backend,
            language=resolved_language,
            triggered_by=triggered_by,
        )
        if gemini_admission_timeout:
            _set_final_transcription_state(meeting, provider_started_at=None)
        await db.commit()
        raise
    except Exception as exc:
        heartbeat_task.cancel()
        await asyncio.gather(heartbeat_task, return_exceptions=True)
        # Fetching or converting the audio failed: nothing was sent, nothing was billed.
        try_again = (resumable or not (sent_to_provider or lane_sources)) and attempts < PARTS_MAX_ATTEMPTS
        await _reload_run(meeting, db, run_id)
        _set_final_transcription_state(
            meeting,
            status="failed",
            failed_at=_utcnow_iso(),
            updated_at=_utcnow_iso(),
            last_error=str(exc),
            retryable=try_again or not _is_gemini_requested(),
            error_code="schema_invalid" if _is_gemini_requested() else None,
            source_recording_path=source.storage_path,
            source_recording_backend=source.storage_backend,
            language=resolved_language,
            triggered_by=triggered_by,
        )
        await db.commit()
        raise HTTPException(status_code=502, detail=f"Deferred transcription failed: {exc}") from exc

    heartbeat_task.cancel()
    await asyncio.gather(heartbeat_task, return_exceptions=True)

    if _is_gemini_requested():
        meeting = (await db.execute(
            select(Meeting)
            .where(Meeting.id == meeting_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )).scalars().first()
        if meeting is None or dict(_meeting_data(meeting).get("final_transcription") or {}).get("run_id") != run_id:
            raise HTTPException(status_code=409, detail="Deferred transcription run lost its lease")

    replaced_count = 0
    if mode == "replace":
        existing_final_count = (await db.execute(
            select(func.count(Transcription.id)).where(Transcription.meeting_id == meeting_id)
        )).scalar() or 0
        # ST-8 — replace may only delete existing rows when at least one
        # segment will actually be stored. The check mirrors the save loop
        # below (non-blank text) and runs at the delete site so it holds for
        # every producer path (mixed and lanes alike).
        has_effective_segments = any(
            str(seg.get("text", "")).strip() for seg in segments
        )
        if not has_effective_segments and existing_final_count > 0:
            no_speech = nobody_talks or silent_text_dropped > 0
            _set_final_transcription_state(
                meeting,
                status="failed",
                failed_at=_utcnow_iso(),
                updated_at=_utcnow_iso(),
                last_error=(
                    ("nobody talks in the recording; " if no_speech
                     else "transcription provider returned no non-empty segments; ")
                    + f"existing {existing_final_count} transcription row(s) preserved"
                ),
                error_code="no_speech_in_recording" if no_speech else "empty_transcription_result",
                retryable=not _is_gemini_requested(),
                segment_count=0,
                lease_expires_at=None,
                source_recording_path=source.storage_path,
                source_recording_backend=source.storage_backend,
                language=resolved_language,
                triggered_by=triggered_by,
            )
            await db.commit()
            logger.warning(
                "Deferred transcription for meeting %s returned zero effective "
                "segments in replace mode — existing %d row(s) preserved, marked failed",
                meeting_id, existing_final_count,
            )
            raise HTTPException(
                status_code=502,
                detail="Transcription provider returned an empty transcript; existing transcription preserved",
            )
        replaced_count = existing_final_count
        await db.execute(delete(Transcription).where(Transcription.meeting_id == meeting_id))

    # Re-apply saved manual cluster corrections so replace never silently
    # discards human edits; the auto label stays in speaker_auto for undo.
    # Issue #26 AC5 — for shared-mic lane segments, _apply_lane_identity
    # already forced seg["speaker"] to None (discarding the DOM vote) before
    # _transcribe_lanes returned, so speaker_auto below captures None, not
    # the discarded DOM name. A saved rename keyed "lane:{laneKey}:{cluster}"
    # still applies here exactly like any other cluster key — the sub-
    # cluster's own id is untouched by the None overwrite, only `speaker`
    # was cleared, so a prior human rename for that sub-cluster still wins.
    corrections = _saved_cluster_corrections(meeting)
    for seg in segments:
        seg["speaker_auto"] = seg.get("speaker")
        cluster = seg.get("speaker_cluster")
        if cluster and cluster in corrections:
            seg["speaker"] = corrections[cluster]

    stored = 0
    for idx, seg in enumerate(segments):
        start = float(seg.get("start", 0))
        end = float(seg.get("end", 0))
        text = str(seg.get("text", "")).strip()
        if not text:
            continue
        # Lane segments carry the laneKey in segment_id so re-runs stay
        # deterministic even if two lanes emit identical (idx, start) pairs.
        lane_key = seg.get("_lane_key")
        segment_id = (
            f"deferred:{meeting_id}:lane-{lane_key}:{idx}:{start:.3f}"
            if lane_key else
            f"deferred:{meeting_id}:{idx}:{start:.3f}"
        )
        db.add(Transcription(
            meeting_id=meeting_id,
            start_time=start,
            end_time=end,
            text=text,
            speaker=seg.get("speaker"),
            speaker_cluster=seg.get("speaker_cluster"),
            speaker_auto=seg.get("speaker_auto"),
            language=detected_language,
            # BUG-023 — a lane segment is stamped with its OWN recording's
            # session_uid, not the mixed source's; they can differ for a
            # multi-session (bot rejoin) meeting.
            session_uid=seg.get("_lane_session_uid") or source.session_uid,
            segment_id=segment_id,
            created_at=datetime.utcnow(),
        ))
        stored += 1

    speakers = sorted({
        str(seg.get("speaker") or "Unknown")
        for seg in segments
        if str(seg.get("text", "")).strip()
    })
    redis_cache_cleared = False
    if mode == "replace":
        redis_cache_cleared = await _clear_live_transcript_cache(meeting_id)

    meeting_data = _meeting_data(meeting)
    meeting_data["transcribed_at"] = _utcnow_iso()
    current_state = dict(meeting_data.get("final_transcription") or {})
    current_state.update({
        "status": "succeeded",
        "completed_at": _utcnow_iso(),
        "updated_at": _utcnow_iso(),
        "source": "deferred_lane_masters" if lane_used else "deferred_recording_master",
        "lane_count": len(lane_sources) if lane_used else 0,
        "lane_keys": [lane.lane_key for lane in lane_sources] if lane_used else [],
        # BUG-023 — lane master storage paths, so an operator auditing "which
        # audio produced this transcript" isn't pointed at the (unused, in
        # the lane_used branch) mixed master path alone.
        "source_lane_paths": [lane.storage_path for lane in lane_sources] if lane_used else [],
        # Issue #26 — lane_keys whose K_stable >= 2 (shared mic detected):
        # these lanes' sub-cluster segments are speaker=None / needs_review
        # until a human names them via the rename correction API.
        "shared_mic_lanes": shared_mic_lane_keys if lane_used else [],
        "lane_fallback_reason": lane_fallback_reason,
        "source_recording_path": source.storage_path,
        "source_recording_backend": source.storage_backend,
        "segment_count": stored,
        "silent_text_dropped": silent_text_dropped,
        "replaced_realtime_count": replaced_count,
        "detected_language": detected_language,
        "language": resolved_language,
        "speakers": speakers,
        "redis_cache_cleared": redis_cache_cleared,
        "last_error": None,
        "error_code": None,
        "retryable": False,
        "triggered_by": triggered_by,
        "run_id": run_id,
        "lease_expires_at": None,
    })
    meeting_data["final_transcription"] = current_state
    meeting_data["final_transcription_status"] = "succeeded"
    meeting.data = meeting_data
    attributes.flag_modified(meeting, "data")
    if _gemini_package_requested():
        requeue_drive_export(meeting, triggered_by=triggered_by)
    else:
        queue_drive_export_if_needed(meeting, triggered_by=triggered_by)
    await db.commit()
    await _delete_part_results(part_result_keys)
    if mode == "replace":
        await _publish_transcript_finalized(
            meeting_id,
            segment_count=stored,
            triggered_by=triggered_by,
        )

    # Issue #27 Phase 4 — voiceprint matching follow-up. Runs AFTER the
    # success commit + finalized-notification above, in its OWN commit, so a
    # slow (up to VOICEPRINT_MATCH_TOTAL_BUDGET_S) or failing matching pass can never
    # affect this function's success/failure result or delay the
    # transcript.finalized notification (plan §6, Codex critique FC-4/5/20).
    # run_voiceprint_matching_followup already catches everything internally
    # (never raises); this try/except is belt-and-suspenders so a bug in
    # that isolation can never propagate into "final transcription failed".
    try:
        from .voiceprint_matching import run_voiceprint_matching_followup

        await run_voiceprint_matching_followup(
            meeting, db,
            segments=segments,
            mixed_source=source,
            lane_sources=lane_sources,
            mode=mode,
        )
    except Exception:
        logger.exception(
            "voiceprint matching followup crashed for meeting %s — "
            "transcript success is unaffected",
            meeting_id,
        )

    logger.info(
        "Deferred final transcription succeeded for meeting %s: stored=%s replaced=%s speakers=%s",
        meeting_id,
        stored,
        replaced_count,
        speakers,
    )
    return DeferredTranscriptionResult(
        meeting_id=meeting_id,
        segment_count=stored,
        speakers=speakers,
        source_recording_path=source.storage_path,
        replaced_realtime_count=replaced_count,
    )


def final_transcription_retry_eligible(job: Dict[str, Any], *, now: Optional[datetime] = None) -> bool:
    attempts = int(job.get("attempts") or 0)
    if attempts <= 0:
        return True
    last_at = job.get("updated_at") or job.get("failed_at") or job.get("started_at")
    if not last_at:
        return True
    try:
        last_dt = datetime.fromisoformat(str(last_at).replace("Z", "+00:00"))
        if last_dt.tzinfo is not None:
            last_dt = last_dt.replace(tzinfo=None)
    except (TypeError, ValueError):
        return True
    now = now or datetime.utcnow()
    backoff_seconds = min(60 * (2 ** min(attempts - 1, 10)), 86400)
    return now - last_dt >= timedelta(seconds=backoff_seconds)
