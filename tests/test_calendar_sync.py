import json
import sqlite3
import subprocess
import sys
from datetime import date, datetime, timedelta, timezone

import pytest

from gyakusan import auth, calendar_sync, db, gmail_sync
from gyakusan.calendar_sync import (SampleCalendarService, main, make_event, sync_calendar)
from gyakusan.models import Task
from gyakusan.planner import free_hours_from_events, plan

TODAY = date(2026, 12, 8)


def d(day):
    return date(2026, 12, day)


def at(day, hour, minute=0):
    return datetime(2026, 12, day, hour, minute)


def sync(path, events, **kw):
    return sync_calendar(SampleCalendarService(events), path, today=TODAY, **kw)


def spans(path):
    return [(e["external_id"], e["start"], e["end"]) for e in db.list_events(path)]


def free(path, first=8, last=14, capacity=8.0):
    result = free_hours_from_events(db.list_events(path), d(first), d(last), capacity)
    return {day.day: hours for day, hours in result.items()}


# --- 取り込み ---

def test_timed_event_is_imported_with_its_length(tmp_path):
    path = tmp_path / "t.db"
    result = sync(path, [make_event("a", "シフト", at(10, 18), at(10, 21, 30))])
    assert (result.fetched, result.imported, result.rows) == (1, 1, 1)
    [event] = db.list_events(path)
    assert (event["title"], event["source"], event["external_id"]) == ("シフト", "google", "a")
    assert (event["start"], event["end"]) == (at(10, 18), at(10, 21, 30))
    assert free(path, 10, 10) == {10: 4.5}


def test_other_timezones_are_converted_to_jst(tmp_path):
    path = tmp_path / "t.db"
    utc = timezone.utc
    event = make_event("a", "面談", datetime(2026, 12, 9, 16, tzinfo=utc),
                       datetime(2026, 12, 9, 17, tzinfo=utc))
    event["end"] = {"dateTime": "2026-12-09T17:00:00Z"}
    sync(path, [event])
    assert spans(path) == [("a", at(10, 1), at(10, 2))]


def test_all_day_busy_fills_the_day_and_free_is_ignored(tmp_path):
    path = tmp_path / "t.db"
    result = sync(path, [
        make_event("busy", "合宿", d(10), d(11)),  # transparency 省略は busy
        make_event("opaque", "帰省", d(11), d(12), transparency="opaque"),
        make_event("free", "給料日", d(12), d(13), transparency="transparent"),
    ])
    assert (result.imported, result.free_all_day) == (2, 1)
    assert free(path, 10, 12) == {10: 0, 11: 0, 12: 8}
    assert free(path, 10, 10, capacity=24) == {10: 0}  # 作業枠を変えても埋まる


def test_timed_transparent_event_still_counts(tmp_path):
    path = tmp_path / "t.db"
    sync(path, [make_event("a", "予定", at(10, 9), at(10, 11), transparency="transparent")])
    assert free(path, 10, 10) == {10: 6}


def test_cancelled_is_excluded(tmp_path):
    path = tmp_path / "t.db"
    result = sync(path, [
        make_event("a", "中止", at(10, 9), at(10, 12), status="cancelled"),
        {"id": "b", "status": "cancelled"},  # 繰り返しの削除分は開始・終了がないことがある
        make_event("c", "授業", at(10, 13), at(10, 14)),
    ])
    assert (result.cancelled, result.imported) == (2, 1)
    assert [s[0] for s in spans(path)] == ["c"]


def test_multi_day_events_are_split_per_day(tmp_path):
    path = tmp_path / "t.db"
    result = sync(path, [
        make_event("night", "夜勤", at(9, 22), at(10, 5)),
        make_event("trip", "旅行", d(11), d(14)),
        make_event("midnight", "飲み会", at(14, 21), at(15, 0)),  # 翌0時終了は翌日の行を作らない
    ])
    assert (result.imported, result.rows) == (3, 6)
    assert spans(path) == [
        ("night", at(9, 22), at(10, 0)), ("night", at(10, 0), at(10, 5)),
        ("trip", at(11, 0), at(12, 0)), ("trip", at(12, 0), at(13, 0)),
        ("trip", at(13, 0), at(14, 0)),
        ("midnight", at(14, 21), at(15, 0)),
    ]
    assert free(path, 9, 14) == {9: 6, 10: 3, 11: 0, 12: 0, 13: 0, 14: 5}


def test_events_are_clipped_to_the_window_and_empty_ones_skipped(tmp_path):
    path = tmp_path / "t.db"
    result = sync(path, [
        make_event("long", "長期", d(1), d(31)),
        make_event("zero", "締切メモ", at(8, 12), at(8, 12)),
    ], days=2)
    assert (result.imported, result.skipped) == (1, 1)
    assert [s[1] for s in spans(path)] == [at(8, 0), at(9, 0)]


def test_request_parameters_and_pagination(tmp_path):
    service = SampleCalendarService(
        [make_event(str(i), "x", at(9, i), at(9, i + 1)) for i in range(5)], page_size=2)
    assert sync_calendar(service, tmp_path / "t.db", days=7, today=TODAY).imported == 5
    assert [c.get("pageToken") for c in service.calls] == [None, "2", "4"]
    first = service.calls[0]
    assert (first["calendarId"], first["singleEvents"]) == ("primary", True)
    assert first["timeMin"] == "2026-12-08T00:00:00+09:00"
    assert first["timeMax"] == "2026-12-15T00:00:00+09:00"


# --- 洗い替え ---

def test_resync_replaces_google_rows_and_keeps_manual(tmp_path):
    path = tmp_path / "t.db"
    db.init_db(path)
    manual_id = db.add_event("手入力", at(10, 9), at(10, 10), path)
    sync(path, [make_event("a", "旧", at(10, 11), at(10, 12)),
                make_event("b", "削除される", at(11, 11), at(11, 12))])
    result = sync(path, [make_event("a", "新", at(10, 13), at(10, 15))])
    assert result.removed == 2
    events = db.list_events(path)
    assert [(e["title"], e["source"], e["external_id"]) for e in events] == [
        ("手入力", "manual", ""), ("新", "google", "a")]
    assert events[0]["id"] == manual_id

    sync(path, [])  # Google側が空になったら google 分だけ消える
    assert [e["title"] for e in db.list_events(path)] == ["手入力"]


def test_failed_fetch_keeps_previous_rows(tmp_path):
    path = tmp_path / "t.db"
    sync(path, [make_event("a", "予定", at(10, 11), at(10, 12))])

    class Broken(SampleCalendarService):
        def list(self, **params):
            if params.get("pageToken"):
                raise OSError("network")
            return super().list(**params)

    events = [make_event(i, "x", at(9, 9), at(9, 10)) for i in ("p", "q")]
    with pytest.raises(OSError):
        sync_calendar(Broken(events, page_size=1), path, today=TODAY)
    assert [s[0] for s in spans(path)] == ["a"]


def test_old_database_is_migrated_and_rows_become_manual(tmp_path):
    path = tmp_path / "old.db"
    conn = sqlite3.connect(path)
    conn.executescript(
        "CREATE TABLE calendar_events (id INTEGER PRIMARY KEY AUTOINCREMENT, "
        "title TEXT NOT NULL, start TEXT NOT NULL, end TEXT NOT NULL);"
        "INSERT INTO calendar_events (title, start, end) "
        "VALUES ('授業', '2026-12-10T09:00', '2026-12-10T12:00');")
    conn.commit()
    conn.close()
    sync(path, [])
    db.init_db(path)  # 2回目の移行でも壊れない
    [event] = db.list_events(path)
    assert (event["title"], event["source"], event["external_id"]) == ("授業", "manual", "")


# --- 計画との組み合わせ ---

def test_synced_events_cause_overload(tmp_path):
    path = tmp_path / "t.db"
    db.init_db(path)
    task = Task("A社", "ES", at(10, 23, 59), 10)

    def current():
        hours = free_hours_from_events(db.list_events(path), TODAY, d(10))
        return plan([task], hours, TODAY)

    assert current().overload == []
    sync(path, [make_event("a", "合宿", d(8), d(10)),
                make_event("b", "シフト", at(10, 10), at(10, 17))])
    result = current()
    assert result.task_plans[0].shortfall == 9
    assert [(o.day, o.required, o.free) for o in result.overload] == [(d(10), 10, 1)]


# --- CLI ---

def test_dry_run_does_not_touch_default_db(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("GYAKUSAN_DB", str(tmp_path / "real.db"))
    assert main(["--dry-run"]) == 0
    out = capsys.readouterr().out
    assert "取得 4件 / 取り込み 3件" in out and "予定なしの終日 1件" in out
    assert "12/09 5h" in out and "12/10 4.5h" in out
    assert "12/11 0h" in out and "12/12 8h" in out
    assert not (tmp_path / "real.db").exists()


def test_cli_rejects_non_positive_days():
    with pytest.raises(SystemExit):
        main(["--dry-run", "--days", "0"])


def test_missing_credentials_message(tmp_path, capsys):
    assert main(["--credentials", str(tmp_path / "none.json"),
                 "--token", str(tmp_path / "none-token.json")]) == 1
    assert "--dry-run" in capsys.readouterr().err


def test_api_disabled_message(tmp_path, monkeypatch, capsys):
    class Forbidden(Exception):
        resp = type("Resp", (), {"status": 403})()

    class Service(SampleCalendarService):
        def list(self, **params):
            raise Forbidden("accessNotConfigured")

    token = tmp_path / "token.json"
    token.write_text("{}")
    monkeypatch.setattr(calendar_sync, "build_service", lambda *a: Service([]))
    assert main(["--token", str(token), "--db", str(tmp_path / "t.db")]) == 1
    assert "Calendar API" in capsys.readouterr().err


def test_import_does_not_load_google_libraries():
    code = ("import sys; sys.path.insert(0, 'src'); import gyakusan.calendar_sync, gyakusan.auth; "
            "assert not [m for m in sys.modules if m.split('.')[0] in "
            "('google', 'googleapiclient', 'google_auth_oauthlib', 'oauthlib')]")
    subprocess.run([sys.executable, "-c", code], check=True)


# --- 認証 ---

def write_token(path, scopes, **extra):
    path.write_text(json.dumps({
        "token": "old", "refresh_token": "r", "client_id": "c", "client_secret": "s",
        "expiry": "2099-01-01T00:00:00Z", "scopes": scopes, **extra}))


def test_token_scope_detection(tmp_path):
    token = tmp_path / "token.json"
    assert not auth.token_has_scopes(token)  # ファイルなし
    for text in ("", "{", "[]", "{}"):
        token.write_text(text)
        assert not auth.token_has_scopes(token)
    write_token(token, [auth.GMAIL_SCOPE])
    assert not auth.token_has_scopes(token)
    write_token(token, auth.SCOPES)
    assert auth.token_has_scopes(token)
    write_token(token, " ".join(auth.SCOPES))
    assert auth.token_has_scopes(token)


class FakeCreds:
    valid = True
    refresh_token = "r"

    def __init__(self, granted=None):
        self.granted_scopes = granted

    def to_json(self):
        return json.dumps({"token": "new", "scopes": auth.SCOPES})


@pytest.fixture
def flow(monkeypatch):
    """ブラウザ認証の代役。呼ばれた要求スコープを記録する。"""
    module = pytest.importorskip("google_auth_oauthlib.flow")

    class Flow:
        requested = []
        outcome = FakeCreds()

        @classmethod
        def from_client_secrets_file(cls, path, scopes):
            cls.requested.append(list(scopes))
            return cls()

        def run_local_server(self, port=0):
            if isinstance(self.outcome, BaseException):
                raise self.outcome
            return self.outcome

    monkeypatch.setattr(module, "InstalledAppFlow", Flow)
    return Flow


def files(tmp_path, scopes):
    secrets, token = tmp_path / "credentials.json", tmp_path / "token.json"
    secrets.write_text("{}")
    write_token(token, scopes)
    return secrets, token


def test_gmail_only_token_triggers_reauthorization(tmp_path, flow):
    secrets, token = files(tmp_path, [auth.GMAIL_SCOPE])
    assert auth.load_credentials(secrets, token) is flow.outcome
    assert flow.requested == [auth.SCOPES]
    assert json.loads(token.read_text())["token"] == "new"
    assert token.stat().st_mode & 0o777 == 0o600


def test_sufficient_token_is_reused(tmp_path, flow):
    secrets, token = files(tmp_path, auth.SCOPES)
    assert auth.load_credentials(secrets, token).token == "old"
    assert flow.requested == []


@pytest.mark.parametrize("outcome", [
    Warning("Scope has changed"), FakeCreds(granted=[auth.GMAIL_SCOPE])])
def test_partial_consent_is_rejected_and_token_kept(tmp_path, flow, outcome):
    secrets, token = files(tmp_path, [auth.GMAIL_SCOPE])
    before = token.read_text()
    flow.outcome = outcome
    with pytest.raises(auth.AuthError, match="両方"):
        auth.load_credentials(secrets, token)
    assert token.read_text() == before


@pytest.mark.parametrize("module", [calendar_sync, gmail_sync])
def test_old_token_without_credentials_file_explains_why(tmp_path, capsys, module):
    pytest.importorskip("googleapiclient")
    token = tmp_path / "token.json"
    write_token(token, [auth.GMAIL_SCOPE])
    assert module.main(["--credentials", str(tmp_path / "none.json"),
                        "--token", str(token), "--db", str(tmp_path / "t.db")]) == 1
    assert "再認証が必要" in capsys.readouterr().err


@pytest.mark.parametrize("module, api", [(calendar_sync, ("calendar", "v3")),
                                         (gmail_sync, ("gmail", "v1"))])
def test_both_services_share_authentication(monkeypatch, module, api):
    seen = []
    monkeypatch.setattr(module, "build_google_service", lambda *a: seen.append(a))
    module.build_service("c.json", "t.json")
    assert seen == [(*api, "c.json", "t.json")]
