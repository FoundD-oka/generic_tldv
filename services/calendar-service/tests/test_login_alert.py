"""Bot の Google ログイン切れの通知: いつ送るか、だれも呼び出さないか、二重に送らないか。"""
from __future__ import annotations

import os
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

for _key, _value in {
    "DB_HOST": "localhost", "DB_PORT": "5432", "DB_NAME": "test_db",
    "DB_USER": "test_user", "DB_PASSWORD": "test_pass",
}.items():
    os.environ.setdefault(_key, _value)

import pytest

from sqlalchemy.dialects import postgresql

from app import login_alert
from app.login_alert import (
    ALERT_RECOVERED,
    ALERT_SENT,
    ALERT_SUPPRESSED,
    MeetingSnapshot,
    build_login_alert_message,
    check_google_login_alerts,
    plan_login_alerts,
)

NOW = datetime(2026, 12, 11, 3, 0)
COOLDOWN = timedelta(hours=6)
LOST = {"google_auth_fallback": {"reason": "google_sign_in_required"}}


def _snapshot(meeting_id: int, data: dict, status: str = "failed") -> MeetingSnapshot:
    return MeetingSnapshot(id=meeting_id, status=status, created_at=NOW, data=data)


def _plan(*snapshots: MeetingSnapshot) -> list[tuple[int, str]]:
    return [(d.meeting_id, d.action) for d in plan_login_alerts(snapshots, now=NOW, cooldown=COOLDOWN)]


def test_only_the_first_of_several_failures_is_announced():
    assert _plan(_snapshot(1, LOST), _snapshot(2, LOST)) == [(1, ALERT_SENT), (2, ALERT_SUPPRESSED)]


@pytest.mark.parametrize("hours, action", [(5, ALERT_SUPPRESSED), (7, ALERT_SENT)])
def test_a_new_failure_is_announced_again_after_the_cooldown(hours, action):
    sent = {**LOST, "google_login_alert": {"status": ALERT_SENT, "at": (NOW - timedelta(hours=hours)).isoformat()}}
    assert _plan(_snapshot(1, sent), _snapshot(2, LOST)) == [(2, action)]


@pytest.mark.parametrize("status", ["active", "completed"])
def test_a_later_signed_in_meeting_means_the_login_is_back(status):
    assert _plan(
        _snapshot(1, LOST), _snapshot(2, {"authenticated": True}, status=status),
    ) == [(1, ALERT_RECOVERED)]


@pytest.mark.parametrize("reason", ["google_sign_in_required", "anonymous_lobby"])
def test_both_ways_of_losing_the_login_are_announced(reason):
    assert _plan(_snapshot(1, {"google_auth_fallback": {"reason": reason}})) == [(1, ALERT_SENT)]


@pytest.mark.parametrize("later", [
    _snapshot(2, {}, status="completed"),  # joined as a guest
    _snapshot(2, {"authenticated": True}, status="failed"),
    # Started signed in, then switched to joining as a guest. Already announced.
    _snapshot(2, {"authenticated": True, **LOST, "google_login_alert": {"status": ALERT_SUPPRESSED}}, status="completed"),
])
def test_a_later_meeting_without_a_working_login_does_not_silence_the_alert(later):
    assert _plan(_snapshot(1, LOST), later) == [(1, ALERT_SENT)]


@pytest.mark.parametrize("data", [
    {},
    {"google_auth_fallback": {"reason": "something_else"}},
    {"google_auth_fallback": "broken"},
    {**LOST, "google_login_alert": {"status": ALERT_SUPPRESSED}},
])
def test_other_and_already_handled_meetings_are_left_alone(data):
    assert _plan(_snapshot(1, data)) == []


def test_the_message_names_the_meeting_in_japan_time_and_mentions_nobody():
    message = build_login_alert_message(_snapshot(1, {"calendar_event": {"title": "@everyone 定例"}}))
    assert "「@everyone 定例」（12/11 12:00）" in message["content"]
    assert message["allowed_mentions"] == {"parse": []}


def _db(*rows):
    db = MagicMock()
    db.commit = AsyncMock()
    result = MagicMock()
    result.scalars.return_value.all.return_value = list(rows)
    db.execute = AsyncMock(return_value=result)
    return db


def _sql(db, call: int) -> tuple[str, dict]:
    compiled = db.execute.await_args_list[call].args[0].compile(dialect=postgresql.dialect())
    return " ".join(str(compiled).split()), compiled.params


def _row(meeting_id=1, data=None):
    return SimpleNamespace(id=meeting_id, status="failed", created_at=NOW, data=LOST if data is None else data)


@pytest.fixture
def discord(monkeypatch):
    monkeypatch.setenv("KABOSU_DISCORD_BOT_TOKEN", "test-token")
    monkeypatch.setenv("KABOSU_DISCORD_DEFAULT_CHANNEL_ID", "100")
    for name in ("CHANNEL_ID", "ENABLED", "COOLDOWN_HOURS", "LOOKBACK_HOURS"):
        monkeypatch.delenv(f"KABOSU_LOGIN_ALERT_{name}", raising=False)
    client = SimpleNamespace(create_message=AsyncMock(return_value={"id": "9"}))
    monkeypatch.setattr(login_alert, "DiscordClient", lambda *_, **__: client)
    return client


@pytest.mark.asyncio
async def test_an_alert_is_sent_once_and_recorded_on_the_meeting(discord):
    db = _db(_row())
    result = await check_google_login_alerts(db, now=NOW)
    assert result == {"status": "processed", "results": [{"meeting_id": 1, "status": ALERT_SENT}]}
    assert discord.create_message.await_args.args[0] == "100"
    sql, params = _sql(db, 1)
    # Only this key is added, and only to this meeting: meeting-api writes the same row.
    assert "||" in sql and "jsonb_build_object" in sql
    assert "WHERE meetings.id = %(id_1)s" in sql and params["id_1"] == 1
    assert "google_login_alert" in params.values()
    assert {"status": ALERT_SENT, "at": NOW.isoformat(), "channel_id": "100", "message_id": "9"} in params.values()
    db.commit.assert_awaited_once()


@pytest.mark.asyncio
async def test_only_recent_google_meet_meetings_are_read(discord, monkeypatch):
    db = _db()
    assert await check_google_login_alerts(db, now=NOW) == {"status": "idle"}
    sql, params = _sql(db, 0)
    assert "meetings.platform = " in sql and "google_meet" in params.values()
    assert "meetings.created_at >= " in sql and NOW - timedelta(hours=24) in params.values()
    monkeypatch.setenv("KABOSU_LOGIN_ALERT_LOOKBACK_HOURS", "2")
    await check_google_login_alerts(db, now=NOW)
    assert NOW - timedelta(hours=2) in _sql(db, 1)[1].values()


@pytest.mark.asyncio
async def test_the_channel_and_the_cooldown_can_be_changed(discord, monkeypatch):
    monkeypatch.setenv("KABOSU_LOGIN_ALERT_CHANNEL_ID", "200")
    monkeypatch.setenv("KABOSU_LOGIN_ALERT_COOLDOWN_HOURS", "1")
    sent = {**LOST, "google_login_alert": {"status": ALERT_SENT, "at": (NOW - timedelta(hours=2)).isoformat()}}
    await check_google_login_alerts(_db(_row(1, sent), _row(2)), now=NOW)
    assert discord.create_message.await_args.args[0] == "200"


@pytest.mark.asyncio
async def test_a_silenced_failure_is_recorded_without_a_second_post(discord):
    db = _db(_row(1), _row(2))
    result = await check_google_login_alerts(db, now=NOW)
    assert [r["status"] for r in result["results"]] == [ALERT_SENT, ALERT_SUPPRESSED]
    discord.create_message.assert_awaited_once()
    assert {"status": ALERT_SUPPRESSED, "at": NOW.isoformat()} in _sql(db, 2)[1].values()


@pytest.mark.asyncio
async def test_a_failed_post_leaves_no_mark_so_the_next_round_tries_again(discord):
    discord.create_message.side_effect = RuntimeError("Discord is down")
    db = _db(_row(1), _row(2))
    result = await check_google_login_alerts(db, now=NOW)
    # The second meeting is silenced because the first one was due to be announced.
    assert result["results"] == [{"meeting_id": 1, "status": "error"}, {"meeting_id": 2, "status": ALERT_SUPPRESSED}]
    assert db.execute.await_count == 2  # the SELECT and the second meeting's mark


@pytest.mark.asyncio
@pytest.mark.parametrize("env, reason", [
    ({"KABOSU_LOGIN_ALERT_ENABLED": "false"}, "disabled"),
    ({"KABOSU_DISCORD_BOT_TOKEN": ""}, "discord_not_configured"),
])
async def test_nothing_is_read_or_sent_when_switched_off(discord, monkeypatch, env, reason):
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    db = _db(_row())
    assert await check_google_login_alerts(db, now=NOW) == {"status": "skipped", "reason": reason}
    db.execute.assert_not_awaited()
    discord.create_message.assert_not_awaited()
