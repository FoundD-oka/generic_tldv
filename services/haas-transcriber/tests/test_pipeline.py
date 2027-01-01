import json
import sys
from pathlib import Path

import numpy as np
import pytest
import soundfile as sf

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from haas_transcriber import pipeline  # noqa: E402
from haas_transcriber.diarizer import parse_segments  # noqa: E402
from haas_transcriber.pipeline import Turn  # noqa: E402


def test_merge_turns_joins_same_speaker_across_short_pause_only():
    raw = [Turn(0.0, 2.0, 0), Turn(2.5, 4.0, 0), Turn(4.2, 5.0, 1), Turn(6.5, 7.0, 1), Turn(8.0, 9.0, 0)]
    assert pipeline.merge_turns(raw) == [
        Turn(0.0, 4.0, 0), Turn(4.2, 5.0, 1), Turn(6.5, 7.0, 1), Turn(8.0, 9.0, 0),
    ]


def test_merge_turns_sorts_and_drops_empty_ranges():
    raw = [Turn(3.0, 4.0, 1), Turn(0.0, 1.0, 0), Turn(2.0, 2.0, 0)]
    assert pipeline.merge_turns(raw) == [Turn(0.0, 1.0, 0), Turn(3.0, 4.0, 1)]


def test_merge_turns_keeps_overlapping_speakers_apart():
    raw = [Turn(0.0, 3.0, 0), Turn(2.0, 4.0, 1)]
    assert pipeline.merge_turns(raw) == raw


def test_parse_nemo_segments():
    assert parse_segments(["0.32 1.84 speaker_0", "1.92 3.04 speaker_2"]) == [
        Turn(0.32, 1.84, 0), Turn(1.92, 3.04, 2),
    ]


def test_vocabulary_from_meeting_api_dictionary_prompt():
    snapshot = [
        {"term": "カボス", "reading": "かぼす"},
        {"term": "Vexa"},
        {"term": "架空学園", "reading": "かくうがくえん、かくう"},
        {"term": "a=b"},  # would be split by haas-gguf: skipped
        {"term": "カボス", "reading": "重複"},
    ]
    payload = json.dumps(snapshot, ensure_ascii=False, separators=(",", ":"))
    payload = payload.replace("<", "\\u003c").replace(">", "\\u003e").replace("&", "\\u0026")
    prompt = f"語彙ヒントです。\n<lexical_hints_json>{payload}</lexical_hints_json>"
    assert pipeline.vocabulary_from_prompt(prompt) == [
        "カボス=かぼす", "Vexa", "架空学園=かくうがくえん,かくう",
    ]


@pytest.mark.parametrize("prompt", [None, "", "free text only", "<lexical_hints_json>not json</lexical_hints_json>"])
def test_vocabulary_from_prompt_ignores_anything_else(prompt):
    assert pipeline.vocabulary_from_prompt(prompt) == []


@pytest.mark.parametrize(
    ("raw", "clean"),
    [
        ("関/そうですね。", "そうですね。"),
        ("青木/ただ、あのー", "ただ、あのー"),
        ("/こちらで最適化します。", "こちらで最適化します。"),
        ("関/", ""),
        ("1/2くらいです", "1/2くらいです"),
        ("そこに今いただいた/ v 1をつけたら", "そこに今いただいた/ v 1をつけたら"),
        ("普通の発言です", "普通の発言です"),
    ],
)
def test_clean_text_drops_only_a_leading_speaker_tag(raw, clean):
    assert pipeline.clean_text(raw) == clean


def test_build_segments_skips_empty_text_and_keeps_meeting_wide_ids():
    turns = [Turn(0.0, 1.0, 3), Turn(1.0, 2.0, 0), Turn(2.0, 3.0, 3), Turn(3.0, 4.0, 1)]
    segs = pipeline.build_segments(turns, ["はい", "関/", "そうです", "了解"], salt="abcd1234")
    assert [(s["id"], s["speaker"], s["text"]) for s in segs] == [
        (0, "h:abcd1234:s1", "はい"),
        (1, "h:abcd1234:s1", "そうです"),
        (2, "h:abcd1234:s2", "了解"),
    ]


def test_build_segments_rejects_count_mismatch():
    with pytest.raises(pipeline.HaasError):
        pipeline.build_segments([Turn(0, 1, 0)], [])


def test_parse_haas_output_requires_every_file():
    out = "/tmp/a.wav\tこんにちは\n/tmp/b.wav\t\n"
    assert pipeline.parse_haas_output(out, ["/tmp/a.wav", "/tmp/b.wav"]) == {"/tmp/a.wav": "こんにちは", "/tmp/b.wav": ""}
    with pytest.raises(pipeline.HaasError):
        pipeline.parse_haas_output("/tmp/a.wav\tこんにちは\n", ["/tmp/a.wav", "/tmp/b.wav"])


def test_turn_clips_pad_and_clamp():
    audio = np.arange(16000 * 3, dtype=np.float32)
    clips = pipeline.turn_clips(audio, [Turn(0.0, 1.0, 0), Turn(2.5, 3.5, 1)], padding=0.1)
    assert len(clips[0]) == int(1.1 * 16000)
    assert clips[1][-1] == audio[-1]


def test_transcribe_file_end_to_end_with_fakes(tmp_path):
    wav = tmp_path / "a.wav"
    sf.write(wav, np.full(16000 * 4, 0.1, dtype=np.float32), 16000, subtype="PCM_16")
    seen = {}

    def fake_diarize(audio):
        return [Turn(0.0, 1.0, 1), Turn(1.2, 1.3, 0), Turn(1.5, 3.0, 1), Turn(3.0, 4.0, 0)]

    def fake_asr(clips, words):
        seen["n"], seen["words"] = len(clips), list(words)
        return ["一つ目", "関/二つ目"]

    result = pipeline.transcribe_file(wav, diarize=fake_diarize, asr=fake_asr, words=["カボス"])
    # 0.0-1.0 and 1.5-3.0 of speaker 1 merge; the 0.1 s turn is dropped.
    assert seen == {"n": 2, "words": ["カボス"]}
    assert [(s["start"], s["end"], s["text"]) for s in result["segments"]] == [(0.0, 3.0, "一つ目"), (3.0, 4.0, "二つ目")]
    assert result["text"] == "一つ目 二つ目"
    assert result["duration"] == 4.0
    assert len({s["speaker"] for s in result["segments"]}) == 2


def test_transcribe_file_silence_skips_models(tmp_path):
    wav = tmp_path / "s.wav"
    sf.write(wav, np.zeros(16000, dtype=np.float32), 16000, subtype="PCM_16")

    def boom(*_a, **_k):
        raise AssertionError("models must not run on digital silence")

    result = pipeline.transcribe_file(wav, diarize=boom, asr=boom)
    assert result["segments"] == [] and result["text"] == ""
