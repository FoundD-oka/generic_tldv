import pytest

from app.discord_notify import DiscordDeliveryError, build_message, handle_drive_export_completed
from test_discord_notify import (
    _configure_discord, _calendar_meeting, _envelope, _fake_db, _install_fakes,
    _channels, FakeDiscord, FakeClientFactory,
)


def package_fixture():
    final = {"status": "succeeded", "provider": "gemini", "source": "deferred_recording_master", "segment_count": 12, "run_id": "run-1"}
    minutes = {"web_view_link": "https://drive/minutes", "generator": "kabosu", "reviewed": True, "channel_id": "1", "generation_id": "gen-1", "review_sha256": "review-1"}
    export = {"status": "done", "package_version": 1, "web_view_link": "https://drive/file", "final_transcription_run_id": "run-1", "minutes": dict(minutes)}
    meeting = _calendar_meeting(final_transcription=final, drive_export=export)
    envelope = _envelope()
    envelope["data"].update(package_version=1, minutes=dict(minutes), final_transcription_run_id="run-1")
    return meeting, envelope


@pytest.mark.asyncio
async def test_two_links_posted_once_after_full_final_package(monkeypatch):
    _configure_discord(monkeypatch)
    monkeypatch.setenv("KABOSU_POST_MEETING_PACKAGE_ENABLED", "true")
    meeting, envelope = package_fixture()
    db = _fake_db(meeting)
    fake = FakeDiscord(_channels())
    _install_fakes(monkeypatch, fake, {"channel_id": "1", "confidence": 0.99, "reason": "案件"})
    result = await handle_drive_export_completed(db, envelope, http_client_factory=FakeClientFactory())
    assert result["status"] == "posted"
    assert "文字起こし: https://drive/file" in fake.posts[0][1]["content"]
    assert "議事録: https://drive/minutes" in fake.posts[0][1]["content"]
    again = await handle_drive_export_completed(db, envelope, http_client_factory=FakeClientFactory())
    assert again["status"] == "duplicate"
    assert len(fake.posts) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("invalid", ["no_minutes", "live_only", "wrong_run", "old_payload", "wrong_link", "export_pending", "other_provider"])
async def test_incomplete_or_stale_package_never_posts(monkeypatch, invalid):
    _configure_discord(monkeypatch)
    monkeypatch.setenv("KABOSU_POST_MEETING_PACKAGE_ENABLED", "true")
    meeting, envelope = package_fixture()
    if invalid == "no_minutes":
        envelope["data"].pop("minutes")
    elif invalid == "live_only":
        meeting.data["final_transcription"]["status"] = "skipped_no_speaker_events"
    elif invalid == "wrong_run":
        meeting.data["final_transcription"]["run_id"] = "new-run"
    elif invalid == "old_payload":
        envelope["data"].pop("package_version")
    elif invalid == "wrong_link":
        envelope["data"]["minutes"]["web_view_link"] = "https://wrong/file"
    elif invalid == "export_pending":
        meeting.data["drive_export"]["status"] = "running"
    else:
        meeting.data["final_transcription"]["provider"] = "soniox"
    factory = FakeClientFactory()
    with pytest.raises(DiscordDeliveryError, match="not ready"):
        await handle_drive_export_completed(_fake_db(meeting), envelope, http_client_factory=factory)
    assert factory.calls == 0
    assert "discord_notify" not in meeting.data


@pytest.mark.asyncio
async def test_v2_posts_one_combined_link_and_deduplicates(monkeypatch):
    _configure_discord(monkeypatch)
    # Payload version enforces verification even if an operator misses the flag.
    monkeypatch.setenv("KABOSU_POST_MEETING_PACKAGE_ENABLED", "false")
    meeting, envelope = package_fixture()
    export = meeting.data["drive_export"]
    export.update(package_version=2, file_id="combined", content_sha256="hash")
    envelope["data"].update(package_version=2)
    envelope["data"]["drive_export"].update(file_id="combined", content_sha256="hash")
    envelope["data"]["minutes"].pop("web_view_link")
    fake = FakeDiscord(_channels())
    _install_fakes(monkeypatch, fake, {"channel_id": "999", "confidence": 0.99, "reason": "wrong"})
    db = _fake_db(meeting)
    result = await handle_drive_export_completed(db, envelope, http_client_factory=FakeClientFactory())
    assert result["status"] == "posted" and result["channel_id"] == "1"
    content = fake.posts[0][1]["content"]
    assert "議事録・文字起こし（1ファイル）: https://drive/file" in content
    assert content.count("https://") == 1
    again = await handle_drive_export_completed(db, envelope, http_client_factory=FakeClientFactory())
    assert again["status"] == "duplicate" and len(fake.posts) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("invalid", ["missing_hash", "wrong_hash", "wrong_file", "old_export", "unreviewed", "wrong_run"])
async def test_v2_incomplete_or_stale_combined_file_is_not_sent(monkeypatch, invalid):
    _configure_discord(monkeypatch)
    meeting, envelope = package_fixture()
    export = meeting.data["drive_export"]
    export.update(package_version=2, file_id="combined", content_sha256="hash")
    envelope["data"].update(package_version=2)
    envelope["data"]["drive_export"].update(file_id="combined", content_sha256="hash")
    if invalid == "missing_hash":
        envelope["data"]["drive_export"].pop("content_sha256")
    elif invalid == "wrong_hash":
        envelope["data"]["drive_export"]["content_sha256"] = "stale"
    elif invalid == "wrong_file":
        envelope["data"]["drive_export"]["file_id"] = "different"
    elif invalid == "old_export":
        export["package_version"] = 1
    elif invalid == "unreviewed":
        export["minutes"]["reviewed"] = False
    else:
        meeting.data["final_transcription"]["run_id"] = "new-run"
    factory = FakeClientFactory()
    with pytest.raises(DiscordDeliveryError):
        await handle_drive_export_completed(_fake_db(meeting), envelope, http_client_factory=factory)
    assert factory.calls == 0


def test_combined_link_survives_long_title_and_disables_mentions():
    message = build_message("長いタイトル" * 1000, "https://drive/combined", {}, None, combined=True)
    assert len(message["content"]) <= 2000
    assert message["content"].count("https://drive/combined") == 1
    assert message["allowed_mentions"]["parse"] == []


def test_both_links_survive_long_title_message_limit():
    message = build_message("長いタイトル" * 1000, "https://drive/transcript", {}, None, "https://drive/minutes")
    assert len(message["content"]) <= 2000
    assert "https://drive/transcript" in message["content"]
    assert "https://drive/minutes" in message["content"]
    assert message["allowed_mentions"]["parse"] == []


@pytest.mark.asyncio
async def test_kabosu_project_channel_is_not_reselected(monkeypatch):
    from app import discord_notify
    from unittest.mock import AsyncMock
    _configure_discord(monkeypatch)
    meeting, envelope = package_fixture()
    fake = FakeDiscord(_channels())
    _install_fakes(monkeypatch, fake, {"channel_id": "999", "confidence": 0.99, "reason": "別案件"})
    router = AsyncMock(side_effect=AssertionError("reviewed project must not be re-routed"))
    monkeypatch.setattr(discord_notify, "select_channel_with_model", router)
    result = await handle_drive_export_completed(_fake_db(meeting), envelope, http_client_factory=FakeClientFactory())
    assert result["channel_id"] == "1"
    router.assert_not_awaited()


@pytest.mark.asyncio
async def test_kabosu_channel_permission_failure_does_not_send_to_another_project(monkeypatch):
    _configure_discord(monkeypatch)
    meeting, envelope = package_fixture()
    fake = FakeDiscord(_channels(), failures={"1": 403})
    _install_fakes(monkeypatch, fake, {"channel_id": "999", "confidence": 1, "reason": "fallback"})
    with pytest.raises(DiscordDeliveryError):
        await handle_drive_export_completed(_fake_db(meeting), envelope, http_client_factory=FakeClientFactory())
    assert [channel for channel, _ in fake.posts] == ["1"]
    assert "discord_notify" not in meeting.data


@pytest.mark.asyncio
@pytest.mark.parametrize("invalid", ["original_generator", "unreviewed", "wrong_channel", "wrong_review"])
async def test_unreviewed_or_mismatched_kabosu_package_cannot_be_sent(monkeypatch, invalid):
    _configure_discord(monkeypatch)
    meeting, envelope = package_fixture()
    if invalid == "original_generator":
        meeting.data["drive_export"]["minutes"]["generator"] = "groq"
    elif invalid == "unreviewed":
        meeting.data["drive_export"]["minutes"]["reviewed"] = False
    elif invalid == "wrong_channel":
        envelope["data"]["minutes"]["channel_id"] = "999"
    else:
        envelope["data"]["minutes"]["review_sha256"] = "different"
    factory = FakeClientFactory()
    with pytest.raises(DiscordDeliveryError):
        await handle_drive_export_completed(_fake_db(meeting), envelope, http_client_factory=factory)
    assert factory.calls == 0
