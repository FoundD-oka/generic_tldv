# Calendar Service

## Why

Users shouldn't have to manually send a bot to every meeting. Most meetings are already on their calendar with URLs attached. The calendar service watches for upcoming events and auto-schedules bots, turning Vexa from "tool you invoke" into "tool that acts on your behalf." Without it, every meeting requires a manual `POST /bots` call or a Telegram message.

## What

Syncs Google Calendar events and automatically schedules meeting bots to join upcoming calls. Runs a background sync loop that polls all connected users on a configurable interval.

## What

### Key Endpoints

| Method | Path | Description |
|--------|------|-------------|
| `POST` | `/internal/webhooks/drive-export-completed` | Receive meeting-api's `drive_export.completed` hook and post the Drive link to Discord (HMAC required) |
| `POST` | `/calendar/connect` | Trigger initial sync after OAuth connection |
| `GET` | `/calendar/status` | Check if a user has a calendar connected |
| `GET` | `/calendar/events` | List upcoming calendar events for a user |
| `PUT` | `/calendar/preferences` | Set auto-join and lead time preferences |
| `DELETE` | `/calendar/disconnect` | Remove OAuth tokens and stop syncing |
| `GET` | `/health` | Health check |

All `/calendar/*` endpoints accept `user_id` as a query parameter.

### Google ログイン切れ → Discord 通知

Bot の保存済み Google ログインが切れると、`sync_loop` が `KABOSU_DISCORD_DEFAULT_CHANNEL_ID` へ1通投稿する
（`app/login_alert.py`）。同じ会議では二度送らず、送ってから6時間以内の失敗はまとめて黙る。
失敗のあとにログイン状態での参加が成功していれば送らない。
`KABOSU_LOGIN_ALERT_ENABLED=false` で止められる。送り先を分けるときは `KABOSU_LOGIN_ALERT_CHANNEL_ID`、
間隔を変えるときは `KABOSU_LOGIN_ALERT_COOLDOWN_HOURS`（既定6）と `KABOSU_LOGIN_ALERT_LOOKBACK_HOURS`（既定24）を使う。
どれも今の `deploy/compose/docker-compose.yml` は渡していないので、使うときは calendar-service の `environment` に足す。

### Drive export 完了 → Discord 通知

packageモードでは、カレンダー経由・手動参加ともに同じ条件で処理する。
カレンダーのタイトルまたは手動入力タイトルがあれば、再文字起こし後に議事録を生成して送付する。
どちらのタイトルもない（空白だけを含む）場合は、Geminiでの全録音再文字起こしまでで終了し、
議事録生成・Drive保存・Discord送付は実行しない。従来のcalendar-only設定よりこの条件を優先する。
過去に滞留した手動会議は、更新だけでは一括送信せず、新たな再処理等でキューへ登録したときに対象にする。

`KABOSU_POST_MEETING_PACKAGE_ENABLED=true` のときは、会議終了後に全録音のGemini
再文字起こしが成功するまで送付しない。meeting-apiの
`DEFERRED_TRANSCRIPTION_MODEL` に対応するGeminiモデル（稼働確認: `gemini-3.5-flash`）を
指定し、transcription-serviceの既存Gemini認証を使う。話者イベントが取れなくても
全録音を再処理し、Geminiの話者クラスタは保持する（実名を推測しない）。
Geminiへの送信結果が不明な場合は、既存の手動照合待ちを維持し、重複課金を招く再送をしない。

確定した全文をカボス本体の`kabosu-meeting-minutes`へ渡す。カボスの既存CLI・
案件台帳/指摘参照・AI検品・補正・JSON/本文検証を使い、独自プロンプトでは生成しない。
投稿先を先に確定してカボスへ渡し、そのチャンネルに対応する案件台帳を参照する。
カボス側は`--no-post`で成果物を返し、検品済み議事録を上部、文字起こし全文を下部に
結合したMarkdownを1ファイルだけDrive保存する（package_version=2）。
全文を分割・切捨てせず渡し、未検品・別原文・不完全な結果は拒否する。

保存と必要な共有設定が完了すると、Discordへ「議事録・文字起こし（1ファイル）」の
1リンクを1通知で送る。受信側でもDB上のGemini成功・出力リンク・処理世代・統合本文hashを確認し、
古い速報通知や未完成の組合せを拒否する。失敗時は既存のDriveジョブ再試行を使い、
生成済み議事録と保存済みファイルIDを再利用する。既に通知済みの会議は自動再投稿しない。

議事録のモデルと生成方式はカボスの既存設定を使う。会議アプリ側に議事録用モデル設定はない。
Groqは既存の投稿先選択にのみ使用する。投稿時はカボスが参照したチャンネルへ固定し、
権限エラーでも別案件へ転送しない。
接続サービスは`services/kabosu-minutes-bridge/README.md`を参照。
過去の独自生成キャッシュは再利用せず、カボス失敗時の独自生成フォールバックもない。

継続運用では`.env`に`KABOSU_POST_MEETING_PACKAGE_ENABLED=true`を保存し、
meeting-apiとcalendar-serviceの両方に同じ値を渡す。一度だけのシェル指定にしない。
両サービスの稼働版は`MEETING_API_IMAGE`と`CALENDAR_SERVICE_IMAGE`で個別固定できる。
未指定の場合は従来の`IMAGE_TAG`を使う。反映後は`docker compose config`の対象2サービスと
実コンテナのイメージID・フラグ・コードhashを照合する。
旧2ファイルの受信イベントは移行互換として処理できるが、新しい出力は常にversion 2。
過去のDriveファイルを再出力するときは主ファイルIDを再利用し、古い議事録単独ファイルは削除しない。

meeting-api が Drive への Markdown 議事録エクスポートを `done` にした直後、内部フック
`drive_export.completed` を `POST /internal/webhooks/drive-export-completed` へ送る。
この受信エンドポイントは:

1. `X-Webhook-Signature` / `X-Webhook-Timestamp`（`sha256=HMAC(secret, "<ts>." + body)`）を
   検証する。`KABOSU_DRIVE_EXPORT_WEBHOOK_SECRET` が未設定なら 503（fail-closed）、
   署名不一致・タイムスタンプ期限切れは 401。`Authorization: Bearer` は判定に使わない。
2. `GET /guilds/{guild}/channels` を毎回呼び、text(0)/announcement(5) だけを候補にする
   （固定 allowlist は持たない）。
3. 候補一覧・会議タイトル・本文抜粋をモデルへ渡し、`{channel_id, confidence, reason}` の
   JSON を厳格パースする。
4. 投稿先を決める。`confidence >= KABOSU_DISCORD_ROUTER_CONFIDENCE_THRESHOLD` かつ候補内の
   id ならそのチャンネル、それ以外は default チャンネル
   （`model_unavailable` / `low_confidence` / `unknown_channel`）。
   選択先が 403/404 を返したら default へ 1 回だけ再投稿する（`selected_403` / `selected_404`）。
   default 投稿も失敗したら 502 を返し、送信側のリトライに委ねる。
5. 投稿は Drive リンクを含み `allowed_mentions.parse=[]` でメンションを抑止する。
   同じ `event_id` の再送は `meeting.data.discord_notify` を見て二重投稿しない。

Discord の 3 変数（token / guild / default channel）のいずれかが空なら、外部呼び出しを
一切せず `skipped` を返す。

| Variable | Default | Description |
|----------|---------|-------------|
| `KABOSU_DRIVE_EXPORT_WEBHOOK_SECRET` | — | 受信 HMAC 秘密。空なら 503 |
| `KABOSU_WEBHOOK_TIMESTAMP_TOLERANCE_SECONDS` | `300` | timestamp 許容差（秒） |
| `KABOSU_DISCORD_BOT_TOKEN` | — | Discord Bot token |
| `KABOSU_DISCORD_GUILD_ID` | — | 対象 Guild id |
| `KABOSU_DISCORD_DEFAULT_CHANNEL_ID` | — | フォールバック先チャンネル id |
| `KABOSU_DISCORD_API_BASE` | `https://discord.com/api/v10` | Discord API base |
| `KABOSU_DISCORD_TIMEOUT_SECONDS` | `10` | Discord HTTP timeout |
| `KABOSU_DISCORD_ROUTER_CONFIDENCE_THRESHOLD` | `0.85` | 採用する確信度の閾値 |
| `GROQ_API_KEY` / `GROQ_API_BASE` / `GROQ_MODEL` | — / `https://api.groq.com/openai/v1` / `openai/gpt-oss-20b` | 投稿先選択モデル |
| `KABOSU_DISCORD_ROUTER_TIMEOUT_SECONDS` | `8` | モデル呼び出し timeout |
| `KABOSU_DISCORD_ROUTER_CONTEXT_CHARS` | `3000` | モデルへ渡す本文の上限文字数 |

## How It Works

Two sync modes are supported:

1. `per_user` (legacy): users connect their Google Calendar via OAuth and the refresh token is stored in `users.data.google_calendar.oauth`.
2. `single_account`: the dedicated Kabosu account (`e@bonginkan.ai`) is synced from `KABOSU_GOOGLE_REFRESH_TOKEN`. Inviting that account to an event is enough to schedule Kabosu.

In `single_account` mode, upcoming events with meeting URLs are scheduled with:

- `bot_name=カボス`
- `language=ja`
- `voice_agent_enabled=false` by default, so calendar-created joins do not wake Kabosu unless `KABOSU_VOICE_AGENT_ENABLED=true` is set.

After bot creation, the service stores `meeting.data.calendar_event` so meeting-api can export only calendar-origin meetings to Google Drive after final transcription finishes.

## How

### Environment Variables

| Variable | Default | Description |
|----------|---------|-------------|
| `LOG_LEVEL` | `INFO` | Log level |
| `SYNC_INTERVAL_SECONDS` | `300` | Seconds between calendar sync cycles |
| `DATABASE_URL` | — | PostgreSQL connection string (via admin-models/meeting-api) |
| `KABOSU_CALENDAR_MODE` | `per_user` | Set `single_account` for invite-only Kabosu calendar sync |
| `KABOSU_CALENDAR_ACCOUNT_EMAIL` | — | Dedicated Kabosu Google account to invite to calendar events |
| `GOOGLE_CLIENT_ID` / `GOOGLE_CLIENT_SECRET` | — | OAuth client used to refresh the Kabosu Google token |
| `KABOSU_GOOGLE_REFRESH_TOKEN` | — | Refresh token with `calendar.events`, `calendar.readonly`, and `drive.file` scopes. `calendar.events` is needed when Kabosu/Codex creates test meetings; invite-only auto-join reads events. |
| `KABOSU_BOT_OWNER_USER_ID` | — | Vexa user ID that owns calendar-created bots; must match the wake orchestrator API key owner |
| `KABOSU_DRIVE_FOLDER_ID` | — | Drive folder used by meeting-api for Markdown transcript export |
| `BOT_API_TOKEN` | — | API token for the owner user; used to call meeting-api `/bots` |

### Run

```bash
cd services/calendar-service
pip install -r requirements.txt
uvicorn app.main:app --host 0.0.0.0 --port 8050 --reload
```

Requires PostgreSQL with the shared database schema initialized.

In Compose:

```bash
docker compose --profile calendar up -d calendar-service
```

## DoD

| # | Check | Weight | Ceiling | Status | Evidence | Last checked | Tests |
|---|-------|--------|---------|--------|----------|--------------|-------|
| 1 | `GET /health` returns 200 | 15 | ceiling | untested | — | — | — |
| 2 | `POST /calendar/connect` triggers initial sync for user | 20 | ceiling | untested | — | — | — |
| 3 | `GET /calendar/events` returns upcoming events for connected user | 20 | — | untested | — | — | — |
| 4 | Background sync loop polls on `SYNC_INTERVAL_SECONDS` and schedules bots | 20 | ceiling | untested | — | — | — |
| 5 | `DATABASE_URL` set and PostgreSQL reachable | 15 | ceiling | untested | — | — | — |
| 6 | `DELETE /calendar/disconnect` removes OAuth tokens and stops syncing | 10 | — | untested | — | — | — |

Confidence: 0 (untested — experimental service, not in default compose, no tests3 checks)
