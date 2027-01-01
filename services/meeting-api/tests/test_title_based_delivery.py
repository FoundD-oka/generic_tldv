from contextlib import asynccontextmanager
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from meeting_api import drive_export, sweeps
from .conftest import MockResult
from .test_final_meeting_package import ready_meeting, export_db, kabosu_result
from .test_final_transcription import FetchAllResult


@pytest.fixture(autouse=True)
def package_mode(monkeypatch):
    monkeypatch.setenv("KABOSU_POST_MEETING_PACKAGE_ENABLED", "true")
    monkeypatch.setenv("KABOSU_DRIVE_SHARE_DOMAIN", "example.test")
    monkeypatch.setattr(drive_export.attributes, "flag_modified", MagicMock())


def titled_meeting(origin, title):
    meeting = ready_meeting()
    meeting.data.pop("calendar_event")
    key = "calendar_event" if origin == "calendar" else "meeting_title"
    meeting.data[key] = {"source": "google_calendar" if origin == "calendar" else "manual_join", "title": title}
    return meeting


@pytest.mark.parametrize("origin", ["calendar", "manual"])
@pytest.mark.parametrize("title", [None, "", " \t\u3000", "案件定例"])
@pytest.mark.parametrize("queue", [drive_export.queue_drive_export_if_needed, drive_export.requeue_drive_export])
def test_queue_requires_a_title_for_both_origins(origin, title, queue):
    meeting = titled_meeting(origin, title)
    meeting.data.pop("drive_export")
    eligible = bool(title and title.strip())
    assert queue(meeting, triggered_by="final_transcription_sweep") is eligible
    if eligible:
        assert meeting.data["drive_export"]["status"] == "queued"
        assert meeting.data["drive_export"]["title_delivery_enabled"] is True
    else:
        assert "drive_export" not in meeting.data


@pytest.mark.asyncio
@pytest.mark.parametrize("origin", ["calendar", "manual"])
@pytest.mark.parametrize("title", [None, "", " \t\u3000"])
async def test_untitled_pending_job_stops_before_minutes_upload_or_notification(origin, title):
    meeting = titled_meeting(origin, title)
    with patch.object(drive_export, "generate_meeting_minutes", new=AsyncMock()) as generate, \
         patch.object(drive_export, "upload_markdown_to_drive", new=AsyncMock()) as upload, \
         patch.object(drive_export, "send_drive_export_completed_hook", new=AsyncMock()) as notify:
        result = await drive_export.run_drive_export(meeting.id, export_db(meeting))
    assert result == {"status": "skipped", "reason": "meeting_title_missing"}
    assert meeting.data["drive_export"]["status"] == "skipped"
    generate.assert_not_awaited()
    upload.assert_not_awaited()
    notify.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("origin", ["calendar", "manual"])
async def test_titled_job_creates_and_sends_both_artifacts_for_either_origin(origin, monkeypatch):
    # The unified package policy supersedes the legacy calendar-only switch.
    monkeypatch.setenv("KABOSU_DRIVE_EXPORT_CALENDAR_ONLY", "true")
    meeting = titled_meeting(origin, "案件定例")
    meeting.data.pop("drive_export")
    assert drive_export.requeue_drive_export(meeting, triggered_by="post_meeting")
    upload = AsyncMock(side_effect=[
        {"id": "transcript", "webViewLink": "https://drive/transcript"},
        {"id": "minutes", "webViewLink": "https://drive/minutes"},
    ])
    with patch.object(drive_export, "generate_meeting_minutes", new=AsyncMock(return_value=kabosu_result())) as generate, \
         patch.object(drive_export, "upload_markdown_to_drive", new=upload), \
         patch.object(drive_export, "grant_domain_reader_permission", new=AsyncMock(return_value={"id": "permission"})), \
         patch.object(drive_export, "send_drive_export_completed_hook", new=AsyncMock()) as notify:
        result = await drive_export.run_drive_export(meeting.id, export_db(meeting))
    assert result["status"] == "done"
    assert upload.await_count == 1
    assert generate.call_args.args[0] == "案件定例"
    assert meeting.data["drive_export"]["package_version"] == 2
    uploaded = upload.call_args.args[1]
    # Trust notice first, then the minutes, then the verbatim transcript.
    assert uploaded.startswith("# この記録の扱い（AI・読み手向け）\n")
    assert uploaded.index("\n# 議事録\n") < uploaded.index("\n# 文字起こし（全文）\n")
    assert uploaded.endswith(generate.call_args.args[1])
    notify.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("new_title", ["", "別の案件"])
async def test_title_changed_during_export_prevents_stale_notification(new_title):
    meeting = titled_meeting("manual", "案件定例")
    async def generate(*args, **kwargs):
        meeting.data["meeting_title"]["title"] = new_title
        return kabosu_result()
    with patch.object(drive_export, "generate_meeting_minutes", new=generate), \
         patch.object(drive_export, "upload_markdown_to_drive", new=AsyncMock(return_value={"id": "file", "webViewLink": "https://drive/file"})), \
         patch.object(drive_export, "grant_domain_reader_permission", new=AsyncMock(return_value={"id": "permission"})), \
         patch.object(drive_export, "send_drive_export_completed_hook", new=AsyncMock()) as notify:
        result = await drive_export.run_drive_export(meeting.id, export_db(meeting))
    assert result["status"] == ("queued" if new_title else "skipped")
    notify.assert_not_awaited()


@pytest.mark.asyncio
async def test_direct_hook_without_title_never_claims_or_delivers(monkeypatch):
    monkeypatch.setenv("KABOSU_DRIVE_EXPORT_WEBHOOK_URL", "https://hook.test")
    meeting = titled_meeting("manual", "")
    db = AsyncMock()
    db.execute.return_value = MockResult([meeting])
    with patch("meeting_api.outbound_events.claim_outbound_event", new=AsyncMock()) as claim, \
         patch("meeting_api.webhook_delivery.deliver_with_result", new=AsyncMock()) as deliver:
        result = await drive_export.send_drive_export_completed_hook(meeting.id, db, file_id="file", web_view_link="https://drive/file", filename="file.md", content="text", calendar_event={})
    assert result is None
    claim.assert_not_awaited()
    deliver.assert_not_awaited()


@pytest.mark.asyncio
async def test_newly_requeued_manual_job_is_processed_by_sweep():
    meeting = titled_meeting("manual", "案件定例")
    assert "title_delivery_enabled" not in meeting.data["drive_export"]
    assert drive_export.requeue_drive_export(meeting, triggered_by="manual_api") is True
    assert meeting.data["drive_export"]["title_delivery_enabled"] is True
    assert drive_export.requeue_drive_export(meeting, triggered_by="manual_api") is False
    db = AsyncMock()
    db.execute.side_effect = [FetchAllResult([(meeting.id,)]), MockResult([meeting])]
    @asynccontextmanager
    async def factory():
        yield db
    with patch.object(drive_export, "run_drive_export", new=AsyncMock(return_value={"status":"done"})) as run:
        assert await sweeps._sweep_drive_export_jobs(factory) == 1
    run.assert_awaited_once_with(meeting.id, db)
    assert db.execute.call_args_list[0].args[1]["title_delivery_enabled"] is True
