"""Bot の Google ログイン切れを Discord へ即時通知する。

保存済みログインが切れると、Bot は Google のログイン画面へ飛ばされ、ゲスト参加に
切り替える。ゲスト参加も Google 側で弾かれることが多く、気付かないまま自動参加が
失敗し続けていた（2026-12-10〜11 に5回連続）。

sync_loop が数分おきにこのモジュールを呼ぶ。直近の会議に
`google_auth_fallback` が記録されていたら、既定チャンネルへ1通投稿する。

- 通知した会議には `data.google_login_alert` を付け、同じ会議では二度通知しない。
- 通知から `KABOSU_LOGIN_ALERT_COOLDOWN_HOURS`（既定6時間）以内の失敗はまとめて黙る。
  再ログインされないまま期間が過ぎたら、次の失敗でもう一度知らせる。
- 失敗のあとにログイン状態での参加が成功していれば、復旧済みとして通知しない。
"""
from __future__ import annotations

import logging
import os
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Iterable, List, Optional

import httpx
from sqlalchemy import cast, func, select, text, update
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.asyncio import AsyncSession

from meeting_api.models import Meeting

from app.discord_notify import DiscordClient

logger = logging.getLogger("calendar-service.login_alert")

LOGIN_LOST_REASONS = {"google_sign_in_required", "anonymous_lobby"}
RECOVERED_STATUSES = {"active", "completed"}
JST = timezone(timedelta(hours=9))

ALERT_SENT = "sent"
ALERT_SUPPRESSED = "suppressed"
ALERT_RECOVERED = "recovered"


@dataclass(frozen=True)
class MeetingSnapshot:
    id: int
    status: str
    created_at: datetime  # naive UTC (DB と同じ)
    data: Dict[str, Any]


@dataclass(frozen=True)
class AlertDecision:
    meeting_id: int
    action: str  # ALERT_SENT / ALERT_SUPPRESSED / ALERT_RECOVERED


def _env_bool(name: str, default: bool) -> bool:
    raw = os.getenv(name)
    if raw is None or raw.strip() == "":
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def _lost_login(data: Dict[str, Any]) -> bool:
    fallback = data.get("google_auth_fallback")
    return isinstance(fallback, dict) and fallback.get("reason") in LOGIN_LOST_REASONS


def _joined_with_login(snapshot: MeetingSnapshot) -> bool:
    return (
        snapshot.data.get("authenticated") is True
        and not snapshot.data.get("google_auth_fallback")
        and snapshot.status in RECOVERED_STATUSES
    )


def _parse_sent_at(value: Any) -> Optional[datetime]:
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    if parsed.tzinfo is not None:
        parsed = parsed.astimezone(timezone.utc).replace(tzinfo=None)
    return parsed


def plan_login_alerts(
    meetings: Iterable[MeetingSnapshot],
    *,
    now: datetime,
    cooldown: timedelta,
) -> List[AlertDecision]:
    """未処理のログイン切れ会議ごとに、通知するかどうかを決める（DB・通信なし）。"""
    ordered = sorted(meetings, key=lambda m: m.id)

    last_sent: Optional[datetime] = None
    for snapshot in ordered:
        alert = snapshot.data.get("google_login_alert")
        if isinstance(alert, dict) and alert.get("status") == ALERT_SENT:
            sent_at = _parse_sent_at(alert.get("at"))
            if sent_at and (last_sent is None or sent_at > last_sent):
                last_sent = sent_at

    decisions: List[AlertDecision] = []
    for index, snapshot in enumerate(ordered):
        if "google_login_alert" in snapshot.data or not _lost_login(snapshot.data):
            continue
        if any(_joined_with_login(later) for later in ordered[index + 1:]):
            decisions.append(AlertDecision(snapshot.id, ALERT_RECOVERED))
            continue
        if last_sent is not None and now - last_sent < cooldown:
            decisions.append(AlertDecision(snapshot.id, ALERT_SUPPRESSED))
            continue
        decisions.append(AlertDecision(snapshot.id, ALERT_SENT))
        last_sent = now
    return decisions


def _meeting_title(data: Dict[str, Any]) -> str:
    for key in ("calendar_event", "meeting_title"):
        entry = data.get(key)
        if isinstance(entry, dict):
            title = str(entry.get("title") or "").strip()
            if title:
                return title
    return "（タイトルなし）"


def build_login_alert_message(snapshot: MeetingSnapshot) -> Dict[str, Any]:
    started = snapshot.created_at.replace(tzinfo=timezone.utc).astimezone(JST)
    title = _meeting_title(snapshot.data)
    lines = [
        "【録音カボス】カボスの Google ログインが切れました",
        f"会議「{title}」（{started:%m/%d %H:%M}）に参加できませんでした。",
        "再ログインするまで、カレンダーからの自動参加は失敗し続けます。",
        "管理担当の人は、カボスの再ログインをお願いします。",
    ]
    return {
        "content": "\n".join(lines)[:2000],
        # 会議タイトルに @everyone などが入っていても、誰も呼び出さない。
        "allowed_mentions": {"parse": []},
    }


def _utcnow_naive() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


async def check_google_login_alerts(
    db: AsyncSession,
    *,
    now: Optional[datetime] = None,
    http_client_factory=httpx.AsyncClient,
) -> Dict[str, Any]:
    if not _env_bool("KABOSU_LOGIN_ALERT_ENABLED", True):
        return {"status": "skipped", "reason": "disabled"}
    token = os.getenv("KABOSU_DISCORD_BOT_TOKEN", "").strip()
    channel_id = (
        os.getenv("KABOSU_LOGIN_ALERT_CHANNEL_ID", "").strip()
        or os.getenv("KABOSU_DISCORD_DEFAULT_CHANNEL_ID", "").strip()
    )
    if not token or not channel_id:
        return {"status": "skipped", "reason": "discord_not_configured"}

    now = now or _utcnow_naive()
    lookback = timedelta(hours=float(os.getenv("KABOSU_LOGIN_ALERT_LOOKBACK_HOURS", "24")))
    cooldown = timedelta(hours=float(os.getenv("KABOSU_LOGIN_ALERT_COOLDOWN_HOURS", "6")))

    rows = (await db.execute(
        select(Meeting)
        .where(Meeting.platform == "google_meet")
        .where(Meeting.created_at >= now - lookback)
        .order_by(Meeting.id)
    )).scalars().all()
    snapshots = [
        MeetingSnapshot(
            id=row.id,
            status=str(row.status or ""),
            created_at=row.created_at,
            data=dict(row.data) if isinstance(row.data, dict) else {},
        )
        for row in rows
    ]
    decisions = plan_login_alerts(snapshots, now=now, cooldown=cooldown)
    if not decisions:
        return {"status": "idle"}

    snapshot_by_id = {s.id: s for s in snapshots}
    timeout = float(os.getenv("KABOSU_DISCORD_TIMEOUT_SECONDS", "10"))
    results: List[Dict[str, Any]] = []
    async with http_client_factory(timeout=timeout) as client:
        discord = DiscordClient(client, token=token)
        for decision in decisions:
            marker: Dict[str, Any] = {"status": decision.action, "at": now.isoformat()}
            if decision.action == ALERT_SENT:
                try:
                    response = await discord.create_message(
                        channel_id, build_login_alert_message(snapshot_by_id[decision.meeting_id])
                    )
                except Exception as exc:  # 次の周回で再送する
                    logger.error("Google login alert for meeting %s failed: %s", decision.meeting_id, exc)
                    results.append({"meeting_id": decision.meeting_id, "status": "error"})
                    continue
                marker["channel_id"] = channel_id
                marker["message_id"] = response.get("id") if isinstance(response, dict) else None
                logger.warning("Google login expired: alerted Discord for meeting %s", decision.meeting_id)
            # meeting-api が同じ行の data を並行して書き換えることがあるので、
            # 行全体を書き戻さず、このキーだけを DB 側で足す。
            await db.execute(
                update(Meeting)
                .where(Meeting.id == decision.meeting_id)
                .values(data=func.coalesce(Meeting.data, text("'{}'::jsonb")).op("||")(
                    func.jsonb_build_object("google_login_alert", cast(marker, JSONB))
                ))
            )
            results.append({"meeting_id": decision.meeting_id, "status": decision.action})
    await db.commit()
    return {"status": "processed", "results": results}
