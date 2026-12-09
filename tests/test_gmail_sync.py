import subprocess
import sys
from datetime import date, datetime

from gyakusan import db
from gyakusan.gmail_sync import (SampleService, fetch_messages, main, make_message, message_body,
                                 sync_inbox)
from gyakusan.models import Task

TODAY = date(2026, 12, 8)
RECEIVED = datetime(2026, 12, 8, 9, 0)


def mail(i, body, received=RECEIVED, **kw):
    return make_message(i, kw.pop("subject", "ご案内"), body, received, **kw)


def test_sync_saves_pending_and_second_run_adds_nothing(tmp_path):
    path = tmp_path / "t.db"
    service = SampleService()
    first = sync_inbox(service, path, "q", today=TODAY)
    assert (first.fetched, len(first.added), first.duplicates, first.no_deadline) == (3, 2, 1, 0)
    saved = db.list_tasks(path=path)
    assert [(t.company, t.kind, t.deadline, t.status) for t in saved] == [
        ("株式会社テックサンプル", "aptitude", datetime(2026, 12, 13, 17, 0), "candidate"),
        ("サンプル商事株式会社", "ES", datetime(2026, 12, 13, 23, 59), "candidate"),
    ]
    assert saved[1].source_url.endswith("#all/sample-1")
    assert saved[1].effort_hours == 3.0

    second = sync_inbox(service, path, "q", today=TODAY)
    assert (second.added, second.duplicates) == ([], 3)
    assert db.list_tasks(path=path) == saved


def test_approved_and_edited_task_is_not_reimported(tmp_path):
    path = tmp_path / "t.db"
    service = SampleService()
    sync_inbox(service, path, today=TODAY)
    item = db.list_tasks(path=path)[0]
    item.company, item.status = "テックサンプル（修正後）", "todo"
    db.update_task(item, path)
    assert sync_inbox(service, path, today=TODAY).added == []


def test_deadline_change_is_reported_without_overwriting(tmp_path):
    path = tmp_path / "t.db"
    db.init_db(path)
    old = Task("株式会社サンプル", "ES", datetime(2026, 12, 13, 23, 59), 3)
    db.add_task(old, path)
    service = SampleService([mail("a", "株式会社サンプル ES締切を12月20日までに延長します")])
    result = sync_inbox(service, path, today=TODAY)
    assert result.conflicts == [(result.added[0][0], old.id)]
    assert db.get_task(old.id, path) == old


def test_year_is_based_on_received_date_and_no_deadline_is_counted(tmp_path):
    path = tmp_path / "t.db"
    service = SampleService([
        mail("a", "株式会社サンプル ES 締切 12/5", datetime(2026, 12, 1, 9, 0)),
        mail("b", "説明会へのご参加ありがとうございました"),
    ])
    result = sync_inbox(service, path, today=TODAY)
    assert result.no_deadline == 1
    assert db.list_tasks(path=path)[0].deadline == datetime(2026, 12, 5, 23, 59)


def test_fetch_messages_paginates_and_limits():
    class Paged(SampleService):
        def list(self, userId, q="", maxResults=100, pageToken=None):
            return super().list(userId, q, min(maxResults, 2), pageToken)  # 1ページ2件

    service = Paged([mail(str(i), "本文") for i in range(5)])
    assert [m["id"] for m in fetch_messages(service, "q", 10)] == ["4", "3", "2", "1", "0"]
    assert [m["id"] for m in fetch_messages(service, "q", 3)] == ["4", "3", "2"]
    assert fetch_messages(SampleService([]), "q", 10) == []


def test_body_decoding():
    assert message_body(mail("a", "締切は12月13日", charset="iso-2022-jp")) == "締切は12月13日"
    assert message_body(mail("b", "締切は12月13日", charset="cp932")) == "締切は12月13日"
    html_part = mail("c", "<style>p{}</style><p>締切&amp;案内</p>", mime="text/html")["payload"]
    plain_part = mail("d", "プレーン本文")["payload"]
    multipart = {"payload": {"mimeType": "multipart/alternative",
                             "parts": [html_part, plain_part]}}
    assert message_body(multipart) == "プレーン本文"
    assert message_body({"payload": html_part}).strip() == "締切&案内"


def test_company_from_sender_name(tmp_path):
    service = SampleService([mail("a", "ES締切 12/13",
                                  sender="株式会社サンプル 採用担当 <a@example.com>")])
    result = sync_inbox(service, tmp_path / "t.db", today=TODAY)
    assert result.added[0][1].company == "株式会社サンプル"


def test_dry_run_demo_does_not_touch_default_db(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("GYAKUSAN_DB", str(tmp_path / "real.db"))
    assert main(["--dry-run"]) == 0
    out = capsys.readouterr().out
    assert "追加 2件" in out and "追加 0件" in out
    assert not (tmp_path / "real.db").exists()


def test_import_does_not_load_google_libraries():
    code = ("import sys; sys.path.insert(0, 'src'); import gyakusan.gmail_sync; "
            "assert not [m for m in sys.modules if m.split('.')[0] in "
            "('google', 'googleapiclient', 'google_auth_oauthlib')]")
    subprocess.run([sys.executable, "-c", code], check=True)


def test_missing_credentials_message(tmp_path, capsys):
    assert main(["--credentials", str(tmp_path / "none.json"),
                 "--token", str(tmp_path / "none-token.json")]) == 1
    assert "--dry-run" in capsys.readouterr().err
