"""HTTP failures must never be recorded as successful transcript delivery."""

import json
import time
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest

from meeting_api import webhook_delivery, webhook_retry_worker
from meeting_api.drive_export import send_drive_export_completed_hook

from .conftest import MockResult, make_meeting


def http_response(status_code):
    response = httpx.Response(status_code, request=httpx.Request("POST", "https://hook.test"))
    client = AsyncMock()
    client.post.return_value = response
    context = AsyncMock()
    context.__aenter__.return_value = client
    return response, client, context


@pytest.mark.asyncio
@pytest.mark.parametrize("code", [301, 400, 401, 403, 404, 410, 422])
async def test_http_rejection_is_failed_without_retry(code):
    response, client, context = http_response(code)
    redis = AsyncMock()
    with patch.object(webhook_delivery.httpx, "AsyncClient", return_value=context):
        result = await webhook_delivery.deliver_with_result(
            "https://hook.test", {}, redis_client=redis,
        )
    assert result.status == "failed"
    assert result.response is response
    assert str(code) in result.error
    assert result.queued is False
    client.post.assert_awaited_once()
    redis.rpush.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("code", [200, 202, 204, 429, 503])
async def test_success_and_transient_retry_ownership(code):
    _, _, context = http_response(code)
    redis = AsyncMock()
    with patch.object(webhook_delivery.httpx, "AsyncClient", return_value=context):
        result = await webhook_delivery.deliver_with_result(
            "https://hook.test", {}, redis_client=redis, max_retries=0,
        )
    assert result.status == ("delivered" if code < 300 else "queued")
    assert redis.rpush.await_count == (0 if code < 300 else 1)


@pytest.mark.asyncio
@pytest.mark.parametrize("code", [200, 204, 301, 401, 404, 429, 503])
async def test_retry_worker_records_rejections_as_failed_and_drops_them(code):
    _, client, context = http_response(code)
    now = time.time()
    entry = {
        "url": "https://hook.test", "payload": {}, "created_at": now,
        "next_retry_at": now - 1, "attempt": 0,
        "metadata": {"meeting_id": 81, "outbound_event_key": "drive-event"},
    }
    redis = AsyncMock()
    redis.llen.return_value = 1
    redis.lpop.return_value = json.dumps(entry)
    update = AsyncMock()
    with patch.object(webhook_retry_worker.httpx, "AsyncClient", return_value=context), \
         patch.object(webhook_retry_worker, "_update_meeting_delivery_status", new=update):
        assert await webhook_retry_worker._process_queue(redis) == 1
    client.post.assert_awaited_once()
    if code in {429, 503}:
        update.assert_not_awaited()
        redis.rpush.assert_awaited_once()
    else:
        redis.rpush.assert_not_awaited()
        update.assert_awaited_once()
        assert update.call_args.args[0] == 81
        assert update.call_args.args[1]["status"] == ("delivered" if code < 300 else "failed")
        assert update.call_args.kwargs["outbound_event_key"] == "drive-event"


@pytest.mark.asyncio
async def test_drive_hook_404_is_reclaimable_after_receiver_recovery(monkeypatch):
    monkeypatch.setenv("KABOSU_DRIVE_EXPORT_WEBHOOK_URL", "https://hook.test")
    meeting = make_meeting(data={})
    db = AsyncMock()
    db.execute.return_value = MockResult([meeting])
    _, client, context = http_response(404)
    kwargs = dict(
        file_id="file", web_view_link="https://drive.test/file", filename="meeting.md",
        content="transcript", calendar_event={"title": "Meeting"},
    )
    with patch.object(webhook_delivery.httpx, "AsyncClient", return_value=context), \
         patch("meeting_api.outbound_events.flag_modified", new=MagicMock()):
        assert await send_drive_export_completed_hook(meeting.id, db, **kwargs) == "failed"
        event = next(iter(meeting.data["outbound_events"].values()))
        assert event["status"] == "failed"
        assert event["status_code"] == 404
        assert "delivered_at" not in event
        client.post.return_value = httpx.Response(200)
        assert await send_drive_export_completed_hook(meeting.id, db, **kwargs) == "delivered"
        assert await send_drive_export_completed_hook(meeting.id, db, **kwargs) is None
        assert client.post.await_count == 2
