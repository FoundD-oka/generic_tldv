"""議事録づくりを待っている間も、Bot の停止や録音の復旧が進むことの検証。

Drive 保存はカボスの議事録を1会議につき最長30分待つ。同じループで待つと、その間
container-stops などの処理がすべて止まる。
"""
from __future__ import annotations

import asyncio
import logging
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from meeting_api import sweeps

QUICK_SWEEPS = (
    "_sweep_stale_stopping",
    "_sweep_aggregation_retry",
    "_sweep_unfinalized_recordings",
    "_sweep_voiceprint_retention",
)


@pytest.fixture(autouse=True)
def fast_loop(monkeypatch):
    monkeypatch.setenv("MEETING_API_SWEEPS_ENABLED", "true")
    monkeypatch.setattr(sweeps, "STALE_STOPPING_POLL_INTERVAL", 0.01)
    monkeypatch.setattr(sweeps, "DRIVE_EXPORT_WAIT_SECONDS", 0.05, raising=False)


async def _run_rounds(rounds: int, drive_export) -> dict[str, AsyncMock]:
    """Run the real loop until the bot-stop step has been reached `rounds` times."""
    stops = 0

    async def container_stops():
        nonlocal stops
        stops += 1
        if stops >= rounds:
            await sweeps.stop_sweeps()
        return {}

    patches = {name: AsyncMock(return_value=0) for name in QUICK_SWEEPS}
    patches["_sweep_container_stops"] = AsyncMock(side_effect=container_stops)
    patches["_sweep_drive_export_jobs"] = AsyncMock(side_effect=drive_export)
    with patch.multiple(sweeps, **patches):
        await asyncio.wait_for(sweeps.start_sweeps(MagicMock()), timeout=10.0)
    return patches


@pytest.mark.asyncio
async def test_bots_are_stopped_while_minutes_are_being_written():
    release, finished = asyncio.Event(), []

    async def slow_export(_factory):
        await release.wait()
        finished.append(True)
        return 1

    try:
        patches = await _run_rounds(3, slow_export)
        for name in (*QUICK_SWEEPS, "_sweep_container_stops"):
            assert patches[name].await_count == 3, name
        # Still the same export, not one per round: a second one would ask for the minutes twice.
        assert patches["_sweep_drive_export_jobs"].call_count == 1
        assert finished == []
    finally:
        release.set()
        await asyncio.sleep(0.01)
    assert finished == [True] and not sweeps._long_jobs


@pytest.mark.asyncio
async def test_the_next_export_starts_once_the_slow_one_is_done():
    started = []

    async def export(_factory):
        started.append(True)
        if len(started) == 1:
            await asyncio.sleep(0.1)  # longer than the loop waits for it
        else:
            await sweeps.stop_sweeps()
        return 1

    await _run_rounds(500, export)
    assert len(started) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("delay", [0, 0.1], ids=["at once", "in the background"])
async def test_a_failing_export_is_logged_and_tried_again(caplog, delay):
    calls = []

    async def failing(_factory):
        calls.append(True)
        if len(calls) == 2:
            await sweeps.stop_sweeps()
            return 0
        await asyncio.sleep(delay)
        raise RuntimeError("database is down")

    with caplog.at_level(logging.ERROR, logger="meeting_api.sweeps"):
        patches = await _run_rounds(500, failing)
    assert len(calls) == 2
    assert patches["_sweep_container_stops"].await_count >= 2
    assert "drive-export error: database is down" in caplog.text
