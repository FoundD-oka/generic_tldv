# カボス議事録への接続

会議アプリのコンテナから、ホスト上の既存カボス/Hermesへ議事録生成を依頼する接続サービス。
議事録の生成プロンプト・レンダラー・台帳読込を複製しない。
`hermes chat --skills kabosu-meeting-minutes`を呼び、既存スキルによるCLI生成・AI検品・補正を完了してから、カボスの検証コマンドで成果物の一致を再確認する。

- `POST /jobs`: meeting_id / final_run_id / title / transcript（UTF-8本文、最大2MB）。同じ入力は同じ永続ジョブになる。
- `GET /jobs/<id>`: queued / running / succeeded / failed / unknown。成功結果には本文、生成・検品証跡、案件チャンネルIDを返す。
- 両APIは`KABOSU_DRIVE_EXPORT_WEBHOOK_SECRET`をBearer認証に使用する。秘密をURL・ログへ出さない。
- `GET /health`: 非機密の稼働確認。
- 検品の後に、カボスのスキルの手順でアクション一覧をアクションカード（schema 1.5）に置き換える。作れなかったときは検品済みの一覧のまま返し、結果の`action_cards`がfalseになる。
- カボスには投稿させず、会議アプリの既存Drive保存・Discord通知で2リンクを送る。
- モデルやカボスの設定は変更しない。既存の生成方式structuredを検証する。
- 失敗・再起動時に結果不明のジョブを自動で再実行しない。成果物とログを照合してから運用者が復旧する。
- 未処理の過去会議を走査したり、自動で投稿したりしない。

## ローカル起動

```sh
python3 -m venv ~/.local/share/vexa-kabosu-minutes/.venv
~/.local/share/vexa-kabosu-minutes/.venv/bin/pip install -r services/kabosu-minutes-bridge/requirements.txt
~/.local/share/vexa-kabosu-minutes/.venv/bin/python services/kabosu-minutes-bridge/kabosu_minutes_bridge.py
```

既定の待受は127.0.0.1:8093。会議APIの`KABOSU_MINUTES_SERVICE_URL`の既定は
`http://host.docker.internal:8093`で、Docker Desktopからの到達を確認済み。
認証と既存投稿先選択のキーはプロジェクト`.env`から必要なものだけ読み取る（書換えない）。
永続ジョブは`~/.local/share/vexa-kabosu-minutes/<job_id>/`、生成成果物は既存カボスrepoの`raw/minutes/vexa-<job_id>/`。
両方とも機微な会議データとして扱う。接続サービスのファイルはowner-onlyで保存する。

ホストではLaunchAgent `ai.vexa.kabosu-minutes-bridge`で継続稼働する。
カボスのDiscord gatewayは変更・再起動しない。カボス本体の認証・既存スキル・CLIが実行可能であることが必要。
`KABOSU_REPO`と`KABOSU_HERMES_REPO`で既存インストールの場所を指定できる。

## 検証

```sh
python -m pytest services/kabosu-minutes-bridge/test_bridge.py -q
```

会議API側は未検品・入力hash不一致・別生成元の結果を拒否する。送付側はDB上の生成元・検品hash・チャンネルを照合する。
チャンネルの権限が失われた場合、別案件へのフォールバック送信は行わない。
