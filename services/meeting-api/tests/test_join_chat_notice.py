"""録音カボス: 録画のチャット告知 (joinChatNotice) と投稿時刻を Bot へ渡す条件。"""

import json
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from meeting_api.meetings import DEFAULT_JOIN_CHAT_NOTICE

from .conftest import TEST_CONTAINER_ID, TEST_CONTAINER_NAME
from .test_meetings import _setup_create_meeting_db

GOOGLE_MEET = {"platform": "google_meet", "native_meeting_id": "abc-defg-hij"}
TEAMS = {"platform": "teams", "native_meeting_id": "9876543210123", "passcode": "abc123"}


async def _bot_config(client, mock_db, payload):
    _setup_create_meeting_db(mock_db)
    with patch("meeting_api.meetings._spawn_via_runtime_api", new_callable=AsyncMock,
               return_value={"container_id": TEST_CONTAINER_ID, "name": TEST_CONTAINER_NAME}) as spawn, \
         patch("meeting_api.meetings.mint_meeting_token", return_value="fake.jwt.token"), \
         patch("meeting_api.meetings.async_session_local") as factory:
        inner = AsyncMock()
        inner.add = MagicMock()
        factory.return_value.__aenter__ = AsyncMock(return_value=inner)
        factory.return_value.__aexit__ = AsyncMock(return_value=False)
        response = await client.post("/bots", json=payload)
    assert response.status_code == 201, response.text
    return json.loads(spawn.call_args.kwargs["config"]["env"]["BOT_CONFIG"])


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    monkeypatch.delenv("BOT_JOIN_CHAT_NOTICE", raising=False)
    monkeypatch.delenv("RECORDING_ENABLED", raising=False)


@pytest.mark.asyncio
async def test_recorded_google_meet_gets_the_default_notice(client, mock_db):
    config = await _bot_config(client, mock_db, {**GOOGLE_MEET, "recording_enabled": True})
    assert config["joinChatNotice"] == "この会議は議事録の作成のために録画されています。"
    assert config["joinChatNotice"] == DEFAULT_JOIN_CHAT_NOTICE


@pytest.mark.asyncio
async def test_notice_does_not_depend_on_the_camera(client, mock_db, monkeypatch):
    monkeypatch.setenv("BOT_CAMERA_ENABLED", "false")
    config = await _bot_config(client, mock_db, {**GOOGLE_MEET, "recording_enabled": True})
    assert "cameraEnabled" not in config
    assert config["joinChatNotice"] == DEFAULT_JOIN_CHAT_NOTICE


@pytest.mark.asyncio
async def test_unrecorded_meeting_is_not_told_it_is_recorded(client, mock_db):
    config = await _bot_config(client, mock_db, {**GOOGLE_MEET, "recording_enabled": False})
    assert config["recordingEnabled"] is False
    assert "joinChatNotice" not in config


@pytest.mark.asyncio
async def test_other_platforms_get_no_notice(client, mock_db):
    config = await _bot_config(client, mock_db, {**TEAMS, "recording_enabled": True})
    assert "joinChatNotice" not in config


@pytest.mark.asyncio
@pytest.mark.parametrize("value,expected", [
    ("  録画中です。 ", "録画中です。"),
    ("", None),
    ("   ", None),
])
async def test_env_replaces_or_disables_the_notice(client, mock_db, monkeypatch, value, expected):
    monkeypatch.setenv("BOT_JOIN_CHAT_NOTICE", value)
    config = await _bot_config(client, mock_db, {**GOOGLE_MEET, "recording_enabled": True})
    assert config.get("joinChatNotice") == expected


@pytest.mark.asyncio
@pytest.mark.parametrize("scheduled_start", [
    "2026-12-23T01:00:00+00:00",
    "2026-12-23T10:00:00+09:00",
    "2026-12-23T01:00:00",  # no offset: UTC
])
async def test_scheduled_meeting_is_told_two_minutes_after_the_start(client, mock_db, scheduled_start):
    config = await _bot_config(client, mock_db, {
        **GOOGLE_MEET, "recording_enabled": True, "scheduled_start_time": scheduled_start,
    })
    assert config["joinChatNotice"] == DEFAULT_JOIN_CHAT_NOTICE
    assert config["joinChatNoticeNotBefore"] == "2026-12-23T01:02:00+00:00"


@pytest.mark.asyncio
async def test_unscheduled_meeting_is_told_right_away(client, mock_db):
    config = await _bot_config(client, mock_db, {**GOOGLE_MEET, "recording_enabled": True})
    assert "joinChatNoticeNotBefore" not in config


@pytest.mark.asyncio
async def test_posting_time_is_only_sent_with_a_notice(client, mock_db):
    config = await _bot_config(client, mock_db, {
        **GOOGLE_MEET, "recording_enabled": False, "scheduled_start_time": "2026-12-23T01:00:00+00:00",
    })
    assert "joinChatNotice" not in config
    assert "joinChatNoticeNotBefore" not in config


@pytest.mark.asyncio
@pytest.mark.parametrize("scheduled_start", [
    None, "", "soon", "2026-13-40T00:00:00Z", {"start": "10:00"}, True,
    "9999-12-31T23:59:59+00:00", "0001-01-01T00:00:00+09:00",
])
async def test_unusable_start_time_still_sends_the_bot(client, mock_db, scheduled_start):
    config = await _bot_config(client, mock_db, {
        **GOOGLE_MEET, "recording_enabled": True, "scheduled_start_time": scheduled_start,
    })
    assert config["joinChatNotice"] == DEFAULT_JOIN_CHAT_NOTICE
    assert "joinChatNoticeNotBefore" not in config
