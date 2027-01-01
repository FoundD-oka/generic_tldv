"""24時間級の会議: 分割文字起こし、話者名割り当ての速度、録音結合のロック。"""

from __future__ import annotations

import array
import asyncio
import random
import time
import wave
from datetime import datetime, timedelta
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import HTTPException

from meeting_api import drive_export, final_transcription, recording_finalizer, sweeps
from meeting_api.final_transcription import (
    ProviderTranscriptionError,
    _merge_part_results,
    _parse_segments,
    _plan_audio_parts,
    _speaking_ranges,
    _transcribe_master,
    map_speakers_to_segments,
    name_clusters_by_dom_vote,
)

from meeting_api.meeting_minutes import MinutesGenerationError

from .conftest import MockResult

RATE = 16000


def _write_wav(path, seconds, *, pauses=()):
    """Constant tone level, silent during `pauses` (start, end)."""
    samples = array.array("h", [4000, -4000] * (int(seconds * RATE) // 2))
    for start, end in pauses:
        first, last = int(start * RATE), int(end * RATE)
        samples[first:last] = array.array("h", bytes(2 * (last - first)))
    with wave.open(str(path), "wb") as wav_file:
        wav_file.setnchannels(1)
        wav_file.setsampwidth(2)
        wav_file.setframerate(RATE)
        wav_file.writeframes(samples.tobytes())
    return str(path), samples


@pytest.fixture
def short_limits(monkeypatch):
    """Scale hours down to seconds: 90 s per request, parts of about 60 s."""
    monkeypatch.setattr(final_transcription, "FINAL_TRANSCRIPTION_MAX_REQUEST_SECONDS", 90.0)
    monkeypatch.setattr(final_transcription, "FINAL_TRANSCRIPTION_PART_SECONDS", 60.0)
    monkeypatch.setattr(final_transcription, "PART_CUT_SEARCH_SECONDS", 5.0)


@pytest.fixture(autouse=True)
def lease(monkeypatch):
    """Every run keeps its lease unless a test says otherwise."""
    extend = AsyncMock(return_value=True)
    monkeypatch.setattr(final_transcription, "_extend_run_lease", extend)
    return extend


class FakeRedis:
    def __init__(self):
        self.values = {}
        self.expiry = {}

    async def get(self, key):
        return self.values.get(key)

    async def set(self, key, value, ex=None, nx=False):
        if nx and key in self.values:
            return None
        self.values[key] = value.encode() if isinstance(value, str) else value
        self.expiry[key] = ex
        return True

    async def expire(self, key, seconds):
        self.expiry[key] = seconds
        return True

    async def delete(self, *keys):
        for key in keys:
            self.values.pop(key, None)
        return len(keys)


@pytest.fixture
def redis():
    fake = FakeRedis()
    with patch("meeting_api.meetings.get_redis", MagicMock(return_value=fake)):
        yield fake


# --- 分割 -----------------------------------------------------------------


def test_defaults_stay_within_what_the_transcription_service_accepts():
    longest_part = (
        final_transcription.FINAL_TRANSCRIPTION_PART_SECONDS
        + 2 * final_transcription.PART_CUT_SEARCH_SECONDS
    )
    assert final_transcription.FINAL_TRANSCRIPTION_MAX_REQUEST_SECONDS <= 10800
    assert longest_part <= final_transcription.FINAL_TRANSCRIPTION_MAX_REQUEST_SECONDS


def test_a_recording_within_the_limit_is_not_split(tmp_path, short_limits):
    path, _ = _write_wav(tmp_path / "a.wav", 90)
    assert _plan_audio_parts(path, "wav") == []


def test_parts_cover_everything_once_and_are_cut_in_a_pause(tmp_path, short_limits):
    # Nominal cuts of 150 s in 3 parts: 50 s and 100 s.
    path, _ = _write_wav(tmp_path / "a.wav", 150, pauses=[(53.0, 54.0), (97.0, 98.0)])
    parts = _plan_audio_parts(path, "wav")
    assert [first for first, _ in parts[1:]] == [end for _, end in parts[:-1]]
    assert (parts[0][0], parts[-1][1]) == (0, 150 * RATE)
    cuts = [end / RATE for _, end in parts[:-1]]
    assert 53.2 <= cuts[0] <= 53.8 and 97.2 <= cuts[1] <= 97.8


def test_cut_stays_at_the_planned_place_without_any_pause(tmp_path, short_limits):
    path, _ = _write_wav(tmp_path / "a.wav", 120)
    ((_, cut), _) = _plan_audio_parts(path, "wav")
    assert abs(cut / RATE - 60) < 0.3


@pytest.mark.asyncio
async def test_long_recording_is_sent_in_parts_on_one_timeline(tmp_path, short_limits, redis):
    path, samples = _write_wav(tmp_path / "a.wav", 150, pauses=[(53.0, 54.0), (97.0, 98.0)])
    sent = []

    async def provider(audio_path, media_format, *, language, prompt=None):
        with wave.open(audio_path, "rb") as wav_file:
            assert (wav_file.getframerate(), wav_file.getnchannels()) == (RATE, 1)
            sent.append(wav_file.readframes(wav_file.getnframes()))
        assert (media_format, language, prompt) == ("wav", "ja", "辞書")
        return {"language": "ja", "segments": [
            {"start": 1.0, "end": 2.0, "text": f"発話{len(sent)}", "speaker": "g:0123abcd:s1"},
        ]}

    with patch.object(final_transcription, "_call_transcription_service", provider):
        result, keys = await _transcribe_master(
            path, "wav", _plan_audio_parts(path, "wav"),
            meeting_id=1, run_id="r", source_path="rec/master.webm", language="ja", prompt="辞書",
        )
    # Nothing is lost or sent twice at the boundaries.
    assert b"".join(sent) == samples.tobytes()
    assert [segment["text"] for segment in result["segments"]] == ["発話1", "発話2", "発話3"]
    starts = [segment["start"] for segment in result["segments"]]
    assert starts[0] == 1.0 and 54.2 <= starts[1] <= 54.8 and 98.2 <= starts[2] <= 98.8
    assert len(keys) == 3


@pytest.mark.asyncio
async def test_a_rerun_does_not_resend_finished_parts(tmp_path, short_limits, redis):
    path, _ = _write_wav(tmp_path / "a.wav", 150)
    calls = 0

    async def provider(audio_path, media_format, *, language, prompt=None):
        nonlocal calls
        calls += 1
        if calls == 3:
            raise ProviderTranscriptionError(502, "failed")
        return {"language": "ja", "segments": [{"start": 0.0, "end": 1.0, "text": f"発話{calls}"}]}

    parts = _plan_audio_parts(path, "wav")
    arguments = dict(meeting_id=1, run_id="r", source_path="rec/master.webm", language="ja", prompt=None)
    with patch.object(final_transcription, "_call_transcription_service", provider):
        with pytest.raises(ProviderTranscriptionError):
            await _transcribe_master(path, "wav", parts, **arguments)
        assert len(redis.values) == 2
        result, keys = await _transcribe_master(path, "wav", parts, **arguments)
        assert calls == 4
        assert [segment["text"] for segment in result["segments"]] == ["発話1", "発話2", "発話4"]
        # Another recording never reuses them.
        await _transcribe_master(path, "wav", parts, **{**arguments, "source_path": "other.webm"})
        assert calls == 7
    assert all(redis.expiry[key] == final_transcription.PART_RESULT_TTL_SECONDS for key in keys)


@pytest.mark.asyncio
async def test_parts_work_without_redis(tmp_path, short_limits):
    path, _ = _write_wav(tmp_path / "a.wav", 120)
    provider = AsyncMock(return_value={"language": "ja", "segments": []})
    with patch("meeting_api.meetings.get_redis", MagicMock(return_value=None)), \
         patch.object(final_transcription, "_call_transcription_service", provider):
        await _transcribe_master(
            path, "wav", _plan_audio_parts(path, "wav"),
            meeting_id=1, run_id="r", source_path="r", language="ja", prompt=None,
        )
    assert provider.await_count == 2


@pytest.mark.asyncio
async def test_a_run_that_was_replaced_stops_sending(tmp_path, short_limits, redis, lease):
    path, _ = _write_wav(tmp_path / "a.wav", 150)
    provider = AsyncMock(return_value={"language": "ja", "segments": []})
    lease.side_effect = [True, False]
    with patch.object(final_transcription, "_call_transcription_service", provider):
        with pytest.raises(HTTPException) as error:
            await _transcribe_master(
                path, "wav", _plan_audio_parts(path, "wav"),
                meeting_id=1, run_id="r", source_path="r", language="ja", prompt=None,
            )
    assert error.value.status_code == 409
    assert provider.await_count == 1


@pytest.mark.asyncio
async def test_one_database_error_does_not_end_the_heartbeat(monkeypatch, lease):
    monkeypatch.setattr(final_transcription, "RUN_HEARTBEAT_SECONDS", 0)
    lease.side_effect = [True, ConnectionError("db restarted"), True, False]
    await asyncio.wait_for(final_transcription._heartbeat_run_lease(1, "r"), timeout=2)
    assert lease.await_count == 4


def test_merging_keeps_unique_labels_and_separates_reused_ones():
    merged = _merge_part_results([
        (0.0, 10.0, {"language": "und", "segments": [
            {"start": 1, "end": 2, "text": "a", "speaker": "g:0123abcd:s1"},
            {"start": 3, "end": 4, "text": "b", "speaker": "x:0123abcd:s2"},
            {"start": 5, "end": 6, "text": "c", "speaker": "1"},
        ]}),
        (10.0, 10.0, {"language": "ja", "segments": [{"start": 1, "end": 2, "text": "d", "speaker": "1"}]}),
        (20.0, 7.0, {"text": "話者なしの応答"}),
    ])
    assert [segment.get("speaker") for segment in merged["segments"]] == [
        "g:0123abcd:s1", "x:0123abcd:s2", "p1:1", "p2:1", None,
    ]
    assert merged["language"] == "ja"
    assert [(s["start"], s["end"]) for s in merged["segments"]][-2:] == [(11.0, 12.0), (20.0, 27.0)]
    segments, language = _parse_segments(merged, language="ja", speaker_events=[])
    assert (len(segments), language) == (5, "ja")


# --- 話者名の割り当て -------------------------------------------------------


def _random_events(rng, count, seconds, names):
    return [{
        "event_type": rng.choice(["SPEAKER_START", "SPEAKER_END"]),
        "participant_name": rng.choice(names),
        "relative_timestamp_ms": rng.choice([rng.uniform(0, seconds * 1000), rng.randrange(seconds) * 1000]),
    } for _ in range(count)]


def _all_pairs_mapping(events, segments):
    """The definition: the range with the largest overlap, the earliest one on a tie."""
    names = []
    for segment in segments:
        best, best_overlap = "Unknown", 0.0
        for name, start, end in _speaking_ranges(events):
            overlap = max(0.0, min(segment["end"], end) - max(segment["start"], start))
            if overlap > best_overlap:
                best, best_overlap = name, overlap
        names.append(best)
    return names


def _all_pairs_votes(events, segments, ratio):
    totals, votes = {}, {}
    for segment in segments:
        cluster = segment["speaker_cluster"]
        totals[cluster] = totals.get(cluster, 0.0) + segment["end"] - segment["start"]
        for name, start, end in _speaking_ranges(events):
            overlap = max(0.0, min(segment["end"], end) - max(segment["start"], start))
            if overlap > 0:
                votes.setdefault(cluster, {}).setdefault(name, 0.0)
                votes[cluster][name] += overlap
    names = {}
    for cluster, total in totals.items():
        ranked = sorted((votes.get(cluster) or {}).items(), key=lambda item: (-item[1], item[0]))
        sure = ranked and ranked[0][0] != "Unknown" and total > 0 and ranked[0][1] / total >= ratio
        names[cluster] = ranked[0][0] if sure else "Unknown"
    return names


def test_lookup_by_time_gives_the_same_names_as_comparing_everything():
    rng = random.Random(24)
    for _ in range(150):
        events = _random_events(rng, rng.randrange(0, 60), 60, ["佐藤", "鈴木", "Unknown", "田中"])
        segments = []
        for _ in range(rng.randrange(1, 15)):
            start = rng.choice([rng.uniform(0, 60), float(rng.randrange(60))])
            segments.append({"start": start, "end": start + rng.choice([0.0, 1.0, rng.uniform(0, 9)]),
                             "text": "x", "speaker_cluster": rng.choice("abc")})
        expected = _all_pairs_mapping(events, segments)
        assert name_clusters_by_dom_vote(segments, events, min_overlap_ratio=0.2) == \
            _all_pairs_votes(events, segments, 0.2)
        assert [s["speaker"] for s in map_speakers_to_segments(events, segments)] == expected


def test_naming_a_day_long_meeting_takes_seconds_not_minutes():
    rng = random.Random(1)
    day = 24 * 3600
    events = []
    for index in range(85_000):
        at, name = index * day / 85_000 * 1000, f"参加者{rng.randrange(8)}"
        events += [
            {"event_type": "SPEAKER_START", "participant_name": name, "relative_timestamp_ms": at},
            {"event_type": "SPEAKER_END", "participant_name": name, "relative_timestamp_ms": at + 700},
        ]
    segments = [{"start": i * day / 8000, "end": i * day / 8000 + 9, "text": "x",
                 "speaker_cluster": f"c{i // 10}"} for i in range(8000)]
    started = time.perf_counter()
    names = name_clusters_by_dom_vote(segments, events)
    assert time.perf_counter() - started < 10
    assert len(names) == 800


# --- 録音結合のロック --------------------------------------------------------


@pytest.mark.asyncio
async def test_the_lock_is_renewed_while_a_long_recording_is_assembled(redis, monkeypatch):
    monkeypatch.setattr(recording_finalizer, "MASTER_LOCK_RENEW_SECONDS", 0.01)
    key = "finalizer:master:7"
    async with recording_finalizer.master_finalize_lock(7) as acquired:
        assert acquired is True
        redis.expiry[key] = 1  # almost expired
        await asyncio.sleep(0.05)
        assert redis.expiry[key] == recording_finalizer.MASTER_LOCK_TTL_SECONDS
        async with recording_finalizer.master_finalize_lock(7) as second:
            assert second is False
        assert key in redis.values  # the loser must not release it
    assert key not in redis.values


@pytest.mark.asyncio
async def test_the_lock_is_not_renewed_after_someone_else_took_over(redis, monkeypatch):
    monkeypatch.setattr(recording_finalizer, "MASTER_LOCK_RENEW_SECONDS", 0.01)
    key = "finalizer:master:7"
    async with recording_finalizer.master_finalize_lock(7):
        redis.values[key] = b"someone-else"
        redis.expiry[key] = 1
        await asyncio.sleep(0.05)
        assert redis.expiry[key] == 1
    assert redis.values[key] == b"someone-else"


@pytest.mark.asyncio
async def test_the_lock_is_released_when_assembly_fails(redis):
    with pytest.raises(ValueError):
        async with recording_finalizer.master_finalize_lock(7):
            raise ValueError("ffmpeg")
    assert redis.values == {}


# --- 議事録 -----------------------------------------------------------------


def _transcript(lines, text="発言です。"):
    head = "# 合宿\n\n## 会議メタ\n\n- 会議ID: google_meet/x\n\n## 文字起こし\n\n"
    body = "".join(
        f"- [L{i:04d} {drive_export._format_offset(i * 10)}] **佐藤（推定）**: {text}\n"
        for i in range(1, lines + 1)
    )
    return head, body


def _minutes_result(markdown, number):
    return {"generator": "kabosu", "reviewed": True, "markdown": markdown, "channel_id": "123",
            "job_id": f"job{number}", "generation_id": f"gen{number}", "review_sha256": f"rev{number}"}


@pytest.mark.asyncio
async def test_a_normal_transcript_is_sent_whole():
    head, body = _transcript(100)
    generate = AsyncMock(return_value=_minutes_result("本文", 1))
    with patch.object(drive_export, "generate_meeting_minutes", generate):
        result = await drive_export._generate_minutes("合宿", head + body, meeting_id=1, final_run_id="r")
    generate.assert_awaited_once_with("合宿", head + body, meeting_id=1, final_run_id="r")
    assert result == _minutes_result("本文", 1)


@pytest.mark.asyncio
async def test_a_very_long_transcript_gets_minutes_per_time_range(monkeypatch):
    monkeypatch.setattr(drive_export, "MINUTES_MAX_TRANSCRIPT_CHARS", 20_000)
    head, body = _transcript(1500)
    calls = []

    async def generate(title, transcript, *, meeting_id, final_run_id, wait_seconds):
        assert 0 < wait_seconds <= drive_export.MINUTES_RUN_SECONDS
        calls.append((title, transcript))
        return _minutes_result(f"## 要点\n\n{len(calls)}部の議事録", len(calls))

    with patch.object(drive_export, "generate_meeting_minutes", generate):
        result = await drive_export._generate_minutes("合宿", head + body, meeting_id=1, final_run_id="r")
    assert len(calls) == 3  # about 57,000 characters
    assert all(transcript.startswith(head) for _, transcript in calls)
    assert all(len(transcript) <= 20_000 + len(head) for _, transcript in calls)
    # Every line appears once, unchanged, so its ID still points at the full transcript.
    assert "".join(transcript.removeprefix(head) for _, transcript in calls) == body
    assert calls[0][0].startswith("合宿（1/3 00:10〜") and calls[-1][0].endswith("〜4:10:00）")
    assert (result["generator"], result["reviewed"], result["channel_id"]) == ("kabosu", True, "123")
    positions = [result["markdown"].index(f"# 議事録 {n}/3（") for n in range(1, 4)]
    assert positions == sorted(positions) and "3部の議事録" in result["markdown"]
    assert [part["generation_id"] for part in result["parts"]] == ["gen1", "gen2", "gen3"]


@pytest.mark.asyncio
async def test_all_pieces_share_the_time_one_export_may_take(monkeypatch):
    monkeypatch.setattr(drive_export, "MINUTES_MAX_TRANSCRIPT_CHARS", 20_000)
    clock = [0.0]
    monkeypatch.setattr(drive_export.time, "monotonic", lambda: clock[0])
    head, body = _transcript(1500)
    waits = []

    async def generate(title, transcript, *, meeting_id, final_run_id, wait_seconds):
        waits.append(wait_seconds)
        clock[0] += 1000
        return _minutes_result("本文", 1)

    with patch.object(drive_export, "generate_meeting_minutes", generate):
        with pytest.raises(MinutesGenerationError) as error:
            await drive_export._generate_minutes("合宿", head + body, meeting_id=1, final_run_id="r")
    assert error.value.retryable is True
    assert waits == [1800, 800]


def test_a_line_separator_inside_a_remark_does_not_lose_text(monkeypatch):
    monkeypatch.setattr(drive_export, "MINUTES_MAX_TRANSCRIPT_CHARS", 20_000)
    head, body = _transcript(1500, text="前半\u2028後半")
    pieces = drive_export._split_transcript(head + body)
    assert len(pieces) > 1
    assert "".join(piece.removeprefix(head) for _, piece in pieces) == body


def test_an_export_cut_off_by_a_restart_is_resumed():
    now = datetime(2026, 12, 23, 12, 0)
    started = lambda minutes: {"started_at": (now - timedelta(minutes=minutes)).isoformat()}
    assert drive_export.drive_export_is_stale(started(59), now=now) is False
    assert drive_export.drive_export_is_stale(started(61), now=now) is True
    assert drive_export.drive_export_is_stale({}, now=now) is True


# --- 長い処理と、ほかの会議 ---------------------------------------------------


@pytest.mark.asyncio
async def test_a_long_job_goes_on_without_holding_up_the_sweep():
    release, finished = asyncio.Event(), []

    async def job():
        await release.wait()
        finished.append(True)
        return True

    assert await sweeps._run_without_blocking(job(), wait_seconds=0.01, name="long") is False
    assert finished == [] and len(sweeps._long_jobs) == 1
    release.set()
    await asyncio.sleep(0.01)
    assert finished == [True] and not sweeps._long_jobs

    # Redis down: the lock fails open, so the name is what prevents a second copy.
    release.clear()
    assert await sweeps._run_without_blocking(job(), wait_seconds=0.01, name="long") is False
    for _ in range(3):
        assert await sweeps._run_without_blocking(job(), wait_seconds=0.01, name="long") is False
    assert len(sweeps._long_jobs) == 1
    release.set()
    await asyncio.sleep(0.01)
    assert finished == [True, True]

    async def short():
        return True

    assert await sweeps._run_without_blocking(short(), wait_seconds=1, name="short") is True


# --- 失敗と再開 ---------------------------------------------------------------


async def _run_failing(meeting, error, parts, monkeypatch, tmp_path):
    path, _ = _write_wav(tmp_path / "a.wav", 1)
    monkeypatch.setenv("DEFERRED_TRANSCRIPTION_MODEL", "gemini-3.5-flash")
    monkeypatch.setattr(final_transcription, "_download_recording_audio", AsyncMock(return_value=path))
    monkeypatch.setattr(final_transcription, "_convert_audio_to_wav", lambda *_: (path, "wav"))
    monkeypatch.setattr(final_transcription, "_plan_audio_parts", lambda *_: parts)
    monkeypatch.setattr(final_transcription, "_call_transcription_service", AsyncMock(side_effect=error))
    monkeypatch.setattr("meeting_api.transcription_dictionary.load_dictionary_snapshot", AsyncMock(return_value=[]))
    monkeypatch.setattr(final_transcription.attributes, "flag_modified", MagicMock())
    db = AsyncMock()
    db.execute = AsyncMock(side_effect=lambda statement, *_, **__: (
        MockResult(scalar_value=0) if "count(" in str(statement) else MockResult([meeting])
    ))
    with pytest.raises(HTTPException):
        await final_transcription.run_deferred_transcription(meeting.id, db, mode="replace")
    return meeting.data["final_transcription"], db


UNKNOWN = ProviderTranscriptionError(409, "unknown", code="unknown_manual_reconcile")


@pytest.mark.asyncio
@pytest.mark.parametrize("error", [UNKNOWN, ProviderTranscriptionError(502, "failed"), RuntimeError("bad json")])
async def test_only_a_run_in_parts_is_repeated_on_its_own(error, monkeypatch, tmp_path):
    from .test_final_transcription import _meeting_with_audio_master

    whole, _ = await _run_failing(_meeting_with_audio_master(), error, [], monkeypatch, tmp_path)
    assert (whole["retryable"], whole["resumable"]) == (False, False)
    assert whole["status"] == ("unknown_manual_reconcile" if error is UNKNOWN else "failed")

    in_parts, db = await _run_failing(_meeting_with_audio_master(), error, [(0, 8000), (8000, 16000)], monkeypatch, tmp_path)
    assert (in_parts["status"], in_parts["retryable"], in_parts["resumable"]) == ("failed", True, True)
    # Hours may have passed: what was saved meanwhile must not be overwritten.
    db.refresh.assert_awaited()

    tired = _meeting_with_audio_master()
    tired.data["final_transcription"] = {"status": "failed", "attempts": 4, "retryable": True}
    given_up, _ = await _run_failing(tired, error, [(0, 8000), (8000, 16000)], monkeypatch, tmp_path)
    assert (given_up["attempts"], given_up["retryable"]) == (5, False)


@pytest.mark.asyncio
async def test_a_failed_download_is_repeated_because_nothing_was_billed(monkeypatch, tmp_path):
    from .test_final_transcription import _meeting_with_audio_master

    provider = AsyncMock()
    meeting = _meeting_with_audio_master()
    monkeypatch.setenv("DEFERRED_TRANSCRIPTION_MODEL", "gemini-3.5-flash")
    monkeypatch.setattr(final_transcription, "_download_recording_audio", AsyncMock(side_effect=OSError("GCS")))
    monkeypatch.setattr(final_transcription, "_call_transcription_service", provider)
    monkeypatch.setattr("meeting_api.transcription_dictionary.load_dictionary_snapshot", AsyncMock(return_value=[]))
    monkeypatch.setattr(final_transcription.attributes, "flag_modified", MagicMock())
    db = AsyncMock()
    db.execute = AsyncMock(side_effect=lambda statement, *_, **__: (
        MockResult(scalar_value=0) if "count(" in str(statement) else MockResult([meeting])
    ))
    with pytest.raises(HTTPException):
        await final_transcription.run_deferred_transcription(meeting.id, db, mode="replace")
    state = meeting.data["final_transcription"]
    assert (state["status"], state["retryable"]) == ("failed", True)
    provider.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("error", [ProviderTranscriptionError(502, "failed"), ConnectionError("db down")])
async def test_the_lease_runs_out_when_the_failure_cannot_be_recorded(error, monkeypatch, tmp_path, lease):
    """Otherwise the meeting stays `running` until meeting-api is restarted."""
    from .test_final_transcription import _meeting_with_audio_master

    monkeypatch.setattr(final_transcription, "RUN_HEARTBEAT_SECONDS", 0.01)
    monkeypatch.setattr(final_transcription, "_reload_run", AsyncMock(side_effect=ConnectionError("db down")))
    with pytest.raises(ConnectionError):
        await _run_failing(_meeting_with_audio_master(), error, [(0, 8000), (8000, 16000)], monkeypatch, tmp_path)
    renewals = lease.await_count
    await asyncio.sleep(0.05)
    assert lease.await_count == renewals
