from __future__ import annotations

from contextlib import asynccontextmanager
from datetime import datetime
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from meeting_api import sweeps
from meeting_api.drive_export import (
    build_combined_markdown,
    build_drive_markdown,
    build_record_notice,
    drive_export_filename,
    queue_drive_export_if_needed,
    requeue_drive_export,
    resolve_export_title,
    run_drive_export,
    send_drive_export_completed_hook,
)
from meeting_api.models import Transcription
from meeting_api.schemas import MeetingStatus

from .conftest import TEST_MEETING_ID, MockResult, make_meeting
from .test_final_transcription import FetchAllResult


def _calendar_event():
    return {
        "source": "google_calendar",
        "calendar_event_id": 7,
        "external_event_id": "gcal-1",
        "title": "週次定例",
        "start_time": "2026-07-03T10:00:00+09:00",
        "end_time": "2026-07-03T11:00:00+09:00",
        "meeting_url": "https://meet.google.com/abc-defg-hij",
        "platform": "google_meet",
    }


def test_queue_drive_export_only_for_calendar_origin():
    meeting = make_meeting(
        status=MeetingStatus.COMPLETED.value,
        data={"calendar_event": _calendar_event()},
    )

    with patch("meeting_api.drive_export.attributes.flag_modified", new=MagicMock()):
        changed = queue_drive_export_if_needed(meeting, triggered_by="final_transcription_sweep")

    assert changed is True
    assert meeting.data["drive_export"]["status"] == "queued"
    assert meeting.data["drive_export"]["attempts"] == 0
    assert meeting.data["drive_export_status"] == "queued"


def test_queue_drive_export_defaults_to_all_meetings():
    meeting = make_meeting(status=MeetingStatus.COMPLETED.value, data={})

    with patch("meeting_api.drive_export.attributes.flag_modified", new=MagicMock()):
        changed = queue_drive_export_if_needed(meeting, triggered_by="final_transcription_sweep")

    assert changed is True
    assert meeting.data["drive_export"]["status"] == "queued"


def test_queue_drive_export_calendar_only_skips_non_calendar(monkeypatch):
    monkeypatch.setenv("KABOSU_DRIVE_EXPORT_CALENDAR_ONLY", "true")
    meeting = make_meeting(status=MeetingStatus.COMPLETED.value, data={})

    with patch("meeting_api.drive_export.attributes.flag_modified", new=MagicMock()):
        changed = queue_drive_export_if_needed(meeting, triggered_by="final_transcription_sweep")

    assert changed is False
    assert "drive_export" not in meeting.data


def test_build_drive_markdown_uses_calendar_meta_and_speaker_labels():
    meeting = make_meeting(data={"calendar_event": _calendar_event()})
    rows = [
        Transcription(meeting_id=meeting.id, start_time=0, end_time=2, speaker="Alice", text="こんにちは", language="ja"),
        Transcription(meeting_id=meeting.id, start_time=62, end_time=65, speaker="Bob", text="進めます", language="ja"),
    ]

    markdown = build_drive_markdown(meeting, _calendar_event(), rows)

    assert "# 週次定例" in markdown
    assert "- 参加者: Alice, Bob" in markdown
    assert "- [L0001 00:00] **Alice（推定）**: こんにちは" in markdown
    assert "- [L0002 01:02] **Bob（推定）**: 進めます" in markdown


def _reliability_rows(meeting_id):
    return [
        Transcription(meeting_id=meeting_id, start_time=0, end_time=2, speaker="Alice",
                      speaker_auto="Alice", text="こんにちは", language="ja"),
        Transcription(meeting_id=meeting_id, start_time=5, end_time=6, speaker="Bob",
                      text="   ", language="ja"),
        Transcription(meeting_id=meeting_id, start_time=62, end_time=65, speaker="Bob",
                      speaker_auto="Speaker 2", text="進めます", language="ja"),
        Transcription(meeting_id=meeting_id, start_time=70, end_time=72, speaker="Unknown",
                      speaker_auto="Unknown", text="はい", language="ja"),
        Transcription(meeting_id=meeting_id, start_time=80, end_time=82, speaker=None,
                      text="以上です", language="ja"),
    ]


def test_build_drive_markdown_numbers_lines_and_marks_speaker_reliability():
    # Speaker names are guesses unless a person corrected them, and every
    # spoken line gets a stable ID the minutes cite as evidence.
    meeting = make_meeting(data={"calendar_event": _calendar_event()})

    markdown = build_drive_markdown(meeting, _calendar_event(), _reliability_rows(meeting.id))

    assert "- [L0001 00:00] **Alice（推定）**: こんにちは" in markdown
    assert "- [L0002 01:02] **Bob（修正済み）**: 進めます" in markdown
    assert "- [L0003 01:10] **話者不明**: はい" in markdown
    assert "- [L0004 01:20] **話者不明**: 以上です" in markdown
    assert "L0005" not in markdown  # blank rows get no line ID
    assert "- 日時（予定）: 2026-07-03(金) 10:00〜11:00 JST" in markdown
    assert "- 話者名: 自動推定（人による修正 1件、話者不明 2/4行）" in markdown


def test_build_drive_markdown_uses_hours_for_long_meetings_and_keeps_one_line_per_utterance():
    # "105:30" would not be a valid transcript time for the minutes validator.
    meeting = make_meeting(data={"calendar_event": _calendar_event()})
    rows = [Transcription(meeting_id=meeting.id, start_time=6330, end_time=6332, speaker="Alice",
                          speaker_auto="Alice", text="一行目\n二行目\r\n三行目", language="ja")]

    markdown = build_drive_markdown(meeting, _calendar_event(), rows)

    assert "- [L0001 1:45:30] **Alice（推定）**: 一行目 二行目 三行目" in markdown


def test_cluster_rename_of_unnamed_speaker_counts_as_human_correction():
    # Renaming a cluster that had no auto label leaves speaker_auto NULL; the
    # saved cluster correction is what proves a person named it.
    meeting = make_meeting(data={
        "calendar_event": _calendar_event(),
        "speaker_corrections": {"clusters": {"c1": "Carol"}},
    })
    rows = [
        Transcription(meeting_id=meeting.id, start_time=0, end_time=2, speaker="Carol",
                      speaker_auto=None, speaker_cluster="c1", text="お願いします", language="ja"),
        Transcription(meeting_id=meeting.id, start_time=3, end_time=4, speaker="Dave",
                      speaker_auto=None, speaker_cluster="c2", text="はい", language="ja"),
    ]

    markdown = build_drive_markdown(meeting, _calendar_event(), rows)
    notice = build_record_notice(meeting, _calendar_event(), rows, with_minutes=True)

    assert "- [L0001 00:00] **Carol（修正済み）**: お願いします" in markdown
    assert "- [L0002 00:03] **Dave（推定）**: はい" in markdown
    assert "人による修正 1件" in markdown
    assert "人による修正は1件" in notice


def test_record_notice_states_how_far_the_record_can_be_trusted():
    meeting = make_meeting(
        data={"calendar_event": _calendar_event()},
        start_time=datetime(2026, 7, 3, 1, 2, 0),  # naive UTC = 10:02 JST
        end_time=datetime(2026, 7, 3, 1, 58, 0),
    )

    notice = build_record_notice(meeting, _calendar_event(), _reliability_rows(meeting.id), with_minutes=True)

    assert notice.startswith("# この記録の扱い（AI・読み手向け）\n")
    assert "人による内容確認はしていない" in notice
    assert "人による修正は1件、話者不明は4行中2行（50%）" in notice
    assert "発言者や担当者を話者名だけで断定しない" in notice
    assert "2026-07-03(金) 10:02〜10:58 JST（予定 10:00〜11:00）" in notice
    assert "記録にないことは「話されなかった」ことを意味しない" in notice
    assert "「カボスの所感」はカボスの解釈" in notice
    assert "〔根拠 L0012〕" in notice

    plain = build_record_notice(meeting, _calendar_event(), [], with_minutes=False)
    assert "文字起こしなし" in plain
    assert "カボスの所感" not in plain


def test_combined_markdown_puts_record_notice_before_minutes():
    combined = build_combined_markdown("議事録本文", "全文", notice="# この記録の扱い\n\n- 注意\n\n")

    assert combined.startswith("# この記録の扱い\n\n- 注意\n\n# 議事録\n\n議事録本文")
    assert combined.endswith("# 文字起こし（全文）\n\n全文")


@pytest.mark.asyncio
async def test_run_drive_export_uploads_markdown_and_marks_done():
    meeting = make_meeting(
        id=TEST_MEETING_ID,
        status=MeetingStatus.COMPLETED.value,
        data={
            "calendar_event": _calendar_event(),
            "drive_export": {"status": "queued", "attempts": 0},
        },
        created_at=datetime(2026, 7, 3, 1, 0, 0),
    )
    transcripts = [
        Transcription(meeting_id=meeting.id, start_time=0, end_time=2, speaker="Alice", text="完了です", language="ja"),
    ]
    db = AsyncMock()
    db.execute = AsyncMock(side_effect=[
        MockResult([meeting]),
        MockResult(transcripts),
        MockResult([meeting]),  # pre-done refresh (mid-export mutation check)
    ])
    db.commit = AsyncMock()
    uploaded = AsyncMock(return_value={"id": "drive-file-1", "webViewLink": "https://drive/file"})

    with patch("meeting_api.drive_export.attributes.flag_modified", new=MagicMock()), \
         patch("meeting_api.drive_export.upload_markdown_to_drive", new=uploaded):
        result = await run_drive_export(TEST_MEETING_ID, db)

    assert result["status"] == "done"
    assert result["id"] == "drive-file-1"
    assert meeting.data["drive_export"]["status"] == "done"
    assert meeting.data["drive_export"]["file_id"] == "drive-file-1"
    filename, content = uploaded.await_args.args
    assert filename == "2026-07-03_1000_週次定例.md"
    assert "- [L0001 00:00] **Alice（推定）**: 完了です" in content
    assert content.startswith("# この記録の扱い（AI・読み手向け）\n")
    assert "カボスの所感" not in content  # transcript-only export has no minutes
    assert db.commit.await_count == 2


@pytest.mark.asyncio
async def test_run_drive_export_non_calendar_meeting_uses_meeting_metadata():
    meeting = make_meeting(
        id=TEST_MEETING_ID,
        status=MeetingStatus.COMPLETED.value,
        data={"drive_export": {"status": "queued", "attempts": 0}},
        start_time=datetime(2026, 7, 3, 10, 0, 0),
    )
    transcripts = [
        Transcription(meeting_id=meeting.id, start_time=0, end_time=2, speaker="Alice", text="手動参加", language="ja"),
    ]
    db = AsyncMock()
    db.execute = AsyncMock(side_effect=[
        MockResult([meeting]),
        MockResult(transcripts),
        MockResult([meeting]),  # pre-done refresh (mid-export mutation check)
    ])
    db.commit = AsyncMock()
    uploaded = AsyncMock(return_value={"id": "drive-file-2", "webViewLink": "https://drive/file2"})

    with patch("meeting_api.drive_export.attributes.flag_modified", new=MagicMock()), \
         patch("meeting_api.drive_export.upload_markdown_to_drive", new=uploaded):
        result = await run_drive_export(TEST_MEETING_ID, db)

    assert result["status"] == "done"
    assert meeting.data["drive_export"]["status"] == "done"
    filename, content = uploaded.await_args.args
    assert filename.endswith(".md")
    assert "**Alice（推定）**: 手動参加" in content


@pytest.mark.asyncio
async def test_upload_markdown_to_drive_supports_shared_drives(monkeypatch):
    from meeting_api.drive_export import upload_markdown_to_drive

    monkeypatch.setenv("KABOSU_DRIVE_FOLDER_ID", "shared-drive-folder")
    response = MagicMock()
    response.status_code = 200
    response.json = MagicMock(return_value={"id": "f1", "webViewLink": "https://drive/f1"})
    client = AsyncMock()
    client.post = AsyncMock(return_value=response)
    client_ctx = MagicMock()
    client_ctx.__aenter__ = AsyncMock(return_value=client)
    client_ctx.__aexit__ = AsyncMock(return_value=False)

    with patch("meeting_api.drive_export.refresh_google_access_token", new=AsyncMock(return_value="tok")), \
         patch("meeting_api.drive_export.httpx.AsyncClient", return_value=client_ctx):
        await upload_markdown_to_drive("note.md", "# hi")

    assert client.post.await_args.kwargs["params"]["supportsAllDrives"] == "true"


def _drive_client(*, get_mime=None):
    created = MagicMock(status_code=200)
    created.json = MagicMock(return_value={"id": "new-doc", "webViewLink": "https://docs/new-doc"})
    patched = MagicMock(status_code=200)
    patched.json = MagicMock(return_value={"id": "doc-1", "webViewLink": "https://docs/doc-1"})
    meta = MagicMock(status_code=200)
    meta.json = MagicMock(return_value={"id": "doc-1", "mimeType": get_mime})
    client = AsyncMock()
    client.post = AsyncMock(return_value=created)
    client.patch = AsyncMock(return_value=patched)
    client.get = AsyncMock(return_value=meta)
    ctx = MagicMock()
    ctx.__aenter__ = AsyncMock(return_value=client)
    ctx.__aexit__ = AsyncMock(return_value=False)
    return client, ctx


def _sent_metadata(call) -> dict:
    import json as _json
    body = call.kwargs["content"].decode("utf-8")
    start = body.index("\r\n\r\n") + 4
    return _json.loads(body[start:body.index("\r\n", start)])


@pytest.mark.asyncio
async def test_upload_converts_markdown_into_google_doc(monkeypatch):
    from meeting_api.drive_export import GOOGLE_DOC_MIME, upload_markdown_to_drive

    monkeypatch.setenv("KABOSU_DRIVE_FOLDER_ID", "folder")
    client, ctx = _drive_client()
    with patch("meeting_api.drive_export.refresh_google_access_token", new=AsyncMock(return_value="tok")), \
         patch("meeting_api.drive_export.httpx.AsyncClient", return_value=ctx):
        result = await upload_markdown_to_drive("2026-07-03_1000_週次定例.md", "# 議事録")

    metadata = _sent_metadata(client.post.await_args)
    assert metadata["mimeType"] == GOOGLE_DOC_MIME
    assert metadata["name"] == "2026-07-03_1000_週次定例"
    assert metadata["parents"] == ["folder"]
    assert b"Content-Type: text/markdown" in client.post.await_args.kwargs["content"]
    assert result["id"] == "new-doc"


@pytest.mark.asyncio
async def test_upload_replaces_existing_google_doc_in_place(monkeypatch):
    from meeting_api.drive_export import GOOGLE_DOC_MIME, upload_markdown_to_drive

    monkeypatch.setenv("KABOSU_DRIVE_FOLDER_ID", "folder")
    client, ctx = _drive_client(get_mime=GOOGLE_DOC_MIME)
    with patch("meeting_api.drive_export.refresh_google_access_token", new=AsyncMock(return_value="tok")), \
         patch("meeting_api.drive_export.httpx.AsyncClient", return_value=ctx):
        result = await upload_markdown_to_drive("note.md", "# hi", file_id="doc-1")

    assert client.patch.await_args.args[0].endswith("/doc-1")
    assert "parents" not in _sent_metadata(client.patch.await_args)
    client.post.assert_not_awaited()
    assert result["id"] == "doc-1"


@pytest.mark.asyncio
async def test_upload_recreates_legacy_markdown_file_as_google_doc(monkeypatch):
    from meeting_api.drive_export import GOOGLE_DOC_MIME, upload_markdown_to_drive

    monkeypatch.setenv("KABOSU_DRIVE_FOLDER_ID", "folder")
    client, ctx = _drive_client(get_mime="text/markdown")
    with patch("meeting_api.drive_export.refresh_google_access_token", new=AsyncMock(return_value="tok")), \
         patch("meeting_api.drive_export.httpx.AsyncClient", return_value=ctx):
        result = await upload_markdown_to_drive("note.md", "# hi", file_id="legacy-md")

    client.patch.assert_not_awaited()
    assert _sent_metadata(client.post.await_args)["mimeType"] == GOOGLE_DOC_MIME
    assert result["id"] == "new-doc"


@pytest.mark.asyncio
async def test_sweep_drive_export_jobs_runs_queued_job():
    meeting = make_meeting(
        id=TEST_MEETING_ID,
        status=MeetingStatus.COMPLETED.value,
        data={
            "calendar_event": _calendar_event(),
            "drive_export": {"status": "queued", "attempts": 0},
        },
    )
    db = AsyncMock()
    db.execute = AsyncMock(side_effect=[
        FetchAllResult([(TEST_MEETING_ID,)]),
        MockResult([meeting]),
    ])
    db.commit = AsyncMock()

    @asynccontextmanager
    async def db_session_factory():
        yield db

    with patch("meeting_api.drive_export.run_drive_export", new=AsyncMock(return_value={"status": "done"})) as run:
        swept = await sweeps._sweep_drive_export_jobs(db_session_factory)

    assert swept == 1
    run.assert_awaited_once_with(TEST_MEETING_ID, db)


# ---------------------------------------------------------------------------
# Speaker-update requeue (issue #23) — including the mid-export race
# ---------------------------------------------------------------------------


def test_requeue_drive_export_requeues_done_export():
    meeting = make_meeting(
        id=TEST_MEETING_ID,
        status=MeetingStatus.COMPLETED.value,
        data={"drive_export": {"status": "done", "file_id": "f-1", "attempts": 2}},
    )
    with patch("meeting_api.drive_export.attributes.flag_modified", new=MagicMock()):
        assert requeue_drive_export(meeting, triggered_by="speaker_update") is True
    state = meeting.data["drive_export"]
    assert state["status"] == "queued"
    assert state["requeued_from"] == "done"
    assert state["file_id"] == "f-1"
    assert state["attempts"] == 0


def test_requeue_during_running_export_flags_rerun_instead_of_requeue():
    """A running export is rendering OLD rows; flag rerun_requested so the
    exporter re-queues itself instead of finishing as stale `done`."""
    meeting = make_meeting(
        id=TEST_MEETING_ID,
        status=MeetingStatus.COMPLETED.value,
        data={"drive_export": {"status": "running", "attempts": 1}},
    )
    with patch("meeting_api.drive_export.attributes.flag_modified", new=MagicMock()):
        assert requeue_drive_export(meeting, triggered_by="speaker_update") is True
    state = meeting.data["drive_export"]
    assert state["status"] == "running"  # untouched
    assert state["rerun_requested"] is True


def test_requeue_while_already_queued_is_noop():
    meeting = make_meeting(
        id=TEST_MEETING_ID,
        status=MeetingStatus.COMPLETED.value,
        data={"drive_export": {"status": "queued", "attempts": 0}},
    )
    assert requeue_drive_export(meeting, triggered_by="speaker_update") is False
    assert meeting.data["drive_export"]["status"] == "queued"


@pytest.mark.asyncio
async def test_run_drive_export_requeues_when_content_changed_mid_export():
    """rerun_requested committed by a speaker PATCH during the upload must
    send the export back to queued (the uploaded file has stale names)."""
    meeting = make_meeting(
        id=TEST_MEETING_ID,
        status=MeetingStatus.COMPLETED.value,
        data={
            "calendar_event": _calendar_event(),
            "drive_export": {"status": "queued", "attempts": 0},
        },
        created_at=datetime(2026, 7, 3, 1, 0, 0),
    )
    transcripts = [
        Transcription(meeting_id=meeting.id, start_time=0, end_time=2, speaker="Alice", text="完了です", language="ja"),
    ]
    # The refresh select returns a meeting whose drive_export was mutated
    # mid-export by the speaker-update endpoint.
    refreshed = make_meeting(
        id=TEST_MEETING_ID,
        status=MeetingStatus.COMPLETED.value,
        data={
            "calendar_event": _calendar_event(),
            "drive_export": {"status": "running", "attempts": 1, "rerun_requested": True},
        },
    )
    db = AsyncMock()
    db.execute = AsyncMock(side_effect=[
        MockResult([meeting]),
        MockResult(transcripts),
        MockResult([refreshed]),
    ])
    db.commit = AsyncMock()
    uploaded = AsyncMock(return_value={"id": "drive-file-1", "webViewLink": "https://drive/file"})

    with patch("meeting_api.drive_export.attributes.flag_modified", new=MagicMock()), \
         patch("meeting_api.drive_export.upload_markdown_to_drive", new=uploaded):
        result = await run_drive_export(TEST_MEETING_ID, db)

    assert result["status"] == "queued"
    state = refreshed.data["drive_export"]
    assert state["status"] == "queued"
    assert state["rerun_requested"] is False
    assert state["file_id"] == "drive-file-1"  # next run updates the same file


@pytest.mark.asyncio
async def test_run_drive_export_updates_existing_drive_file_in_place():
    meeting = make_meeting(
        id=TEST_MEETING_ID,
        status=MeetingStatus.COMPLETED.value,
        data={
            "calendar_event": _calendar_event(),
            "drive_export": {"status": "queued", "attempts": 0, "file_id": "existing-file"},
        },
        created_at=datetime(2026, 7, 3, 1, 0, 0),
    )
    transcripts = []
    db = AsyncMock()
    db.execute = AsyncMock(side_effect=[
        MockResult([meeting]),
        MockResult(transcripts),
        MockResult([meeting]),
    ])
    db.commit = AsyncMock()
    uploaded = AsyncMock(return_value={"id": "existing-file", "webViewLink": "https://drive/file"})

    with patch("meeting_api.drive_export.attributes.flag_modified", new=MagicMock()), \
         patch("meeting_api.drive_export.upload_markdown_to_drive", new=uploaded):
        result = await run_drive_export(TEST_MEETING_ID, db)

    assert result["status"] == "done"
    assert uploaded.await_args.kwargs["file_id"] == "existing-file"


# ---------------------------------------------------------------------------
# Domain read permission on the exported Drive file
# ---------------------------------------------------------------------------


def _permission_client(status_code=200, body=None):
    """AsyncClient context manager double that records POST calls."""
    response = MagicMock()
    response.status_code = status_code
    response.text = "permission error" if status_code >= 400 else "ok"
    response.json = MagicMock(return_value=body or {"id": "perm-1", "type": "domain", "role": "reader"})
    client = AsyncMock()
    client.post = AsyncMock(return_value=response)
    ctx = MagicMock()
    ctx.__aenter__ = AsyncMock(return_value=client)
    ctx.__aexit__ = AsyncMock(return_value=False)
    return client, ctx


@pytest.mark.asyncio
async def test_grant_domain_reader_permission_posts_domain_reader(monkeypatch):
    from meeting_api.drive_export import grant_domain_reader_permission

    monkeypatch.setenv("KABOSU_DRIVE_SHARE_DOMAIN", "bonginkan.ai")
    client, ctx = _permission_client()

    with patch("meeting_api.drive_export.refresh_google_access_token", new=AsyncMock(return_value="tok")), \
         patch("meeting_api.drive_export.httpx.AsyncClient", return_value=ctx):
        granted = await grant_domain_reader_permission("drive-file-1")

    assert granted["id"] == "perm-1"
    url = client.post.await_args.args[0]
    assert url.endswith("/drive/v3/files/drive-file-1/permissions")
    assert client.post.await_args.kwargs["params"]["supportsAllDrives"] == "true"
    assert client.post.await_args.kwargs["json"] == {
        "type": "domain",
        "role": "reader",
        "domain": "bonginkan.ai",
        "allowFileDiscovery": False,
    }


@pytest.mark.asyncio
async def test_grant_domain_reader_permission_skips_without_domain(monkeypatch):
    from meeting_api.drive_export import grant_domain_reader_permission

    monkeypatch.delenv("KABOSU_DRIVE_SHARE_DOMAIN", raising=False)
    client, ctx = _permission_client()

    with patch("meeting_api.drive_export.refresh_google_access_token", new=AsyncMock(return_value="tok")), \
         patch("meeting_api.drive_export.httpx.AsyncClient", return_value=ctx):
        granted = await grant_domain_reader_permission("drive-file-1")

    assert granted == {"skipped": True}
    assert client.post.await_count == 0


@pytest.mark.asyncio
async def test_run_drive_export_records_domain_permission_once(monkeypatch):
    monkeypatch.setenv("KABOSU_DRIVE_SHARE_DOMAIN", "bonginkan.ai")
    monkeypatch.delenv("KABOSU_DRIVE_EXPORT_WEBHOOK_URL", raising=False)
    meeting = make_meeting(
        id=TEST_MEETING_ID,
        status=MeetingStatus.COMPLETED.value,
        data={
            "calendar_event": _calendar_event(),
            "drive_export": {"status": "queued", "attempts": 0},
        },
        created_at=datetime(2026, 7, 3, 1, 0, 0),
    )
    db = AsyncMock()
    db.execute = AsyncMock(side_effect=[
        MockResult([meeting]),
        MockResult([]),
        MockResult([meeting]),
    ])
    db.commit = AsyncMock()
    uploaded = AsyncMock(return_value={"id": "drive-file-1", "webViewLink": "https://drive/file"})
    client, ctx = _permission_client()

    with patch("meeting_api.drive_export.attributes.flag_modified", new=MagicMock()), \
         patch("meeting_api.drive_export.upload_markdown_to_drive", new=uploaded), \
         patch("meeting_api.drive_export.refresh_google_access_token", new=AsyncMock(return_value="tok")), \
         patch("meeting_api.drive_export.httpx.AsyncClient", return_value=ctx):
        await run_drive_export(TEST_MEETING_ID, db)

    state = meeting.data["drive_export"]
    assert state["status"] == "done"
    assert state["domain_permission"]["permission_id"] == "perm-1"
    assert state["domain_permission"]["domain"] == "bonginkan.ai"
    assert client.post.await_count == 1

    # Re-export of the same meeting must not grant the permission twice.
    meeting.data["drive_export"]["status"] = "queued"
    db2 = AsyncMock()
    db2.execute = AsyncMock(side_effect=[
        MockResult([meeting]),
        MockResult([]),
        MockResult([meeting]),
    ])
    db2.commit = AsyncMock()

    with patch("meeting_api.drive_export.attributes.flag_modified", new=MagicMock()), \
         patch("meeting_api.drive_export.upload_markdown_to_drive", new=uploaded), \
         patch("meeting_api.drive_export.refresh_google_access_token", new=AsyncMock(return_value="tok")), \
         patch("meeting_api.drive_export.httpx.AsyncClient", return_value=ctx):
        await run_drive_export(TEST_MEETING_ID, db2)

    assert client.post.await_count == 1
    assert meeting.data["drive_export"]["domain_permission"]["permission_id"] == "perm-1"


@pytest.mark.asyncio
async def test_run_drive_export_permission_failure_marks_failed_with_file_id(monkeypatch):
    from meeting_api.drive_export import DriveExportError

    monkeypatch.setenv("KABOSU_DRIVE_SHARE_DOMAIN", "bonginkan.ai")
    monkeypatch.setenv("KABOSU_DRIVE_EXPORT_WEBHOOK_URL", "http://calendar-service:8050/internal/webhooks/drive-export-completed")
    meeting = make_meeting(
        id=TEST_MEETING_ID,
        status=MeetingStatus.COMPLETED.value,
        data={
            "calendar_event": _calendar_event(),
            "drive_export": {"status": "queued", "attempts": 0},
        },
        created_at=datetime(2026, 7, 3, 1, 0, 0),
    )
    db = AsyncMock()
    db.execute = AsyncMock(side_effect=[
        MockResult([meeting]),
        MockResult([]),
    ])
    db.commit = AsyncMock()
    uploaded = AsyncMock(return_value={"id": "drive-file-1", "webViewLink": "https://drive/file"})
    client, ctx = _permission_client(status_code=500)
    delivered = AsyncMock()

    with patch("meeting_api.drive_export.attributes.flag_modified", new=MagicMock()), \
         patch("meeting_api.drive_export.upload_markdown_to_drive", new=uploaded), \
         patch("meeting_api.drive_export.refresh_google_access_token", new=AsyncMock(return_value="tok")), \
         patch("meeting_api.drive_export.httpx.AsyncClient", return_value=ctx), \
         patch("meeting_api.webhook_delivery.deliver_with_result", new=delivered):
        with pytest.raises(DriveExportError):
            await run_drive_export(TEST_MEETING_ID, db)

    state = meeting.data["drive_export"]
    assert state["status"] == "failed"
    assert state["retryable"] is True
    assert state["file_id"] == "drive-file-1"  # retry PATCHes the same file
    assert "domain_permission" not in state
    assert delivered.await_count == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("package", ["true", "false"])
@pytest.mark.parametrize("error", [RuntimeError("down"), "drive"], ids=["unexpected", "drive error"])
async def test_a_failed_export_keeps_what_was_written_meanwhile(monkeypatch, package, error):
    """The recording rescue runs at the same time and writes the same JSON."""
    from meeting_api.drive_export import DriveExportError

    monkeypatch.setenv("KABOSU_POST_MEETING_PACKAGE_ENABLED", package)
    meeting = make_meeting(
        id=TEST_MEETING_ID,
        status=MeetingStatus.COMPLETED.value,
        data={
            "calendar_event": _calendar_event(),
            "final_transcription": {
                "status": "succeeded", "provider": "gemini", "run_id": "run-1",
                "source": "deferred_recording_master", "segment_count": 1,
            },
            "drive_export": {"status": "queued", "attempts": 0},
        },
        created_at=datetime(2026, 7, 3, 1, 0, 0),
    )
    db = AsyncMock()
    db.execute = AsyncMock(side_effect=[MockResult([meeting]), MockResult([])])

    async def refresh(row, with_for_update=False):
        assert with_for_update is True  # or a write could still land before our commit
        row.data = {**row.data, "recordings": [{"id": 1}]}

    db.refresh = AsyncMock(side_effect=refresh)
    failing = AsyncMock(side_effect=DriveExportError("down") if error == "drive" else error)

    with patch("meeting_api.drive_export.attributes.flag_modified", new=MagicMock()), \
         patch("meeting_api.drive_export._generate_minutes", new=failing), \
         patch("meeting_api.drive_export.upload_markdown_to_drive", new=failing):
        with pytest.raises(DriveExportError):
            await run_drive_export(TEST_MEETING_ID, db)

    assert meeting.data["recordings"] == [{"id": 1}]
    assert meeting.data["drive_export"]["status"] == "failed"


@pytest.mark.asyncio
async def test_run_drive_export_regrants_permission_when_file_recreated(monkeypatch):
    """Drive 404 on the recorded file -> new file, so the old grant no longer applies."""
    monkeypatch.setenv("KABOSU_DRIVE_SHARE_DOMAIN", "bonginkan.ai")
    monkeypatch.delenv("KABOSU_DRIVE_EXPORT_WEBHOOK_URL", raising=False)
    meeting = make_meeting(
        id=TEST_MEETING_ID,
        status=MeetingStatus.COMPLETED.value,
        data={
            "calendar_event": _calendar_event(),
            "drive_export": {
                "status": "queued",
                "attempts": 0,
                "file_id": "deleted-file",
                "domain_permission": {
                    "domain": "bonginkan.ai",
                    "permission_id": "perm-old",
                    "granted_at": "2026-07-03T01:00:00Z",
                },
            },
        },
        created_at=datetime(2026, 7, 3, 1, 0, 0),
    )
    db = AsyncMock()
    db.execute = AsyncMock(side_effect=[
        MockResult([meeting]),
        MockResult([]),
        MockResult([meeting]),
    ])
    db.commit = AsyncMock()
    # upload_markdown_to_drive answers a PATCH 404 by creating a fresh file.
    uploaded = AsyncMock(return_value={"id": "recreated-file", "webViewLink": "https://drive/new"})
    client, ctx = _permission_client(body={"id": "perm-new", "type": "domain", "role": "reader"})

    with patch("meeting_api.drive_export.attributes.flag_modified", new=MagicMock()), \
         patch("meeting_api.drive_export.upload_markdown_to_drive", new=uploaded), \
         patch("meeting_api.drive_export.refresh_google_access_token", new=AsyncMock(return_value="tok")), \
         patch("meeting_api.drive_export.httpx.AsyncClient", return_value=ctx):
        await run_drive_export(TEST_MEETING_ID, db)

    assert uploaded.await_args.kwargs["file_id"] == "deleted-file"
    assert client.post.await_count == 1
    assert client.post.await_args.args[0].endswith("/drive/v3/files/recreated-file/permissions")
    state = meeting.data["drive_export"]
    assert state["status"] == "done"
    assert state["file_id"] == "recreated-file"
    assert state["web_view_link"] == "https://drive/new"
    assert state["domain_permission"]["permission_id"] == "perm-new"


# ---------------------------------------------------------------------------
# drive_export.completed internal hook
# ---------------------------------------------------------------------------


HOOK_URL = "http://calendar-service:8050/internal/webhooks/drive-export-completed"


def _hook_patches(claim, mark, delivered, uploaded):
    return [
        patch("meeting_api.drive_export.attributes.flag_modified", new=MagicMock()),
        patch("meeting_api.drive_export.upload_markdown_to_drive", new=uploaded),
        patch("meeting_api.outbound_events.claim_outbound_event", new=claim),
        patch("meeting_api.outbound_events.mark_outbound_event", new=mark),
        patch("meeting_api.webhook_delivery.deliver_with_result", new=delivered),
    ]


@pytest.mark.asyncio
async def test_run_drive_export_sends_completed_hook_with_deterministic_event_id(monkeypatch):
    from meeting_api.outbound_events import event_key
    from meeting_api.webhook_delivery import DeliveryResult

    monkeypatch.setenv("KABOSU_DRIVE_EXPORT_WEBHOOK_URL", HOOK_URL)
    monkeypatch.setenv("KABOSU_DRIVE_EXPORT_WEBHOOK_SECRET", "hook-secret")
    monkeypatch.delenv("KABOSU_DRIVE_SHARE_DOMAIN", raising=False)
    expected_key = event_key("drive_export_hooks", "drive_export.completed", TEST_MEETING_ID, HOOK_URL)

    meeting = make_meeting(
        id=TEST_MEETING_ID,
        status=MeetingStatus.COMPLETED.value,
        data={
            "calendar_event": _calendar_event(),
            "drive_export": {"status": "queued", "attempts": 0},
        },
        created_at=datetime(2026, 7, 3, 1, 0, 0),
    )
    transcripts = [
        Transcription(meeting_id=meeting.id, start_time=0, end_time=2, speaker="Alice", text="完了です", language="ja"),
    ]

    claim = AsyncMock(side_effect=[
        (expected_key, {"attempts": 0}, True),
        (expected_key, {"attempts": 1, "status": "delivered"}, False),
    ])
    mark = AsyncMock()
    delivered = AsyncMock(return_value=DeliveryResult(status="delivered"))
    uploaded = AsyncMock(return_value={"id": "drive-file-1", "webViewLink": "https://drive/file"})

    async def _run():
        db = AsyncMock()
        db.execute = AsyncMock(side_effect=[
            MockResult([meeting]),
            MockResult(transcripts),
            MockResult([meeting]),
            MockResult([meeting]),  # hook payload lookup
        ])
        db.commit = AsyncMock()
        patches = _hook_patches(claim, mark, delivered, uploaded)
        for p in patches:
            p.start()
        try:
            return await run_drive_export(TEST_MEETING_ID, db)
        finally:
            for p in patches:
                p.stop()

    await _run()
    meeting.data["drive_export"]["status"] = "queued"
    await _run()

    # Re-export claims the same ledger key, so the hook is delivered once.
    assert delivered.await_count == 1
    assert [call.kwargs["payload"]["event_id"] for call in claim.await_args_list] == [
        expected_key, expected_key,
    ]

    payload = delivered.await_args.kwargs["payload"]
    assert payload["event_type"] == "drive_export.completed"
    assert payload["event_id"] == expected_key
    assert delivered.await_args.kwargs["url"] == HOOK_URL
    assert delivered.await_args.kwargs["webhook_secret"] == "hook-secret"
    data = payload["data"]
    assert data["drive_export"]["web_view_link"] == "https://drive/file"
    assert data["drive_export"]["file_id"] == "drive-file-1"
    assert data["title"] == "週次定例"
    assert "完了です" in data["context_excerpt"]
    for field in ("id", "platform", "native_meeting_id", "status", "start_time", "end_time"):
        assert field in data["meeting"]
    assert data["meeting"]["id"] == TEST_MEETING_ID
    assert mark.await_args.kwargs["status"] == "delivered"


@pytest.mark.asyncio
async def test_run_drive_export_skips_hook_when_ledger_already_owns_event(monkeypatch):
    monkeypatch.setenv("KABOSU_DRIVE_EXPORT_WEBHOOK_URL", HOOK_URL)
    monkeypatch.delenv("KABOSU_DRIVE_SHARE_DOMAIN", raising=False)
    meeting = make_meeting(
        id=TEST_MEETING_ID,
        status=MeetingStatus.COMPLETED.value,
        data={
            "calendar_event": _calendar_event(),
            "drive_export": {"status": "queued", "attempts": 0},
        },
        created_at=datetime(2026, 7, 3, 1, 0, 0),
    )
    db = AsyncMock()
    db.execute = AsyncMock(side_effect=[
        MockResult([meeting]),
        MockResult([]),
        MockResult([meeting]),
        MockResult([meeting]),
    ])
    db.commit = AsyncMock()
    claim = AsyncMock(return_value=("k", {"status": "pending", "attempts": 1}, False))
    mark = AsyncMock()
    delivered = AsyncMock()
    uploaded = AsyncMock(return_value={"id": "drive-file-1", "webViewLink": "https://drive/file"})

    patches = _hook_patches(claim, mark, delivered, uploaded)
    for p in patches:
        p.start()
    try:
        result = await run_drive_export(TEST_MEETING_ID, db)
    finally:
        for p in patches:
            p.stop()

    assert result["status"] == "done"
    assert delivered.await_count == 0
    assert mark.await_count == 0


@pytest.mark.asyncio
async def test_run_drive_export_rerun_branch_does_not_send_hook(monkeypatch):
    monkeypatch.setenv("KABOSU_DRIVE_EXPORT_WEBHOOK_URL", HOOK_URL)
    monkeypatch.delenv("KABOSU_DRIVE_SHARE_DOMAIN", raising=False)
    meeting = make_meeting(
        id=TEST_MEETING_ID,
        status=MeetingStatus.COMPLETED.value,
        data={
            "calendar_event": _calendar_event(),
            "drive_export": {"status": "queued", "attempts": 0},
        },
        created_at=datetime(2026, 7, 3, 1, 0, 0),
    )
    refreshed = make_meeting(
        id=TEST_MEETING_ID,
        status=MeetingStatus.COMPLETED.value,
        data={
            "calendar_event": _calendar_event(),
            "drive_export": {"status": "running", "attempts": 1, "rerun_requested": True},
        },
    )
    db = AsyncMock()
    db.execute = AsyncMock(side_effect=[
        MockResult([meeting]),
        MockResult([]),
        MockResult([refreshed]),
    ])
    db.commit = AsyncMock()
    claim = AsyncMock(return_value=("k", {"attempts": 0}, True))
    mark = AsyncMock()
    delivered = AsyncMock()
    uploaded = AsyncMock(return_value={"id": "drive-file-1", "webViewLink": "https://drive/file"})

    patches = _hook_patches(claim, mark, delivered, uploaded)
    for p in patches:
        p.start()
    try:
        result = await run_drive_export(TEST_MEETING_ID, db)
    finally:
        for p in patches:
            p.stop()

    assert result["status"] == "queued"
    assert claim.await_count == 0
    assert delivered.await_count == 0


@pytest.mark.asyncio
async def test_run_drive_export_without_hook_url_does_not_deliver(monkeypatch):
    monkeypatch.delenv("KABOSU_DRIVE_EXPORT_WEBHOOK_URL", raising=False)
    monkeypatch.delenv("KABOSU_DRIVE_SHARE_DOMAIN", raising=False)
    meeting = make_meeting(
        id=TEST_MEETING_ID,
        status=MeetingStatus.COMPLETED.value,
        data={
            "calendar_event": _calendar_event(),
            "drive_export": {"status": "queued", "attempts": 0},
        },
        created_at=datetime(2026, 7, 3, 1, 0, 0),
    )
    db = AsyncMock()
    db.execute = AsyncMock(side_effect=[
        MockResult([meeting]),
        MockResult([]),
        MockResult([meeting]),
    ])
    db.commit = AsyncMock()
    claim = AsyncMock()
    mark = AsyncMock()
    delivered = AsyncMock()
    uploaded = AsyncMock(return_value={"id": "drive-file-1", "webViewLink": "https://drive/file"})

    patches = _hook_patches(claim, mark, delivered, uploaded)
    for p in patches:
        p.start()
    try:
        result = await run_drive_export(TEST_MEETING_ID, db)
    finally:
        for p in patches:
            p.stop()

    assert result["status"] == "done"
    assert claim.await_count == 0
    assert delivered.await_count == 0
    assert "domain_permission" not in meeting.data["drive_export"]


MANUAL_TITLE = "四半期レビュー"


def _manual_meeting(title=MANUAL_TITLE, **data_overrides):
    data = {"meeting_title": {"title": title, "source": "manual_join"}}
    data.update(data_overrides)
    return make_meeting(
        id=TEST_MEETING_ID,
        status=MeetingStatus.COMPLETED.value,
        data=data,
        start_time=datetime(2026, 7, 3, 10, 0, 0),
    )


def test_resolve_export_title_prefers_calendar_over_manual():
    meeting = _manual_meeting(calendar_event=_calendar_event())
    assert resolve_export_title(meeting, _calendar_event()) == ("週次定例", "google_calendar")


def test_resolve_export_title_uses_manual_title_without_calendar():
    meeting = _manual_meeting(title=f"  {MANUAL_TITLE}  ")
    assert resolve_export_title(meeting, {}) == (MANUAL_TITLE, "manual_join")


def test_resolve_export_title_without_any_title_is_fallback():
    meeting = make_meeting(id=TEST_MEETING_ID, data={})
    assert resolve_export_title(meeting, {}) == (None, "fallback")
    assert resolve_export_title(meeting, {"title": "   "}) == (None, "fallback")


@pytest.mark.parametrize("manual", [
    "週次定例",
    {"title": MANUAL_TITLE, "source": "google_calendar"},
    {"title": "   ", "source": "manual_join"},
    {"source": "manual_join"},
])
def test_resolve_export_title_ignores_invalid_manual_title(manual):
    meeting = make_meeting(id=TEST_MEETING_ID, data={"meeting_title": manual})
    assert resolve_export_title(meeting, {}) == (None, "fallback")


def test_manual_and_calendar_titles_render_identically():
    calendar_event = {**_calendar_event(), "title": MANUAL_TITLE}
    calendar_meeting = make_meeting(
        id=TEST_MEETING_ID,
        status=MeetingStatus.COMPLETED.value,
        data={"calendar_event": calendar_event},
        start_time=datetime(2026, 7, 3, 10, 0, 0),
    )
    manual_meeting = _manual_meeting()

    assert (
        drive_export_filename(manual_meeting, {})
        == drive_export_filename(calendar_meeting, calendar_event)
        == f"2026-07-03_1000_{MANUAL_TITLE}.md"
    )
    manual_markdown = build_drive_markdown(manual_meeting, {}, [])
    calendar_markdown = build_drive_markdown(calendar_meeting, calendar_event, [])
    assert manual_markdown.splitlines()[0] == calendar_markdown.splitlines()[0] == f"# {MANUAL_TITLE}"


async def _hook_data(meeting, calendar_event, monkeypatch):
    from meeting_api.webhook_delivery import DeliveryResult

    monkeypatch.setenv("KABOSU_DRIVE_EXPORT_WEBHOOK_URL", HOOK_URL)
    db = AsyncMock()
    db.execute = AsyncMock(side_effect=[MockResult([meeting] if meeting else [])])
    claim = AsyncMock(return_value=("k", {"attempts": 0}, True))
    mark = AsyncMock()
    delivered = AsyncMock(return_value=DeliveryResult(status="delivered"))

    with patch("meeting_api.outbound_events.claim_outbound_event", new=claim), \
         patch("meeting_api.outbound_events.mark_outbound_event", new=mark), \
         patch("meeting_api.webhook_delivery.deliver_with_result", new=delivered):
        await send_drive_export_completed_hook(
            TEST_MEETING_ID,
            db,
            file_id="drive-file-1",
            web_view_link="https://drive/file",
            filename=f"2026-07-03_1000_{MANUAL_TITLE}.md",
            content="本文です",
            calendar_event=calendar_event,
        )

    return delivered.await_args.kwargs["payload"]["data"]


@pytest.mark.asyncio
async def test_hook_payload_title_matches_for_calendar_and_manual(monkeypatch):
    calendar_event = {**_calendar_event(), "title": MANUAL_TITLE}
    calendar_meeting = make_meeting(
        id=TEST_MEETING_ID,
        status=MeetingStatus.COMPLETED.value,
        data={"calendar_event": calendar_event},
    )

    calendar_data = await _hook_data(calendar_meeting, calendar_event, monkeypatch)
    manual_data = await _hook_data(_manual_meeting(), {}, monkeypatch)

    assert calendar_data["title"] == manual_data["title"] == MANUAL_TITLE
    assert calendar_data["title_source"] == "google_calendar"
    assert manual_data["title_source"] == "manual_join"


@pytest.mark.asyncio
async def test_hook_payload_title_source_fallback_without_meeting(monkeypatch):
    data = await _hook_data(None, {}, monkeypatch)
    assert data["title"] == f"meeting-{TEST_MEETING_ID}"
    assert data["title_source"] == "fallback"
