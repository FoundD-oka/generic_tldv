"""v0.10.5 Pack E.3.2 + Pack D.2 + H.4 + E.1-sibling sweeps.

Long-running idle-loop equivalent for meeting-api. Each sweep is a
periodic scan that catches state-machine rows that genuinely got
stuck — escapes from the canonical durable mechanisms (Pack J's
exit-callback in callbacks.py, Pack E.1's chunk-finalize outbox, etc).

Active responsibilities:
  - Pack E.3.2: stale-stopping sweep (postgres scan + force-finalize).
  - Pack H.4: aggregation retry for transient infra failures.
  - Pack E.1-sibling: unfinalized recording repair/finalize.
  - Pack D.2 (#266): durable container-stop outbox consumer
    (Redis Stream `meeting-api:container-stops` → runtime-api DELETE
    with retry + DLQ). The producer side is `_delayed_container_stop`
    in meetings.py, which now XADDs onto the stream instead of running
    an in-process timer.

Principle filter: every sweep is OBSERVABLE. Rows found = the canonical
mechanism failed somewhere; operators must see it. Loud warning logs
on each row + a per-iteration summary count. Pack M wires Prometheus
counter increments here when metrics infra ships.

Pattern mirrors webhook_retry_worker.py — same shape, different
responsibility. Spawned from main.py startup alongside the retry worker.
"""
from __future__ import annotations

import asyncio
import logging
import os
import time
import uuid
from datetime import datetime, timedelta
from typing import Any, Callable, Coroutine, Optional

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import attributes

from .media_types import is_lane_media_type
from .models import Meeting, MeetingSession
from .schemas import MeetingStatus, MeetingCompletionReason

logger = logging.getLogger("meeting_api.sweeps")

# v0.10.5 Pack E.3.2 — stale-stopping sweep config.
#
# Threshold is generous: the runtime-api exit callback (260421 Pack J)
# is the canonical durable mechanism for stopping → completed; legitimate
# stops complete in well under 90 s. A row stuck in 'stopping' for 5+ min
# means the canonical path genuinely failed — log loud, force-finalize.
STALE_STOPPING_THRESHOLD_SECONDS = 300  # 5 min
STALE_STOPPING_POLL_INTERVAL = 60  # check every 60 s
UNFINALIZED_RECORDINGS_MIN_AGE_SECONDS = 5
UNFINALIZED_RECORDINGS_LIMIT = 100

# ST-6: final-transcription 専用ワーカーループのポーリング間隔。
# 既定 60 秒は分離前の実効周期(start_sweeps の STALE_STOPPING_POLL_INTERVAL)と
# 同じ値で、新規必須 env なしに挙動を据え置く。
FINAL_TRANSCRIPTION_POLL_INTERVAL = int(
    os.getenv("FINAL_TRANSCRIPTION_POLL_INTERVAL_SECONDS", "60")
)

# v0.10.5 Pack K.5 (meeting-api side analog).
# Module-level state for /health probe / Pack M metrics.
sweep_iterations: int = 0
sweep_last_iteration_at: float = 0.0

# ST-6: 独立ワーカーの可観測性カウンタ(sweep_iterations とは別系統)。
final_transcription_worker_iterations: int = 0
final_transcription_worker_last_iteration_at: float = 0.0

_stop_event: Optional[asyncio.Event] = None

# ST-6: 新ワーカー専用の stop イベント。_stop_event と共有すると片方の
# 再代入・set が他方へ漏れるため、必ず別変数にする。
_ft_stop_event: Optional[asyncio.Event] = None


def _get_default_storage_client():
    """Reuse the recordings singleton so sweeps do not re-open storage clients."""
    from .recordings import get_storage_client

    return get_storage_client()


async def _sweep_stale_stopping(
    db_session_factory: Callable[[], AsyncSession],
) -> int:
    """One iteration of the stale-stopping sweep.

    Scans for rows where status='stopping' AND the time since the meeting
    last *progressed* (last status_transition.timestamp/at, fall back to
    created_at) exceeds STALE_STOPPING_THRESHOLD_SECONDS. Force-completes
    each with
    `completion_reason=STOPPED` + transition_reason='stale_stopping_sweep'
    so the source is visible in audit logs.

    #313 — pre-fix used `updated_at` as the staleness predicate, which is
    bumped by every webhook-retry. A meeting stuck in 'stopping' with
    active webhook retries kept looking fresh and the sweep never fired.
    Now we read the immutable transition timestamps from
    `data.status_transition` (append-only history), which reflects actual
    progress; webhook retries do not append to that list.

    Returns the number of rows swept. Operators reading logs see:
      WARNING [sweep] meeting <id> stuck stopping for X s — finalizing
    Each row found indicates the canonical exit-callback path failed.

    Idempotent: force-completing an already-completed meeting is a no-op
    (status is already terminal).
    """
    from datetime import datetime, timedelta
    from .meetings import update_meeting_status, publish_meeting_status_change, get_redis

    threshold = datetime.utcnow() - timedelta(seconds=STALE_STOPPING_THRESHOLD_SECONDS)
    swept = 0

    async with db_session_factory() as db:
        # SQL pre-filter: status='stopping' AND created_at < threshold.
        # created_at is immutable so it's safe; updated_at is poisoned by
        # webhook retries (#313) and other JSONB writes, so it cannot prove
        # lifecycle progress. Post-filter by status_transition below.
        stmt = (
            select(Meeting)
            .where(Meeting.status == MeetingStatus.STOPPING.value)
            .where(Meeting.created_at < threshold)
            .limit(200)  # candidate cap — we post-filter in Python
        )
        candidates = (await db.execute(stmt)).scalars().all()

        # Post-filter: compute the actual last-progress timestamp from
        # data.status_transition (append-only). Falls back to created_at
        # for rows missing the JSONB history (legacy data).
        rows = []
        for meeting in candidates:
            data = (meeting.data or {}) if isinstance(meeting.data, dict) else {}
            transitions = data.get("status_transition") or []
            last_progress_at = meeting.created_at
            for transition in transitions:
                if not isinstance(transition, dict):
                    continue
                # Pack 4 writes 'timestamp'; pre-pack-4 history wrote 'at'.
                at_str = transition.get("timestamp") or transition.get("at")
                if not at_str:
                    continue
                try:
                    at_dt = datetime.fromisoformat(at_str.replace("Z", "+00:00"))
                    # Strip tzinfo to compare with naive utcnow()-derived threshold.
                    if at_dt.tzinfo is not None:
                        at_dt = at_dt.replace(tzinfo=None)
                except (TypeError, ValueError, AttributeError):
                    continue
                if at_dt > last_progress_at:
                    last_progress_at = at_dt
            if last_progress_at < threshold:
                rows.append((meeting, last_progress_at))
            if len(rows) >= 50:  # bound work per iteration
                break

        for meeting, last_progress_at in rows:
            stuck_for = (datetime.utcnow() - last_progress_at).total_seconds()
            logger.warning(
                f"[sweep] meeting {meeting.id} stuck stopping for {stuck_for:.0f}s — "
                f"finalizing via stale-stopping sweep "
                f"(canonical exit-callback path appears to have failed)"
            )
            try:
                # Use Pack J's classifier to route correctly — even though
                # we're forcing the finalize, the classifier's principle
                # (positive proof of success vs default-to-failed) still
                # applies. If the meeting genuinely had no segments, this
                # routes to STOPPED_WITH_NO_AUDIO; if it ran clean, STOPPED.
                from .callbacks import _classify_stopped_exit
                target_status, classified_reason = await _classify_stopped_exit(
                    meeting, db, MeetingCompletionReason.STOPPED
                )
                success = await update_meeting_status(
                    meeting,
                    target_status,
                    db,
                    completion_reason=classified_reason,
                    transition_reason="stale_stopping_sweep",
                    transition_metadata={
                        "sweep_source": "Pack E.3.2",
                        "stuck_for_seconds": int(stuck_for),
                        "pack_j_classification": classified_reason.value,
                    },
                )
                if success:
                    swept += 1
                    # Notify dashboard via WS pubsub
                    redis_client = get_redis()
                    if redis_client:
                        await publish_meeting_status_change(
                            meeting.id,
                            target_status.value,
                            redis_client,
                            meeting.platform,
                            meeting.platform_specific_id,
                            meeting.user_id,
                        )
            except Exception as e:
                logger.error(
                    f"[sweep] failed to finalize stuck meeting {meeting.id}: {e}",
                    exc_info=True,
                )

    return swept


async def _sweep_aggregation_retry(
    db_session_factory: Callable[[], AsyncSession],
) -> int:
    """v0.10.5 Pack H.4 — retry meetings stuck on transient-infra aggregation failure.

    Scans `data->>'aggregation_failure_class' = 'transient_infra'` AND
    `data->>'aggregation_last_retry_at'` older than the next-attempt
    backoff window. For each, re-attempts aggregate_transcription. On
    success: clears failure_class. On 24-attempt budget exhaustion
    (~7 days at exponential backoff): flips to 'permanent_infra' +
    fires critical alert (Pack M wires the actual Prometheus counter
    when metrics infra ships).

    Returns count of rows successfully retried this iteration.
    """
    from datetime import datetime, timedelta
    from .models import Meeting

    BUDGET_ATTEMPTS = 24  # 7 days at exponential backoff
    swept = 0

    # Backoff schedule: 1m, 5m, 15m, 30m, 1h, 2h, 4h, 8h, 16h, 24h × N
    # Keep simple — use retry_count to determine next-eligible time.
    def _eligible_for_retry(retry_count: int, last_retry_at_str: str) -> bool:
        try:
            last_retry = datetime.fromisoformat(last_retry_at_str)
        except (ValueError, TypeError):
            return True
        # Backoff: 60s base, 2× per attempt, capped at 24h
        backoff_s = min(60 * (2 ** min(retry_count, 10)), 86400)
        return datetime.utcnow() - last_retry > timedelta(seconds=backoff_s)

    async with db_session_factory() as db:
        from sqlalchemy import text
        # Use JSONB query — meetings.data->>'aggregation_failure_class' = 'transient_infra'
        stmt = text("""
            SELECT id FROM meetings
            WHERE data->>'aggregation_failure_class' = :cls
            ORDER BY (data->>'aggregation_last_retry_at')::timestamp NULLS FIRST
            LIMIT 50
        """)
        rows = (await db.execute(stmt, {"cls": "transient_infra"})).fetchall()

        if not rows:
            return 0

        from .post_meeting import (
            aggregate_transcription,
            set_aggregation_failure_class,
            AggregationFailureClass,
        )

        for row in rows:
            meeting_id = row[0]
            meeting = await db.get(Meeting, meeting_id)
            if not meeting:
                continue
            data = meeting.data or {}
            retry_count = data.get("aggregation_retry_count") or 0
            last_retry = data.get("aggregation_last_retry_at") or ""

            # Budget exhausted — flip to permanent + emit critical event
            if retry_count >= BUDGET_ATTEMPTS:
                logger.error(
                    f"[sweep] Pack H.4: meeting {meeting_id} exhausted aggregation "
                    f"retry budget after {retry_count} attempts — flipping to "
                    f"'permanent_infra' + critical alert"
                )
                set_aggregation_failure_class(
                    meeting, AggregationFailureClass.PERMANENT_INFRA
                )
                await db.commit()
                # TODO: emit meeting.aggregation_failed_permanent webhook event
                # (Pack H.3 wire-up — webhook_delivery infrastructure exists;
                # event dispatch lands in next commit)
                continue

            # Within budget — check eligibility
            if not _eligible_for_retry(retry_count, last_retry):
                continue

            try:
                ok = await aggregate_transcription(meeting, db)
                if ok:
                    logger.info(
                        f"[sweep] Pack H.4: meeting {meeting_id} aggregation "
                        f"retry {retry_count + 1} succeeded"
                    )
                    swept += 1
                else:
                    # Still transient — set_aggregation_failure_class inside
                    # aggregate_transcription already incremented retry_count.
                    logger.debug(
                        f"[sweep] Pack H.4: meeting {meeting_id} aggregation "
                        f"retry {retry_count + 1} still transient"
                    )
            except Exception as e:
                logger.error(
                    f"[sweep] Pack H.4 aggregation retry failed for {meeting_id}: "
                    f"{type(e).__name__}: {e!r}",
                    exc_info=True,
                )

    return swept


async def _sweep_container_stops() -> dict:
    """v0.10.5 Pack D.2 (#266) — durable container-stop outbox consumer.

    One iteration of the consumer for the
    `meeting-api:container-stops` Redis Stream. Producer side is
    `_delayed_container_stop` in meetings.py. The consumer reads all
    entries due-now (fire_at <= now), invokes `_stop_via_runtime_api`
    (idempotent — runtime-api 200 no-op for already-stopped), and
    handles retry / DLQ on failure.

    Returns the consumer's per-iteration summary dict (succeeded /
    retried / dlq / deferred), or {} on Redis unavailability.

    Why here, not in a dedicated worker: the per-iteration sweep cadence
    (60 s) is sufficient for the BOT_STOP_DELAY_SECONDS=90 window, and
    co-locating with the other sweeps keeps the operational surface
    small (one supervisor, one task). Same shape as Pack H.4's
    aggregation-retry sweep above.
    """
    from .meetings import get_redis, _stop_via_runtime_api
    from .container_stop_outbox import consume_pending_stops

    redis_client = get_redis()
    if redis_client is None:
        return {}

    return await consume_pending_stops(redis_client, _stop_via_runtime_api)


def _new_recording_numeric_id() -> int:
    return int(uuid.uuid4().int % 900000000000 + 100000000000)


def _parse_recording_chunk_key(user_id: int, session_uid: str, key: str) -> Optional[tuple[int, str, str]]:
    """Return (recording_id, media_type, media_format) for a canonical chunk key."""
    parts = key.split("/")
    if len(parts) < 6:
        return None
    if parts[0] != "recordings" or parts[1] != str(user_id) or parts[3] != session_uid:
        return None
    media_type = parts[4]
    filename = parts[-1]
    if media_type not in {"audio", "video"} and not is_lane_media_type(media_type):
        return None
    if filename.startswith("master."):
        return None
    if "." not in filename:
        return None
    try:
        recording_id = int(parts[2])
    except (TypeError, ValueError):
        return None
    return recording_id, media_type, filename.rsplit(".", 1)[-1].lower()


def _recording_has_playback_url(rec: dict) -> bool:
    playback_url = rec.get("playback_url") if isinstance(rec, dict) else None
    if not isinstance(playback_url, dict):
        return False
    return bool(playback_url.get("audio") or playback_url.get("video"))


def _recording_has_unfinalized_lane(rec: dict) -> bool:
    """Lane masters never produce a playback_url, so a recording can look
    "done" (audio playback_url present) while its lanes are still raw
    chunks. The unfinalized sweep must keep such recordings in scope
    (issue #25)."""
    if not isinstance(rec, dict):
        return False
    for mf in rec.get("media_files") or []:
        if not isinstance(mf, dict) or not is_lane_media_type(mf.get("type")):
            continue
        if mf.get("finalized_by") != "recording_finalizer.master":
            return True
    return False


async def recover_recordings_jsonb_from_storage(
    meeting,
    db: AsyncSession,
) -> bool:
    """Inline counterpart to the sweep's "recover JSONB from chunks" path.

    Used when recording_finalizer is invoked but meeting.data.recordings is
    empty even though chunks have already been written to storage. This
    happens when the bot's exit callback fires before the chunk-write
    handler has populated meeting.data — a race that previously waited
    for the sweep (up to UNFINALIZED_RECORDINGS_MIN_AGE_SECONDS + sweep
    interval, ~90-180s) to recover.

    Returns True if at least one recording was seeded.
    """
    data = dict(meeting.data or {}) if isinstance(meeting.data, dict) else {}
    if data.get("recording_enabled") is False:
        return False

    meeting_id = meeting.id
    user_id = meeting.user_id

    sessions = (await db.execute(
        select(MeetingSession).where(MeetingSession.meeting_id == meeting_id)
    )).scalars().all()
    if not sessions:
        return False
    session_snapshots = [(s.session_uid, s.session_start_time) for s in sessions]

    storage = None
    now = datetime.utcnow().isoformat()
    recordings = list(data.get("recordings") or [])
    existing_sessions = {
        rec.get("session_uid")
        for rec in recordings
        if isinstance(rec, dict) and rec.get("session_uid")
    }

    # Close the read transaction before the storage listing below: Postgres
    # disconnects idle-in-transaction sessions and the listing is unbounded
    # in time. Only snapshots may be used until the write phase re-reads.
    await db.rollback()

    # The listing covers every recording of the user (recording_id precedes
    # session_uid in the key), so it can take minutes on a large bucket.
    # Run it off the event loop and only once per meeting, as the sweep does.
    recovered: list = []
    keys = None
    listed = False
    prefix = f"recordings/{user_id}/"
    for session_uid, session_start_time in session_snapshots:
        if session_uid in existing_sessions:
            continue
        if not listed:
            listed = True
            try:
                if storage is None:
                    storage = await asyncio.to_thread(_get_default_storage_client)
                keys = await asyncio.to_thread(storage.list_objects_bounded, prefix)
            except Exception as e:
                logger.warning(
                    "[finalizer-recovery] storage list failed meeting_id=%s prefix=%s error=%s",
                    meeting_id, prefix, str(e)[:200],
                )
        if keys is None:
            continue

        grouped: dict = {}
        for key in keys:
            parsed = _parse_recording_chunk_key(user_id, session_uid, key)
            if parsed is None:
                continue
            grouped.setdefault(parsed, []).append(key)
        if not grouped:
            continue

        media_files = []
        recording_id = None
        for (rec_id, media_type, media_format), chunk_keys in sorted(grouped.items()):
            chunk_keys = sorted(chunk_keys)
            recording_id = recording_id or rec_id
            if is_lane_media_type(media_type):
                # BUG-014 — lane_id/lane_label/lane_id_source only ever lived
                # in upload metadata, never in the storage key, so a
                # storage-only recovery cannot reconstruct the `lane` object.
                # The solo-lane auto-confirm silently degrades to no name;
                # log it so operators can see identity was lost, not just
                # infer it from a missing lane_label.
                logger.warning(
                    "[finalizer-recovery] lane identity metadata lost for recovered "
                    "entry meeting_id=%s media_type=%s — recovered from storage keys "
                    "alone, no lane_label available (issue #25 BUG-014)",
                    meeting_id, media_type,
                )
            media_files.append({
                "id": _new_recording_numeric_id(),
                "type": media_type,
                "format": media_format,
                "storage_path": chunk_keys[-1],
                "storage_backend": os.environ.get("STORAGE_BACKEND", "minio"),
                "file_size_bytes": None,
                "last_chunk_size_bytes": None,
                "chunk_count": len(chunk_keys),
                "duration_seconds": None,
                "chunk_seq": len(chunk_keys) - 1,
                "first_chunk_at": getattr(session_start_time, "isoformat", lambda: now)(),
                "metadata": {},
                "created_at": now,
                "is_final": False,
                "finalized_at": None,
                "finalized_by": None,
            })
        if recording_id is None or not media_files:
            continue
        recovered.append({
            "id": recording_id,
            "meeting_id": meeting_id,
            "user_id": user_id,
            "session_uid": session_uid,
            "source": "bot",
            "status": "completed",
            "created_at": now,
            "completed_at": now,
            "media_files": media_files,
        })
        existing_sessions.add(session_uid)
        logger.info(
            "[finalizer-recovery] recovered JSONB metadata meeting_id=%s recording_id=%s session_uid=%s media_files=%s",
            meeting_id, recording_id, session_uid, len(media_files),
        )

    if not recovered:
        return False

    # Write phase: re-lock, re-read, merge by session_uid.
    await db.refresh(meeting, with_for_update=True)
    current = dict(meeting.data or {}) if isinstance(meeting.data, dict) else {}
    current_recordings = list(current.get("recordings") or [])
    already_present = {
        rec.get("session_uid")
        for rec in current_recordings
        if isinstance(rec, dict) and rec.get("session_uid")
    }
    to_add = [rec for rec in recovered if rec["session_uid"] not in already_present]
    if not to_add:
        await db.rollback()
        return False

    current_recordings.extend(to_add)
    current["recordings"] = current_recordings
    meeting.data = current
    attributes.flag_modified(meeting, "data")
    await db.commit()

    return True


# Jobs that outlived the sweep that found them (see _run_without_blocking).
_long_jobs: set[asyncio.Task] = set()
FINALIZE_WAIT_SECONDS = 60
# Longer than any single transcription request, so only recordings sent in parts go on
# in the background.
FINAL_TRANSCRIPTION_WAIT_SECONDS = 1800
# A plain upload takes a few seconds. Kabosu's minutes take up to half an hour per meeting.
DRIVE_EXPORT_WAIT_SECONDS = 5


async def _run_without_blocking(job: Coroutine[Any, Any, bool], *, wait_seconds: float, name: str) -> bool:
    """Run a job; if it takes longer than `wait_seconds`, let it finish in the background.

    A day-long recording takes up to an hour to assemble and hours to transcribe. The
    sweep that found it also serves every other meeting. The job handles its own
    errors. Returns its result, or False while it is still running. A job of the same
    name is never started twice, also when Redis is down and its lock fails open.
    """
    if any(running.get_name() == name for running in _long_jobs):
        job.close()
        return False
    task = asyncio.create_task(job, name=name)
    _long_jobs.add(task)
    task.add_done_callback(_long_jobs.discard)
    done, _ = await asyncio.wait({task}, timeout=wait_seconds)
    if not done:
        logger.info("[sweep] %s continues in the background", name)
        return False
    return task.result()


async def _finalize_recording_job(
    db_session_factory: Callable[[], AsyncSession], meeting_id: int,
) -> bool:
    from .recording_finalizer import finalize_recording_master, master_finalize_lock

    try:
        async with master_finalize_lock(meeting_id) as acquired:
            if not acquired:
                return False  # the exit callback's job is on it
            async with db_session_factory() as db:
                await finalize_recording_master(meeting_id, db)
        logger.warning("[sweep] unfinalized-recordings finalized meeting_id=%s", meeting_id)
        return True
    except Exception as e:
        logger.error(
            "[sweep] unfinalized-recordings finalize failed meeting_id=%s: %s",
            meeting_id, str(e)[:200], exc_info=True,
        )
        return False


async def _sweep_unfinalized_recordings(
    db_session_factory: Callable[[], AsyncSession],
) -> int:
    """Repair terminal meetings whose durable chunks never became playback_url.

    Canonical path: bot exit callback calls recording_finalizer before terminal
    status. This sweep is the local OSS safety net for escaped states:
      * meeting is terminal and recording was requested;
      * JSONB recording exists but lacks playback_url; or
      * chunks exist in storage for a MeetingSession but meeting.data.recordings
        was lost by a stale JSONB writer.

    The sweep is idempotent. It only seeds enough JSONB metadata for
    recording_finalizer to own the master path/playback_url write.
    """
    from datetime import datetime, timedelta
    from .video_mux import needs_video_audio_mux

    cutoff = datetime.utcnow() - timedelta(seconds=UNFINALIZED_RECORDINGS_MIN_AGE_SECONDS)
    swept = 0
    storage = None
    # One snapshot per user per sweep, including empty/failed listings. A new
    # sweep retries failures and sees chunks that arrived after this snapshot.
    keys_by_prefix: dict[str, Optional[list[str]]] = {}

    async with db_session_factory() as db:
        id_rows = (await db.execute(
            select(Meeting.id)
            .where(Meeting.status.in_([MeetingStatus.COMPLETED.value, MeetingStatus.FAILED.value]))
            .where(Meeting.created_at < cutoff)
            .order_by(Meeting.id.desc())
            .limit(UNFINALIZED_RECORDINGS_LIMIT)
        )).fetchall()

        for row in id_rows:
            meeting_id = row[0]
            # --- phase 1: claim/read transaction -------------------------
            # Read everything the storage phase needs, then end the
            # transaction. Postgres kills idle-in-transaction sessions after
            # 60s, and the storage listing below can take longer than that;
            # holding the row lock across that I/O is what made the sweep
            # die mid-run.
            meeting = (await db.execute(
                select(Meeting)
                .where(Meeting.id == meeting_id)
                .with_for_update(skip_locked=True)
                .execution_options(populate_existing=True)
            )).scalar_one_or_none()
            if meeting is None:
                await db.rollback()
                continue

            data = dict(meeting.data or {}) if isinstance(meeting.data, dict) else {}
            if data.get("recording_enabled") is False:
                await db.rollback()
                continue

            user_id = meeting.user_id
            recordings = list(data.get("recordings") or [])
            has_unfinalized_jsonb = any(
                isinstance(rec, dict)
                and rec.get("status") != "failed"
                and rec.get("media_files")
                and (
                    not _recording_has_playback_url(rec)
                    or _recording_has_unfinalized_lane(rec)
                    or needs_video_audio_mux(rec)
                )
                for rec in recordings
            )

            sessions = (await db.execute(
                select(MeetingSession).where(MeetingSession.meeting_id == meeting_id)
            )).scalars().all()
            session_snapshots = [
                (s.session_uid, s.session_start_time) for s in sessions
            ]

            existing_sessions = {
                rec.get("session_uid")
                for rec in recordings
                if isinstance(rec, dict) and rec.get("session_uid")
            }

            # Release the row lock and close the transaction before any I/O.
            # Only snapshots (plain values) may be used from here on — ORM
            # attributes are expired by the rollback.
            await db.rollback()

            # --- phase 2: storage I/O, no transaction held ---------------
            recovered: list = []
            for session_uid, session_start_time in session_snapshots:
                if session_uid in existing_sessions:
                    continue

                prefix = f"recordings/{user_id}/"
                if prefix not in keys_by_prefix:
                    try:
                        if storage is None:
                            storage = await asyncio.to_thread(_get_default_storage_client)
                        keys_by_prefix[prefix] = await asyncio.to_thread(
                            storage.list_objects_bounded, prefix,
                        )
                    except Exception as e:
                        keys_by_prefix[prefix] = None
                        logger.warning(
                            "[sweep] unfinalized-recordings storage list failed "
                            "meeting_id=%s prefix=%s error=%s",
                            meeting_id, prefix, str(e)[:200],
                        )
                keys = keys_by_prefix[prefix]
                if keys is None:
                    continue

                grouped: dict = {}
                for key in keys:
                    parsed = _parse_recording_chunk_key(user_id, session_uid, key)
                    if parsed is None:
                        continue
                    grouped.setdefault(parsed, []).append(key)

                if not grouped:
                    continue

                now = datetime.utcnow().isoformat()
                media_files = []
                recording_id = None
                for (rec_id, media_type, media_format), chunk_keys in sorted(grouped.items()):
                    chunk_keys = sorted(chunk_keys)
                    recording_id = recording_id or rec_id
                    if is_lane_media_type(media_type):
                        # BUG-014 — see recover_recordings_jsonb_from_storage: this
                        # sweep rebuilds from storage keys alone, so lane_label/
                        # lane_id/lane_id_source can never be recovered here.
                        logger.warning(
                            "[sweep] unfinalized-recordings lane identity metadata lost "
                            "for recovered entry meeting_id=%s media_type=%s — recovered "
                            "from storage keys alone, no lane_label available "
                            "(issue #25 BUG-014)",
                            meeting_id, media_type,
                        )
                    media_files.append({
                        "id": _new_recording_numeric_id(),
                        "type": media_type,
                        "format": media_format,
                        "storage_path": chunk_keys[-1],
                        "storage_backend": os.environ.get("STORAGE_BACKEND", "minio"),
                        "file_size_bytes": None,
                        "last_chunk_size_bytes": None,
                        "chunk_count": len(chunk_keys),
                        "duration_seconds": None,
                        "chunk_seq": len(chunk_keys) - 1,
                        "first_chunk_at": getattr(session_start_time, "isoformat", lambda: now)(),
                        "metadata": {},
                        "created_at": now,
                        "is_final": False,
                        "finalized_at": None,
                        "finalized_by": None,
                    })

                if recording_id is None or not media_files:
                    continue

                recovered.append({
                    "id": recording_id,
                    "meeting_id": meeting_id,
                    "user_id": user_id,
                    "session_uid": session_uid,
                    "source": "bot",
                    "status": "completed",
                    "created_at": now,
                    "completed_at": now,
                    "media_files": media_files,
                })
                existing_sessions.add(session_uid)
                logger.warning(
                    "[sweep] unfinalized-recordings recovered JSONB metadata "
                    "meeting_id=%s recording_id=%s session_uid=%s media_files=%s",
                    meeting_id, recording_id, session_uid, len(media_files),
                )

            # --- phase 3: write transaction ------------------------------
            # Re-lock and re-read, then merge by session_uid so a writer that
            # landed during the I/O phase is not clobbered.
            changed = False
            if recovered:
                await db.refresh(meeting, with_for_update=True)
                current = dict(meeting.data or {}) if isinstance(meeting.data, dict) else {}
                current_recordings = list(current.get("recordings") or [])
                already_present = {
                    rec.get("session_uid")
                    for rec in current_recordings
                    if isinstance(rec, dict) and rec.get("session_uid")
                }
                to_add = [rec for rec in recovered if rec["session_uid"] not in already_present]
                if to_add:
                    current_recordings.extend(to_add)
                    current["recordings"] = current_recordings
                    meeting.data = current
                    attributes.flag_modified(meeting, "data")
                    await db.commit()
                    changed = True
                else:
                    await db.rollback()

            if changed or has_unfinalized_jsonb:
                if await _run_without_blocking(
                    _finalize_recording_job(db_session_factory, meeting_id),
                    wait_seconds=FINALIZE_WAIT_SECONDS,
                    name=f"finalize-recording-{meeting_id}",
                ):
                    swept += 1

    return swept


async def _final_transcription_job(
    db_session_factory: Callable[[], AsyncSession], meeting_id: int,
) -> bool:
    from fastapi import HTTPException
    from .final_transcription import run_deferred_transcription

    try:
        async with db_session_factory() as db:
            result = await run_deferred_transcription(
                meeting_id,
                db,
                mode="replace",
                triggered_by="final_transcription_sweep",
            )
        if result.segment_count == 0 and result.replaced_realtime_count == 0:
            logger.info(
                "[sweep] final-transcription skipped meeting_id=%s reason=no_speaker_events",
                meeting_id,
            )
        else:
            logger.info(
                "[sweep] final-transcription succeeded meeting_id=%s",
                meeting_id,
            )
        return True
    except HTTPException as exc:
        if exc.status_code == 404:
            logger.debug(
                "[sweep] final-transcription waiting for master meeting_id=%s detail=%s",
                meeting_id,
                exc.detail,
            )
        elif exc.status_code in {500, 502, 503, 504}:
            logger.warning(
                "[sweep] final-transcription retryable failure meeting_id=%s status=%s detail=%s",
                meeting_id,
                exc.status_code,
                exc.detail,
            )
        else:
            logger.error(
                "[sweep] final-transcription terminal failure meeting_id=%s status=%s detail=%s",
                meeting_id,
                exc.status_code,
                exc.detail,
            )
    except Exception as exc:
        logger.error(
            "[sweep] final-transcription unexpected failure meeting_id=%s: %s",
            meeting_id,
            str(exc)[:200],
            exc_info=True,
        )
    return False


async def _sweep_final_transcription_jobs(
    db_session_factory: Callable[[], AsyncSession],
) -> int:
    """Process queued final transcription jobs.

    Post-meeting completion only writes `meeting.data.final_transcription`.
    This sweep does the heavy work after recording master finalization has had
    a chance to complete.
    """
    from sqlalchemy import text
    from .final_transcription import (
        FINAL_TRANSCRIPTION_MAX_ATTEMPTS,
        FINAL_TRANSCRIPTION_SWEEP_LIMIT,
        _set_final_transcription_state,
        final_transcription_retry_eligible,
    )

    swept = 0
    async with db_session_factory() as db:
        rows = (await db.execute(text("""
            SELECT id FROM meetings
            WHERE status IN (:completed, :failed)
              AND COALESCE(data->>'transcribe_enabled', 'true') <> 'false'
              AND COALESCE(data->>'recording_enabled', 'true') <> 'false'
              AND (
                data #>> '{final_transcription,status}' = 'queued'
                OR (
                  data #>> '{final_transcription,status}' = 'failed'
                  AND COALESCE(data #>> '{final_transcription,retryable}', 'false') = 'true'
                )
                OR data #>> '{final_transcription,status}' = 'running'
              )
            ORDER BY
              CASE WHEN data #>> '{final_transcription,status}' = 'running' THEN 1 ELSE 0 END,
              id DESC
            LIMIT :limit
        """), {
            "completed": MeetingStatus.COMPLETED.value,
            "failed": MeetingStatus.FAILED.value,
            "limit": FINAL_TRANSCRIPTION_SWEEP_LIMIT,
        })).fetchall()

        for row in rows:
            meeting_id = row[0]
            meeting = (await db.execute(
                select(Meeting)
                .where(Meeting.id == meeting_id)
                .with_for_update(skip_locked=True)
                .execution_options(populate_existing=True)
            )).scalars().first()
            if meeting is None:
                continue

            data = dict(meeting.data or {}) if isinstance(meeting.data, dict) else {}
            job = dict(data.get("final_transcription") or {})
            status = job.get("status")
            if status in {"succeeded", "unknown_manual_reconcile"}:
                continue
            if status == "running":
                lease_raw = job.get("lease_expires_at")
                try:
                    lease = datetime.fromisoformat(str(lease_raw).replace("Z", "+00:00")).replace(tzinfo=None)
                except (TypeError, ValueError):
                    lease = datetime.min
                if lease > datetime.utcnow():
                    continue
                if (
                    job.get("provider") == "gemini"
                    and job.get("provider_started_at")
                    and not job.get("resumable")
                ):
                    _set_final_transcription_state(
                        meeting,
                        status="unknown_manual_reconcile",
                        retryable=False,
                        error_code="unknown_manual_reconcile",
                        last_error="stale Gemini run may have reached provider; automatic retry disabled",
                        updated_at=datetime.utcnow().isoformat(),
                    )
                    await db.commit()
                    continue
                _set_final_transcription_state(
                    meeting,
                    status="queued",
                    run_id=None,
                    lease_expires_at=None,
                    provider_started_at=None,
                    heartbeat_at=None,
                    started_at=None,
                    retryable=True,
                    updated_at=datetime.utcnow().isoformat(),
                )
                await db.commit()
            if status == "failed" and not job.get("retryable"):
                continue
            if not final_transcription_retry_eligible(job):
                continue
            attempts = int(job.get("attempts") or 0)
            if attempts >= FINAL_TRANSCRIPTION_MAX_ATTEMPTS:
                _set_final_transcription_state(
                    meeting,
                    status="failed",
                    retryable=False,
                    last_error="final transcription retry budget exhausted",
                    failed_at=datetime.utcnow().isoformat(),
                    updated_at=datetime.utcnow().isoformat(),
                )
                await db.commit()
                logger.error(
                    "[sweep] final-transcription meeting_id=%s exhausted retry budget attempts=%s",
                    meeting_id,
                    attempts,
                )
                continue

            # The job locks the row in its own session.
            await db.rollback()
            if await _run_without_blocking(
                _final_transcription_job(db_session_factory, meeting_id),
                wait_seconds=FINAL_TRANSCRIPTION_WAIT_SECONDS,
                name=f"final-transcription-{meeting_id}",
            ):
                swept += 1

    return swept


async def _sweep_drive_export_jobs(
    db_session_factory: Callable[[], AsyncSession],
) -> int:
    """Process calendar jobs and newly queued title-based delivery jobs."""
    from sqlalchemy import text
    from .meeting_minutes import final_package_enabled
    from .drive_export import (
        DRIVE_EXPORT_MAX_ATTEMPTS,
        DRIVE_EXPORT_SWEEP_LIMIT,
        DriveExportError,
        _set_drive_export_state,
        drive_export_is_stale,
        drive_export_retry_eligible,
        run_drive_export,
    )

    swept = 0
    async with db_session_factory() as db:
        rows = (await db.execute(text("""
            SELECT id FROM meetings
            WHERE status IN (:completed, :failed)
              AND (
                data #>> '{calendar_event,source}' = 'google_calendar'
                OR (
                  :title_delivery_enabled
                  AND data #>> '{drive_export,title_delivery_enabled}' = 'true'
                )
              )
              AND (
                data #>> '{drive_export,status}' IN ('queued', 'running')
                OR (
                  data #>> '{drive_export,status}' = 'failed'
                  AND COALESCE(data #>> '{drive_export,retryable}', 'false') = 'true'
                )
              )
            ORDER BY id DESC
            LIMIT :limit
        """), {
            "completed": MeetingStatus.COMPLETED.value,
            "failed": MeetingStatus.FAILED.value,
            "limit": DRIVE_EXPORT_SWEEP_LIMIT,
            "title_delivery_enabled": final_package_enabled(),
        })).fetchall()

        for row in rows:
            meeting_id = row[0]
            meeting = (await db.execute(
                select(Meeting)
                .where(Meeting.id == meeting_id)
                .with_for_update(skip_locked=True)
                .execution_options(populate_existing=True)
            )).scalars().first()
            if meeting is None:
                continue

            data = dict(meeting.data or {}) if isinstance(meeting.data, dict) else {}
            job = dict(data.get("drive_export") or {})
            status = job.get("status")
            if status == "done":
                continue
            if status == "running" and not drive_export_is_stale(job):
                continue
            if status == "failed" and not job.get("retryable"):
                continue
            if not drive_export_retry_eligible(job):
                continue
            attempts = int(job.get("attempts") or 0)
            if attempts >= DRIVE_EXPORT_MAX_ATTEMPTS:
                _set_drive_export_state(
                    meeting,
                    status="failed",
                    retryable=False,
                    last_error="Drive export retry budget exhausted",
                    failed_at=datetime.utcnow().isoformat(),
                    updated_at=datetime.utcnow().isoformat(),
                )
                await db.commit()
                logger.error(
                    "[sweep] drive-export meeting_id=%s exhausted retry budget attempts=%s",
                    meeting_id,
                    attempts,
                )
                continue

            try:
                await run_drive_export(meeting_id, db)
                swept += 1
                logger.info("[sweep] drive-export succeeded meeting_id=%s", meeting_id)
            except DriveExportError as exc:
                logger.warning(
                    "[sweep] drive-export failure meeting_id=%s retryable=%s detail=%s",
                    meeting_id,
                    exc.retryable,
                    str(exc)[:200],
                )
            except Exception as exc:
                logger.error(
                    "[sweep] drive-export unexpected failure meeting_id=%s: %s",
                    meeting_id,
                    str(exc)[:200],
                    exc_info=True,
                )

    return swept


async def _drive_export_job(db_session_factory: Callable[[], AsyncSession]) -> bool:
    try:
        exported = await _sweep_drive_export_jobs(db_session_factory)
    except Exception as e:
        logger.error("[sweeps] drive-export error: %s", e, exc_info=True)
        return False
    if exported > 0:
        logger.info("[sweeps] exported %s transcript(s) to Drive", exported)
    return exported > 0


# Issue #27 Phase 4 / PII policy §3 — voiceprint retention runs ~daily, not
# every 60s poll interval; a module-level guard timestamp is the cheapest
# way to add a day-cadence sub-schedule inside the existing sweep loop
# without a separate asyncio task (plan §5: "daily-ish...internal day-guard").
VOICEPRINT_RETENTION_SWEEP_INTERVAL_SECONDS = 86400
_voiceprint_retention_last_run: Optional[datetime] = None


async def _sweep_voiceprint_retention(
    db_session_factory: Callable[[], AsyncSession],
) -> int:
    """Issue #27 Phase 4 / PII policy §3 — delete voiceprints whose
    COALESCE(last_matched_at, created_at) is older than
    VOICEPRINT_RETENTION_MONTHS (default 24), recording an audit `delete`
    event (detail.reason="retention") per row. Cascades do NOT apply here —
    this deletes the Voiceprint row directly, leaving its SpeakerProfile
    and any other voiceprints for that profile untouched, since a dormant
    embedding expiring is not the same as the human deleting their profile.

    Day-guarded so the 60s-cadence sweep loop doesn't re-scan every
    iteration; returns 0 without querying when called before the next
    day-boundary is due.
    """
    global _voiceprint_retention_last_run
    from sqlalchemy import func as sa_func
    from .models import Voiceprint, VoiceprintAuditLog
    from .voiceprint_matching import VOICEPRINT_RETENTION_MONTHS

    now = datetime.utcnow()
    if (
        _voiceprint_retention_last_run is not None
        and (now - _voiceprint_retention_last_run).total_seconds()
        < VOICEPRINT_RETENTION_SWEEP_INTERVAL_SECONDS
    ):
        return 0

    # Calendar months approximated as 30d — acceptable for a 24-month-scale
    # retention window; a few days of slop either way is not meaningful here.
    cutoff = now - timedelta(days=30 * VOICEPRINT_RETENTION_MONTHS)
    swept = 0

    async with db_session_factory() as db:
        rows = (await db.execute(
            select(Voiceprint).where(
                sa_func.coalesce(Voiceprint.last_matched_at, Voiceprint.created_at) < cutoff
            )
        )).scalars().all()

        for vp in rows:
            logger.info(
                "[sweep] voiceprint-retention deleting voiceprint_id=%s "
                "profile_id=%s user_id=%s (>%s months unused)",
                vp.id, vp.profile_id, vp.user_id, VOICEPRINT_RETENTION_MONTHS,
            )
            db.add(VoiceprintAuditLog(
                user_id=vp.user_id,
                event="delete",
                subject_profile_id=vp.profile_id,
                detail={"reason": "retention", "voiceprint_id": vp.id},
            ))
            await db.delete(vp)
            swept += 1

        if swept:
            await db.commit()

    # BUG-005: stamp the day-guard only AFTER the sweep body has fully
    # completed without raising — attempt vs success. Stamping before the
    # fallible DB work (as this used to) would disable the 24-month PII
    # retention sweep for a full day on any transient failure, since
    # start_sweeps' caller only logs exceptions and never resets this
    # guard; that repeats indefinitely if the failure persists. Leaving
    # `_voiceprint_retention_last_run` untouched on failure lets the very
    # next 60s-cadence sweep loop iteration retry instead.
    _voiceprint_retention_last_run = now

    return swept


def _sweeps_enabled() -> bool:
    raw = os.environ.get("MEETING_API_SWEEPS_ENABLED", "true")
    return raw.strip().lower() not in {"0", "false", "no", "off"}


async def start_sweeps(
    db_session_factory: Callable[[], AsyncSession],
) -> None:
    """Run sweeps in a periodic loop. Call via asyncio.create_task().

    Currently runs:
      - Pack E.3.2: stale-stopping sweep
      - Pack H.4: aggregation_failure_class='transient_infra' retry
      - Pack D.2: container-stop outbox consumer (durable retry + DLQ)
      - Pack E.1-sibling: unfinalized recordings repair/finalize
      - Issue #2: final transcription replacement
        → ST-6 で start_final_transcription_worker(独立ループ)へ分離
      - Calendar-origin Drive export after final transcription (one at a time,
        continues in the background while Kabosu writes the minutes)
      - Issue #27 Phase 4: voiceprint retention (day-guarded)

    Pattern mirrors webhook_retry_worker.start_retry_worker — same
    shape, different responsibility.
    """
    if not _sweeps_enabled():
        logger.warning(
            "[sweeps] disabled via MEETING_API_SWEEPS_ENABLED=%r — "
            "this replica will not run idle sweeps",
            os.environ.get("MEETING_API_SWEEPS_ENABLED"),
        )
        return

    global _stop_event, sweep_iterations, sweep_last_iteration_at
    _stop_event = asyncio.Event()

    logger.info("[sweeps] Starting meeting-api idle sweeps loop (Pack E.3.2 + H.4 + E.1-sibling + D.2)")

    while not _stop_event.is_set():
        sweep_iterations += 1
        sweep_last_iteration_at = time.time()

        try:
            swept = await _sweep_stale_stopping(db_session_factory)
            if swept > 0:
                logger.warning(
                    f"[sweeps] iteration {sweep_iterations}: "
                    f"swept {swept} stale-stopping rows "
                    f"(operators should investigate why exit-callback path failed)"
                )
        except Exception as e:
            logger.error(f"[sweeps] iteration {sweep_iterations} stale-stopping error: {e}", exc_info=True)

        try:
            retried = await _sweep_aggregation_retry(db_session_factory)
            if retried > 0:
                logger.info(
                    f"[sweeps] iteration {sweep_iterations}: "
                    f"successfully retried {retried} aggregation_failed rows (Pack H.4)"
                )
        except Exception as e:
            logger.error(f"[sweeps] iteration {sweep_iterations} aggregation-retry error: {e}", exc_info=True)

        try:
            finalized = await _sweep_unfinalized_recordings(db_session_factory)
            if finalized > 0:
                logger.warning(
                    f"[sweeps] iteration {sweep_iterations}: "
                    f"repaired/finalized {finalized} unfinalized recording meeting(s)"
                )
        except Exception as e:
            logger.error(f"[sweeps] iteration {sweep_iterations} unfinalized-recordings error: {e}", exc_info=True)

        # ST-6: final-transcription はこのループから除去済み。
        # 1件あたり最大 DEFERRED_TRANSCRIPTION_TIMEOUT_SECONDS 待つ処理が
        # 他 sweep を直列に止めていたため、start_final_transcription_worker へ分離した。

        # The export waits for Kabosu's minutes. Waiting here would hold up the bot stops
        # below and the rescues above for as long, so it goes on in the background.
        await _run_without_blocking(
            _drive_export_job(db_session_factory),
            wait_seconds=DRIVE_EXPORT_WAIT_SECONDS,
            name="drive-export",
        )

        try:
            voiceprints_retired = await _sweep_voiceprint_retention(db_session_factory)
            if voiceprints_retired > 0:
                logger.info(
                    f"[sweeps] iteration {sweep_iterations}: "
                    f"retired {voiceprints_retired} expired voiceprint(s) (issue #27 retention)"
                )
        except Exception as e:
            logger.error(f"[sweeps] iteration {sweep_iterations} voiceprint-retention error: {e}", exc_info=True)

        try:
            stop_summary = await _sweep_container_stops()
            if stop_summary and (
                stop_summary.get("processed") or stop_summary.get("dlq")
            ):
                logger.info(
                    f"[sweeps] iteration {sweep_iterations} container-stops (Pack D.2): {stop_summary}"
                )
                if stop_summary.get("dlq", 0) > 0:
                    logger.warning(
                        f"[sweeps] iteration {sweep_iterations}: "
                        f"{stop_summary['dlq']} container-stop entries moved to DLQ "
                        f"(meeting-api:container-stop-dlq) — operator must investigate "
                        f"persistent runtime-api communication failures"
                    )
        except Exception as e:
            logger.error(
                f"[sweeps] iteration {sweep_iterations} container-stops error: {e}",
                exc_info=True,
            )

        # Wait for POLL_INTERVAL or until stopped.
        try:
            await asyncio.wait_for(_stop_event.wait(), timeout=STALE_STOPPING_POLL_INTERVAL)
            break  # stop_event was set
        except asyncio.TimeoutError:
            pass  # normal — poll again

    logger.info(f"[sweeps] Stopped after {sweep_iterations} iterations")


async def stop_sweeps() -> None:
    """Signal the sweep loop to stop."""
    global _stop_event
    if _stop_event is not None:
        _stop_event.set()


async def start_final_transcription_worker(
    db_session_factory: Callable[[], AsyncSession],
) -> None:
    """Run the final-transcription sweep in its own periodic loop (ST-6).

    Separated from start_sweeps because one iteration can await a single
    STT call for up to DEFERRED_TRANSCRIPTION_TIMEOUT_SECONDS, which used
    to stall every other sweep (stale-stopping rescue, aggregation retry,
    unfinalized repair, Drive export, voiceprint retention, container-stops).

    Concurrency safety is unchanged: row selection uses
    with_for_update(skip_locked=True) and each run is guarded by
    run_id + lease + heartbeat in final_transcription.py.

    Shares the MEETING_API_SWEEPS_ENABLED guard with start_sweeps: the knob
    means "this replica runs no idle background work".
    """
    if not _sweeps_enabled():
        logger.warning(
            "[final-transcription worker] disabled via MEETING_API_SWEEPS_ENABLED=%r — "
            "this replica will not run final-transcription jobs",
            os.environ.get("MEETING_API_SWEEPS_ENABLED"),
        )
        return

    global _ft_stop_event, final_transcription_worker_iterations
    global final_transcription_worker_last_iteration_at
    _ft_stop_event = asyncio.Event()

    logger.info(
        "[final-transcription worker] Starting dedicated loop (ST-6: separated from sweeps)"
    )

    while not _ft_stop_event.is_set():
        final_transcription_worker_iterations += 1
        final_transcription_worker_last_iteration_at = time.time()

        try:
            final_transcribed = await _sweep_final_transcription_jobs(db_session_factory)
            if final_transcribed > 0:
                logger.info(
                    f"[final-transcription worker] iteration "
                    f"{final_transcription_worker_iterations}: "
                    f"generated {final_transcribed} final transcript(s)"
                )
        except Exception as e:
            logger.error(
                f"[final-transcription worker] iteration "
                f"{final_transcription_worker_iterations} error: {e}",
                exc_info=True,
            )

        # Wait for POLL_INTERVAL or until stopped.
        try:
            await asyncio.wait_for(
                _ft_stop_event.wait(), timeout=FINAL_TRANSCRIPTION_POLL_INTERVAL
            )
            break  # stop_event was set
        except asyncio.TimeoutError:
            pass  # normal — poll again

    logger.info(
        f"[final-transcription worker] Stopped after "
        f"{final_transcription_worker_iterations} iterations"
    )


async def stop_final_transcription_worker() -> None:
    """Signal the final-transcription worker loop to stop."""
    global _ft_stop_event
    if _ft_stop_event is not None:
        _ft_stop_event.set()
