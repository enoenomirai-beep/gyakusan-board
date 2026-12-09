# 逆算ボード (Gyakusan Board)

締切を「作業時間」で管理する就活ツール。要件は `REQUIREMENTS.md`。

## 起動

Python 3.12。

```sh
python3 -m venv .venv && . .venv/bin/activate   # Windows: .venv\Scripts\activate
pip install -r requirements.txt
pip install -e .   # python -m gyakusan.… を使うために必要
python -m sample_data   # 任意: 12/13に4件集中する例を投入（データが空のときのみ）
streamlit run app.py
pytest
```

DBは `data/gyakusan.db`（環境変数 `GYAKUSAN_DB` で変更可）。
サンプルの日付は2026年12月固定です。後日試す場合はサイドバーの「基準日」を 2026/12/08 にしてください。

朝レポートはダッシュボード下部の「朝レポート（テキスト）」で確認できます。自動実行は「毎朝の自動実行」を参照。

## 計算ルール

- 1日の空き = 作業枠（既定8h）− その日の予定時間（重なる時間は1回だけ数える）。予定がない日は作業枠そのまま。
- 締切が遅いタスクから、締切日→今日の順に空きを埋める。最初の割当日が「着手日」。
- 同じ締切では、所要時間の大きいタスクほど早い枠に置く。
- 入りきらない時間は締切日に積んで「過密」にする。どのタスクが「不足」になるかは計算順で決まるもので、優先度ではない。
- 締切日に使える時間は締切時刻まで。ただし予定の時間帯と締切時刻の前後関係は見ない。
- 今日の経過時間は差し引かない。進捗の部分消化もない（完了にするまで全量を計上）。

## 抽出の制限

- 年なし日付（「12月13日まで」「12/13 17:00必着」）は基準日から年を推定する。基準日より前の日付は翌年扱い。
  貼り付け抽出の基準日はサイドバーの「基準日」、Gmail取り込みはメールの受信日。
  曜日と日付の食い違いは確認しない。「1/2」のようなページ番号や分数を日付と誤認することがある。
- 企業名は「株式会社」等が付くものが対象。ひらがなの社名は拾えない。
- 正規表現の抽出は1通につき候補1件。受け箱で必ず確認してください。
- 複数締切の抽出とノイズ除去はGmail取り込みのLLM抽出（下記）で行う。貼り付け抽出は正規表現のまま。

## 重複と締切変更

- 取り込み（貼り付け・Gmail）では、企業名×種別×締切日時が同じものはスキップする（却下・完了済みも含む）。
  企業名不明の候補は、元リンクも同じ場合だけ重複とみなす。手動追加は重複チェックしない。
- 企業名×種別が同じで締切だけ違うタスクがあると、受け箱に「締切変更の可能性」を表示する。
  自動では上書きしないので、古い方は手で「rejected」などにする。
- v0.1のDBは初回起動時に `dedupe_key` 列が追加される（既存の行は変わらない）。

## Gmail連携

認証なしで流れを確認するデモ（サンプル3通、一時DBを使い通常のDBは触らない）:

```sh
python -m gyakusan.gmail_sync --dry-run
```

実際のGmailを使う手順:

1. [Google Cloud Console](https://console.cloud.google.com/) でプロジェクトを作成する。
2. 「APIとサービス」→「ライブラリ」で **Gmail API** を有効にする。
3. 「Google Auth Platform」（OAuth同意画面）でアプリ名などを入力し、対象は「外部」、
   テストユーザーに自分のGmailアドレスを追加する。
4. 「クライアント」→「クライアントを作成」→ 種類は **デスクトップアプリ**。
   JSONをダウンロードし、`credentials.json` という名前でこのリポジトリ直下に置く。
5. 初回認証と取り込みを実行する。

```sh
python -m gyakusan.gmail_sync
```

ブラウザが開くのでログインして許可する。権限は読み取り専用の `gmail.readonly` と
`calendar.readonly` の2つ（Calendar連携と共通）。**両方にチェックを入れる**こと。
`token.json` が保存され、次回からは認証不要。取り込んだ候補は受け箱で承認するまで計画に入らない。

- `credentials.json` と `token.json` は秘密情報。`.gitignore` 済みだが、共有しない。
- 同意画面が「テスト」状態のままだと認証は約7日で失効し、次回またブラウザ認証になる。
- 主なオプション: `--query`（Gmailの検索式。既定は直近30日の締切らしい語）、
  `--max-results`（既定100）、`--db`、`--credentials`、`--token`。

## Google Calendar連携

認証なしで流れを確認するデモ（モック予定4件、一時DBを使い通常のDBは触らない）:

```sh
python -m gyakusan.calendar_sync --dry-run
```

実際のカレンダーを使う手順:

1. 上の「Gmail連携」の手順1〜4を済ませる（プロジェクトと `credentials.json` は共通）。
2. 同じプロジェクトの「APIとサービス」→「ライブラリ」で **Google Calendar API** を有効にする。
3. 取り込みを実行する。

```sh
python -m gyakusan.calendar_sync            # 今日から14日分
python -m gyakusan.calendar_sync --days 30
```

初回はブラウザでの許可が必要。**v0.4以前に作った `token.json` にはカレンダーの権限がないため、
v0.5で最初に `calendar_sync` か `gmail_sync` を実行したときに再認証になる**（`credentials.json` が必要）。
許可画面ではGmailとカレンダーの両方にチェックを入れる。

取り込みのルール:

- 対象はメインのカレンダー（primary）だけ。今日を含むN日分（日付と時刻は日本時間）。
- 実行のたびに、Googleから取り込んだ予定をすべて入れ替える。手入力の予定は残る。
  自動では同期しないので、予定が変わったら再実行する。
- 時間指定の予定は開始〜終了の時間。「予定なし」にしていても数え、欠席と回答した招待も数える。
- 終日予定は「予定あり」ならその日の作業枠をすべて埋め、「予定なし」なら無視する。
  Googleカレンダーの終日予定は初期設定が「予定なし」の場合があるので、休めない日は「予定あり」にする。
- 複数日にまたがる予定は日ごとに分ける。キャンセル済みの予定は除く。
- 取り込み期間より先の日は予定なし扱いになる。締切が先にある場合は `--days` を増やす。
- 同じ予定を手入力もしている場合、時間が重なる分は二重に引かないが、一覧には両方出る。
- 主なオプション: `--days`、`--db`、`--credentials`、`--token`。

## LLM抽出（Gemini）

Gmail取り込みでは、環境変数 `GEMINI_API_KEY` があるとLLMが締切かどうかを判定する。
ログイン通知やイベント開始時刻などを除外し、1通から複数の締切を取り出す。

### 有効化（PowerShell）

1. [Google AI Studio](https://aistudio.google.com/apikey) にログインし、APIキーを作成する。
2. 環境変数に設定する。

```powershell
# いま開いているウィンドウだけ
$env:GEMINI_API_KEY = "ここにAPIキー"

# 保存する場合（設定後に開き直したPowerShellから有効）
[Environment]::SetEnvironmentVariable("GEMINI_API_KEY", "ここにAPIキー", "User")

# 任意: モデルを変える（既定 gemini-flash-lite-latest）
$env:GYAKUSAN_LLM_MODEL = "モデル名"

python -m gyakusan.gmail_sync
```

やめるときは次を実行して、PowerShellを開き直す。

```powershell
[Environment]::SetEnvironmentVariable("GEMINI_API_KEY", $null, "User")
```

APIキーは秘密情報。リポジトリのファイルに書かない。

### 送信される内容

取得したメールの**差出人・件名・本文・受信日時がGoogleのGemini APIに送られる**
（ログイン通知など就活以外のメールも、検索に合えば含まれる）。
無料枠では送信内容がGoogleの製品改善に使われる場合があるので、利用規約を確認すること。
送りたくない場合は `--no-llm`（正規表現のみ）を付ける。

### 動作

- `is_deadline=false` と確信度0.6未満の候補は取り込まない。
- 本文に年がない締切は、受信日の30日前以降になる最も早い年にする（直近の過ぎた締切は翌年にしない）。
  正規表現側は従来どおり、受信日より前なら翌年。
- 失敗したメールは正規表現で抽出し、通数と理由を表示する。キーやモデル名の誤り、
  または3通続けて呼び出しに失敗した場合は、残りのメールでAPIを呼ばない。
- 429（回数制限）と5xxは待って再試行するため、通数が多いと時間がかかる。
- `--dry-run` はモックLLMを使い、APIキーがあっても通信しない。

### 注意

- 取り込み済みの候補は消えない。以前のノイズ候補は受け箱で却下する。
- 同期のたびに全メールを判定し直す。LLMが企業名や種別を前回と違う形で返すと
  （正規表現で取り込んだ分との違いを含む）、同じ締切が重複して追加されることがある。
- 確信度と理由はコマンドの出力にだけ表示し、DBには保存しない。

## 毎朝の自動実行

```sh
python -m gyakusan.morning
```

Gmail同期（`GEMINI_API_KEY` があればLLM、なければ正規表現）→ Calendar同期（14日分）→ 朝レポートの順に実行する。

- レポートは画面に表示し、`data/reports/YYYY-MM-DD.txt` に保存する（同じ日に再実行すると上書き）。
- `DISCORD_WEBHOOK_URL` があればDiscordにも送る（2000字を超えると分割）。なければ送信しない。
  レポートには**企業名と締切が含まれる**ので、送り先のチャンネルに注意する。
- 途中で失敗しても残りは続け、失敗箇所をレポート末尾と終了メッセージに出す（終了コード1）。
- ブラウザ認証はしない。認証が必要になったら認証エラーと表示するので、
  `python -m gyakusan.gmail_sync` を手で実行して認証し直す。
  **同意画面が「テスト」状態だと約7日で失効する**ため、そのままでは毎週この操作が必要になる。
- 作業枠は既定の8h（画面のサイドバーで変えた値は反映されない）。
- 承認待ちの候補は計画に含まれない。件数だけレポートに出る。

### Windowsのタスクスケジューラに登録

1. プロジェクト直下に `.venv` を作り、`pip install -r requirements.txt` と `pip install -e .` を済ませる（「起動」を参照）。
2. 一度手で `python -m gyakusan.gmail_sync` を実行して認証する（`token.json` ができる）。
3. 必要ならプロジェクト直下に `.env.ps1` を作る（なくても動く）。

```powershell
# .env.ps1  秘密情報なので共有しない（.gitignore 済み）
$env:GEMINI_API_KEY = "ここにAPIキー"
$env:DISCORD_WEBHOOK_URL = "https://discord.com/api/webhooks/..."
```

   `GEMINI_API_KEY` を設定すると、毎朝メール本文がGemini APIに送られる（「送信される内容」を参照）。
   Webhook URLは、Discordのチャンネル設定 →「連携サービス」→「ウェブフック」で作成する。

4. プロジェクト直下のPowerShellで登録する（タスク名 `GyakusanMorning`、毎日7:00。再実行すると上書き）。

```powershell
powershell -ExecutionPolicy Bypass -File .\scripts\register_task.ps1
```

5. すぐに試して、ログを確認する。

```powershell
Start-ScheduledTask -TaskName GyakusanMorning
Get-Content .\data\logs\morning.log -Encoding UTF8 -Tail 30   # 数十秒待ってから
```

- ログは `data/logs/morning.log` に追記される（自動では削除しない）。
- タスクは登録したユーザーがログオンしている間だけ動く。7:00に電源が切れていた場合は、次に使えるときに実行する。
- プロジェクトのフォルダを移動したら、登録し直す。
- 解除: `Unregister-ScheduledTask -TaskName GyakusanMorning`

## 候補の一括却下

受け箱の「正規表現由来の候補を一括却下」は、出どころ（`origin`）が `regex` の承認待ちだけを `rejected` にする。

| origin | 意味 | 一括却下 |
|---|---|---|
| `regex` | Gmail取り込みの正規表現抽出（LLM失敗時の代替を含む） | 対象 |
| `llm` | Gmail取り込みのLLM抽出 | 対象外 |
| `manual` | 手動追加・受け箱の貼り付け抽出 | 対象外 |
| `unknown` | v0.6より前に作られた行 | 対象外 |

- **v0.6より前に取り込んだ候補は `unknown` なので、このボタンでは消えない。**
- 正規表現の候補と同じ締切をLLMも抽出した場合は `llm` に変わる。
- 却下した締切は重複扱いになり、次の同期でLLMが抽出しても再登場しない。
  戻す場合はタスク一覧で状態を `candidate` にする。

## 未実装

貼り付け抽出のLLM対応、
提出完了の自動消し込み、監視ドメイン編集、`sources` / `notifications` テーブル。
