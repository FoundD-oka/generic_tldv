"""Delegate minutes to Kabosu's existing generation and review workflow."""
from __future__ import annotations

import asyncio
import hashlib
import os
import time

import httpx


class MinutesGenerationError(ValueError):
    def __init__(self, message: str, *, retryable: bool = True):
        super().__init__(message)
        self.retryable = retryable


def final_package_enabled() -> bool:
    return os.getenv("KABOSU_POST_MEETING_PACKAGE_ENABLED", "false").lower() in {"1", "true", "yes", "on"}


def final_package_ready(data: dict) -> bool:
    final = data.get("final_transcription") or {}
    return (
        final.get("status") == "succeeded"
        and final.get("provider") == "gemini"
        and final.get("source") == "deferred_recording_master"
        and int(final.get("segment_count") or 0) > 0
    )


def nothing_was_said(data: dict) -> bool:
    """The final transcription finished without a single line, so there is nothing to deliver."""
    final = data.get("final_transcription") or {}
    return final.get("status") == "succeeded" and final.get("segment_count") == 0


async def generate_meeting_minutes(
    title: str, transcript: str, *, meeting_id: int, final_run_id: str,
    wait_seconds: float | None = None,
) -> dict:
    if not title.strip() or not transcript.strip() or not final_run_id:
        raise MinutesGenerationError("Kabosu requires title, full transcript and final run ID", retryable=False)
    secret = os.getenv("KABOSU_DRIVE_EXPORT_WEBHOOK_SECRET", "").strip()
    if not secret:
        raise MinutesGenerationError("Kabosu connection authentication is not configured", retryable=False)
    base = os.getenv("KABOSU_MINUTES_SERVICE_URL", "http://host.docker.internal:8093").rstrip("/")
    timeout = float(os.getenv("KABOSU_MINUTES_WAIT_SECONDS", "1800")) if wait_seconds is None else wait_seconds
    source_hash = hashlib.sha256(transcript.encode()).hexdigest()
    deadline = time.monotonic() + timeout
    async with httpx.AsyncClient(timeout=30, headers={"Authorization": f"Bearer {secret}"}) as client:
        response = await client.post(f"{base}/jobs", json={
            "meeting_id": meeting_id, "final_run_id": final_run_id,
            "title": title, "transcript": transcript,
        })
        if response.status_code not in {200, 202}:
            raise MinutesGenerationError(f"Kabosu request failed: HTTP {response.status_code}", retryable=response.status_code >= 500)
        job = response.json()
        job_id = job.get("id")
        if not isinstance(job_id, str) or len(job_id) != 64 or any(c not in "0123456789abcdef" for c in job_id):
            raise MinutesGenerationError("Kabosu returned an invalid job ID", retryable=False)
        while job.get("status") in {"queued", "running"}:
            if time.monotonic() >= deadline:
                # Same content/run resubmits to the same durable Kabosu job.
                raise MinutesGenerationError("Kabosu generation is still pending")
            await asyncio.sleep(5)
            response = await client.get(f"{base}/jobs/{job_id}")
            if response.status_code != 200:
                raise MinutesGenerationError(f"Kabosu status check failed: HTTP {response.status_code}")
            job = response.json()
        result = job.get("result") or {}
        if (
            job.get("status") != "succeeded"
            or result.get("generator") != "kabosu"
            or result.get("reviewed") is not True
            or result.get("transcript_sha256") != source_hash
            or not str(result.get("markdown") or "").strip()
            or not str(result.get("channel_id") or "").isdigit()
            or not result.get("generation_id")
            or not result.get("review_sha256")
        ):
            raise MinutesGenerationError("Kabosu returned a failed, unreviewed or incomplete result", retryable=False)
        return {**result, "job_id": job_id}
