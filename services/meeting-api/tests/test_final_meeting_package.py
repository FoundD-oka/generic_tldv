from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest

from meeting_api import drive_export, meeting_minutes
from meeting_api.final_transcription import run_deferred_transcription
from meeting_api.models import Transcription
from .conftest import MockResult, TEST_MEETING_ID, make_meeting
from .test_final_transcription import _meeting_with_audio_master


@pytest.fixture(autouse=True)
def package_enabled(monkeypatch):
    monkeypatch.setenv("KABOSU_POST_MEETING_PACKAGE_ENABLED", "true")
    monkeypatch.setenv("DEFERRED_TRANSCRIPTION_MODEL", "gemini-3.5-flash")
    monkeypatch.setenv("KABOSU_DRIVE_SHARE_DOMAIN", "example.test")
    monkeypatch.setattr(drive_export.attributes, "flag_modified", MagicMock())


def kabosu_result(markdown="# 議事録\n決定事項"):
    return {"markdown": markdown, "generator": "kabosu", "reviewed": True,
            "channel_id": "1", "generation_id": "kabosu-run", "review_sha256": "review-hash"}


def ready_meeting():
    return make_meeting(data={
        "calendar_event": {"source": "google_calendar", "title": "案件定例"},
        "final_transcription": {"status": "succeeded", "provider": "gemini", "source": "deferred_recording_master", "segment_count": 1, "run_id": "run-1"},
        "drive_export": {"status": "queued"},
    })


def export_db(meeting):
    db = AsyncMock()
    row = Transcription(meeting_id=meeting.id, start_time=0, end_time=2, text="確定した発言です", speaker="Alice")
    db.execute.side_effect = [MockResult([meeting]), MockResult([row]), MockResult([meeting])]
    return db


@pytest.mark.asyncio
@pytest.mark.parametrize("status,provider", [("skipped_no_speaker_events", "gemini"), ("failed", "gemini"), ("running", "gemini"), ("succeeded", "soniox")])
async def test_unfinalized_or_other_provider_never_exports_or_notifies(status, provider):
    meeting = ready_meeting()
    meeting.data["final_transcription"].update(status=status, provider=provider)
    with patch.object(drive_export, "upload_markdown_to_drive", new=AsyncMock()) as upload, \
         patch.object(drive_export, "send_drive_export_completed_hook", new=AsyncMock()) as notify:
        result = await drive_export.run_drive_export(meeting.id, export_db(meeting))
    assert result["status"] == "queued"
    upload.assert_not_awaited()
    notify.assert_not_awaited()
    assert meeting.data["drive_export"].get("attempts", 0) == 0


@pytest.mark.asyncio
async def test_two_artifacts_shared_before_notification_and_reused_on_retry():
    # Both artifacts now share a single file; a sharing failure must retain it.
    meeting = ready_meeting()
    upload = AsyncMock(return_value={"id": "combined", "webViewLink": "https://drive/combined"})
    generate = AsyncMock(return_value=kabosu_result())
    grant = AsyncMock(side_effect=[drive_export.DriveExportError("sharing unavailable"), {"id": "permission"}])
    notify = AsyncMock()
    with patch.object(drive_export, "upload_markdown_to_drive", new=upload), \
         patch.object(drive_export, "generate_meeting_minutes", new=generate), \
         patch.object(drive_export, "grant_domain_reader_permission", new=grant), \
         patch.object(drive_export, "send_drive_export_completed_hook", new=notify):
        with pytest.raises(drive_export.DriveExportError):
            await drive_export.run_drive_export(meeting.id, export_db(meeting))
        assert meeting.data["drive_export"]["file_id"] == "combined"
        assert meeting.data["drive_export"]["minutes"]["markdown"] == kabosu_result()["markdown"]
        notify.assert_not_awaited()
        result = await drive_export.run_drive_export(meeting.id, export_db(meeting))
    assert result["status"] == "done"
    assert upload.await_count == 2  # one file per attempt
    assert upload.call_args_list[0].kwargs["file_id"] is None
    assert upload.call_args_list[1].kwargs["file_id"] == "combined"
    generate.assert_awaited_once()
    assert grant.await_count == 2
    assert "確定した発言です" in generate.call_args.args[1]
    # Minutes cite the same numbered lines Kabosu was given.
    assert "[L0001 00:00]" in generate.call_args.args[1]
    uploaded = upload.call_args.args[1]
    assert uploaded.startswith("# この記録の扱い（AI・読み手向け）\n")
    assert uploaded.endswith(drive_export.build_combined_markdown(kabosu_result()["markdown"], generate.call_args.args[1]))
    notify.assert_awaited_once()
    assert meeting.data["drive_export"]["domain_permission"]["permission_id"]
    assert meeting.data["drive_export"]["package_version"] == 2


@pytest.mark.asyncio
async def test_minutes_failure_preserves_uploaded_transcript_and_never_notifies():
    # Preserve an existing file, but never upload a transcript-only replacement.
    meeting = ready_meeting()
    meeting.data["drive_export"]["file_id"] = "tx"
    with patch.object(drive_export, "upload_markdown_to_drive", new=AsyncMock()) as upload, \
         patch.object(drive_export, "grant_domain_reader_permission", new=AsyncMock(return_value={"id": "p"})), \
         patch.object(drive_export, "generate_meeting_minutes", new=AsyncMock(side_effect=ValueError("model unavailable"))), \
         patch.object(drive_export, "send_drive_export_completed_hook", new=AsyncMock()) as notify:
        with pytest.raises(drive_export.DriveExportError):
            await drive_export.run_drive_export(meeting.id, export_db(meeting))
    assert meeting.data["drive_export"]["status"] == "failed"
    assert meeting.data["drive_export"]["file_id"] == "tx"
    assert meeting.data["drive_export"]["retryable"] is True
    upload.assert_not_awaited()
    notify.assert_not_awaited()


@pytest.mark.asyncio
async def test_changed_final_run_during_export_is_requeued_without_notification():
    meeting = ready_meeting()
    async def generate(*args, **kwargs):
        meeting.data["final_transcription"]["run_id"] = "run-2"
        return kabosu_result()
    with patch.object(drive_export, "upload_markdown_to_drive", new=AsyncMock(return_value={"id": "file", "webViewLink": "https://drive/file"})), \
         patch.object(drive_export, "grant_domain_reader_permission", new=AsyncMock(return_value={"id": "p"})), \
         patch.object(drive_export, "generate_meeting_minutes", new=generate), \
         patch.object(drive_export, "send_drive_export_completed_hook", new=AsyncMock()) as notify:
        result = await drive_export.run_drive_export(meeting.id, export_db(meeting))
    assert result["status"] == "queued"
    notify.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("origin", ["calendar", "manual"])
@pytest.mark.parametrize("title", [None, "", " \t\u3000", "案件定例"])
async def test_gemini_package_uses_full_master_even_without_speaker_events(origin, title):
    metadata = {"speaker_events": []}
    key = "calendar_event" if origin == "calendar" else "meeting_title"
    metadata[key] = {"source": "google_calendar" if origin == "calendar" else "manual_join", "title": title}
    meeting = _meeting_with_audio_master(data=metadata)
    db = AsyncMock()
    async def execute(statement, *args, **kwargs):
        sql = str(statement)
        if "count(transcriptions.id)" in sql:
            return MockResult(scalar_value=2)
        if "FROM meetings" in sql:
            return MockResult([meeting])
        return MockResult()
    db.execute.side_effect = execute
    added = []
    db.add = MagicMock(side_effect=added.append)
    transcribe = AsyncMock(return_value={"language": "ja", "segments": [{"start": 0, "end": 10, "text": "音声全体からの確定本文", "speaker": "1"}]})
    with patch("meeting_api.final_transcription._download_recording_audio", new=AsyncMock(return_value=b"wav")), \
         patch("meeting_api.final_transcription._convert_audio_to_wav", return_value=(b"wav", "wav")), \
         patch("meeting_api.final_transcription._call_transcription_service", new=transcribe), \
         patch("meeting_api.final_transcription._lane_master_sources") as lanes, \
         patch("meeting_api.transcription_dictionary.load_dictionary_snapshot", new=AsyncMock(return_value=[])), \
         patch("meeting_api.final_transcription._clear_live_transcript_cache", new=AsyncMock()), \
         patch("meeting_api.final_transcription._publish_transcript_finalized", new=AsyncMock()):
        result = await run_deferred_transcription(TEST_MEETING_ID, db, mode="replace")
    assert result.segment_count == 1
    transcribe.assert_awaited_once()
    lanes.assert_not_called()
    assert added[0].text == "音声全体からの確定本文"
    assert added[0].speaker_cluster == "1"
    assert meeting_minutes.final_package_ready(meeting.data)
    if title and title.strip():
        assert meeting.data["drive_export"]["status"] == "queued"
        assert meeting.data["drive_export"]["title_delivery_enabled"] is True
    else:
        assert "drive_export" not in meeting.data


@pytest.mark.asyncio
async def test_long_transcript_uses_every_character_including_last_section(monkeypatch):
    import hashlib
    monkeypatch.setenv("KABOSU_DRIVE_EXPORT_WEBHOOK_SECRET", "test")
    transcript = "先頭\n" + "会議での発言\n" * 5000 + "最後の重要な決定"
    result = kabosu_result()
    result["transcript_sha256"] = hashlib.sha256(transcript.encode()).hexdigest()
    client = AsyncMock()
    client.__aenter__.return_value = client
    client.post.return_value = httpx.Response(200, json={"id": "a" * 64, "status": "succeeded", "result": result})
    with patch.object(meeting_minutes.httpx, "AsyncClient", return_value=client):
        returned = await meeting_minutes.generate_meeting_minutes("定例", transcript, meeting_id=81, final_run_id="run-1")
    assert client.post.call_args.kwargs["json"]["transcript"] == transcript
    assert client.post.call_args.kwargs["json"]["transcript"].endswith("最後の重要な決定")
    client.post.assert_awaited_once()
    assert returned["markdown"] == result["markdown"]
    assert returned["generator"] == "kabosu"


@pytest.mark.asyncio
async def test_truncated_minutes_are_rejected(monkeypatch):
    monkeypatch.setenv("KABOSU_DRIVE_EXPORT_WEBHOOK_SECRET", "test")
    client = AsyncMock()
    client.__aenter__.return_value = client
    client.post.return_value = httpx.Response(200, json={"id": "a" * 64, "status": "succeeded", "result": {"markdown": "途切れた本文", "reviewed": False}})
    with patch.object(meeting_minutes.httpx, "AsyncClient", return_value=client):
        with pytest.raises(ValueError, match="incomplete"):
            await meeting_minutes.generate_meeting_minutes("定例", "全文", meeting_id=81, final_run_id="run-1")


@pytest.mark.asyncio
async def test_completion_hook_carries_both_artifacts_and_final_revision(monkeypatch):
    from meeting_api.webhook_delivery import DeliveryResult
    monkeypatch.setenv("KABOSU_DRIVE_EXPORT_WEBHOOK_URL", "https://internal.test/hook")
    meeting = ready_meeting()
    meeting.data["drive_export"].update(
        status="done", final_transcription_run_id="run-1", package_version=2,
        file_id="tx", web_view_link="https://drive/tx", content_sha256="combined-hash",
        minutes={**kabosu_result(), "file_id": "minutes", "filename": "議事録.md", "web_view_link": "https://drive/minutes"},
    )
    db = AsyncMock()
    db.execute.return_value = MockResult([meeting])
    deliver = AsyncMock(return_value=DeliveryResult(status="delivered", response=httpx.Response(200)))
    with patch("meeting_api.webhook_delivery.deliver_with_result", new=deliver), \
         patch("meeting_api.outbound_events.flag_modified", new=MagicMock()):
        await drive_export.send_drive_export_completed_hook(
            meeting.id, db, file_id="tx", web_view_link="https://drive/tx",
            filename="文字起こし.md", content="確定本文", calendar_event=meeting.data["calendar_event"],
        )
    data = deliver.call_args.kwargs["payload"]["data"]
    assert data["package_version"] == 2
    assert data["final_transcription_run_id"] == "run-1"
    assert data["drive_export"]["web_view_link"] == "https://drive/tx"
    assert data["drive_export"]["content_sha256"] == "combined-hash"
    assert data["minutes"]["reviewed"] is True
    assert "web_view_link" not in data["minutes"]


def test_combined_document_preserves_both_inputs_verbatim_and_in_order():
    minutes = "  検品済み議事録\n決定事項\n"
    transcript = "会議の最初\n" + "発言全文\n" * 12000 + "末尾の発言\n  "
    combined = drive_export.build_combined_markdown(minutes, transcript)
    assert combined == "# 議事録\n\n" + minutes + "\n\n---\n\n# 文字起こし（全文）\n\n" + transcript
    assert combined.endswith(transcript)


@pytest.mark.parametrize("minutes,transcript", [("", "全文"), ("議事録", " \n")])
def test_combined_document_rejects_missing_sections(minutes, transcript):
    with pytest.raises(drive_export.DriveExportError):
        drive_export.build_combined_markdown(minutes, transcript)


@pytest.mark.asyncio
async def test_existing_v1_file_and_permission_are_reused_without_another_minutes_file():
    import hashlib
    meeting = ready_meeting()
    transcript = "既存の全文\n"
    meeting.data["drive_export"].update(
        package_version=1, file_id="existing-transcript", domain_permission={"permission_id": "shared"},
        minutes={**kabosu_result(), "source_sha256": hashlib.sha256(transcript.encode()).hexdigest(), "file_id": "old-minutes"},
    )
    with patch.object(drive_export, "build_drive_markdown", return_value=transcript), \
         patch.object(drive_export, "generate_meeting_minutes", new=AsyncMock()) as generate, \
         patch.object(drive_export, "upload_markdown_to_drive", new=AsyncMock(return_value={"id": "existing-transcript", "webViewLink": "https://drive/combined"})) as upload, \
         patch.object(drive_export, "grant_domain_reader_permission", new=AsyncMock()) as grant, \
         patch.object(drive_export, "send_drive_export_completed_hook", new=AsyncMock()):
        await drive_export.run_drive_export(meeting.id, export_db(meeting))
    generate.assert_not_awaited()
    grant.assert_not_awaited()
    upload.assert_awaited_once()
    assert upload.call_args.kwargs["file_id"] == "existing-transcript"
    assert upload.call_args.args[1].endswith(transcript)
    assert meeting.data["drive_export"]["content_sha256"] == hashlib.sha256(upload.call_args.args[1].encode()).hexdigest()
