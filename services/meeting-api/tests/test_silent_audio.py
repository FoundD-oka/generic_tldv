"""だれも話していない録音・区間に、文字起こしの AI が書いた作り話を残さない。"""

from __future__ import annotations

import array
import wave
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import HTTPException

from meeting_api import drive_export, final_transcription
from meeting_api.final_transcription import (
    _drop_text_written_for_silence,
    _silent_ranges,
    _transcribe_master,
    run_deferred_transcription,
)
from meeting_api.meeting_minutes import nothing_was_said
from meeting_api.models import Transcription

from .conftest import MockResult
from .test_final_transcription import _meeting_with_audio_master

RATE = 16000
SPEECH, FAINT_SPEECH, DITHER, SILENCE = 4000, 40, 1, 0


def _write_wav(path, *stretches, channels=1):
    """`stretches` are (seconds, level) one after the other."""
    with wave.open(str(path), "wb") as wav_file:
        wav_file.setnchannels(channels)
        wav_file.setsampwidth(2)
        wav_file.setframerate(RATE)
        for seconds, level in stretches:
            wav_file.writeframes(array.array("h", [level, -level] * int(seconds * RATE * channels / 2)).tobytes())
    return str(path)


def _segment(start, end, text="はい。"):
    return {"start": start, "end": end, "text": text, "speaker": "g:0123abcd:s1"}


# --- 無音の測定 -------------------------------------------------------------


def test_only_long_stretches_without_speech_count_as_silent(tmp_path):
    path = _write_wav(
        tmp_path / "a.wav",
        (70, SILENCE), (30, SPEECH), (59, SILENCE), (10, SPEECH), (61, DITHER), (5, SPEECH), (600.05, 140),
    )
    ranges = _silent_ranges(path, "wav")
    assert ranges == [(0.0, 70.0), (169.0, 230.0), (235.0, pytest.approx(835.05))]


@pytest.mark.parametrize("stretches", [
    # Meeting 165: remarks at level 20-100 between louder ones, for however long.
    [(5, SPEECH), (40, FAINT_SPEECH), (5, SPEECH), (300, FAINT_SPEECH), (5, SPEECH)],
    # Digital silence, but not long enough to rule out a drifted timestamp.
    [(5, SPEECH), (59, DITHER), (5, SPEECH)],
    # A quiet voice from beginning to end, or once the others have finished.
    [(300, 300)],
    [(30, SPEECH), (300, 300)],
])
def test_a_quiet_voice_is_not_silence(tmp_path, stretches):
    assert _silent_ranges(_write_wav(tmp_path / "a.wav", *stretches), "wav") == []


def test_a_short_noise_does_not_end_the_silence_after_a_meeting(tmp_path):
    """Meeting 170: 59 s, a noise of 0.7 s, then nine minutes."""
    path = _write_wav(tmp_path / "a.wav", (100, SPEECH), (59, DITHER), (0.7, SPEECH), (540, DITHER))
    assert _silent_ranges(path, "wav") == [(100.0, 159.0), (159.7, 699.7)]


def test_noises_before_a_meeting_are_treated_the_same(tmp_path):
    path = _write_wav(tmp_path / "a.wav", (1, SPEECH), (30, SILENCE), (2, SPEECH), (40, SILENCE), (100, SPEECH))
    assert _silent_ranges(path, "wav") == [(1.0, 31.0), (33.0, 73.0)]


def test_silence_is_listed_once_when_part_of_it_is_digital(tmp_path):
    """Listed twice, it would count twice against a remark that reaches into it."""
    path = _write_wav(tmp_path / "a.wav", (100, SPEECH), (70, DITHER), (30, 140))
    assert _silent_ranges(path, "wav") == [(100.0, 200.0)]


@pytest.mark.parametrize("tail", [
    [(50, SILENCE), (3, SPEECH), (50, SILENCE)],  # three seconds can be a sentence
    [(50, SILENCE), (1, SPEECH), (15, SILENCE), (1, SPEECH), (50, SILENCE)],  # a conversation with pauses
    [(59, SILENCE)],
])
def test_speech_with_pauses_at_the_end_is_not_silence(tmp_path, tail):
    assert _silent_ranges(_write_wav(tmp_path / "a.wav", (100, SPEECH), *tail), "wav") == []


@pytest.mark.parametrize("seconds,level", [(5, DITHER), (5, SILENCE), (300, 7), (740, 145)])
def test_a_recording_without_any_audible_sound_is_silent_as_a_whole(tmp_path, seconds, level):
    """Meetings 155 (peak 7) and 166 (faint noise up to level 145)."""
    path = _write_wav(tmp_path / "a.wav", (seconds, level))
    assert _silent_ranges(path, "wav") == [(0.0, seconds)]


def test_stereo_is_measured_on_the_same_clock(tmp_path):
    path = _write_wav(tmp_path / "a.wav", (10, SPEECH), (65, SILENCE), channels=2)
    assert _silent_ranges(path, "wav") == [(10.0, 75.0)]


def test_what_cannot_be_measured_is_not_called_silent(tmp_path):
    broken = tmp_path / "broken.wav"
    broken.write_bytes(b"not audio")
    assert _silent_ranges(str(broken), "wav") == []
    assert _silent_ranges(str(broken), "mp3") == []
    assert _silent_ranges(_write_wav(tmp_path / "empty.wav"), "wav") == []


# --- 作り話の除外 -----------------------------------------------------------

# Silent before 398 s and from 2397 s to the end at 2939 s (meetings 168 and 170).
RANGES, DURATION = [(0.0, 398.0), (2397.0, 2939.0)], 2939.0


@pytest.mark.parametrize("segment", [
    _segment(0, 6),
    _segment(390, 395),
    _segment(2614, 2660, "なんとか勝利を目指していきたい"),
    _segment(2930, 2939.5),
    # Starts in the last real second and goes on for minutes: 400 characters in 3 seconds.
    _segment(2394, 2614, "架空学園さん" + "強豪チームです。" * 50),
    # Two audible seconds and the margin: 5 s, but 20 characters for each of them.
    _segment(2395, 2420, "あ" * 100),
])
def test_text_written_for_silence_is_dropped(segment):
    real = _segment(1000, 1003, "本物の発言")
    result = {"segments": [real, segment], "text": "全文", "language": "ja"}
    kept, dropped = _drop_text_written_for_silence(result, RANGES, DURATION)
    assert (kept["segments"], dropped, kept["text"], kept["language"]) == ([real], 1, "", "ja")


def test_a_noise_in_the_silence_leaves_room_for_a_remark_but_not_for_a_story():
    ranges = [(0.0, 180.0), (181.5, 361.5)]
    story, remark = _segment(100, 280, "作り話です。" * 200), _segment(178, 183, "失礼します。")
    kept, dropped = _drop_text_written_for_silence({"segments": [story, remark]}, ranges, 361.5)
    assert (kept["segments"], dropped) == ([remark], 1)


@pytest.mark.parametrize("segment", [
    _segment(396, 400, "おはようございます。"),
    _segment(398, 398, "お疲れさまです、聞こえていますでしょうか。"),
    # The last real words, with a timestamp that runs into the silence.
    _segment(2391, 2399, "はい。ありがとうございました。では、資料は、あとで共有しますので"),
    _segment(2396, 2500, "ありがとうございました。"),
    # Somebody talks fast (10 characters a second) until the very end.
    _segment(2395, 2420, "あ" * 50),
    # The timestamp has drifted by two seconds.
    _segment(2399, 2401, "失礼します。"),
    # Mostly audible, so the length of the text says nothing.
    _segment(2380, 2405, "あ" * 400),
    _segment(2000, 2030, "本物の発言" * 40),
])
def test_real_words_next_to_silence_are_kept(segment):
    result = {"segments": [segment]}
    assert _drop_text_written_for_silence(result, RANGES, DURATION) == (result, 0)


def test_segments_without_usable_times_are_left_to_the_existing_checks():
    result = {"segments": [{"text": "時刻なし"}, {"start": None, "end": 3, "text": "壊れた時刻"}]}
    assert _drop_text_written_for_silence(result, RANGES, DURATION) == (result, 0)


# --- 文字起こし全体 ---------------------------------------------------------


@pytest.fixture
def transcribe(monkeypatch, tmp_path):
    """Run the whole job on a WAV and return (meeting state, stored rows, provider)."""
    monkeypatch.setenv("KABOSU_POST_MEETING_PACKAGE_ENABLED", "true")
    monkeypatch.setenv("DEFERRED_TRANSCRIPTION_MODEL", "gemini-3.5-flash")
    monkeypatch.setattr("meeting_api.transcription_dictionary.load_dictionary_snapshot", AsyncMock(return_value=[]))
    monkeypatch.setattr("meeting_api.voiceprint_matching.run_voiceprint_matching_followup", AsyncMock())
    monkeypatch.setattr(final_transcription, "_clear_live_transcript_cache", AsyncMock(return_value=True))
    monkeypatch.setattr(final_transcription, "_publish_transcript_finalized", AsyncMock())
    monkeypatch.setattr(final_transcription.attributes, "flag_modified", MagicMock())

    async def run(path, response, meeting=None, existing_rows=0):
        meeting = meeting or _meeting_with_audio_master()
        meeting.data["calendar_event"] = {"source": "google_calendar", "title": "案件定例"}
        provider = AsyncMock(return_value=response)
        monkeypatch.setattr(final_transcription, "_download_recording_audio", AsyncMock(return_value=path))
        monkeypatch.setattr(final_transcription, "_convert_audio_to_wav", lambda *_: (path, "wav"))
        monkeypatch.setattr(final_transcription, "_call_transcription_service", provider)
        db = AsyncMock()
        db.add = MagicMock()
        db.execute = AsyncMock(side_effect=lambda statement, *_, **__: (
            MockResult(scalar_value=existing_rows) if "count(" in str(statement) else MockResult([meeting])
        ))
        await run_deferred_transcription(meeting.id, db, mode="replace")
        rows = [call.args[0] for call in db.add.call_args_list if isinstance(call.args[0], Transcription)]
        return meeting, rows, provider

    return run


INVENTED = {"language": "ja", "text": "作り話", "segments": [_segment(0, 5, "本日のゲストのご紹介です。")]}


@pytest.mark.asyncio
async def test_a_silent_meeting_ends_without_transcript_minutes_or_document(transcribe, tmp_path, monkeypatch):
    path = _write_wav(tmp_path / "a.wav", (300, 7))
    meeting, rows, provider = await transcribe(path, INVENTED)
    state = meeting.data["final_transcription"]
    provider.assert_not_awaited()
    assert rows == []
    assert (state["status"], state["segment_count"], state["speakers"]) == ("succeeded", 0, [])
    assert not state.get("provider_started_at")

    upload, generate, notify = AsyncMock(), AsyncMock(), AsyncMock()
    monkeypatch.setattr(drive_export, "upload_markdown_to_drive", upload)
    monkeypatch.setattr(drive_export, "generate_meeting_minutes", generate)
    monkeypatch.setattr(drive_export, "send_drive_export_completed_hook", notify)
    assert meeting.data["drive_export"]["status"] == "queued"
    db = AsyncMock()
    db.execute.return_value = MockResult([meeting])
    result = await drive_export.run_drive_export(meeting.id, db)
    assert result == {"status": "skipped", "reason": "no_speech"}
    export = meeting.data["drive_export"]
    # `skipped` is what takes it out of the queue that the sweep works through.
    assert (export["status"], export["skipped_reason"], export["retryable"]) == ("skipped", "no_speech", False)
    for never in (upload, generate, notify):
        never.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_later_transcription_with_words_is_delivered_after_all(transcribe, tmp_path):
    meeting, _, _ = await transcribe(_write_wav(tmp_path / "a.wav", (300, 7)), INVENTED)
    meeting.data["drive_export"].update(status="skipped", skipped_reason="no_speech")
    spoken = _write_wav(tmp_path / "b.wav", (30, SPEECH))
    meeting, rows, _ = await transcribe(spoken, INVENTED, meeting)
    assert len(rows) == 1
    assert meeting.data["drive_export"]["status"] == "queued"


@pytest.mark.asyncio
async def test_only_what_was_said_is_stored_when_people_leave_before_the_bot(transcribe, tmp_path):
    path = _write_wav(tmp_path / "a.wav", (100, SPEECH), (600, DITHER))
    real = [_segment(1, 5, "始めます。"), _segment(95, 101, "ありがとうございました。")]
    invented = [_segment(105, 110, "ラジオ第13回です。"), _segment(640, 700, "閉会のご挨拶をお願いします。")]
    meeting, rows, provider = await transcribe(
        path, {"language": "ja", "text": "全部", "segments": [*real, *invented]},
    )
    provider.assert_awaited_once()
    assert [row.text for row in rows] == ["始めます。", "ありがとうございました。"]
    state = meeting.data["final_transcription"]
    assert (state["segment_count"], state["silent_text_dropped"]) == (2, 2)


@pytest.mark.asyncio
async def test_nothing_comes_back_when_every_segment_was_invented(transcribe, tmp_path):
    """The provider's `text` is a fallback for results without segments."""
    path = _write_wav(tmp_path / "a.wav", (1, SPEECH), (300, SILENCE))
    meeting, rows, _ = await transcribe(
        path, {"language": "ja", "text": "作り話", "segments": [_segment(50, 60, "作り話")]},
    )
    assert rows == []
    assert meeting.data["final_transcription"]["silent_text_dropped"] == 1


@pytest.mark.asyncio
async def test_a_noise_does_not_bring_the_made_up_story_back(transcribe, tmp_path):
    path = _write_wav(tmp_path / "a.wav", (180, SILENCE), (1.5, SPEECH), (180, SILENCE))
    story = {"language": "ja", "segments": [_segment(100, 280, "作り話です。" * 200)]}
    meeting, rows, _ = await transcribe(path, story)
    assert rows == []
    assert meeting.data["final_transcription"]["segment_count"] == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("stretches", [[(300, SILENCE)], [(1, SPEECH), (300, SILENCE)]])
async def test_existing_rows_survive_and_the_reason_is_named(transcribe, tmp_path, stretches):
    """The recording may have failed while live transcription worked."""
    path = _write_wav(tmp_path / "a.wav", *stretches)
    meeting = _meeting_with_audio_master()
    with pytest.raises(HTTPException):
        await transcribe(path, {"language": "ja", "segments": [_segment(50, 60, "作り話")]}, meeting, existing_rows=12)
    state = meeting.data["final_transcription"]
    assert (state["status"], state["error_code"], state["retryable"]) == ("failed", "no_speech_in_recording", False)
    assert "existing 12 transcription row(s) preserved" in state["last_error"]


@pytest.mark.asyncio
async def test_transcription_goes_on_when_loudness_cannot_be_measured(transcribe, tmp_path, monkeypatch):
    path = _write_wav(tmp_path / "a.wav", (300, SILENCE))
    import numpy

    monkeypatch.setattr(numpy, "frombuffer", MagicMock(side_effect=ValueError("bad buffer")))
    _, rows, provider = await transcribe(path, INVENTED)
    provider.assert_awaited_once()
    assert len(rows) == 1


@pytest.mark.asyncio
async def test_silent_parts_of_a_long_recording_are_not_sent(tmp_path, monkeypatch):
    monkeypatch.setattr(final_transcription, "_extend_run_lease", AsyncMock(return_value=True))
    monkeypatch.setattr(final_transcription, "_load_part_result", AsyncMock(return_value=None))
    monkeypatch.setattr(final_transcription, "_save_part_result", AsyncMock())
    provider = AsyncMock(return_value={"language": "ja", "segments": [_segment(1, 2)]})
    monkeypatch.setattr(final_transcription, "_call_transcription_service", provider)
    path = _write_wav(tmp_path / "a.wav", (70, SPEECH), (150, DITHER), (50, SPEECH))
    parts = [(0, 90 * RATE), (90 * RATE, 180 * RATE), (180 * RATE, 270 * RATE)]
    result, keys = await _transcribe_master(
        path, "wav", parts, meeting_id=1, run_id="r", source_path="m.webm",
        language="ja", prompt=None, silent_ranges=_silent_ranges(path, "wav"),
    )
    assert provider.await_count == len(keys) == 2
    assert [seg["start"] for seg in result["segments"]] == [1.0, 181.0]


@pytest.mark.asyncio
async def test_the_whole_job_leaves_silent_parts_out(transcribe, tmp_path, monkeypatch):
    monkeypatch.setattr(final_transcription, "_extend_run_lease", AsyncMock(return_value=True))
    monkeypatch.setattr(final_transcription, "_load_part_result", AsyncMock(return_value=None))
    monkeypatch.setattr(final_transcription, "_save_part_result", AsyncMock())
    monkeypatch.setattr(final_transcription, "_delete_part_results", AsyncMock())
    parts = [(0, 90 * RATE), (90 * RATE, 180 * RATE)]
    monkeypatch.setattr(final_transcription, "_plan_audio_parts", lambda *_: parts)
    path = _write_wav(tmp_path / "a.wav", (70, SPEECH), (110, DITHER))
    _, rows, provider = await transcribe(path, {"language": "ja", "segments": [_segment(1, 2)]})
    provider.assert_awaited_once()
    assert [row.start_time for row in rows] == [1.0]


@pytest.mark.parametrize("final,empty", [
    ({"status": "succeeded", "segment_count": 0}, True),
    ({"status": "succeeded", "segment_count": 3}, False),
    ({"status": "succeeded"}, False),
    # Being transcribed again: the count is the one of the previous run.
    ({"status": "running", "segment_count": 0}, False),
    ({"status": "failed", "segment_count": 0}, False),
])
def test_only_a_finished_transcription_without_lines_ends_the_delivery(final, empty):
    assert nothing_was_said({"final_transcription": final}) is empty
