import io
import sys
import textwrap
from pathlib import Path

import numpy as np
import pytest
import soundfile as sf

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from haas_transcriber import realtime  # noqa: E402
from haas_transcriber.realtime import (  # noqa: E402
    ClipDecoder,
    DecoderError,
    Phrase,
    segments_for,
    split_phrases,
    whisper_response,
)

RATE = 16_000


def _speech(seconds, level=0.1, seed=0):
    rng = np.random.default_rng(seed)
    return (rng.standard_normal(int(seconds * RATE)) * level).astype(np.float32)


def _silence(seconds, level=0.0005, seed=1):
    rng = np.random.default_rng(seed)
    return (rng.standard_normal(int(seconds * RATE)) * level).astype(np.float32)


def _audio(*parts):
    """('s', seconds) for speech and ('q', seconds) for a pause."""
    out = []
    for i, (kind, seconds) in enumerate(parts):
        out.append(_speech(seconds, seed=i) if kind == "s" else _silence(seconds, seed=i))
    return np.concatenate(out)


def _spans(*parts):
    """The speech of _audio(*parts) as sample spans (what the VAD would find)."""
    out, pos = [], 0
    for kind, seconds in parts:
        n = int(seconds * RATE)
        if kind == "s":
            out.append((pos, pos + n))
        pos += n
    return out


def _energy_spans(audio, rate=RATE, pause=0.3):
    """A stand-in for Silero on synthetic noise bursts."""
    frame = rate // 50
    loud = [float(np.sqrt(np.mean(audio[i:i + frame] ** 2))) > 0.01 for i in range(0, len(audio), frame)]
    spans = []
    for i, on in enumerate(loud):
        if not on:
            continue
        if spans and i * frame - spans[-1][1] < pause * rate:
            spans[-1][1] = (i + 1) * frame
        else:
            spans.append([i * frame, (i + 1) * frame])
    return [tuple(x) for x in spans]


def test_split_in_the_middle_of_pauses():
    parts = (("q", 0.4), ("s", 2.1), ("q", 0.5), ("s", 2.0), ("q", 0.6))
    audio = _audio(*parts)
    first, second = split_phrases(audio, spans=_spans(*parts))
    assert (first.speech_start, first.speech_end) == (int(0.4 * RATE), int(2.5 * RATE))
    assert (second.speech_start, second.speech_end) == (int(3.0 * RATE), int(5.0 * RATE))
    # The phrases tile the audio, split in the middle of the pause.
    assert first.start == 0 and second.end == len(audio)
    assert first.end == second.start == int(2.75 * RATE)


def test_every_sample_is_decoded_once():
    parts = (("q", 0.3), ("s", 0.7), ("q", 0.45), ("s", 0.3), ("q", 0.9), ("s", 1.1), ("q", 0.2))
    audio = _audio(*parts)
    phrases = split_phrases(audio, spans=_spans(*parts) + [(len(audio) - 10, len(audio) + 500)])
    assert phrases[0].start == 0 and phrases[-1].end == len(audio)
    assert all(a.end == b.start for a, b in zip(phrases, phrases[1:]))
    assert all(p.start <= p.speech_start <= p.speech_end <= p.end for p in phrases)


def test_audio_without_speech_is_one_phrase():
    audio = _silence(3.0)
    assert split_phrases(audio, spans=[]) == [Phrase(0, len(audio), 0, len(audio))]
    assert split_phrases(np.zeros(0, dtype=np.float32), spans=[]) == []


def test_silero_finds_no_speech_in_silence_and_keeps_torch_threads():
    import torch

    threads = torch.get_num_threads()
    audio = np.zeros(2 * RATE, dtype=np.float32)
    assert realtime.speech_spans(audio) == []
    assert split_phrases(audio) == [Phrase(0, len(audio), 0, len(audio))]
    assert torch.get_num_threads() == threads  # silero_vad sets 1 on import; the diarizer needs more


def test_last_segment_stays_open_when_speech_may_be_starting():
    phrases = [Phrase(0, 16000, 1000, 12000), Phrase(16000, 40000, 17000, 32000)]
    segs = segments_for(phrases, ["一", "二"], duration=2.5)
    assert segs[1]["end"] == 2.5  # 0.5 s of quiet at the end: a word may be starting
    segs = segments_for([Phrase(0, 40000, 1000, 28000)], ["一"], duration=2.5)
    assert segs[0]["end"] == 1.75  # 0.75 s of quiet: a real pause


def test_made_up_speaker_tags_are_removed():
    segs = segments_for([Phrase(0, 16000, 0, 8000), Phrase(16000, 32000, 16000, 24000)],
                        ["関/感じで出しますか。", "/"], duration=4.0)
    assert [s["text"] for s in segs] == ["感じで出しますか。"]


def test_segments_and_response_shape():
    phrases = [Phrase(0, 16000, 2400, 14000), Phrase(16000, 40000, 18000, 38000), Phrase(40000, 58000, 41000, 47000)]
    segments = segments_for(phrases, ["こんにちは。", "", " 次です "], duration=3.625)
    assert [s["text"] for s in segments] == ["こんにちは。", "次です"]
    assert segments[0]["start"] == pytest.approx(0.15) and segments[0]["end"] == pytest.approx(0.875)
    assert [s["id"] for s in segments] == [0, 1]
    result = whisper_response(segments, duration=3.625)
    assert result["text"] == "こんにちは。次です"
    assert result["language"] == "ja" and result["language_probability"] == 1.0
    # Neutral quality values pass the Bot's checks (no_speech/logprob/compression).
    assert all(s["no_speech_prob"] == 0.0 and s["avg_logprob"] == 0.0 and s["compression_ratio"] == 1.0
               for s in result["segments"])


FAKE_CLIPD = textwrap.dedent("""
    import os, struct, sys
    out = sys.stdout
    mode = os.environ.get("FAKE_MODE", "")
    if mode == "nostart":
        print("boom", flush=True)
        sys.exit(1)
    print("READY", flush=True)
    seen = 0
    while True:
        head = sys.stdin.buffer.read(4)
        if len(head) < 4:
            break
        (n,) = struct.unpack("<I", head)
        if n == 0:
            break
        data = sys.stdin.buffer.read(4 * n)
        seen += 1
        mark = os.environ.get("FAKE_MARK", "")
        if mode == "crash" and seen == 2 and not os.path.exists(mark):
            open(mark, "w").close()
            sys.exit(3)
        if mode == "error":
            print("ERROR\\tclip over 30 s", flush=True)
            continue
        print(f"n={n} pid={os.getpid()}", flush=True)
""")


@pytest.fixture
def fake_clipd(tmp_path):
    script = tmp_path / "fake_clipd.py"
    script.write_text(FAKE_CLIPD)
    return [sys.executable, str(script)]


def test_decoder_decodes_and_caches(fake_clipd):
    d = ClipDecoder(fake_clipd, timeout=5)
    try:
        a, b = _speech(0.5, seed=1), _speech(0.25, seed=2)
        first = d.decode([a, b])
        assert first[0].startswith("n=8000 ") and first[1].startswith("n=4000 ")
        assert d.decode([a]) == [first[0]] and d.cache_hits == 1
        assert d.running
    finally:
        d.close()
    assert not d.running


def test_decoder_restarts_after_a_crash(fake_clipd, monkeypatch, tmp_path):
    monkeypatch.setenv("FAKE_MODE", "crash")
    monkeypatch.setenv("FAKE_MARK", str(tmp_path / "crashed"))
    d = ClipDecoder(fake_clipd, timeout=5)
    try:
        texts = d.decode([_speech(0.1, seed=i) for i in range(3)])
        pids = {t.split("pid=")[1] for t in texts}
        assert len(texts) == 3 and len(pids) == 2  # the second clip was sent again to a new process
    finally:
        d.close()


def test_decoder_reports_errors(fake_clipd, monkeypatch):
    monkeypatch.setenv("FAKE_MODE", "error")
    d = ClipDecoder(fake_clipd, timeout=5)
    try:
        with pytest.raises(DecoderError, match="over 30 s"):
            d.decode([_speech(0.1)])
    finally:
        d.close()
    monkeypatch.setenv("FAKE_MODE", "nostart")
    with pytest.raises(DecoderError, match="did not start"):
        ClipDecoder(fake_clipd, timeout=5).start()


def test_transcribe_maps_phrases_to_segments(monkeypatch):
    monkeypatch.setattr(realtime, "speech_spans", lambda audio, **_k: _energy_spans(audio))
    class Echo:
        def decode(self, clips):
            return [f"句{i}" for i, _ in enumerate(clips)]

    audio = _audio(("q", 0.3), ("s", 1.0), ("q", 0.6), ("s", 1.0), ("q", 0.5))
    result = realtime.transcribe(Echo(), audio)
    assert [s["text"] for s in result["segments"]] == ["句0", "句1"]
    assert result["duration"] == pytest.approx(len(audio) / RATE)
    assert result["segments"][0]["end"] < result["segments"][1]["start"]


def test_command_from_env(monkeypatch, tmp_path):
    words = tmp_path / "words.txt"
    words.write_text("# 辞書\nカボス=かぼす\n\nGemini\n", encoding="utf-8")
    monkeypatch.setenv("HAAS_CLIPD_BIN", "/bin/clipd")
    monkeypatch.setenv("HAAS_GGUF_MODEL", "/m.gguf")
    monkeypatch.setenv("HAAS_THREADS", "4")
    monkeypatch.setenv("HAAS_MODE", "")
    monkeypatch.setenv("HAAS_LIVE_WORDS_FILE", str(words))
    assert realtime.command_from_env() == ["/bin/clipd", "-m", "/m.gguf", "-t", "4",
                                          "--word", "カボス=かぼす", "--word", "Gemini"]
    monkeypatch.setenv("HAAS_CLIPD_BIN", "")
    with pytest.raises(DecoderError):
        realtime.command_from_env()


# --- the HTTP route -------------------------------------------------------------------


@pytest.fixture
def live_client(monkeypatch):
    monkeypatch.setenv("HAAS_WARMUP", "0")
    monkeypatch.setenv("HAAS_LIVE_PRELOAD", "0")
    from fastapi.testclient import TestClient

    from haas_transcriber import server

    seen = {}

    class FakeDecoder:
        running = True
        decoded_seconds = 0.0
        cache_hits = 0

        def decode(self, clips):
            clips = list(clips)
            seen["clips"] = len(clips)
            if seen.get("fail"):
                raise DecoderError("haas-clipd exited")
            return ["はい"] * len(clips)

        def close(self):
            pass

    monkeypatch.setattr(realtime, "speech_spans", lambda audio, **_k: _energy_spans(audio))
    monkeypatch.setattr(server, "LIVE_ENABLED", True)
    monkeypatch.setattr(server, "API_TOKEN", "secret-token")
    monkeypatch.setattr(server, "LIVE_TOKEN", "bot-token")
    monkeypatch.setattr(server, "_live_decoder", FakeDecoder())
    return TestClient(server.app), seen, server


def _clip_wav(seconds_parts=(("q", 0.3), ("s", 1.0), ("q", 0.6), ("s", 0.8), ("q", 0.4)), rate=16000):
    buf = io.BytesIO()
    audio = _audio(*seconds_parts)
    if rate != RATE:
        audio = np.repeat(audio, rate // RATE)
    sf.write(buf, audio, rate, format="WAV", subtype="PCM_16")
    return buf.getvalue()


def _post(c, data=None, token="bot-token", model="whisper-1", **extra):
    form = {"model": model, "language": "ja", "response_format": "verbose_json",
            "timestamp_granularities": "word", "max_speech_duration_s": "5", "prompt": "前の文"}
    form.update(extra)
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    return c.post("/v1/audio/transcriptions", files={"file": ("audio.wav", data or _clip_wav(), "audio/wav")},
                  data=form, headers=headers)


def test_live_route_answers_like_whisper(live_client):
    c, seen, _ = live_client
    r = _post(c)
    assert r.status_code == 200, r.text
    body = r.json()
    assert seen["clips"] == 2
    assert body["text"] == "はいはい" and body["language"] == "ja"
    assert [s["text"] for s in body["segments"]] == ["はい", "はい"]
    assert body["segments"][0]["start"] < body["segments"][0]["end"] <= body["segments"][1]["start"]


def test_live_route_tokens(live_client):
    c, _, _ = live_client
    assert _post(c, token="secret-token").status_code == 200
    assert _post(c, token="wrong").status_code == 401
    assert _post(c, token=None).status_code == 401


def test_live_route_refuses_other_languages_and_long_audio(live_client):
    c, _, _ = live_client
    assert _post(c, language="en").status_code == 422
    assert _post(c, language="auto").status_code == 200
    long = _clip_wav((("s", 61.0),))
    r = _post(c, data=long)
    assert r.status_code == 413


def test_live_route_resamples_other_rates(live_client):
    c, seen, _ = live_client
    r = _post(c, data=_clip_wav(rate=48000))
    assert r.status_code == 200 and seen["clips"] == 2


def test_live_route_decoder_failure_is_503(live_client):
    c, seen, _ = live_client
    seen["fail"] = True
    r = _post(c)
    assert r.status_code == 503 and r.json()["detail"]["code"] == "asr_failed"


def test_live_route_disabled(live_client, monkeypatch):
    c, _, server = live_client
    monkeypatch.setattr(server, "LIVE_ENABLED", False)
    assert _post(c).status_code == 503


def test_live_models_do_not_wait_for_a_recording(live_client):
    c, _, server = live_client
    import asyncio

    async def hold_and_post():
        async with server._busy:
            return await asyncio.to_thread(_post, c)

    # The route does not take _busy, so a request served while it is held still answers.
    assert server._busy.locked() is False
    r = asyncio.run(hold_and_post())
    assert r.status_code == 200
