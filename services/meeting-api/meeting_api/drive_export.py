"""Google Drive export and title-based post-meeting delivery."""
from __future__ import annotations

import json
import hashlib
import logging
import math
import os
import re
import time
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Iterable, Optional

import httpx
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import attributes

from .models import Meeting, Transcription
from .meeting_minutes import (
    MinutesGenerationError,
    final_package_enabled,
    final_package_ready,
    generate_meeting_minutes,
    nothing_was_said,
)

logger = logging.getLogger("meeting_api.drive_export")

TOKEN_URL = "https://oauth2.googleapis.com/token"
DRIVE_UPLOAD_URL = "https://www.googleapis.com/upload/drive/v3/files"
DRIVE_FILES_URL = "https://www.googleapis.com/drive/v3/files"
# Drive converts the uploaded text/markdown media into a native Google Doc so
# headings, bold and lists render instead of showing raw Markdown syntax.
GOOGLE_DOC_MIME = "application/vnd.google-apps.document"
DRIVE_EXPORT_MAX_ATTEMPTS = int(
    os.getenv("KABOSU_DRIVE_EXPORT_MAX_ATTEMPTS", os.getenv("DRIVE_EXPORT_MAX_ATTEMPTS", "24"))
)
DRIVE_EXPORT_SWEEP_LIMIT = int(
    os.getenv("KABOSU_DRIVE_EXPORT_SWEEP_LIMIT", os.getenv("DRIVE_EXPORT_SWEEP_LIMIT", "10"))
)
DRIVE_EXPORT_STATUSES = {"queued", "running", "done", "failed", "skipped"}
JST = timezone(timedelta(hours=9), "JST")
_WEEKDAYS_JA = "月火水木金土日"
UNKNOWN_SPEAKER_LABEL = "話者不明"
# Kabosu gives the whole transcript to a model with a 272k-token window. Past runs used
# about one token per character plus 40k, so this leaves room for the answer.
MINUTES_MAX_TRANSCRIPT_CHARS = int(os.getenv("KABOSU_MINUTES_MAX_TRANSCRIPT_CHARS", "150000"))
MINUTES_RUN_SECONDS = float(os.getenv("KABOSU_MINUTES_WAIT_SECONDS", "1800"))
# An export still marked as running after this long was cut off by a restart.
DRIVE_EXPORT_STALE_SECONDS = MINUTES_RUN_SECONDS + 1800
# "- [L0001 1:02:03] **話者**: 発言" as written by build_drive_markdown
_TRANSCRIPT_LINE_RE = re.compile(r"- \[L\d+ ([\d:]+)\] ")


class DriveExportError(Exception):
    def __init__(self, message: str, *, retryable: bool = True):
        super().__init__(message)
        self.retryable = retryable


def _utcnow_iso() -> str:
    return datetime.utcnow().isoformat()


def _meeting_data(meeting: Meeting) -> Dict[str, Any]:
    return dict(meeting.data or {}) if isinstance(meeting.data, dict) else {}


def _calendar_only_mode() -> bool:
    """Restrict Drive export to Google Calendar-origin meetings when enabled."""
    return os.getenv("KABOSU_DRIVE_EXPORT_CALENDAR_ONLY", "false").strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }


def _calendar_metadata(meeting: Meeting) -> Optional[Dict[str, Any]]:
    data = _meeting_data(meeting)
    calendar_event = data.get("calendar_event")
    if not isinstance(calendar_event, dict):
        return None
    if calendar_event.get("source") != "google_calendar":
        return None
    return dict(calendar_event)


def _export_skip_reason(meeting: Meeting) -> Optional[str]:
    calendar_event = _calendar_metadata(meeting)
    if final_package_enabled():
        title, _ = resolve_export_title(meeting, calendar_event or {})
        return None if title else "meeting_title_missing"
    if _calendar_only_mode() and calendar_event is None:
        return "not_calendar_origin"
    return None


def _set_drive_export_state(meeting: Meeting, **updates: Any) -> Dict[str, Any]:
    data = _meeting_data(meeting)
    current = dict(data.get("drive_export") or {})
    current.update(updates)
    status = current.get("status")
    if status and status not in DRIVE_EXPORT_STATUSES:
        raise ValueError(f"Invalid drive_export status: {status!r}")
    data["drive_export"] = current
    if status:
        data["drive_export_status"] = status
    meeting.data = data
    attributes.flag_modified(meeting, "data")
    return current


def queue_drive_export_if_needed(
    meeting: Meeting,
    *,
    triggered_by: str,
) -> bool:
    """Queue delivery for titled meetings in package mode."""
    if os.getenv("KABOSU_DRIVE_EXPORT_ENABLED", "true").strip().lower() in {"0", "false", "no", "off"}:
        return False
    if _export_skip_reason(meeting):
        return False

    current = dict(_meeting_data(meeting).get("drive_export") or {})
    if current.get("status") in {"queued", "running", "done"}:
        return False
    if current.get("status") == "failed" and not current.get("retryable"):
        return False

    now = _utcnow_iso()
    _set_drive_export_state(
        meeting,
        status="queued",
        queued_at=current.get("queued_at") or now,
        updated_at=now,
        attempts=current.get("attempts") or 0,
        last_error=None,
        retryable=True,
        triggered_by=triggered_by,
        **({"title_delivery_enabled": True} if final_package_enabled() else {}),
    )
    return True


def requeue_drive_export(
    meeting: Meeting,
    *,
    triggered_by: str,
) -> bool:
    """Force a re-export after transcript content mutated (e.g. speaker rename).

    Unlike queue_drive_export_if_needed, a `done` (or terminally `failed`)
    export is re-queued; the existing Drive file_id is kept in state so the
    re-run updates the same document instead of creating a duplicate.
    """
    if os.getenv("KABOSU_DRIVE_EXPORT_ENABLED", "true").strip().lower() in {"0", "false", "no", "off"}:
        return False
    if _export_skip_reason(meeting):
        return False

    current = dict(_meeting_data(meeting).get("drive_export") or {})
    now = _utcnow_iso()
    if current.get("status") == "queued":
        # Not started yet; the pending run reads fresh rows at run time.
        if final_package_enabled() and not current.get("title_delivery_enabled"):
            _set_drive_export_state(
                meeting, title_delivery_enabled=True, updated_at=now,
                triggered_by=triggered_by,
            )
            return True
        return False
    if current.get("status") == "running":
        # An export is mid-flight with the OLD rows. Flag a re-run; the
        # exporter re-queues itself instead of finishing as `done`.
        _set_drive_export_state(
            meeting,
            rerun_requested=True,
            updated_at=now,
            triggered_by=triggered_by,
            **({"title_delivery_enabled": True} if final_package_enabled() else {}),
        )
        return True

    _set_drive_export_state(
        meeting,
        status="queued",
        queued_at=now,
        updated_at=now,
        attempts=0,
        last_error=None,
        retryable=True,
        triggered_by=triggered_by,
        requeued_from=current.get("status"),
        **({"title_delivery_enabled": True} if final_package_enabled() else {}),
    )
    return True


def drive_export_is_stale(job: Dict[str, Any], *, now: Optional[datetime] = None) -> bool:
    """Whether a `running` export was cut off, e.g. by a restart, and must be resumed."""
    try:
        started = datetime.fromisoformat(str(job.get("started_at")).replace("Z", "+00:00")).replace(tzinfo=None)
    except ValueError:
        return True
    return (now or datetime.utcnow()) - started > timedelta(seconds=DRIVE_EXPORT_STALE_SECONDS)


def drive_export_retry_eligible(job: Dict[str, Any], *, now: Optional[datetime] = None) -> bool:
    attempts = int(job.get("attempts") or 0)
    if attempts <= 0:
        return True
    last_at = job.get("updated_at") or job.get("failed_at") or job.get("started_at")
    if not last_at:
        return True
    try:
        last_dt = datetime.fromisoformat(str(last_at).replace("Z", "+00:00"))
        if last_dt.tzinfo is not None:
            last_dt = last_dt.replace(tzinfo=None)
    except (TypeError, ValueError):
        return True
    now = now or datetime.utcnow()
    backoff_seconds = min(60 * (2 ** min(attempts - 1, 10)), 86400)
    return now - last_dt >= timedelta(seconds=backoff_seconds)


async def run_drive_export(
    meeting_id: int,
    db: AsyncSession,
) -> Dict[str, Any]:
    """Export a queued meeting after checking title and final transcript."""
    meeting = (await db.execute(
        select(Meeting)
        .where(Meeting.id == meeting_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )).scalars().first()
    if meeting is None:
        raise DriveExportError("Meeting not found", retryable=False)

    skip_reason = _export_skip_reason(meeting)
    if not skip_reason and final_package_enabled() and nothing_was_said(_meeting_data(meeting)):
        skip_reason = "no_speech"
    if skip_reason:
        _set_drive_export_state(
            meeting, status="skipped", skipped_at=_utcnow_iso(),
            updated_at=_utcnow_iso(), skipped_reason=skip_reason,
            last_error=None, retryable=False,
        )
        await db.commit()
        return {"status": "skipped", "reason": skip_reason}
    calendar_event = _calendar_metadata(meeting) or {}
    export_title, _ = resolve_export_title(meeting, calendar_event)

    data = _meeting_data(meeting)
    current = dict(data.get("drive_export") or {})
    package = final_package_enabled()
    if package and not final_package_ready(data):
        _set_drive_export_state(
            meeting, status="queued", last_error="waiting_for_gemini_final_transcription",
            updated_at=_utcnow_iso(), retryable=True,
        )
        await db.commit()
        return {"status": "queued", "reason": "waiting_for_gemini_final_transcription"}
    final_run_id = (data.get("final_transcription") or {}).get("run_id")
    attempts = int(current.get("attempts") or 0) + 1
    _set_drive_export_state(
        meeting,
        status="running",
        started_at=_utcnow_iso(),
        updated_at=_utcnow_iso(),
        attempts=attempts,
        last_error=None,
        retryable=True,
    )
    await db.commit()

    # Bound before the try so a failure after a successful upload still records
    # the Drive file id (the retry then PATCHes that file instead of creating a
    # duplicate one).
    upload_file_id: Optional[str] = None
    permission = dict(current.get("domain_permission") or {})
    minutes = dict(current.get("minutes") or {})
    try:
        transcripts = (await db.execute(
            select(Transcription)
            .where(Transcription.meeting_id == meeting_id)
            .order_by(Transcription.start_time, Transcription.id)
        )).scalars().all()
        filename = drive_export_filename(meeting, calendar_event)
        if package:
            filename = filename.removesuffix(".md") + "_議事録・文字起こし.md"
        content = build_drive_markdown(meeting, calendar_event, transcripts)
        notice = build_record_notice(meeting, calendar_event, transcripts, with_minutes=package)
        upload_content = notice + content
        if package:
            # Long meeting summaries must not hold a DB transaction during model I/O.
            await db.commit()
            digest = hashlib.sha256(content.encode()).hexdigest()
            if (minutes.get("source_sha256") != digest or not minutes.get("markdown")
                    or minutes.get("generator") != "kabosu" or minutes.get("reviewed") is not True):
                title, _ = resolve_export_title(meeting, calendar_event)
                generated = await _generate_minutes(
                    title, content, meeting_id=meeting_id, final_run_id=final_run_id,
                )
                minutes.update(generated, source_sha256=digest)
            upload_content = build_combined_markdown(minutes["markdown"], content, notice)
        # Re-exports (speaker rename etc.) update the existing Drive file
        # in place instead of creating a duplicate.
        existing_file_id = current.get("file_id")
        upload = await upload_markdown_to_drive(filename, upload_content, file_id=existing_file_id)
        upload_file_id = upload.get("id")
        if existing_file_id and upload_file_id != existing_file_id:
            # The PATCH hit 404 and a fresh file was created: the recorded
            # permission belongs to the old file, so the new one needs its own
            # domain reader grant.
            permission = {}
        share_domain = os.getenv("KABOSU_DRIVE_SHARE_DOMAIN", "").strip()
        if share_domain and not permission.get("permission_id"):
            granted = await grant_domain_reader_permission(upload_file_id)
            if not granted.get("skipped"):
                permission = {
                    "domain": share_domain,
                    "permission_id": granted.get("id"),
                    "granted_at": _utcnow_iso(),
                }
        if package:
            if not upload.get("id") or not upload.get("webViewLink"):
                raise DriveExportError("Combined minutes and transcript link is required")
    except DriveExportError as exc:
        # Other sweeps write the same JSON while this export runs.
        await db.refresh(meeting, with_for_update=True)
        _set_drive_export_state(
            meeting,
            status="failed",
            failed_at=_utcnow_iso(),
            updated_at=_utcnow_iso(),
            attempts=attempts,
            last_error=str(exc),
            retryable=exc.retryable,
            **({"file_id": upload_file_id} if upload_file_id else {}),
            **({"minutes": minutes} if package else {}),
            **({"domain_permission": permission} if permission else {}),
        )
        await db.commit()
        raise
    except Exception as exc:
        # Other sweeps write the same JSON while this export runs.
        await db.refresh(meeting, with_for_update=True)
        _set_drive_export_state(
            meeting,
            status="failed",
            failed_at=_utcnow_iso(),
            updated_at=_utcnow_iso(),
            attempts=attempts,
            last_error=str(exc),
            retryable=getattr(exc, "retryable", True),
            **({"file_id": upload_file_id} if upload_file_id else {}),
            **({"minutes": minutes} if package else {}),
            **({"domain_permission": permission} if permission else {}),
        )
        await db.commit()
        raise DriveExportError(f"Drive export failed: {exc}", retryable=getattr(exc, "retryable", True)) from exc

    # Re-read the meeting before the final state write: a speaker PATCH may
    # have committed corrections (and a rerun_requested flag) while the upload
    # was in flight. Writing the stale in-memory JSONB back would clobber it.
    refreshed = (await db.execute(
        select(Meeting)
        .where(Meeting.id == meeting_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )).scalars().first()
    if refreshed is not None:
        meeting = refreshed
    current = dict(_meeting_data(meeting).get("drive_export") or {})

    if package and _export_skip_reason(meeting):
        _set_drive_export_state(
            meeting, status="skipped", skipped_reason="meeting_title_missing",
            updated_at=_utcnow_iso(), retryable=False,
            file_id=upload_file_id, minutes=minutes, domain_permission=permission,
        )
        await db.commit()
        return {"status": "skipped", "reason": "meeting_title_missing"}
    final_changed = package and (
        not final_package_ready(_meeting_data(meeting))
        or (_meeting_data(meeting).get("final_transcription") or {}).get("run_id") != final_run_id
        or resolve_export_title(meeting, _calendar_metadata(meeting) or {})[0] != export_title
    )
    if current.get("rerun_requested") or final_changed:
        # Transcript content changed mid-export: the uploaded file already has
        # stale names, so go straight back to queued for a fresh render.
        _set_drive_export_state(
            meeting,
            status="queued",
            queued_at=_utcnow_iso(),
            updated_at=_utcnow_iso(),
            attempts=0,
            rerun_requested=False,
            file_id=upload.get("id"),
            web_view_link=upload.get("webViewLink"),
            filename=filename,
            last_error=None,
            retryable=True,
            **({"domain_permission": permission} if permission else {}),
            **({"minutes": minutes} if package else {}),
        )
        await db.commit()
        logger.info(
            "Drive export for meeting %s re-queued (content changed mid-export) file=%s",
            meeting_id, upload.get("id"),
        )
        return {"status": "queued", "filename": filename, **upload}

    _set_drive_export_state(
        meeting,
        status="done",
        completed_at=_utcnow_iso(),
        updated_at=_utcnow_iso(),
        attempts=attempts,
        rerun_requested=False,
        file_id=upload.get("id"),
        web_view_link=upload.get("webViewLink"),
        filename=filename,
        last_error=None,
        retryable=False,
        **({"domain_permission": permission} if permission else {}),
        **({"minutes": minutes, "package_version": 2, "final_transcription_run_id": final_run_id,
            "content_sha256": hashlib.sha256(upload_content.encode()).hexdigest()} if package else {}),
    )
    await db.commit()
    logger.info("Drive export succeeded for meeting %s file=%s", meeting_id, upload.get("id"))
    try:
        await send_drive_export_completed_hook(
            meeting_id,
            db,
            file_id=upload.get("id"),
            web_view_link=upload.get("webViewLink"),
            filename=filename,
            content=content,
            calendar_event=calendar_event,
        )
    except Exception as exc:
        logger.warning(
            "Drive export completion hook failed for meeting %s: %s", meeting_id, exc
        )
    return {"status": "done", "filename": filename, **upload}


def _split_transcript(content: str) -> list[tuple[str, str]]:
    """(time range, markdown) pieces of a transcript too long to be read at once.

    Every piece keeps the meeting header and the original line IDs, so evidence
    cited by its minutes still points at the full transcript below them.
    """
    if len(content) <= MINUTES_MAX_TRANSCRIPT_CHARS:
        return [("", content)]
    lines = re.findall(r"[^\n]*\n|[^\n]+", content)  # splitlines() also breaks at U+2028
    spoken = [index for index, line in enumerate(lines) if _TRANSCRIPT_LINE_RE.match(line)]
    if not spoken:
        return [("", content)]
    header = "".join(lines[:spoken[0]])
    count = math.ceil(len(content) / MINUTES_MAX_TRANSCRIPT_CHARS)
    share = sum(len(lines[index]) for index in spoken) / count
    groups: list[list[str]] = [[]]
    used = 0
    for index in spoken:
        if groups[-1] and len(groups) < count and used >= share * len(groups):
            groups.append([])
        groups[-1].append(lines[index])
        used += len(lines[index])
    return [
        (
            f"{_TRANSCRIPT_LINE_RE.match(group[0])[1]}〜{_TRANSCRIPT_LINE_RE.match(group[-1])[1]}",
            header + "".join(group),
        )
        for group in groups
    ]


async def _generate_minutes(
    title: str, content: str, *, meeting_id: int, final_run_id: str,
) -> Dict[str, Any]:
    """Reviewed minutes for the whole transcript, one section per piece when it is long."""
    pieces = _split_transcript(content)
    if len(pieces) == 1:
        return await generate_meeting_minutes(
            title, content, meeting_id=meeting_id, final_run_id=final_run_id,
        )
    # Other exports wait for this one, so all pieces share the time one export may take.
    # Kabosu keeps working on a piece and keeps finished ones: the next attempt gets
    # those back at once and goes on from there.
    deadline = time.monotonic() + MINUTES_RUN_SECONDS
    results = []
    for number, (span, piece) in enumerate(pieces, start=1):
        left = deadline - time.monotonic()
        if left <= 0:
            raise MinutesGenerationError(
                f"Kabosu finished {len(results)} of {len(pieces)} parts; continuing on the next attempt"
            )
        results.append(await generate_meeting_minutes(
            f"{title}（{number}/{len(pieces)} {span}）", piece,
            meeting_id=meeting_id, final_run_id=final_run_id, wait_seconds=left,
        ))
    sections = [
        f"# 議事録 {number}/{len(pieces)}（{span}）\n\n{result['markdown'].strip()}\n"
        for number, ((span, _), result) in enumerate(zip(pieces, results), start=1)
    ]
    return {
        **results[0],
        "markdown": "長い会議のため、議事録を時間帯ごとに分けて作成しています。\n\n" + "\n".join(sections),
        "parts": [
            {"span": span, **{key: result.get(key) for key in ("job_id", "generation_id", "review_sha256")}}
            for (span, _), result in zip(pieces, results)
        ],
    }


def build_combined_markdown(minutes: str, transcript: str, notice: str = "") -> str:
    """Keep both verified minutes and the entire source verbatim in one file.

    ``notice`` (how far the record can be trusted) goes first so a reader, or
    an AI answering from this document, sees it before any claim.
    """
    if not minutes.strip() or not transcript.strip():
        raise DriveExportError("Both minutes and transcript must be nonempty", retryable=False)
    return f"{notice}# 議事録\n\n{minutes}\n\n---\n\n# 文字起こし（全文）\n\n{transcript}"


def build_record_notice(
    meeting: Meeting,
    calendar_event: Dict[str, Any],
    transcripts: Iterable[Transcription],
    *,
    with_minutes: bool,
) -> str:
    """Describe what the automatic record can and cannot be trusted for."""
    stats = _speaker_stats(transcripts, _corrected_clusters(meeting))
    if stats["total"]:
        ratio = round(stats["unknown"] * 100 / stats["total"])
        speakers = (
            f"自動推定。人による修正は{stats['corrected']}件、話者不明は"
            f"{stats['total']}行中{stats['unknown']}行（{ratio}%）。"
            "発言者や担当者を話者名だけで断定しない。"
        )
    else:
        speakers = "文字起こしなし。"
    recorded = _display_jst_range(_as_jst(meeting.start_time), _as_jst(meeting.end_time))
    planned_start = _as_jst(calendar_event.get("start_time"))
    planned_end = _as_jst(calendar_event.get("end_time"))
    planned = (
        f"（予定 {planned_start:%H:%M}〜{planned_end:%H:%M}）"
        if planned_start and planned_end else ""
    )
    lines = [
        "# この記録の扱い（AI・読み手向け）",
        "",
        "- 作成: 録音カボスが会議の音声から自動で作成した。人による内容確認はしていない。",
        f"- 話者名: {speakers}",
        f"- 録音範囲: {recorded}{planned}。範囲外の発言は記録にない。",
        "- 聞き違い: 音声認識のため、固有名詞・数値・否定の聞き違いがありうる。"
        "記録にないことは「話されなかった」ことを意味しない。",
    ]
    if with_minutes:
        lines.append(
            "- 読み方: 「カボスの所感」はカボスの解釈で、発言や合意の記録ではない。"
            "議事録の〔根拠 L0012〕は、文字起こし（全文）の同じ行番号の発言を指す。"
        )
    lines += ["", ""]
    return "\n".join(lines)


def resolve_export_title(meeting: Meeting, calendar_event: Dict[str, Any]) -> tuple[Optional[str], str]:
    """Pick an export title using calendar, then manual join metadata."""
    calendar_title = str((calendar_event or {}).get("title") or "").strip()
    if calendar_title:
        return calendar_title, "google_calendar"

    manual = _meeting_data(meeting).get("meeting_title")
    if isinstance(manual, dict) and manual.get("source") == "manual_join":
        manual_title = str(manual.get("title") or "").strip()
        if manual_title:
            return manual_title, "manual_join"

    return None, "fallback"


def drive_export_filename(meeting: Meeting, calendar_event: Dict[str, Any]) -> str:
    start_dt = _parse_datetime(calendar_event.get("start_time")) or meeting.start_time or meeting.created_at
    if isinstance(start_dt, datetime):
        prefix = start_dt.strftime("%Y-%m-%d_%H%M")
    else:
        prefix = datetime.utcnow().strftime("%Y-%m-%d_%H%M")
    resolved, _ = resolve_export_title(meeting, calendar_event)
    title = str(resolved or meeting.platform_specific_id or meeting.id)
    return f"{prefix}_{_safe_filename_component(title)}.md"


def build_drive_markdown(
    meeting: Meeting,
    calendar_event: Dict[str, Any],
    transcripts: Iterable[Transcription],
) -> str:
    resolved, _ = resolve_export_title(meeting, calendar_event)
    title = str(resolved or meeting.platform_specific_id or f"meeting-{meeting.id}")
    transcript_rows = list(transcripts)
    participants = _participants(calendar_event, transcript_rows)
    corrected = _corrected_clusters(meeting)
    stats = _speaker_stats(transcript_rows, corrected)
    lines = [
        f"# {title}",
        "",
        "## 会議メタ",
        "",
        f"- 日時（予定）: {_display_jst_range(_as_jst(calendar_event.get('start_time')), _as_jst(calendar_event.get('end_time')))}",
        f"- 会議ID: {meeting.platform}/{meeting.platform_specific_id}",
        f"- 会議URL: {calendar_event.get('meeting_url') or meeting.constructed_meeting_url or ''}",
        f"- 参加者: {', '.join(participants) if participants else '未取得'}",
        f"- 話者名: 自動推定（人による修正 {stats['corrected']}件、"
        f"話者不明 {stats['unknown']}/{stats['total']}行）",
        "",
        "## 文字起こし",
        "",
    ]

    numbered = _numbered_lines(transcript_rows)
    if not numbered:
        lines.append("_文字起こしはありません。_")
        lines.append("")
        return "\n".join(lines)

    for line_id, row, text in numbered:
        start = _format_offset(getattr(row, "start_time", None))
        lines.append(f"- [{line_id} {start}] **{_speaker_label(row, corrected)}**: {text}")

    lines.append("")
    return "\n".join(lines)


def _numbered_lines(rows: Iterable[Transcription]) -> list[tuple[str, Transcription, str]]:
    """Give every spoken line a stable ID (L0001...) that minutes cite as evidence."""
    # One utterance per line: embedded newlines would break the list and the line IDs.
    spoken = [(row, re.sub(r"\s*[\r\n]+\s*", " ", str(getattr(row, "text", "") or "").strip())) for row in rows]
    spoken = [(row, text) for row, text in spoken if text]
    width = max(4, len(str(len(spoken))))
    return [(f"L{index:0{width}d}", row, text) for index, (row, text) in enumerate(spoken, start=1)]


def _is_unknown_speaker(row: Transcription) -> bool:
    speaker = str(getattr(row, "speaker", None) or "").strip()
    return not speaker or speaker.lower() == "unknown"


def _corrected_clusters(meeting: Meeting) -> Dict[str, str]:
    """Cluster→name corrections a person saved through the speaker-update API."""
    saved = _meeting_data(meeting).get("speaker_corrections")
    clusters = saved.get("clusters") if isinstance(saved, dict) else None
    if not isinstance(clusters, dict):
        return {}
    return {str(k): str(v).strip() for k, v in clusters.items() if isinstance(v, str) and v.strip()}


def _is_corrected_speaker(row: Transcription, corrected_clusters: Dict[str, str]) -> bool:
    if _is_unknown_speaker(row):
        return False
    speaker = str(row.speaker).strip()
    # A saved cluster rename proves a person named it, even when the automatic
    # label was empty (speaker_auto stays NULL in that case).
    cluster = str(getattr(row, "speaker_cluster", None) or "")
    if cluster and corrected_clusters.get(cluster) == speaker:
        return True
    # `speaker_auto` keeps the automatic label; a different `speaker` was set by a person.
    auto = str(getattr(row, "speaker_auto", None) or "").strip()
    return bool(auto) and speaker != auto


def _speaker_label(row: Transcription, corrected_clusters: Dict[str, str]) -> str:
    if _is_unknown_speaker(row):
        return UNKNOWN_SPEAKER_LABEL
    speaker = str(row.speaker).strip()
    corrected = _is_corrected_speaker(row, corrected_clusters)
    return f"{speaker}（修正済み）" if corrected else f"{speaker}（推定）"


def _speaker_stats(rows: Iterable[Transcription], corrected_clusters: Dict[str, str]) -> Dict[str, int]:
    spoken = [row for _, row, _ in _numbered_lines(rows)]
    return {
        "total": len(spoken),
        "unknown": sum(_is_unknown_speaker(row) for row in spoken),
        "corrected": sum(_is_corrected_speaker(row, corrected_clusters) for row in spoken),
    }


def _as_jst(value: Any) -> Optional[datetime]:
    """Parse calendar/DB times; naive DB timestamps are UTC."""
    parsed = _parse_datetime(value)
    if parsed is None:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(JST)


def _jst_day(value: datetime) -> str:
    return f"{value:%Y-%m-%d}({_WEEKDAYS_JA[value.weekday()]})"


def _display_jst_range(start: Optional[datetime], end: Optional[datetime]) -> str:
    if start is None:
        return "未取得"
    if end is None:
        return f"{_jst_day(start)} {start:%H:%M}〜（終了時刻不明） JST"
    if end.date() == start.date():
        return f"{_jst_day(start)} {start:%H:%M}〜{end:%H:%M} JST"
    return f"{_jst_day(start)} {start:%H:%M}〜{_jst_day(end)} {end:%H:%M} JST"


async def upload_markdown_to_drive(
    filename: str,
    content: str,
    *,
    file_id: Optional[str] = None,
) -> Dict[str, Any]:
    folder_id = os.getenv("KABOSU_DRIVE_FOLDER_ID", "").strip()
    if not folder_id:
        raise DriveExportError("KABOSU_DRIVE_FOLDER_ID is not configured", retryable=True)

    access_token = await refresh_google_access_token()
    timeout = float(os.getenv("KABOSU_DRIVE_UPLOAD_TIMEOUT_SECONDS", "60"))
    if file_id and not await _is_google_doc(file_id, access_token, timeout):
        # Exports made before the Google Doc conversion are plain .md files.
        # Drive only documents conversion on create, so write a new Doc.
        logger.info("Drive file %s is not a Google Doc; creating a converted export", file_id)
        file_id = None
    metadata: Dict[str, Any] = {
        "name": filename.removesuffix(".md"),
        "mimeType": GOOGLE_DOC_MIME,
    }
    if not file_id:
        # Parents can only be set at creation time.
        metadata["parents"] = [folder_id]
    boundary = f"kabosu_{uuid.uuid4().hex}"
    body = _multipart_related_body(boundary, metadata, content)

    params = {
        "uploadType": "multipart",
        "fields": "id,webViewLink",
        # Required when the parent folder lives in a Shared Drive; harmless for My Drive.
        "supportsAllDrives": "true",
    }
    headers = {
        "Authorization": f"Bearer {access_token}",
        "Content-Type": f"multipart/related; boundary={boundary}",
    }
    async with httpx.AsyncClient(timeout=timeout) as client:
        if file_id:
            resp = await client.patch(
                f"{DRIVE_UPLOAD_URL}/{file_id}",
                params=params,
                content=body,
                headers=headers,
            )
            if resp.status_code == 404:
                # File was deleted from Drive; fall back to creating a new one.
                logger.warning("Drive file %s gone; creating a new export file", file_id)
                return await upload_markdown_to_drive(filename, content)
        else:
            resp = await client.post(
                DRIVE_UPLOAD_URL,
                params=params,
                content=body,
                headers=headers,
            )
    if resp.status_code >= 400:
        raise DriveExportError(
            f"Drive upload failed: {resp.status_code} {resp.text[:300]}",
            retryable=_retryable_google_status(resp.status_code),
        )
    return resp.json()


async def _is_google_doc(file_id: str, access_token: str, timeout: float) -> bool:
    """Return whether an existing export can be updated in place as a Doc."""
    async with httpx.AsyncClient(timeout=timeout) as client:
        resp = await client.get(
            f"{DRIVE_FILES_URL}/{file_id}",
            params={"fields": "id,mimeType", "supportsAllDrives": "true"},
            headers={"Authorization": f"Bearer {access_token}"},
        )
    if resp.status_code == 404:
        return False
    if resp.status_code >= 400:
        raise DriveExportError(
            f"Drive file lookup failed: {resp.status_code} {resp.text[:300]}",
            retryable=_retryable_google_status(resp.status_code),
        )
    return resp.json().get("mimeType") == GOOGLE_DOC_MIME


async def grant_domain_reader_permission(
    file_id: str,
    *,
    access_token: Optional[str] = None,
) -> Dict[str, Any]:
    """Give everyone in KABOSU_DRIVE_SHARE_DOMAIN read access to one file.

    No-op (``{"skipped": True}``) when KABOSU_DRIVE_SHARE_DOMAIN is unset, so
    existing deployments keep the current Drive export behavior.
    """
    domain = os.getenv("KABOSU_DRIVE_SHARE_DOMAIN", "").strip()
    if not domain:
        return {"skipped": True}

    if access_token is None:
        access_token = await refresh_google_access_token()
    timeout = float(os.getenv("KABOSU_DRIVE_UPLOAD_TIMEOUT_SECONDS", "60"))

    async with httpx.AsyncClient(timeout=timeout) as client:
        resp = await client.post(
            f"{DRIVE_FILES_URL}/{file_id}/permissions",
            params={
                # Required when the file lives in a Shared Drive.
                "supportsAllDrives": "true",
                "fields": "id,type,role,domain",
            },
            json={
                "type": "domain",
                "role": "reader",
                "domain": domain,
                "allowFileDiscovery": False,
            },
            headers={"Authorization": f"Bearer {access_token}"},
        )
    if resp.status_code >= 400:
        raise DriveExportError(
            f"Drive permission failed: {resp.status_code} {resp.text[:300]}",
            retryable=_retryable_google_status(resp.status_code),
        )
    return resp.json()


async def send_drive_export_completed_hook(
    meeting_id: int,
    db: AsyncSession,
    *,
    file_id: Optional[str],
    web_view_link: Optional[str],
    filename: str,
    content: str,
    calendar_event: Dict[str, Any],
) -> Optional[str]:
    """Notify the configured internal hook that a Drive export finished.

    Operator-configured internal destination (same pattern as
    POST_MEETING_HOOKS): the outbound_events ledger makes the delivery
    duplicate-safe and the envelope/HMAC are the shared webhook ones. Returns
    ``None`` when KABOSU_DRIVE_EXPORT_WEBHOOK_URL is unset.
    """
    url = os.getenv("KABOSU_DRIVE_EXPORT_WEBHOOK_URL", "").strip()
    if not url:
        return None
    secret = os.getenv("KABOSU_DRIVE_EXPORT_WEBHOOK_SECRET", "").strip()

    from .outbound_events import claim_outbound_event, event_key, mark_outbound_event
    from .webhook_delivery import build_envelope, deliver_with_result

    meeting = (await db.execute(
        select(Meeting).where(Meeting.id == meeting_id)
    )).scalars().first()
    if final_package_enabled() and (meeting is None or _export_skip_reason(meeting)):
        return None
    calendar_event = dict(calendar_event or {})
    native_meeting_id = getattr(meeting, "platform_specific_id", None) if meeting else None
    resolved, title_source = (
        resolve_export_title(meeting, calendar_event) if meeting else (None, "fallback")
    )
    title = str(resolved or native_meeting_id or f"meeting-{meeting_id}")
    context_chars = int(os.getenv("KABOSU_DRIVE_EXPORT_CONTEXT_CHARS", "3000"))
    start_time = getattr(meeting, "start_time", None) if meeting else None
    end_time = getattr(meeting, "end_time", None) if meeting else None

    data = {
        "meeting": {
            "id": meeting_id,
            "platform": getattr(meeting, "platform", None) if meeting else None,
            "native_meeting_id": native_meeting_id,
            "status": getattr(meeting, "status", None) if meeting else None,
            "start_time": start_time.isoformat() if isinstance(start_time, datetime) else None,
            "end_time": end_time.isoformat() if isinstance(end_time, datetime) else None,
        },
        "calendar_event": calendar_event,
        "title": title,
        "title_source": title_source,
        "drive_export": {
            "file_id": file_id,
            "web_view_link": web_view_link,
            "filename": filename,
            "completed_at": _utcnow_iso(),
        },
        "context_excerpt": content[:context_chars],
    }
    if final_package_enabled():
        export = _meeting_data(meeting).get("drive_export") or {}
        if (not final_package_ready(_meeting_data(meeting))
                or export.get("status") != "done"
                or export.get("package_version") != 2
                or export.get("file_id") != file_id or not file_id
                or export.get("web_view_link") != web_view_link or not web_view_link
                or not export.get("content_sha256")
                or export.get("final_transcription_run_id") != (_meeting_data(meeting).get("final_transcription") or {}).get("run_id")
                or (export.get("minutes") or {}).get("generator") != "kabosu"
                or (export.get("minutes") or {}).get("reviewed") is not True):
            raise DriveExportError("Final transcript and minutes are not ready")
        data["package_version"] = 2
        data["drive_export"]["content_sha256"] = export["content_sha256"]
        data["final_transcription_run_id"] = export.get("final_transcription_run_id")
        data["minutes"] = {
            key: export["minutes"].get(key) for key in (
                "generator", "reviewed",
                "channel_id", "generation_id", "review_sha256",
            )
        }

    key = event_key("drive_export_hooks", "drive_export.completed", meeting_id, url)
    payload = build_envelope("drive_export.completed", data, event_id=key)
    key, ledger_event, should_deliver = await claim_outbound_event(
        db,
        meeting_id=meeting_id,
        channel="drive_export_hooks",
        event_type="drive_export.completed",
        destination=url,
        payload=payload,
    )
    if not should_deliver:
        logger.info(
            "send_drive_export_completed_hook: meeting %s event %s already %s; skipping",
            meeting_id,
            key,
            ledger_event.get("status"),
        )
        return None

    result = await deliver_with_result(
        url=url,
        payload=payload,
        webhook_secret=secret or None,
        timeout=30.0,
        label=f"drive-export-hook meeting={meeting_id}",
        metadata={"meeting_id": meeting_id, "outbound_event_key": key},
    )
    await mark_outbound_event(
        db,
        meeting_id=meeting_id,
        key=key,
        status=result.status,
        attempts=int(ledger_event.get("attempts") or 0) + 1,
        error=result.error,
        status_code=result.response.status_code if result.response is not None else None,
    )
    return result.status


async def refresh_google_access_token() -> str:
    client_id = os.getenv("GOOGLE_CLIENT_ID", "").strip()
    client_secret = os.getenv("GOOGLE_CLIENT_SECRET", "").strip()
    refresh_token = (
        os.getenv("KABOSU_GOOGLE_REFRESH_TOKEN", "").strip()
        or os.getenv("KABOSU_CALENDAR_REFRESH_TOKEN", "").strip()
    )
    missing = [
        name for name, value in (
            ("GOOGLE_CLIENT_ID", client_id),
            ("GOOGLE_CLIENT_SECRET", client_secret),
            ("KABOSU_GOOGLE_REFRESH_TOKEN", refresh_token),
        )
        if not value
    ]
    if missing:
        raise DriveExportError(f"Missing Google OAuth env: {', '.join(missing)}", retryable=True)

    async with httpx.AsyncClient(timeout=30) as client:
        resp = await client.post(
            TOKEN_URL,
            data={
                "grant_type": "refresh_token",
                "client_id": client_id,
                "client_secret": client_secret,
                "refresh_token": refresh_token,
            },
        )
    if resp.status_code >= 400:
        raise DriveExportError(
            f"Google token refresh failed: {resp.status_code} {resp.text[:300]}",
            retryable=_retryable_google_status(resp.status_code),
        )
    return resp.json()["access_token"]


def _multipart_related_body(boundary: str, metadata: Dict[str, Any], content: str) -> bytes:
    metadata_json = json.dumps(metadata, ensure_ascii=False).encode("utf-8")
    content_bytes = content.encode("utf-8")
    return b"".join([
        f"--{boundary}\r\n".encode("ascii"),
        b"Content-Type: application/json; charset=UTF-8\r\n\r\n",
        metadata_json,
        b"\r\n",
        f"--{boundary}\r\n".encode("ascii"),
        b"Content-Type: text/markdown; charset=UTF-8\r\n\r\n",
        content_bytes,
        b"\r\n",
        f"--{boundary}--\r\n".encode("ascii"),
    ])


def _participants(calendar_event: Dict[str, Any], transcripts: Iterable[Transcription]) -> list[str]:
    attendees = calendar_event.get("attendees")
    if isinstance(attendees, list):
        names = [str(item).strip() for item in attendees if str(item).strip()]
        if names:
            return sorted(set(names))
    speakers = {
        str(getattr(row, "speaker", "") or "").strip()
        for row in transcripts
    }
    return sorted(name for name in speakers if name and name.lower() != "unknown")


def _format_offset(value: Any) -> str:
    """MM:SS, or H:MM:SS from one hour on (minutes past 99 are not a valid time)."""
    try:
        total = max(0, int(float(value)))
    except (TypeError, ValueError):
        total = 0
    hours, rest = divmod(total, 3600)
    minutes, seconds = divmod(rest, 60)
    if hours:
        return f"{hours}:{minutes:02d}:{seconds:02d}"
    return f"{minutes:02d}:{seconds:02d}"


def _parse_datetime(value: Any) -> Optional[datetime]:
    if isinstance(value, datetime):
        return value
    if not value:
        return None
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None


def _safe_filename_component(value: str) -> str:
    value = re.sub(r"[\x00-\x1f/\\:*?\"<>|]+", "_", value).strip(" ._")
    value = re.sub(r"\s+", " ", value)
    return (value or "meeting")[:80]


def _retryable_google_status(status_code: int) -> bool:
    return status_code in {401, 403, 408, 409, 425, 429} or status_code >= 500
