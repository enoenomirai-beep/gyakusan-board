"""Google Calendar（読み取り専用）の予定を calendar_events へ取り込む。

取り込んだ行は source='google' で、同期のたびに全部入れ替える。手入力の予定は触らない。
行は日ごとに分割するので、planner.free_hours_from_events にそのまま渡せる。
実認証なしのデモ: python -m gyakusan.calendar_sync --dry-run
"""
from __future__ import annotations

import argparse
import sys
import tempfile
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path

from . import db
from .auth import AuthError, build_google_service
from .planner import free_hours_from_events

DEFAULT_DAYS = 14
CALENDAR_ID = "primary"
JST = timezone(timedelta(hours=9))  # DBの日時はタイムゾーンなしの日本時間
NO_TITLE = "（タイトルなし）"


@dataclass
class SyncResult:
    fetched: int = 0    # APIから取得した予定数
    imported: int = 0   # 取り込んだ予定数
    rows: int = 0       # 保存した行数（日ごとに分割した後）
    removed: int = 0    # 入れ替えで消した行数
    cancelled: int = 0
    free_all_day: int = 0  # 無視した「予定なし」の終日予定
    skipped: int = 0    # 長さ0、または期間外


def build_service(credentials_path: str | Path, token_path: str | Path, **options):
    """OAuth認証してCalendar APIクライアントを返す。初回はブラウザが開く。"""
    return build_google_service("calendar", "v3", credentials_path, token_path, **options)


def fetch_events(service, start: date, days: int) -> list[dict]:
    """start の0時から days 日間に重なる予定を全ページ取得する。繰り返し予定は展開する。"""
    time_min = datetime.combine(start, time.min, JST)
    params = {
        "calendarId": CALENDAR_ID,
        "timeMin": time_min.isoformat(),
        "timeMax": (time_min + timedelta(days=days)).isoformat(),
        "singleEvents": True,
        "orderBy": "startTime",
        "maxResults": 2500,
    }
    events: list[dict] = []
    while True:
        response = service.events().list(**params).execute()
        events += response.get("items", [])
        if not response.get("nextPageToken"):
            return events
        params["pageToken"] = response["nextPageToken"]


def _local(value: str) -> datetime:
    """RFC3339の日時を、タイムゾーンなしの日本時間にする。"""
    moment = datetime.fromisoformat(value)
    if moment.tzinfo:
        moment = moment.astimezone(JST).replace(tzinfo=None)
    return moment.replace(second=0, microsecond=0)


def event_span(event: dict) -> tuple[datetime, datetime]:
    """予定の (開始, 終了)。終日予定は0時〜終了日の0時（APIの end.date は翌日を指す）。

    終日予定を丸24時間にしておくと、作業枠の設定値に関係なくその日の空きが0になる。
    """
    start, end = event["start"], event["end"]
    if "date" in start:
        return (datetime.combine(date.fromisoformat(start["date"]), time.min),
                datetime.combine(date.fromisoformat(end["date"]), time.min))
    return _local(start["dateTime"]), _local(end["dateTime"])


def split_by_day(start: datetime, end: datetime, first: date,
                 days: int) -> list[tuple[datetime, datetime]]:
    """first から days 日間に切り詰めて、日ごとの区間に分ける。"""
    start = max(start, datetime.combine(first, time.min))
    end = min(end, datetime.combine(first + timedelta(days=days), time.min))
    spans = []
    while start < end:
        midnight = datetime.combine(start.date() + timedelta(days=1), time.min)
        spans.append((start, min(end, midnight)))
        start = midnight
    return spans


def sync_calendar(service, db_path: str | Path | None = None, days: int = DEFAULT_DAYS,
                  today: date | None = None) -> SyncResult:
    """予定を取得して source='google' の行を入れ替える。

    取得と解釈がすべて成功してから書き換えるので、途中で失敗した場合は前回の内容が残る。
    """
    if days < 1:
        raise ValueError("days must be 1 or more")
    today = today or datetime.now(JST).date()
    db.init_db(db_path)
    events = fetch_events(service, today, days)
    result = SyncResult(fetched=len(events))

    rows = []
    for event in events:
        if event.get("status") == "cancelled":
            result.cancelled += 1
            continue
        # transparency は省略されると opaque（予定あり）
        if "date" in event["start"] and event.get("transparency") == "transparent":
            result.free_all_day += 1
            continue
        spans = split_by_day(*event_span(event), today, days)
        if not spans:
            result.skipped += 1
            continue
        result.imported += 1
        rows += [{"title": event.get("summary") or NO_TITLE, "start": start, "end": end,
                  "external_id": event["id"]} for start, end in spans]
    result.rows = len(rows)
    result.removed = db.replace_google_events(rows, db_path)
    return result


# --- --dry-run 用のサンプル（架空の予定） ---

DEMO_TODAY = date(2026, 12, 8)


def make_event(event_id: str, title: str, start: datetime | date, end: datetime | date,
               **extra) -> dict:
    """Calendar APIの events と同じ形の辞書を作る（デモ・テスト用）。

    date を渡すと終日予定（end は最終日の翌日）。タイムゾーンなしの datetime は日本時間。
    """
    def value(moment):
        if isinstance(moment, datetime):
            return {"dateTime": (moment if moment.tzinfo
                                 else moment.replace(tzinfo=JST)).isoformat()}
        return {"date": moment.isoformat()}

    return {"id": event_id, "status": "confirmed", "summary": title,
            "start": value(start), "end": value(end), **extra}


def sample_events() -> list[dict]:
    return [
        make_event("demo-class", "ゼミ", datetime(2026, 12, 9, 13), datetime(2026, 12, 9, 16)),
        make_event("demo-shift", "塾シフト", datetime(2026, 12, 10, 18),
                   datetime(2026, 12, 10, 21, 30)),
        make_event("demo-trip", "ゼミ合宿", date(2026, 12, 11), date(2026, 12, 12)),
        make_event("demo-memo", "給料日", date(2026, 12, 12), date(2026, 12, 13),
                   transparency="transparent"),
    ]


class _Request:
    def __init__(self, response):
        self._response = response

    def execute(self):
        return self._response


class SampleCalendarService:
    """Calendar APIの events().list だけを真似るオフライン用の代役。期間の絞り込みはしない。"""

    def __init__(self, events: list[dict] | None = None, page_size: int = 2500):
        self.items = sample_events() if events is None else events
        self.page_size = page_size
        self.calls: list[dict] = []

    def events(self):
        return self

    def list(self, **params):
        self.calls.append(params)
        start = int(params.get("pageToken") or 0)
        response = {"items": self.items[start:start + self.page_size]}
        if start + self.page_size < len(self.items):
            response["nextPageToken"] = str(start + self.page_size)
        return _Request(response)


def _print_result(result: SyncResult, path, today: date, days: int) -> None:
    print(f"取得 {result.fetched}件 / 取り込み {result.imported}件（{result.rows}行） / "
          f"前回分の削除 {result.removed}行")
    print(f"  除外: キャンセル {result.cancelled}件 / 予定なしの終日 {result.free_all_day}件 / "
          f"長さ0・期間外 {result.skipped}件")
    free = free_hours_from_events(db.list_events(path), today, today + timedelta(days=days - 1))
    print("空き時間（手入力の予定も含む、作業枠8h）:")
    for day, hours in free.items():
        print(f"  {day:%m/%d} {hours:g}h")


def _positive(value: str) -> int:
    number = int(value)
    if number < 1:
        raise argparse.ArgumentTypeError("1以上を指定してください")
    return number


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m gyakusan.calendar_sync",
        description="Googleカレンダーの予定を取り込む")
    parser.add_argument("--dry-run", action="store_true",
                        help="実認証・API通信なし。モック予定4件を使い捨てDBに取り込むデモ"
                             "（--db を指定すると、そのDBのGoogle予定がモックに入れ替わる）")
    parser.add_argument("--days", type=_positive, default=DEFAULT_DAYS,
                        help=f"今日を含めて何日分取り込むか（既定 {DEFAULT_DAYS}）")
    parser.add_argument("--db", help="DBの場所（省略時は通常のDB。--dry-runでは一時DB）")
    parser.add_argument("--credentials", default="credentials.json")
    parser.add_argument("--token", default="token.json")
    args = parser.parse_args(argv)

    if args.dry_run:
        with tempfile.TemporaryDirectory() as tmp:
            path = args.db or Path(tmp) / "demo.db"
            print(f"デモ（モック予定4件、基準日 {DEMO_TODAY}、DB: {args.db or '一時ファイル'}）")
            result = sync_calendar(SampleCalendarService(), path, args.days, DEMO_TODAY)
            _print_result(result, path, DEMO_TODAY, args.days)
        return 0

    if not Path(args.credentials).exists() and not Path(args.token).exists():
        print(f"{args.credentials} がありません。READMEの「Google Calendar連携」を参照してください"
              "（認証なしで試すには --dry-run）", file=sys.stderr)
        return 1
    try:
        service = build_service(args.credentials, args.token)
    except ImportError as e:
        print(f"Googleのライブラリがありません（{e.name}）。"
              "pip install -r requirements.txt を実行してください", file=sys.stderr)
        return 1
    except AuthError as e:
        print(e, file=sys.stderr)
        return 1
    today = datetime.now(JST).date()
    try:
        result = sync_calendar(service, args.db, args.days, today)
    except Exception as e:
        # googleapiclient の HttpError（import せずに判定する）
        if getattr(getattr(e, "resp", None), "status", None) != 403:
            raise
        print(f"カレンダーを読めません（403）。Google Calendar API が有効か確認してください: {e}",
              file=sys.stderr)
        return 1
    _print_result(result, args.db, today, args.days)
    return 0


if __name__ == "__main__":
    sys.exit(main())
