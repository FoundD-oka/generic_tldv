from __future__ import annotations

from contextlib import asynccontextmanager
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import HTTPException

from meeting_api import sweeps
from meeting_api.final_transcription import (
    DeferredTranscriptionResult,
    _call_transcription_service,
    _parse_segments,
    find_final_transcription_source,
    queue_final_transcription,
    run_deferred_transcription,
)
from meeting_api.models import Transcription
from meeting_api.schemas import MeetingStatus

from .conftest import TEST_MEETING_ID, MockResult, make_meeting


class FetchAllResult:
    def __init__(self, rows):
        self._rows = rows

    def fetchall(self):
        return self._rows


def _meeting_with_audio_master(**overrides):
    data = {
        "transcribe_enabled": True,
        "recording_enabled": True,
        "speaker_events": [
            {"participant_name": "Alice", "event_type": "SPEAKER_START", "relative_timestamp_ms": 0},
            {"participant_name": "Alice", "event_type": "SPEAKER_END", "relative_timestamp_ms": 2000},
        ],
        "recordings": [{
            "id": 1001,
            "session_uid": "sess-1",
            "status": "completed",
            "media_files": [{
                "id": 2001,
                "type": "audio",
                "format": "wav",
                "storage_backend": "minio",
                "storage_path": "recordings/5/1001/sess-1/audio/master.wav",
                "finalized_by": "recording_finalizer.master",
            }],
        }],
    }
    data.update(overrides.pop("data", {}))
    return make_meeting(
        id=TEST_MEETING_ID,
        status=MeetingStatus.COMPLETED.value,
        data=data,
        **overrides,
    )


@pytest.mark.asyncio
async def test_run_deferred_transcription_replace_replaces_existing_rows_after_success():
    meeting = _meeting_with_audio_master()
    meeting.data["final_transcription"] = {
        "status": "failed",
        "error_code": "incomplete_response",
        "last_error": "Transcription provider failed",
    }
    db = AsyncMock()
    db.execute = AsyncMock(side_effect=[
        MockResult([meeting]),
        MockResult(scalar_value=2),
        MockResult(scalar_value=2),
        MockResult(),
    ])
    db.commit = AsyncMock()
    added = []
    db.add = MagicMock(side_effect=added.append)
    clear_cache = AsyncMock(return_value=True)

    async def transcribe_after_running_state(*_args, **_kwargs):
        assert meeting.data["final_transcription"]["status"] == "running"
        assert meeting.data["final_transcription"]["error_code"] is None
        assert meeting.data["final_transcription"]["last_error"] is None
        return {
            "language": "ja",
            "segments": [{"start": 0.25, "end": 1.25, "text": "  hello final  "}],
        }

    call_transcription = AsyncMock(side_effect=transcribe_after_running_state)
    publish_finalized = AsyncMock(return_value=True)

    with patch("meeting_api.final_transcription.attributes.flag_modified", new=MagicMock()), \
         patch("meeting_api.final_transcription._download_recording_audio", new=AsyncMock(return_value=b"wav")), \
         patch("meeting_api.final_transcription._convert_audio_to_wav", return_value=(b"wav", "wav")), \
         patch("meeting_api.final_transcription._call_transcription_service", new=call_transcription), \
         patch("meeting_api.final_transcription._clear_live_transcript_cache", new=clear_cache), \
         patch("meeting_api.final_transcription._publish_transcript_finalized", new=publish_finalized):
        result = await run_deferred_transcription(
            TEST_MEETING_ID,
            db,
            mode="replace",
            triggered_by="final_transcription_sweep",
        )

    assert result.segment_count == 1
    assert result.replaced_realtime_count == 2
    assert len(added) == 1
    assert isinstance(added[0], Transcription)
    assert added[0].speaker == "Alice"
    assert added[0].text == "hello final"
    assert meeting.data["speaker_events"][0]["participant_name"] == "Alice"
    assert meeting.data["final_transcription"]["status"] == "succeeded"
    assert meeting.data["final_transcription"]["source_recording_path"].endswith("/audio/master.wav")
    assert meeting.data["final_transcription"]["redis_cache_cleared"] is True
    assert meeting.data["final_transcription"]["language"] == "ja"
    assert meeting.data["final_transcription"]["error_code"] is None
    assert meeting.data["final_transcription"]["last_error"] is None
    assert meeting.data["drive_export"]["status"] == "queued"
    call_transcription.assert_awaited_once()
    assert call_transcription.await_args.kwargs["language"] == "ja"
    clear_cache.assert_awaited_once_with(TEST_MEETING_ID)
    publish_finalized.assert_awaited_once_with(
        TEST_MEETING_ID,
        segment_count=1,
        triggered_by="final_transcription_sweep",
    )


@pytest.mark.asyncio
async def test_run_deferred_transcription_replace_skips_when_speaker_events_missing():
    meeting = _meeting_with_audio_master(data={"speaker_events": []})
    db = AsyncMock()
    db.execute = AsyncMock(side_effect=[
        MockResult([meeting]),
        MockResult(scalar_value=2),
        MockResult(scalar_value=1),
    ])
    db.commit = AsyncMock()
    db.add = MagicMock()

    with patch("meeting_api.final_transcription.attributes.flag_modified", new=MagicMock()), \
         patch("meeting_api.final_transcription._download_recording_audio", new=AsyncMock()) as download_audio:
        result = await run_deferred_transcription(TEST_MEETING_ID, db, mode="replace")

    assert result.segment_count == 0
    assert result.replaced_realtime_count == 0
    assert meeting.data["final_transcription"]["status"] == "skipped_no_speaker_events"
    assert meeting.data["final_transcription"]["skipped_reason"] == "no_speaker_events"
    assert meeting.data["drive_export"]["status"] == "queued"
    db.add.assert_not_called()
    download_audio.assert_not_awaited()


@pytest.mark.asyncio
async def test_run_deferred_transcription_calendar_success_queues_drive_export():
    meeting = _meeting_with_audio_master(data={
        "calendar_event": {
            "source": "google_calendar",
            "title": "週次定例",
            "start_time": "2026-07-03T10:00:00+09:00",
            "meeting_url": "https://meet.google.com/abc-defg-hij",
            "platform": "google_meet",
        },
    })
    db = AsyncMock()
    db.execute = AsyncMock(side_effect=[
        MockResult([meeting]),
        MockResult(scalar_value=2),
        MockResult(scalar_value=2),
        MockResult(),
    ])
    db.commit = AsyncMock()
    db.add = MagicMock()

    with patch("meeting_api.final_transcription.attributes.flag_modified", new=MagicMock()), \
         patch("meeting_api.final_transcription._download_recording_audio", new=AsyncMock(return_value=b"wav")), \
         patch("meeting_api.final_transcription._convert_audio_to_wav", return_value=(b"wav", "wav")), \
         patch("meeting_api.final_transcription._call_transcription_service", new=AsyncMock(return_value={
             "language": "ja",
             "segments": [{"start": 0.25, "end": 1.25, "text": "  final  "}],
         })), \
         patch("meeting_api.final_transcription._clear_live_transcript_cache", new=AsyncMock(return_value=True)), \
         patch("meeting_api.final_transcription._publish_transcript_finalized", new=AsyncMock()):
        await run_deferred_transcription(
            TEST_MEETING_ID,
            db,
            mode="replace",
            triggered_by="final_transcription_sweep",
        )

    assert meeting.data["final_transcription"]["status"] == "succeeded"
    assert meeting.data["drive_export"]["status"] == "queued"
    assert meeting.data["drive_export"]["triggered_by"] == "final_transcription_sweep"


@pytest.mark.asyncio
async def test_run_deferred_transcription_calendar_skip_queues_drive_export():
    meeting = _meeting_with_audio_master(data={
        "speaker_events": [],
        "calendar_event": {
            "source": "google_calendar",
            "title": "週次定例",
            "start_time": "2026-07-03T10:00:00+09:00",
            "meeting_url": "https://meet.google.com/abc-defg-hij",
            "platform": "google_meet",
        },
    })
    db = AsyncMock()
    db.execute = AsyncMock(side_effect=[
        MockResult([meeting]),
        MockResult(scalar_value=2),
        MockResult(scalar_value=1),
    ])
    db.commit = AsyncMock()
    db.add = MagicMock()

    with patch("meeting_api.final_transcription.attributes.flag_modified", new=MagicMock()), \
         patch("meeting_api.final_transcription._download_recording_audio", new=AsyncMock()) as download_audio:
        result = await run_deferred_transcription(
            TEST_MEETING_ID,
            db,
            mode="replace",
            triggered_by="final_transcription_sweep",
        )

    assert result.segment_count == 0
    assert meeting.data["final_transcription"]["status"] == "skipped_no_speaker_events"
    assert meeting.data["drive_export"]["status"] == "queued"
    db.add.assert_not_called()
    download_audio.assert_not_awaited()


@pytest.mark.asyncio
async def test_run_deferred_transcription_force_overrides_missing_speaker_events_skip():
    meeting = _meeting_with_audio_master(data={"speaker_events": []})
    db = AsyncMock()
    db.execute = AsyncMock(side_effect=[
        MockResult([meeting]),
        MockResult(scalar_value=2),
        MockResult(scalar_value=1),
        MockResult(scalar_value=2),
        MockResult(),
    ])
    db.commit = AsyncMock()
    db.add = MagicMock()

    with patch("meeting_api.final_transcription.attributes.flag_modified", new=MagicMock()), \
         patch("meeting_api.final_transcription._download_recording_audio", new=AsyncMock(return_value=b"wav")), \
         patch("meeting_api.final_transcription._convert_audio_to_wav", return_value=(b"wav", "wav")), \
         patch("meeting_api.final_transcription._call_transcription_service", new=AsyncMock(return_value={
             "language": "ja",
             "segments": [{"start": 0.25, "end": 1.25, "text": "  forced final  "}],
         })), \
         patch("meeting_api.final_transcription._clear_live_transcript_cache", new=AsyncMock(return_value=True)), \
         patch("meeting_api.final_transcription._publish_transcript_finalized", new=AsyncMock()):
        result = await run_deferred_transcription(TEST_MEETING_ID, db, mode="replace", force=True)

    assert result.segment_count == 1
    assert meeting.data["final_transcription"]["status"] == "succeeded"


@pytest.mark.asyncio
async def test_run_deferred_transcription_failure_keeps_existing_rows():
    meeting = _meeting_with_audio_master()
    db = AsyncMock()
    db.execute = AsyncMock(side_effect=[
        MockResult([meeting]),
        MockResult(scalar_value=2),
    ])
    db.commit = AsyncMock()
    db.add = MagicMock()

    with patch("meeting_api.final_transcription.attributes.flag_modified", new=MagicMock()), \
         patch("meeting_api.final_transcription._download_recording_audio", new=AsyncMock(return_value=b"wav")), \
         patch("meeting_api.final_transcription._convert_audio_to_wav", return_value=(b"wav", "wav")), \
         patch("meeting_api.final_transcription._call_transcription_service", new=AsyncMock(side_effect=HTTPException(status_code=503, detail="busy"))):
        with pytest.raises(HTTPException) as exc:
            await run_deferred_transcription(TEST_MEETING_ID, db, mode="replace")

    assert exc.value.status_code == 503
    assert db.execute.await_count == 2
    db.add.assert_not_called()
    assert meeting.data["final_transcription"]["status"] == "failed"
    assert meeting.data["final_transcription"]["retryable"] is True


@pytest.mark.asyncio
async def test_run_deferred_transcription_missing_master_stays_queued():
    meeting = make_meeting(
        id=TEST_MEETING_ID,
        status=MeetingStatus.COMPLETED.value,
        data={
            "transcribe_enabled": True,
            "recording_enabled": True,
            "recordings": [{
                "status": "completed",
                "media_files": [{
                    "type": "audio",
                    "format": "webm",
                    "storage_path": "recordings/5/1001/sess-1/audio/000001.webm",
                }],
            }],
        },
    )
    db = AsyncMock()
    db.execute = AsyncMock(side_effect=[
        MockResult([meeting]),
        MockResult(scalar_value=0),
        MockResult([]),
    ])
    db.commit = AsyncMock()

    with patch("meeting_api.final_transcription.attributes.flag_modified", new=MagicMock()):
        with pytest.raises(HTTPException) as exc:
            await run_deferred_transcription(TEST_MEETING_ID, db, mode="replace")

    assert exc.value.status_code == 404
    assert meeting.data["final_transcription"]["status"] == "queued"
    assert meeting.data["final_transcription"]["last_error"] == "recording_master_not_ready"


@pytest.mark.asyncio
async def test_find_final_transcription_source_requires_finalized_audio_master():
    chunk_meeting = make_meeting(
        data={"recordings": [{"status": "completed", "media_files": [{
            "type": "audio",
            "format": "webm",
            "storage_path": "recordings/5/1001/sess-1/audio/000001.webm",
        }]}]},
    )
    db = AsyncMock()
    db.execute = AsyncMock(return_value=MockResult([]))
    assert await find_final_transcription_source(chunk_meeting, db) is None

    master_meeting = _meeting_with_audio_master()
    source = await find_final_transcription_source(master_meeting, db)
    assert source is not None
    assert source.storage_path.endswith("/audio/master.wav")
    assert source.session_uid == "sess-1"


@pytest.mark.asyncio
async def test_call_transcription_service_marks_deferred_tier(monkeypatch, tmp_path):
    captured = {}

    class FakeResponse:
        text = "ok"
        status_code = 200

        def raise_for_status(self):
            return None

        def json(self):
            return {"language": "ja", "segments": []}

    class FakeClient:
        def __init__(self, timeout):
            captured["timeout"] = timeout

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def post(self, url, *, files, data, headers):
            captured.update({"url": url, "files": files, "data": data, "headers": headers})
            return FakeResponse()

    monkeypatch.setenv("TRANSCRIPTION_SERVICE_URL", "http://tx/v1/audio/transcriptions")
    monkeypatch.setenv("TRANSCRIPTION_SERVICE_TOKEN", "secret")
    monkeypatch.setattr("meeting_api.final_transcription.httpx.AsyncClient", FakeClient)

    audio_path = tmp_path / "recording.wav"
    audio_path.write_bytes(b"wav")

    result = await _call_transcription_service(str(audio_path), "wav", language="ja")

    assert result["language"] == "ja"
    assert captured["data"]["transcription_tier"] == "deferred"
    assert captured["headers"]["X-Transcription-Tier"] == "deferred"
    assert captured["headers"]["Authorization"] == "Bearer secret"


def test_parse_segments_falls_back_to_text_only_response():
    segments, language = _parse_segments(
        {"text": "  hello from text only  ", "language": "en"},
        language=None,
        speaker_events=[
            {"participant_name": "Alice", "event_type": "SPEAKER_START", "relative_timestamp_ms": 0},
            {"participant_name": "Alice", "event_type": "SPEAKER_END", "relative_timestamp_ms": 3000},
        ],
        fallback_duration=2.5,
    )

    assert language == "en"
    assert segments == [{
        "start": 0.0,
        "end": 2.5,
        "text": "hello from text only",
        "speaker": "Alice",
    }]


def test_queue_final_transcription_sets_queued_state():
    meeting = make_meeting(
        status=MeetingStatus.COMPLETED.value,
        data={
            "transcribe_enabled": True,
            "recording_enabled": True,
            "final_transcription": {
                "status": "failed",
                "retryable": True,
                "last_error": "old failure",
                "error_code": "incomplete_response",
                "run_id": "old-run",
                "lease_expires_at": "2099-01-01T00:00:00",
                "provider_started_at": "2026-07-13T00:00:00",
                "heartbeat_at": "2026-07-13T00:01:00",
                "started_at": "2026-07-13T00:00:00",
                "failed_at": "2026-07-13T00:02:00",
            },
        },
    )

    with patch("meeting_api.final_transcription.attributes.flag_modified", new=MagicMock()):
        changed = queue_final_transcription(meeting, triggered_by="post_meeting")

    assert changed is True
    assert meeting.data["final_transcription"]["status"] == "queued"
    assert meeting.data["final_transcription"]["attempts"] == 0
    assert meeting.data["final_transcription"]["last_error"] is None
    assert meeting.data["final_transcription"]["error_code"] is None
    assert meeting.data["final_transcription"]["run_id"] is None
    assert meeting.data["final_transcription"]["lease_expires_at"] is None
    assert meeting.data["final_transcription"]["provider_started_at"] is None
    assert meeting.data["final_transcription"]["heartbeat_at"] is None
    assert meeting.data["final_transcription"]["started_at"] is None
    assert meeting.data["final_transcription"]["failed_at"] is None
    assert meeting.data["final_transcription_status"] == "queued"


def test_queue_final_transcription_keeps_unknown_terminal_for_manual_reconciliation():
    final_state = {
        "status": "unknown_manual_reconcile",
        "retryable": False,
        "last_error": "provider result is unknown",
        "error_code": "unknown_manual_reconcile",
        "provider_started_at": "2026-07-14T00:00:00",
        "run_id": "run-unknown",
    }
    meeting = make_meeting(
        status=MeetingStatus.COMPLETED.value,
        data={
            "transcribe_enabled": True,
            "recording_enabled": True,
            "final_transcription": dict(final_state),
        },
    )

    with patch("meeting_api.final_transcription.attributes.flag_modified", new=MagicMock()):
        changed = queue_final_transcription(meeting, triggered_by="post_meeting")

    assert changed is False
    assert meeting.data["final_transcription"] == final_state


@pytest.mark.asyncio
async def test_sweep_final_transcription_jobs_runs_replace_mode():
    meeting = _meeting_with_audio_master(data={
        "final_transcription": {"status": "queued", "attempts": 0},
    })
    db = AsyncMock()
    db.execute = AsyncMock(side_effect=[
        FetchAllResult([(TEST_MEETING_ID,)]),
        MockResult([meeting]),
    ])
    db.commit = AsyncMock()

    @asynccontextmanager
    async def db_session_factory():
        yield db

    with patch(
        "meeting_api.final_transcription.run_deferred_transcription",
        new=AsyncMock(return_value=DeferredTranscriptionResult(
            meeting_id=TEST_MEETING_ID,
            segment_count=1,
            speakers=["Alice"],
            source_recording_path="recordings/5/1001/sess-1/audio/master.wav",
            replaced_realtime_count=2,
        )),
    ) as run:
        swept = await sweeps._sweep_final_transcription_jobs(db_session_factory)

    assert swept == 1
    run.assert_awaited_once_with(
        TEST_MEETING_ID,
        db,
        mode="replace",
        triggered_by="final_transcription_sweep",
    )


@pytest.mark.asyncio
async def test_sweep_recovers_stale_running_job_before_provider_start():
    meeting = _meeting_with_audio_master(data={
        "final_transcription": {
            "status": "running",
            "attempts": 1,
            "run_id": "stale-run",
            "lease_expires_at": "2000-01-01T00:00:00",
            "provider_started_at": None,
        },
    })
    db = AsyncMock()
    db.execute = AsyncMock(side_effect=[
        FetchAllResult([(TEST_MEETING_ID,)]),
        MockResult([meeting]),
    ])
    db.commit = AsyncMock()

    @asynccontextmanager
    async def db_session_factory():
        yield db

    with patch("meeting_api.final_transcription.attributes.flag_modified", new=MagicMock()), \
         patch(
             "meeting_api.final_transcription.run_deferred_transcription",
             new=AsyncMock(return_value=DeferredTranscriptionResult(
                 meeting_id=TEST_MEETING_ID,
                 segment_count=1,
                 speakers=["Alice"],
                 source_recording_path="recordings/5/1001/sess-1/audio/master.wav",
                 replaced_realtime_count=0,
             )),
         ) as run:
        swept = await sweeps._sweep_final_transcription_jobs(db_session_factory)

    selection_sql = str(db.execute.await_args_list[0].args[0])
    assert "final_transcription,status}' = 'running'" in selection_sql
    assert swept == 1
    run.assert_awaited_once()
    assert meeting.data["final_transcription"]["run_id"] is None
    assert meeting.data["final_transcription"]["lease_expires_at"] is None


@pytest.mark.asyncio
async def test_sweep_marks_stale_started_gemini_job_unknown_terminal():
    meeting = _meeting_with_audio_master(data={
        "final_transcription": {
            "status": "running",
            "attempts": 1,
            "run_id": "stale-run",
            "lease_expires_at": "2000-01-01T00:00:00",
            "provider": "gemini",
            "provider_started_at": "2026-07-13T00:00:00",
        },
    })
    db = AsyncMock()
    db.execute = AsyncMock(side_effect=[
        FetchAllResult([(TEST_MEETING_ID,)]),
        MockResult([meeting]),
    ])
    db.commit = AsyncMock()

    @asynccontextmanager
    async def db_session_factory():
        yield db

    with patch("meeting_api.final_transcription.attributes.flag_modified", new=MagicMock()), \
         patch(
             "meeting_api.final_transcription.run_deferred_transcription",
             new=AsyncMock(),
         ) as run:
        swept = await sweeps._sweep_final_transcription_jobs(db_session_factory)

    assert swept == 0
    run.assert_not_awaited()
    assert meeting.data["final_transcription"]["status"] == "unknown_manual_reconcile"
    assert meeting.data["final_transcription"]["retryable"] is False


def test_deferred_transcription_endpoint_override(monkeypatch):
    from meeting_api.final_transcription import _deferred_transcription_endpoint

    monkeypatch.setenv("TRANSCRIPTION_SERVICE_URL", "http://realtime:8091/v1/audio/transcriptions")
    monkeypatch.setenv("TRANSCRIPTION_SERVICE_TOKEN", "realtime-token")
    monkeypatch.delenv("DEFERRED_TRANSCRIPTION_SERVICE_URL", raising=False)
    monkeypatch.delenv("DEFERRED_TRANSCRIPTION_SERVICE_TOKEN", raising=False)

    # Without an override the deferred path follows the realtime endpoint.
    assert _deferred_transcription_endpoint() == (
        "http://realtime:8091/v1/audio/transcriptions", "realtime-token",
    )

    # The deferred-only override wins without touching the realtime env.
    monkeypatch.setenv("DEFERRED_TRANSCRIPTION_SERVICE_URL", "http://soniox-capable:8092/v1/audio/transcriptions")
    url, token = _deferred_transcription_endpoint()
    assert url == "http://soniox-capable:8092/v1/audio/transcriptions"
    assert token == "realtime-token"  # token falls back independently

    monkeypatch.setenv("DEFERRED_TRANSCRIPTION_SERVICE_TOKEN", "deferred-token")
    assert _deferred_transcription_endpoint()[1] == "deferred-token"

    # Blank override strings are ignored, not treated as configured.
    monkeypatch.setenv("DEFERRED_TRANSCRIPTION_SERVICE_URL", "  ")
    assert _deferred_transcription_endpoint()[0] == "http://realtime:8091/v1/audio/transcriptions"


# --- ST-8: replace mode must not wipe existing rows on an empty transcript ---


def _delete_statements(db):
    """Every DELETE statement actually handed to db.execute()."""
    from sqlalchemy.sql.dml import Delete

    return [
        call.args[0]
        for call in db.execute.call_args_list
        if call.args and isinstance(call.args[0], Delete)
    ]


@pytest.mark.asyncio
async def test_replace_zero_segments_preserves_existing_rows():
    meeting = _meeting_with_audio_master()
    db = AsyncMock()
    db.execute = AsyncMock(side_effect=[
        MockResult([meeting]),
        MockResult(scalar_value=2),
        MockResult(scalar_value=2),
    ])
    db.commit = AsyncMock()
    db.add = MagicMock()
    clear_cache = AsyncMock(return_value=True)
    publish_finalized = AsyncMock(return_value=True)

    with patch("meeting_api.final_transcription.attributes.flag_modified", new=MagicMock()), \
         patch("meeting_api.final_transcription._download_recording_audio", new=AsyncMock(return_value=b"wav")), \
         patch("meeting_api.final_transcription._convert_audio_to_wav", return_value=(b"wav", "wav")), \
         patch("meeting_api.final_transcription._call_transcription_service", new=AsyncMock(return_value={
             "language": "ja",
             "segments": [],
         })), \
         patch("meeting_api.final_transcription._clear_live_transcript_cache", new=clear_cache), \
         patch("meeting_api.final_transcription._publish_transcript_finalized", new=publish_finalized):
        with pytest.raises(HTTPException) as excinfo:
            await run_deferred_transcription(
                TEST_MEETING_ID,
                db,
                mode="replace",
                triggered_by="final_transcription_sweep",
            )

    assert excinfo.value.status_code == 502
    assert _delete_statements(db) == []
    db.add.assert_not_called()
    state = meeting.data["final_transcription"]
    assert state["status"] == "failed"
    assert state["error_code"] == "empty_transcription_result"
    assert state["retryable"] is True
    assert state["segment_count"] == 0
    # AT-005 — no cache invalidation / finalized notification on the guard path.
    clear_cache.assert_not_awaited()
    publish_finalized.assert_not_awaited()


@pytest.mark.asyncio
async def test_replace_whitespace_only_segments_preserves_existing_rows():
    meeting = _meeting_with_audio_master()
    db = AsyncMock()
    db.execute = AsyncMock(side_effect=[
        MockResult([meeting]),
        MockResult(scalar_value=2),
        MockResult(scalar_value=2),
    ])
    db.commit = AsyncMock()
    db.add = MagicMock()

    with patch("meeting_api.final_transcription.attributes.flag_modified", new=MagicMock()), \
         patch("meeting_api.final_transcription._download_recording_audio", new=AsyncMock(return_value=b"wav")), \
         patch("meeting_api.final_transcription._convert_audio_to_wav", return_value=(b"wav", "wav")), \
         patch("meeting_api.final_transcription._call_transcription_service", new=AsyncMock(return_value={
             "language": "ja",
             "segments": [{"start": 0, "end": 1, "text": "   "}],
         })), \
         patch("meeting_api.final_transcription._clear_live_transcript_cache", new=AsyncMock(return_value=True)), \
         patch("meeting_api.final_transcription._publish_transcript_finalized", new=AsyncMock()):
        with pytest.raises(HTTPException) as excinfo:
            await run_deferred_transcription(TEST_MEETING_ID, db, mode="replace")

    assert excinfo.value.status_code == 502
    assert _delete_statements(db) == []
    db.add.assert_not_called()
    state = meeting.data["final_transcription"]
    assert state["status"] == "failed"
    assert state["error_code"] == "empty_transcription_result"
    assert state["retryable"] is True
    assert state["segment_count"] == 0


@pytest.mark.asyncio
async def test_replace_zero_segments_without_existing_rows_succeeds():
    meeting = _meeting_with_audio_master()
    db = AsyncMock()
    db.execute = AsyncMock(side_effect=[
        MockResult([meeting]),
        MockResult(scalar_value=0),
        MockResult(scalar_value=0),
        MockResult(),
    ])
    db.commit = AsyncMock()
    db.add = MagicMock()

    with patch("meeting_api.final_transcription.attributes.flag_modified", new=MagicMock()), \
         patch("meeting_api.final_transcription._download_recording_audio", new=AsyncMock(return_value=b"wav")), \
         patch("meeting_api.final_transcription._convert_audio_to_wav", return_value=(b"wav", "wav")), \
         patch("meeting_api.final_transcription._call_transcription_service", new=AsyncMock(return_value={
             "language": "ja",
             "segments": [],
         })), \
         patch("meeting_api.final_transcription._clear_live_transcript_cache", new=AsyncMock(return_value=True)), \
         patch("meeting_api.final_transcription._publish_transcript_finalized", new=AsyncMock()):
        result = await run_deferred_transcription(TEST_MEETING_ID, db, mode="replace")

    assert result.segment_count == 0
    assert meeting.data["final_transcription"]["status"] == "succeeded"
    assert meeting.data["final_transcription"]["segment_count"] == 0


@pytest.mark.asyncio
async def test_replace_zero_segments_guard_applies_even_with_force():
    meeting = _meeting_with_audio_master()
    db = AsyncMock()
    db.execute = AsyncMock(side_effect=[
        MockResult([meeting]),
        MockResult(scalar_value=2),
        MockResult(scalar_value=2),
    ])
    db.commit = AsyncMock()
    db.add = MagicMock()

    with patch("meeting_api.final_transcription.attributes.flag_modified", new=MagicMock()), \
         patch("meeting_api.final_transcription._download_recording_audio", new=AsyncMock(return_value=b"wav")), \
         patch("meeting_api.final_transcription._convert_audio_to_wav", return_value=(b"wav", "wav")), \
         patch("meeting_api.final_transcription._call_transcription_service", new=AsyncMock(return_value={
             "language": "ja",
             "segments": [],
         })), \
         patch("meeting_api.final_transcription._clear_live_transcript_cache", new=AsyncMock(return_value=True)), \
         patch("meeting_api.final_transcription._publish_transcript_finalized", new=AsyncMock()):
        with pytest.raises(HTTPException) as excinfo:
            await run_deferred_transcription(TEST_MEETING_ID, db, mode="replace", force=True)

    assert excinfo.value.status_code == 502
    assert _delete_statements(db) == []
    db.add.assert_not_called()
    assert meeting.data["final_transcription"]["status"] == "failed"
    assert meeting.data["final_transcription"]["error_code"] == "empty_transcription_result"


def _meeting_without_master(*, ended_ago, recordings):
    from datetime import datetime, timedelta

    return make_meeting(
        id=TEST_MEETING_ID,
        status=MeetingStatus.FAILED.value,
        end_time=datetime.utcnow() - ended_ago,
        data={
            "transcribe_enabled": True,
            "recording_enabled": True,
            "recordings": recordings,
            "final_transcription": {"status": "queued", "attempts": 0},
        },
    )


@pytest.mark.asyncio
async def test_missing_master_without_any_recording_is_skipped_after_grace():
    from datetime import timedelta

    meeting = _meeting_without_master(ended_ago=timedelta(hours=1), recordings=[])
    db = AsyncMock()
    db.execute = AsyncMock(side_effect=[
        MockResult([meeting]),
        MockResult(scalar_value=0),
        MockResult([]),
        MockResult(scalar_value=0),
    ])
    db.commit = AsyncMock()

    with patch("meeting_api.final_transcription.attributes.flag_modified", new=MagicMock()):
        with pytest.raises(HTTPException) as exc:
            await run_deferred_transcription(TEST_MEETING_ID, db, mode="replace")

    assert exc.value.status_code == 404
    state = meeting.data["final_transcription"]
    assert state["status"] == "skipped"
    assert state["skipped_reason"] == "no_recording"
    assert state["retryable"] is False
    assert meeting.data["final_transcription_status"] == "skipped"
    db.commit.assert_awaited()


@pytest.mark.asyncio
async def test_missing_master_without_recording_waits_during_grace():
    from datetime import timedelta

    meeting = _meeting_without_master(ended_ago=timedelta(minutes=2), recordings=[])
    db = AsyncMock()
    db.execute = AsyncMock(side_effect=[
        MockResult([meeting]),
        MockResult(scalar_value=0),
        MockResult([]),
    ])
    db.commit = AsyncMock()

    with patch("meeting_api.final_transcription.attributes.flag_modified", new=MagicMock()):
        with pytest.raises(HTTPException):
            await run_deferred_transcription(TEST_MEETING_ID, db, mode="replace")

    assert meeting.data["final_transcription"]["status"] == "queued"
    assert meeting.data["final_transcription"]["retryable"] is True
    assert meeting.data["final_transcription"]["last_error"] == "recording_master_not_ready"


@pytest.mark.asyncio
async def test_missing_master_with_recording_fails_after_wait_limit():
    from datetime import timedelta

    meeting = _meeting_without_master(
        ended_ago=timedelta(hours=25),
        recordings=[{
            "status": "completed",
            "media_files": [{
                "type": "audio",
                "format": "webm",
                "storage_path": "recordings/5/1001/sess-1/audio/000001.webm",
            }],
        }],
    )
    db = AsyncMock()
    db.execute = AsyncMock(side_effect=[
        MockResult([meeting]),
        MockResult(scalar_value=0),
        MockResult([]),
    ])
    db.commit = AsyncMock()

    with patch("meeting_api.final_transcription.attributes.flag_modified", new=MagicMock()):
        with pytest.raises(HTTPException) as exc:
            await run_deferred_transcription(TEST_MEETING_ID, db, mode="replace")

    assert exc.value.status_code == 404
    state = meeting.data["final_transcription"]
    assert state["status"] == "failed"
    assert state["error_code"] == "recording_master_timeout"
    assert state["retryable"] is False


@pytest.mark.asyncio
async def test_missing_master_with_recording_waits_within_wait_limit():
    from datetime import timedelta

    meeting = _meeting_without_master(
        ended_ago=timedelta(hours=2),
        recordings=[{"status": "in_progress", "media_files": []}],
    )
    db = AsyncMock()
    db.execute = AsyncMock(side_effect=[
        MockResult([meeting]),
        MockResult(scalar_value=0),
        MockResult([]),
    ])
    db.commit = AsyncMock()

    with patch("meeting_api.final_transcription.attributes.flag_modified", new=MagicMock()):
        with pytest.raises(HTTPException):
            await run_deferred_transcription(TEST_MEETING_ID, db, mode="replace")

    assert meeting.data["final_transcription"]["status"] == "queued"
    assert meeting.data["final_transcription"]["retryable"] is True


@pytest.mark.asyncio
async def test_missing_master_with_recording_row_only_is_not_skipped():
    from datetime import timedelta

    meeting = _meeting_without_master(ended_ago=timedelta(hours=1), recordings=[])
    db = AsyncMock()
    db.execute = AsyncMock(side_effect=[
        MockResult([meeting]),
        MockResult(scalar_value=0),
        MockResult([]),
        MockResult(scalar_value=1),
    ])
    db.commit = AsyncMock()

    with patch("meeting_api.final_transcription.attributes.flag_modified", new=MagicMock()):
        with pytest.raises(HTTPException):
            await run_deferred_transcription(TEST_MEETING_ID, db, mode="replace")

    assert meeting.data["final_transcription"]["status"] == "queued"
    assert meeting.data["final_transcription"]["last_error"] == "recording_master_not_ready"


@pytest.mark.asyncio
async def test_sweep_resumes_a_stale_run_in_parts_after_a_restart():
    """Finished parts are kept, so at most one part is sent to the provider twice."""
    meeting = _meeting_with_audio_master(data={
        "final_transcription": {
            "status": "running",
            "attempts": 1,
            "run_id": "stale-run",
            "lease_expires_at": "2000-01-01T00:00:00",
            "provider": "gemini",
            "provider_started_at": "2026-07-13T00:00:00",
            "resumable": True,
        },
    })
    db = AsyncMock()
    db.execute = AsyncMock(side_effect=[
        FetchAllResult([(TEST_MEETING_ID,)]),
        MockResult([meeting]),
    ])

    @asynccontextmanager
    async def db_session_factory():
        yield db

    with patch("meeting_api.final_transcription.attributes.flag_modified", new=MagicMock()), \
         patch(
             "meeting_api.final_transcription.run_deferred_transcription",
             new=AsyncMock(return_value=DeferredTranscriptionResult(
                 meeting_id=TEST_MEETING_ID, segment_count=1, speakers=["Alice"],
                 source_recording_path="master.webm", replaced_realtime_count=0,
             )),
         ) as run:
        assert await sweeps._sweep_final_transcription_jobs(db_session_factory) == 1
    run.assert_awaited_once()
