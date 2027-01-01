import io
import sys
from pathlib import Path

import numpy as np
import pytest
import soundfile as sf

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


@pytest.fixture
def client(monkeypatch, tmp_path):
    monkeypatch.setenv("HAAS_WARMUP", "0")
    from fastapi.testclient import TestClient

    from haas_transcriber import server
    from haas_transcriber.pipeline import Turn

    binary = tmp_path / "haas-gguf"
    model = tmp_path / "m.gguf"
    binary.write_text("")
    model.write_text("")
    monkeypatch.setattr(server, "BINARY", str(binary))
    monkeypatch.setattr(server, "MODEL", str(model))
    monkeypatch.setattr(server, "API_TOKEN", "secret-token")

    class FakeDiarizer:
        def __call__(self, audio, rate=16000):
            return [Turn(0.0, 1.0, 0), Turn(1.0, 2.0, 1)]

    calls = {}

    class FakeAsr:
        def __init__(self, *a, **k):
            pass

        def __call__(self, clips, words):
            calls["words"] = list(words)
            return ["こんにちは", "青木/よろしく"]

    monkeypatch.setattr(server.diarizer_mod, "shared", lambda **_k: FakeDiarizer())
    monkeypatch.setattr(server, "HaasGguf", FakeAsr)
    return TestClient(server.app), calls


def _wav_bytes(seconds=2.0):
    buf = io.BytesIO()
    sf.write(buf, np.full(int(16000 * seconds), 0.05, dtype=np.float32), 16000, format="WAV", subtype="PCM_16")
    return buf.getvalue()


def test_requires_token(client):
    c, _ = client
    r = c.post("/v1/audio/transcriptions", files={"file": ("a.wav", _wav_bytes())}, data={"model": "haas-ja-v1.5"})
    assert r.status_code == 401


def test_rejects_other_models_and_languages(client):
    c, _ = client
    h = {"Authorization": "Bearer secret-token"}
    r = c.post("/v1/audio/transcriptions", headers=h, files={"file": ("a.wav", _wav_bytes())},
               data={"model": "gemini-3.5-flash"})
    assert r.status_code == 400
    r = c.post("/v1/audio/transcriptions", headers=h, files={"file": ("a.wav", _wav_bytes())},
               data={"model": "haas-ja-v1.5", "language": "en"})
    assert r.status_code == 422


def test_transcription_contract_matches_meeting_api_request(client):
    c, calls = client
    prompt = '語彙ヒント\n<lexical_hints_json>[{"term":"カボス","reading":"かぼす"}]</lexical_hints_json>'
    r = c.post(
        "/v1/audio/transcriptions",
        headers={"Authorization": "Bearer secret-token", "X-Transcription-Tier": "deferred"},
        files={"file": ("recording.wav", _wav_bytes(), "audio/wav")},
        data={"model": "haas-ja-v1.5-q8_0", "transcription_tier": "deferred", "language": "ja", "prompt": prompt},
    )
    assert r.status_code == 200, r.text
    body = r.json()
    assert set(body) == {"text", "language", "language_probability", "duration", "segments"}
    assert body["language"] == "ja" and body["duration"] == 2.0
    assert [s["text"] for s in body["segments"]] == ["こんにちは", "よろしく"]
    assert all(set(s) == {"id", "start", "end", "text", "speaker"} for s in body["segments"])
    assert calls["words"] == ["カボス=かぼす"]


def test_diarize_endpoint_returns_turns(client):
    c, _ = client
    r = c.post("/v1/audio/diarize", headers={"X-API-Key": "secret-token"}, files={"file": ("a.wav", _wav_bytes())})
    assert r.status_code == 200
    assert r.json()["turns"] == [{"start": 0.0, "end": 1.0, "speaker": 0}, {"start": 1.0, "end": 2.0, "speaker": 1}]


def test_health_reports_files(client):
    c, _ = client
    body = c.get("/health").json()
    assert body["status"] == "ok" and body["binary_ready"] and body["model_ready"]
