"""朝の一括実行: Gmail同期 → Calendar同期 → 朝レポート（保存・任意でDiscord送信）。

    python -m gyakusan.morning

自動実行が前提なのでブラウザ認証はしない（必要なら認証エラーとして報告する）。
途中の失敗は記録して次へ進み、レポート末尾と終了メッセージに出す。失敗があれば終了コード1。
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import urllib.error
import urllib.request
from datetime import datetime
from pathlib import Path
from typing import Callable

from . import calendar_sync, db, gmail_sync, report
from .auth import AuthError
from .llm_extract import client_from_env

WEBHOOK_ENV = "DISCORD_WEBHOOK_URL"
DISCORD_LIMIT = 2000
REPORTS_DIR = db.DEFAULT_DB_PATH.parent / "reports"

Poster = Callable[[str, dict], None]


def default_gmail_sync(db_path, credentials: str, token: str) -> gmail_sync.SyncResult:
    service = gmail_sync.build_service(credentials, token, interactive=False)
    return gmail_sync.sync_inbox(service, db_path, llm_client=client_from_env())


def default_calendar_sync(db_path, credentials: str, token: str) -> calendar_sync.SyncResult:
    service = calendar_sync.build_service(credentials, token, interactive=False)
    return calendar_sync.sync_calendar(service, db_path, calendar_sync.DEFAULT_DAYS)


def describe_error(error: Exception) -> str:
    if isinstance(error, AuthError):
        return f"認証エラー: {error}"
    if isinstance(error, ImportError):
        return f"ライブラリがありません（{error.name}）。pip install -r requirements.txt"
    lines = str(error).strip().splitlines()
    return f"{type(error).__name__}: {lines[0][:200] if lines else ''}"


def split_message(text: str, limit: int = DISCORD_LIMIT) -> list[str]:
    """limit 字以内に分割する。できるだけ行の切れ目で分け、長すぎる1行は途中で切る。"""
    chunks: list[str] = []
    current = ""
    for line in text.splitlines(keepends=True):
        if current and len(current) + len(line) > limit:
            chunks.append(current)
            current = ""
        while len(line) > limit:
            chunks.append(line[:limit])
            line = line[limit:]
        current += line
    chunks.append(current)
    return [c for c in chunks if c.strip()]  # Discordは空のメッセージを拒否する


def post_webhook(url: str, payload: dict) -> None:
    request = urllib.request.Request(
        url, data=json.dumps(payload).encode("utf-8"), method="POST",
        # 既定の Python-urllib はDiscord側で拒否されることがある
        headers={"Content-Type": "application/json", "User-Agent": "gyakusan-board/0.6"})
    with urllib.request.urlopen(request, timeout=30):
        pass


def send_discord(url: str, text: str, post: Poster = post_webhook) -> int:
    """分割して順に送り、送った通数を返す。失敗したら RuntimeError。

    WebhookのURLは秘密情報なので、エラーメッセージに含めない。
    """
    chunks = split_message(text)
    for number, chunk in enumerate(chunks, 1):
        try:
            # 社名などに含まれる @everyone で通知が飛ばないようにする
            post(url, {"content": chunk, "allowed_mentions": {"parse": []}})
        except Exception as e:
            reason = (f"HTTP {e.code}" if isinstance(e, urllib.error.HTTPError)
                      else type(e).__name__)
            raise RuntimeError(f"{number}/{len(chunks)}通目の送信に失敗（{reason}）") from None
    return len(chunks)


def _gmail_summary(result: gmail_sync.SyncResult, failures: list[str]) -> str:
    if result.fallbacks:
        reason = f": {result.llm_errors[0]}" if result.llm_errors else ""
        failures.append(f"LLM抽出: {result.fallbacks}通は失敗し正規表現で抽出{reason}")
    if result.llm_partial:
        failures.append(f"LLM抽出: {result.llm_partial}通は候補の一部を解釈できず（漏れの可能性）")
    text = f"Gmail: 取得 {result.fetched}通 / 新しい候補 {len(result.added)}件"
    if result.conflicts:
        text += f" / 締切変更の可能性 {len(result.conflicts)}件"
    if result.fetched >= gmail_sync.DEFAULT_MAX_RESULTS:
        text += "（取得上限に到達）"
    return text


def _failure_section(failures: list[str]) -> str:
    return "\n".join(["", "", "■ 失敗した処理", *(f"- {f}" for f in failures)])


def run_morning(db_path: str | Path | None = None, reports_dir: str | Path | None = None,
                credentials: str = "credentials.json", token: str = "token.json",
                now: datetime | None = None, gmail: Callable | None = None,
                calendar: Callable | None = None, post: Poster = post_webhook) -> int:
    """gmail / calendar は引数なしで SyncResult を返す関数（省略時は実際の同期）。"""
    now = now or datetime.now(gmail_sync.JST).replace(tzinfo=None)
    gmail = gmail or (lambda: default_gmail_sync(db_path, credentials, token))
    calendar = calendar or (lambda: default_calendar_sync(db_path, credentials, token))
    failures: list[str] = []
    summary: list[str] = []

    try:
        summary.append(_gmail_summary(gmail(), failures))
    except Exception as e:
        failures.append(f"Gmail同期: {describe_error(e)}")
        summary.append("Gmail: 失敗（新着は未取り込み）")

    try:
        result = calendar()
        summary.append(f"Calendar: 取り込み {result.imported}件")
    except Exception as e:
        failures.append(f"Calendar同期: {describe_error(e)}")
        summary.append("Calendar: 失敗（予定は前回取り込んだ内容で計算）")

    try:
        db.init_db(db_path)
        current, _ = report.build_plan(now, path=db_path)
        text = report.morning_report(current, now)
        waiting = len(db.list_tasks(("candidate",), db_path))
        summary.append(f"承認待ちの候補: {waiting}件（承認するまで計画に含まれません）")
    except Exception as e:
        failures.append(f"朝レポート生成: {describe_error(e)}")
        text = f"【逆算ボード 朝レポート】{now:%Y/%m/%d}\n\nレポートを生成できませんでした"
    text = "\n".join([text, "", "■ 同期結果", *(f"- {line}" for line in summary)])

    def full_text() -> str:
        return text + (_failure_section(failures) if failures else "")

    path = Path(reports_dir or REPORTS_DIR) / f"{now:%Y-%m-%d}.txt"

    def save() -> bool:
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(full_text() + "\n", encoding="utf-8")
            return True
        except OSError as e:
            failures.append(f"レポート保存: {describe_error(e)}")
            return False

    saved = save()
    print(full_text())
    print()
    if saved:
        print(f"保存しました: {path}")

    url = os.environ.get(WEBHOOK_ENV, "").strip()
    if not url:
        print(f"Discord送信: スキップ（{WEBHOOK_ENV} が未設定）")
    else:
        try:
            count = send_discord(url, full_text(), post)
            print(f"Discord送信: 完了（{count}通）")
        except RuntimeError as e:
            failures.append(f"Discord送信: {e}")
            if saved:
                save()  # 保存済みのレポートにも送信失敗を残す

    if failures:
        print(f"終了: {len(failures)}件の失敗があります")
        for failure in failures:
            print(f"  - {failure}")
        return 1
    print("終了: すべて成功しました")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m gyakusan.morning",
        description="Gmail同期・Calendar同期・朝レポートをまとめて実行する")
    parser.add_argument("--db", help="DBの場所（省略時は通常のDB）")
    parser.add_argument("--credentials", default="credentials.json")
    parser.add_argument("--token", default="token.json")
    args = parser.parse_args(argv)
    # Windowsのコンソールやログ(cp932)で表せない文字があっても止まらないようにする
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(errors="replace")
    return run_morning(args.db, credentials=args.credentials, token=args.token)


if __name__ == "__main__":
    sys.exit(main())
