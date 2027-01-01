import io
import re
import sys
from pathlib import Path

import httpx
import numpy as np
import pytest
import soundfile as sf

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from haas_transcriber import bridge  # noqa: E402
from haas_transcriber.bridge import Piece, TimeMap  # noqa: E402
from haas_transcriber.pipeline import Turn  # noqa: E402

UNIQUE_CLUSTER = re.compile(r"^g:[0-9a-f]{8}:s\d+$")  # what meeting-api treats as one voice per request


def test_plan_pieces_joins_short_pauses_and_shortens_long_ones():
    turns = [Turn(1.0, 3.0, 0), Turn(3.5, 5.0, 1), Turn(60.0, 62.0, 0)]
    pieces = bridge.plan_pieces(turns, 100.0, padding=0.3, max_gap=2.0)
    assert pieces == [Piece(0.7, 5.3, 0.7), Piece(59.7, 62.3, 7.3)]
    # 37.7 s of trailing silence also becomes 2 s.
    assert bridge.condensed_duration(pieces, 100.0) == pytest.approx(7.3 + 2.6 + 2.0)


def test_plan_pieces_without_speech_is_empty():
    assert bridge.plan_pieces([], 30.0) == []
    assert bridge.plan_pieces([], 30.0, level=np.zeros(300)) == []


def test_plan_pieces_keeps_sound_the_diarizer_missed():
    level = np.zeros(1000)  # 100 s of digital silence...
    level[300:310] = 25.0  # ...except a faint remark at 30-31 s, outside every turn
    level[700:705] = 4.0  # and a little noise that still counts as digital silence
    pieces = bridge.plan_pieces([Turn(1.0, 3.0, 0)], 100.0, level=level, padding=0.3, max_gap=2.0)
    assert pieces == [Piece(0.7, 3.3, 0.7), Piece(29.7, 31.3, 5.3)]


def test_plan_pieces_does_not_shorten_quiet_sound_between_turns():
    level = np.full(600, 30.0)  # a room that is never digitally silent
    pieces = bridge.plan_pieces([Turn(5.0, 6.0, 0), Turn(40.0, 41.0, 1)], 60.0, level=level)
    assert pieces == [Piece(0.0, 60.0, 0.0)]


def test_frame_levels_match_meeting_api_units():
    rate = 16000
    ints = np.full(rate, 1000, dtype=np.int16)
    floats = ints.astype(np.float32) / 32768
    assert bridge.frame_levels(ints, rate) == pytest.approx(np.full(10, 1000.0))
    assert bridge.frame_levels(floats, rate) == pytest.approx(np.full(10, 1000.0))
    assert len(bridge.frame_levels(ints[:1700], rate)) == 2  # a partial last frame counts


def test_build_condensed_keeps_speech_and_replaces_long_pauses_with_silence():
    rate = 100
    audio = np.arange(1, 10001, dtype=np.float32)  # 100 s, every sample distinct
    pieces = [Piece(10.0, 12.0, 2.0), Piece(50.0, 51.0, 6.0)]
    out = bridge.build_condensed(audio, pieces, rate=rate, max_gap=2.0)
    assert len(out) == round(bridge.condensed_duration(pieces, 100.0, 2.0) * rate)
    assert np.all(out[:200] == 0)
    assert np.array_equal(out[200:400], audio[1000:1200])
    assert np.all(out[400:600] == 0)
    assert np.array_equal(out[600:700], audio[5000:5100])
    assert np.all(out[700:] == 0)


def test_time_map_moves_times_back_to_the_recording():
    tmap = TimeMap([Piece(10.0, 12.0, 2.0), Piece(50.0, 51.0, 6.0)])
    assert tmap.to_orig(3.0, side="start") == pytest.approx(11.0)
    assert tmap.to_orig(6.5, side="end") == pytest.approx(50.5)
    # A segment inside one piece keeps its length.
    assert tmap.map_segment(2.5, 3.5) == pytest.approx((10.5, 11.5))


def test_segment_across_a_shortened_long_pause_keeps_the_side_with_more_speech():
    tmap = TimeMap([Piece(10.0, 12.0, 2.0), Piece(50.0, 51.0, 6.0)])
    start, end = tmap.map_segment(2.0, 6.2)  # 2 s of the first piece, 0.2 s of the second
    assert (start, end) == pytest.approx((10.0, 12.0))


def test_segment_across_a_short_pause_spans_it():
    tmap = TimeMap([Piece(10.0, 12.0, 2.0), Piece(20.0, 22.0, 6.0)])
    assert tmap.map_segment(3.0, 7.0) == pytest.approx((11.0, 21.0))


def test_segment_wholly_in_a_shortened_pause_snaps_to_the_nearest_speech():
    tmap = TimeMap([Piece(10.0, 12.0, 2.0), Piece(50.0, 53.0, 6.0)])
    start, end = tmap.map_segment(5.2, 5.8)  # nearer the start of the second piece (6.0) than the end of the first (4.0)
    assert (start, end) == pytest.approx((50.0, 50.6))
    start, end = tmap.map_segment(4.1, 4.6)
    assert (start, end) == pytest.approx((11.5, 12.0))


def test_assign_speakers_uses_clear_overlap_then_the_cluster_majority():
    turns = [Turn(0.0, 10.0, 0), Turn(10.0, 20.0, 1), Turn(20.0, 30.0, 0)]
    segments = [
        {"start": 1.0, "end": 9.0, "speaker": "a"},  # clearly speaker 0
        {"start": 11.0, "end": 19.0, "speaker": "b"},  # clearly speaker 1
        {"start": 8.0, "end": 12.0, "speaker": "a"},  # half and half: cluster "a" is speaker 0
        {"start": 21.0, "end": 29.0, "speaker": "b"},  # clearly speaker 0, whatever its cluster says
    ]
    assert bridge.assign_speakers(segments, turns) == [0, 1, 0, 0]


def test_remap_result_gives_meeting_wide_ids_on_the_recording_timeline():
    pieces = [Piece(100.0, 110.0, 2.0), Piece(700.0, 710.0, 14.0)]
    turns = [Turn(100.3, 109.7, 0), Turn(700.3, 709.7, 0)]
    # The worker names the same voice differently in its two 5-minute clips.
    result = {
        "language": "ja", "language_probability": 1.0, "duration": 26.0, "text": "x",
        "segments": [
            {"id": 0, "start": 3.0, "end": 8.0, "text": "前半です", "speaker": "g:aaaaaaaa:s1"},
            {"id": 1, "start": 15.0, "end": 20.0, "text": "後半です", "speaker": "g:bbbbbbbb:s1"},
        ],
    }
    out = bridge.remap_result(result, pieces, turns, duration=1800.0, salt="0123abcd")
    assert [s["text"] for s in out["segments"]] == ["前半です", "後半です"]
    assert [(s["start"], s["end"]) for s in out["segments"]] == [(101.0, 106.0), (701.0, 706.0)]
    assert {s["speaker"] for s in out["segments"]} == {"g:0123abcd:s1"}
    assert all(UNIQUE_CLUSTER.match(s["speaker"]) for s in out["segments"])
    assert out["duration"] == 1800.0
    assert out["text"] == "前半です 後半です"
    assert out["language"] == "ja" and out["language_probability"] == 1.0


# --- the bridged HTTP route ---------------------------------------------------------------


TALK = [(10.0, 20.0), (20.5, 30.0), (400.0, 410.0)]


def _wav(seconds, rate=16000, loud=None):
    """A tone where people talk (everywhere by default), digital silence elsewhere."""
    buf = io.BytesIO()
    t = np.arange(int(seconds * rate)) / rate
    tone = 0.1 * np.sin(2 * np.pi * 220 * t)
    if loud is not None:
        mask = np.zeros(len(t), dtype=bool)
        for a, b in loud:
            mask[int(a * rate): int(b * rate)] = True
        tone = np.where(mask, tone, 0.0)
    sf.write(buf, tone.astype(np.float32), rate, format="WAV", subtype="PCM_16")
    return buf.getvalue()


@pytest.fixture
def bridged(monkeypatch):
    monkeypatch.setenv("HAAS_WARMUP", "0")
    from fastapi.testclient import TestClient

    from haas_transcriber import server

    monkeypatch.setattr(server, "UPSTREAM_URL", "http://worker.test/v1/audio/transcriptions")
    monkeypatch.setattr(server, "API_TOKEN", "local-only-token")
    seen = {}
    state = {"turns": [Turn(10.0, 20.0, 0), Turn(20.5, 30.0, 1), Turn(400.0, 410.0, 0)],
             "reply": None, "raise": None}
    monkeypatch.setattr(server, "_speech_turns", lambda audio: state["turns"])

    def handler(request: httpx.Request) -> httpx.Response:
        if state["raise"]:
            raise state["raise"]
        body = request.read()
        seen["headers"] = dict(request.headers)
        seen["body"] = body
        if state["reply"]:
            return state["reply"]
        return httpx.Response(200, json={
            "text": "", "language": "ja", "language_probability": 1.0, "duration": 27.0,
            "segments": [
                {"id": 0, "start": 2.0, "end": 12.0, "text": "最初の人", "speaker": "g:11111111:s1"},
                {"id": 1, "start": 13.0, "end": 21.0, "text": "次の人", "speaker": "g:11111111:s2"},
                {"id": 2, "start": 24.0, "end": 33.0, "text": "最初の人がまた", "speaker": "g:22222222:s1"},
            ],
        })

    real_client = httpx.AsyncClient
    monkeypatch.setattr(server.httpx, "AsyncClient",
                        lambda **kw: real_client(transport=httpx.MockTransport(handler), **kw))
    return TestClient(server.app), seen, state


def _post(c, seconds=600, loud=TALK, **headers):
    return c.post(
        "/v1/audio/transcriptions",
        headers={"Authorization": "Bearer worker-token", "X-Transcription-Tier": "deferred", **headers},
        files={"file": ("recording.wav", _wav(seconds, loud=loud), "audio/wav")},
        data={"model": "gemini-3.5-flash", "transcription_tier": "deferred", "language": "ja",
              "prompt": "<lexical_hints_json>[]</lexical_hints_json>"},
    )


def test_bridge_sends_only_speech_and_passes_the_request_on(bridged):
    c, seen, _ = bridged
    r = _post(c)
    assert r.status_code == 200, r.text
    # The caller's own credential and form fields reach the worker unchanged.
    assert seen["headers"]["authorization"] == "Bearer worker-token"
    assert seen["headers"]["x-transcription-tier"] == "deferred"
    body = seen["body"]
    for field, value in (("model", b"gemini-3.5-flash"), ("language", b"ja"),
                         ("transcription_tier", b"deferred"), ("prompt", b"<lexical_hints_json>[]")):
        assert b'name="' + field.encode() + b'"' in body and value in body
    # 600 s in, about 2 + 20.6 + 2 + 10.6 + 2 s out.
    wav = body[body.index(b"RIFF"):]
    sent_seconds = (len(wav) - 44) / 2 / 16000
    assert 36 < sent_seconds < 38


def test_bridge_returns_the_recording_timeline_and_one_id_per_voice(bridged):
    c, _, _ = bridged
    out = _post(c).json()
    segs = out["segments"]
    assert [s["text"] for s in segs] == ["最初の人", "次の人", "最初の人がまた"]
    # Sent audio: 2 s pause, then 9.7-30.3 s at 2.0, 2 s pause, then 399.7-410.3 s at 24.6.
    assert [(s["start"], s["end"]) for s in segs] == [
        pytest.approx((9.7, 19.7)), pytest.approx((20.7, 28.7)), pytest.approx((399.7, 408.1))]
    assert segs[0]["speaker"] == segs[2]["speaker"] != segs[1]["speaker"]
    assert all(UNIQUE_CLUSTER.match(s["speaker"]) for s in segs)
    assert out["duration"] == pytest.approx(600.0)
    assert out["bridge"]["speakers"] == 2
    assert out["bridge"]["recording_seconds"] == pytest.approx(600.0)


def test_bridge_relays_worker_errors_unchanged(bridged):
    c, _, state = bridged
    state["reply"] = httpx.Response(503, json={"detail": {"code": "admission_timeout", "message": "busy"}})
    r = _post(c)
    assert r.status_code == 503
    assert r.json()["detail"]["code"] == "admission_timeout"


def test_bridge_reports_an_unknown_result_when_the_worker_connection_breaks(bridged):
    c, _, state = bridged
    state["raise"] = httpx.ReadTimeout("slow")
    r = _post(c)
    assert r.status_code == 504
    assert r.json()["detail"]["code"] == "unknown_manual_reconcile"


def test_bridge_reports_an_unreachable_worker(bridged):
    c, _, state = bridged
    state["raise"] = httpx.ConnectError("refused")
    r = _post(c)
    assert r.status_code == 503
    assert r.json()["detail"]["code"] == "upstream_unavailable"


def test_bridge_passes_the_recording_on_unchanged_when_diarization_fails(bridged, monkeypatch):
    c, seen, state = bridged
    from haas_transcriber import server

    def broken(audio):
        raise RuntimeError("diarizer crashed")

    monkeypatch.setattr(server, "_speech_turns", broken)
    r = _post(c, seconds=60)
    assert r.status_code == 200
    wav = seen["body"][seen["body"].index(b"RIFF"):]
    assert (len(wav) - 44) / 2 / 16000 == pytest.approx(60.0, abs=0.01)
    # The worker's answer comes back as it was.
    assert r.json()["segments"][0]["speaker"] == "g:11111111:s1"
    assert "bridge" not in r.json()


@pytest.mark.parametrize("loud", [[], [(3.0, 9.0)]])
def test_bridge_passes_the_recording_on_unchanged_without_speech_turns(bridged, loud):
    # Without turns there is no speaker to give, so the worker's own answer is kept.
    c, seen, state = bridged
    state["turns"] = []
    r = _post(c, seconds=30, loud=loud)
    assert r.status_code == 200
    wav = seen["body"][seen["body"].index(b"RIFF"):]
    assert (len(wav) - 44) / 2 / 16000 == pytest.approx(30.0, abs=0.01)


def test_haas_models_still_need_the_local_token(bridged):
    c, _, _ = bridged
    r = c.post("/v1/audio/transcriptions", headers={"Authorization": "Bearer worker-token"},
               files={"file": ("a.wav", _wav(1))}, data={"model": "haas-ja-v1.5"})
    assert r.status_code == 401
