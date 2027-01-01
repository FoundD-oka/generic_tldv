# haas-transcriber

Haas-ja v1.5（GGUF Q8_0）と NVIDIA Nemotron-3-Diarization を使うホスト常駐サービス。
3つの使い方がある。

- **会議中の文字起こし（Bot 用）**: Bot が話者ごとに1秒おきに送る音声を、Whisper ワーカーの
  代わりに Haas で文字にする。Whisper と同じ形で返すので Bot は変えなくてよい。
- **ブリッジ（会議後）**: meeting-api と Gemini ワーカーの間に入る。録音全体の話者を
  先に分け、無音を縮めた音声だけを Gemini に送り、返ってきた文字起こしを元の時刻に戻して
  会議全体で通しの話者 ID を付ける。
- **Haas 単独（会議後）**: Haas で録音全体の文字起こしまで行う。

Mac の Metal を使うため Docker ではなくホストで動かす。
コンテナからは `http://docker.for.mac.localhost:<port>` で呼べる。

## ブリッジ

`HAAS_UPSTREAM_URL` を設定すると、`model` が `gemini-` で始まる要求を次の順で処理する。

1. 録音全体の話者区間を求める（1時間あたり約80秒、CPU）。
2. 話者区間と、音が出ている 100ms 枠（音量 5 超。meeting-api が発言の合間の無音とみなす
   デジタル無音の上限と同じ）の前後0.3秒を残す。残らなかった区間のうち2秒を超えるものを
   2秒に縮めた WAV を作る。話者分離が拾い損ねた小さな発言は音量で残るので削られない。
   開始前と終了後（Bot が退出を待つ10分など）のデジタル無音は Gemini に届かない。
3. フォームの項目（`model` `language` `prompt` `transcription_tier`）と、呼び出し元の
   `Authorization` / `X-API-Key` / `X-Transcription-Tier` をそのまま Gemini ワーカーへ送る。
   このサービスは Gemini ワーカーの認証情報を持たない。
4. 返ってきた区間を元の録音の時刻に戻す。2秒に縮めた区間をまたぐ文は、30秒を超える沈黙を
   またがないように片側へ寄せる。縮めた無音の中だけに置かれた文は、一番近い発話の端に寄せる。
5. 各区間の話者を、重なる話者区間で決める（7割以上を1人が占めるとき）。はっきりしない区間は、
   Gemini がその区間に付けた番号が録音全体で一番重なる話者にする。ID は Gemini アダプタと同じ
   `g:<8桁16進>:sN` 形式で、meeting-api はこれを「1つの声」として DOM の発言者名で名付ける。

失敗したときの扱い:

| 状況 | 返すもの |
|---|---|
| 話者分離が失敗した・発話が見つからない | 録音をそのまま Gemini に送り、その結果を返す（今までと同じ） |
| Gemini ワーカーがエラーを返した | 同じ状態コードと本文をそのまま返す（`admission_timeout` などの code を保つ） |
| Gemini ワーカーに接続できない（送っていない） | 503 `upstream_unavailable` |
| 送った後に接続が切れた・時間切れ | 504 `unknown_manual_reconcile`（課金されたか分からない） |

応答には `bridge`（`diarizer` `speakers` `recording_seconds` `sent_seconds`）が加わる。

## 会議中の文字起こし（Bot 用）

Bot は `model=whisper-1` で、話者ごとにまだ確定していない音声（最大15秒）を1秒おきに送る。
直近2回の結果が一致した先頭を確定し、音声は結果が示す「間」でだけ切る。Whisper は単語ごとの
時刻を返すが、Haas は文字しか返さない。なので次のようにして Whisper と同じ形で返す。

1. Silero VAD で発話の切れ目（0.3秒以上の間）を探し、間の真ん中で音声を区切る。区切った
   フレーズは音声全体を隙間なく覆うので、VAD が発話を見落としても音声は捨てない
2. フレーズごとに常駐の `haas-clipd` で文字にする（モデルは起動時に1回だけ読む）。
   Bot は同じ音声を毎秒送り直すので、同じフレーズの結果は覚えておいて使い回す
3. フレーズ1つを segment 1つにして、発話の始まりと終わりの時刻を付ける。最後のフレーズの
   後ろの間が0.6秒未満なら、終わりを音声の終わりにする（VAD は話し始めを遅れて見つけるので、
   Bot が次の語の頭を切らないようにする）
4. 実会議で Haas が発言の頭に付ける架空の話者タグ（「関/」など）は、会議後の経路と同じく消す
5. Haas には確からしさの値がないので、Bot の品質チェックが見る値（`no_speech_prob` など）は
   中立の値で返す。言語は日本語に固定

`HAAS_CLIPD_BIN` を設定すると有効になる。`whisper-1` と `haas-live` が会議中の要求として扱われ、
会議後の録音を処理している間も待たされない。Bot の `prompt`（直前の確定文）は使わない。

`haas-clipd` は Haas-ASR の `ondevice/gguf` のソースと `native/haas_clipd.cpp` から作る。
出力は同じ版の `haas-gguf` と一致する（実会議のフレーズ120件で確認）。

```bash
uvx cmake -S native -B ~/opt/haas/clipd-build \
  -DHAAS_GGUF_DIR=$HOME/opt/haas/Haas-ASR/ondevice/gguf \
  -DFETCHCONTENT_SOURCE_DIR_GGML=$HOME/opt/haas/Haas-ASR/build/_deps/ggml-src
uvx cmake --build ~/opt/haas/clipd-build -j 8
```

辞書は `HAAS_LIVE_WORDS_FILE`（1行1語、`表記` か `表記=読み`）で渡す。起動時に読むので、
変えたら再起動する。ダッシュボードの辞書から作るなら次のとおり（読みが空の語は表記だけ）。

```bash
docker exec vexa-postgres-1 sh -c 'psql -U "$POSTGRES_USER" -d "$POSTGRES_DB" -At -c \
  "select case when coalesce(reading, '"''"') = '"''"' then term else term || '"'='"' || reading end
   from transcription_dictionary_terms where enabled order by id"' > ~/opt/haas/live-words.txt
```

## 何を返すか

`POST /v1/audio/transcriptions` は meeting-api が後処理の文字起こしに送る multipart
（`file` `model` `language` `prompt` `transcription_tier`）をそのまま受け、Gemini アダプタと同じ
stt.v1 形の JSON を返す。

```json
{"text": "...", "language": "ja", "language_probability": 1.0, "duration": 122.3,
 "segments": [{"id": 0, "start": 0.0, "end": 3.9, "text": "...", "speaker": "h:1a2b3c4d:s1"}]}
```

- `model` は `haas-` で始まる名前だけ受け付ける（例 `haas-ja-v1.5-q8_0`）。日本語専用。
- `speaker` は呼び出しごとの匿名 ID。Gemini の `g:<salt>:sN` は5分の区切りごとに振り直されるが、
  こちらは録音全体で同じ声に同じ ID が付く。
- `prompt` の `<lexical_hints_json>`（ダッシュボードの辞書）は haas-gguf の `--word 表記=読み`
  に変換して語彙ブーストに使う。自由文のプロンプトはモデルへ渡さない。
- 発言頭に出る架空の話者タグ（`関/` `青木/` など。Haas-ja v1.5 の既知外の挙動）は取り除く。
- `POST /v1/audio/diarize` は話者区間だけを返す（他の文字起こしの話者を付け直す用途）。
- `GET /health` は実行ファイルとモデルの有無を返す。

## 構成

| 段階 | 実体 | 備考 |
|---|---|---|
| 音声変換 | ffmpeg | 16 kHz モノラル WAV へ |
| 話者分離 | `nvidia/Nemotron-3-Diarization`（NeMo、CPU） | 最大8話者。初回にモデルを取得 |
| 文字起こし | `haas-gguf` + `haas-ja-v1.5-q8_0.gguf`（Metal） | 話者区間ごとに切り出して一括処理 |

## セットアップ

```bash
# 1. haas-gguf のビルド（CMake は uvx で取得できる）
git clone https://github.com/third-intelligence/Haas-ASR.git ~/opt/haas/Haas-ASR
cd ~/opt/haas/Haas-ASR && uvx cmake -S ondevice/gguf -B build && uvx cmake --build build -j 8

# 2. モデル（約665MB）
uvx --from huggingface_hub hf download third-intelligence/Haas-ja-v1.5-GGUF \
  haas-ja-v1.5-q8_0.gguf --local-dir ~/opt/haas/models

# 3. Python 環境（Python 3.12。torch は NeMo の都合で 2.14.1 に固定）
cd services/haas-transcriber && uv sync --group dev
```

会議中の文字起こしも使うなら、起動する前に上の「会議中の文字起こし（Bot 用）」で `haas-clipd` と
`live-words.txt` を作る。環境変数で指定したファイルがないと、ブリッジも含めてサービス全体が起動しない。

2026-12-26 の検証時点の版: Haas-ASR `e8764a8`、GGUF Q8_0 の SHA-256
`c404b511ed429131c60292aaea0d5f66d7fcf6dbfa29b56fffe2ed69becfa690`、NeMo `218d0b4`。

## 起動

```bash
export HAAS_GGUF_BIN=~/opt/haas/Haas-ASR/build/haas-gguf
export HAAS_GGUF_MODEL=~/opt/haas/models/haas-ja-v1.5-q8_0.gguf
export HAAS_API_TOKEN=...   # 空なら認証なし。本番では必ず設定する
.venv/bin/python -m uvicorn haas_transcriber.server:app --host 127.0.0.1 --port 8094
```

常駐させる場合は `launchd/ai.kabosu.haas-transcriber.plist.example` を写して使う。

| 環境変数 | 既定 | 意味 |
|---|---|---|
| `HAAS_GGUF_BIN` / `HAAS_GGUF_MODEL` | なし（必須） | 実行ファイルとモデル |
| `HAAS_API_TOKEN` | 空 | `Authorization: Bearer` か `X-API-Key` で照合 |
| `HAAS_MODE` | モデル既定（`verbatim`） | `intended` でフィラーや言い直しを除く |
| `HAAS_THREADS` | haas-gguf 既定 | CPU スレッド数 |
| `HAAS_DIARIZER_DEVICE` | `cpu` | 話者分離の実行先 |
| `HAAS_MAX_UPLOAD_BYTES` | 1 GiB | 受け付ける音声の上限 |
| `HAAS_WARMUP` | `1` | 起動時に話者分離モデルを読み込む |
| `HAAS_UPSTREAM_URL` | 空 | ブリッジの送り先（例 `http://127.0.0.1:8092/v1/audio/transcriptions`）。空ならブリッジしない |
| `HAAS_UPSTREAM_TIMEOUT` | `1560` | Gemini ワーカーの応答を待つ秒数。meeting-api の 1680 秒より短くする |
| `HAAS_LOG_LEVEL` | `INFO` | `bridge ok recording=… sent=… speakers=…` などの行を出す |
| `HAAS_CLIPD_BIN` | 空 | 会議中の文字起こしに使う `haas-clipd`。空なら会議中の要求は 503 |
| `HAAS_LIVE_MODELS` | `whisper-1,haas-live` | 会議中の要求として扱うモデル名 |
| `HAAS_LIVE_TOKEN` | 空 | 会議中の要求だけで、`HAAS_API_TOKEN` のほかに受け付けるトークン（Bot の `TRANSCRIPTION_SERVICE_TOKEN`） |
| `HAAS_LIVE_WORDS_FILE` | 空 | 会議中の文字起こしに使う辞書 |
| `HAAS_LIVE_PRELOAD` | `1` | 起動時に `haas-clipd` を立ち上げる |
| `HAAS_LIVE_STATS_SECONDS` | `60` | 会議中の要求の件数・処理時間をまとめてログに出す間隔 |

話者分離と haas-gguf は1件ずつ順番に処理する（どちらも全コアを使うため）。ブリッジは
Gemini の応答を待つ間に次の要求の話者分離を始められる。

`HAAS_API_TOKEN` は `haas-` モデル、会議中の要求、`/v1/audio/diarize` に効く。会議中の要求は
`HAAS_LIVE_TOKEN` でも通る。ブリッジの要求は Gemini ワーカーが呼び出し元のトークンで確かめる。
どれも 127.0.0.1 だけで待ち受ける。

## ブリッジの検証（2026-12-26）

本物の Gemini は使わず、Haas を Gemini 役にして（整数秒の時刻、送った音声の5分ごとに
話者 ID を振り直す）、ブリッジの時刻の戻しと話者の付け直しを確かめた。正解は Google Meet の
発言者表示（端末単位）。

| 会議 | 送った長さ | 戻した後の ID 数 | 混ざらない割合 | 1対1一致 | 拾えた割合 |
|---|---|---|---|---|---|
| 185（76分） | 95%（開始前38秒・終了後121秒ほかを短縮） | 61→7 | 99.7% | 99.7% | 97.4% |
| 181（91分） | 88%（終了後の待機600秒ほかを短縮） | 74→8 | 99.4% | 68.0% | 94.7% |

縮めずに Haas で処理した場合（185: 99.7/99.7/96.9、181: 99.4/68.0/94.5）と同等。
181 の1対1が低いのは会議室の端末1台に複数人がいるため。拾えた割合は Gemini 役の Haas の
拾い漏れを含む（本番 Gemini 単体は 97.4%/96.9%）。

起動したサーバーに偽の Gemini ワーカーをつなぎ、61分の会議の WAV を meeting-api と同じ形で
送った: 62秒で応答（話者分離込み）、送った長さ 77%、フォーム項目と辞書の prompt はそのまま届いた。
meeting-api のコンテナから `docker.for.mac.localhost:8094/health` に届くことも確かめた。

最初は「話者区間の外」をすべて縮めていたが、FLEURS 長尺で CER strict が 4.05%→4.59%
（脱落 380→566 文字）に悪化した。発話ごとに調べると、話者分離が発話の出だしを拾わず削って
いた。音量でデジタル無音と確かめた区間だけを縮めるように変え、FLEURS では削る区間が
無くなった。

## 1回だけ試す

```bash
.venv/bin/python -m haas_transcriber.cli meeting.webm out.json --word "カボス=かぼす"
```

## 実測（2026-12-26、Apple M3 Pro 18GB）

- 76分の会議: 話者分離＋文字起こしで116秒、ピークメモリ約2.4GB
- FLEURS 日本語テスト650発話を約10分ずつつないだ長尺15本: CER strict 3.45%（jacer v1.2.0）
- 実会議2件の話者分離（Google Meet の発言者表示を正解とした時間単位の採点）:
  1つの ID に別人が混ざらない割合 99.4〜99.7%

## 会議中の文字起こしの検証（2026-12-26）

Bot の実際のコード（`SpeakerStreamManager`・`TranscriptionClient`・index.ts と同じ品質チェック、
本番と同じ設定: 1秒おき・2回一致で確定・最大15秒）に音声を流し、確定した文を採点した
（`~/opt/haas/bench/realtime/replay_live.ts`）。時間は模擬で、各要求の応答を待ってから進める。
Whisper tiny は本番ワーカーのコードを本番と同じ設定でローカルに立てた。

FLEURS 90発話を3人の会話にした約21分（話者ごとの音声、Meet の音声処理に合わせて音量を揃えた）:

| 送り先 | 確定文の CER strict | 1要求の平均 | 話し終わりから確定まで（中央値 / 90%） |
|---|---|---|---|
| Whisper tiny（本番） | 36.64% | 454 ms（CPU） | 0.80 秒 / 4.70 秒 |
| Haas（このサービス） | 2.93% | 105 ms | 0.73 秒 / 0.83 秒 |

実会議185の15分（4人。録音は全員が混ざっているので、Meet の発言者表示の区間だけを話者ごとの
音声にした）でも、要求3,695件に失敗はなかった。本番 Gemini の文との食い違いは 24.8%
（ほかの人の声が混ざる分、挿入が多い）。

途中で見つけた問題と直したこと:

- 音量で間を探すと、Bot が切った後の音声は話の途中から始まるので、話し声を無音と見誤った。
  Silero VAD に替えた
- 最初は発話の外の音声を捨てていたため、VAD が見落とした語が消えた。フレーズで音声全体を
  覆うようにした
- 最後のフレーズの直後に次の語が始まっていると、Bot がその頭を切った。間が0.6秒未満なら
  最後の segment を音声の終わりまで伸ばす

## テスト

```bash
.venv/bin/python -m pytest -q
```

モデルを使わない偽の話者分離と文字起こしで、区間の結合、辞書の変換、話者タグの除去、
meeting-api と同じ形式のリクエストへの応答を確かめる。
