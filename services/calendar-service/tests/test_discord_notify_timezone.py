"""Readable JST timestamps in Discord notices; no calendar or routing changes."""
from __future__ import annotations

import copy
import os

for key, value in {"DB_HOST": "localhost", "DB_PORT": "5432", "DB_NAME": "test_db", "DB_USER": "test_user", "DB_PASSWORD": "test_pass"}.items():
    os.environ.setdefault(key, value)

import pytest
from app.discord_notify import build_message


@pytest.mark.parametrize("event, expected", [
    ({"start_time": "2026-12-03T01:00:00+00:00", "end_time": "2026-12-03T02:30:00+00:00"}, "2026年12月3日（木）10:00〜11:30（日本時間）"),
    ({"start_time": "2026-12-03T01:00:00Z", "end_time": "2026-12-03T02:30:00Z"}, "2026年12月3日（木）10:00〜11:30（日本時間）"),
    ({"start_time": "2026-12-03T10:00:00+09:00", "end_time": "2026-12-03T11:30:00+09:00"}, "2026年12月3日（木）10:00〜11:30（日本時間）"),
    ({"start_time": "2026-12-03T14:00:00Z", "end_time": "2026-12-03T16:00:00Z"}, "2026年12月3日（木）23:00〜2026年12月4日（金）01:00（日本時間）"),
    ({"start_time": "2026-12-03T01:00:00Z"}, "2026年12月3日（木）10:00（日本時間・終了時刻不明）"),
    ({"end_time": "2026-12-03T02:30:00Z"}, "2026年12月3日（木）11:30（日本時間・開始時刻不明）"),
    ({}, "不明"),
    ({"start_time": "2026-12-03T10:00:00", "end_time": "2026-12-03T11:30:00"}, "不明（タイムゾーン要確認）"),
    ({"start_time": "broken", "end_time": "2026-12-03T02:30:00Z"}, "不明（タイムゾーン要確認）"),
])
def test_notice_formats_aware_times_in_jst_without_guessing(event, expected):
    before = copy.deepcopy(event)
    message = build_message("【架空商会】開発定例会議", "https://docs.google.com/document/d/example/edit", event, None, combined=True)
    assert f"日時: {expected}" in message["content"]
    assert "議事録・文字起こし（1ファイル）: https://docs.google.com/document/d/example/edit" in message["content"]
    assert message["allowed_mentions"] == {"parse": []}
    assert event == before
    assert len(message["content"]) <= 2000
