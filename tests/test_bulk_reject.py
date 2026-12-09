import json
import sqlite3
from datetime import date, datetime

import pytest

from gyakusan import db
from gyakusan.gmail_sync import SampleService, make_message, sync_inbox
from gyakusan.models import Task

TODAY = date(2026, 12, 8)
DEADLINE = datetime(2026, 12, 13, 23, 59)


def task(company, origin, status="candidate"):
    return Task(company, "ES", DEADLINE, 3, status=status, origin=origin)


def origins(path):
    return {t.company: (t.origin, t.status) for t in db.list_tasks(path=path)}


def test_only_regex_candidates_are_rejected(tmp_path):
    path = tmp_path / "t.db"
    db.init_db(path)
    rows = [("a", "regex", "candidate"), ("b", "regex", "candidate"), ("c", "llm", "candidate"),
            ("d", "manual", "candidate"), ("e", "unknown", "candidate"),
            ("f", "regex", "todo"), ("g", "regex", "doing"), ("h", "regex", "done")]
    for company, origin, status in rows:
        db.add_task(task(company, origin, status), path)
    assert db.bulk_reject_by_origin("regex", path) == 2
    assert origins(path) == {c: (o, "rejected" if c in "ab" else s) for c, o, s in rows}
    assert db.bulk_reject_by_origin("regex", path) == 0


def test_unknown_origin_name_is_an_error(tmp_path):
    db.init_db(tmp_path / "t.db")
    with pytest.raises(ValueError):
        db.bulk_reject_by_origin("regexp", tmp_path / "t.db")
    with pytest.raises(ValueError):
        task("a", "other")


def test_manual_is_default_and_update_keeps_origin(tmp_path):
    path = tmp_path / "t.db"
    db.init_db(path)
    assert db.get_task(db.add_task(Task("a", "ES", DEADLINE, 3), path), path).origin == "manual"
    item = db.get_task(db.add_task(task("b", "regex"), path), path)
    item.status = "todo"
    db.update_task(item, path)
    assert db.get_task(item.id, path).origin == "regex"


def test_old_db_is_migrated_to_unknown(tmp_path):
    path = tmp_path / "t.db"
    conn = sqlite3.connect(path)
    conn.execute("CREATE TABLE tasks (id INTEGER PRIMARY KEY AUTOINCREMENT, company TEXT NOT NULL,"
                 " kind TEXT NOT NULL, deadline TEXT NOT NULL, effort_hours REAL NOT NULL,"
                 " status TEXT NOT NULL DEFAULT 'todo', source_url TEXT NOT NULL DEFAULT '')")
    conn.execute("INSERT INTO tasks (company, kind, deadline, effort_hours, status)"
                 " VALUES ('旧', 'ES', '2026-12-13T23:59', 3, 'candidate')")
    conn.commit()
    conn.close()
    db.init_db(path)
    db.init_db(path)  # 2回目も壊れない
    assert origins(path) == {"旧": ("unknown", "candidate")}
    assert db.bulk_reject_by_origin("regex", path) == 0
    db.add_task(task("新", "llm"), path)
    assert origins(path)["新"] == ("llm", "candidate")


def mail(i, body, day=8):
    return make_message(i, "ご案内", body, datetime(2026, 12, day, 9, 0))


def llm_for(*answers):
    """呼ばれた順に answers を返す。例外ならそのメールは失敗扱い。"""
    queue = list(answers)

    def client(request):
        answer = queue.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return json.dumps([{"company": company, "kind": "ES", "deadline": "12-13T23:59",
                            "is_deadline": True, "confidence": 0.9, "reason": "r"}
                           for company in answer], ensure_ascii=False)
    return client


A = mail("a", "株式会社アルファ ES締切 12/13", 6)
B = mail("b", "株式会社ベータ ES締切 12/13", 7)


def test_sync_records_llm_and_regex_fallback(tmp_path):
    path = tmp_path / "t.db"
    sync_inbox(SampleService([A, B]), path, today=TODAY,
               llm_client=llm_for(["株式会社アルファ"], OSError("down")))
    assert origins(path) == {"株式会社アルファ": ("llm", "candidate"),
                             "株式会社ベータ": ("regex", "candidate")}


def test_sync_without_llm_records_regex(tmp_path):
    path = tmp_path / "t.db"
    sync_inbox(SampleService([A, B]), path, today=TODAY)
    assert {o for o, _ in origins(path).values()} == {"regex"}


def test_llm_confirmation_in_same_run_wins_over_regex(tmp_path):
    path = tmp_path / "t.db"
    again = mail("c", "株式会社アルファ ES締切 12/13", 8)
    sync_inbox(SampleService([A, again]), path, today=TODAY,
               llm_client=llm_for(OSError("down"), ["株式会社アルファ"]))
    assert origins(path) == {"株式会社アルファ": ("llm", "candidate")}


def test_later_llm_run_protects_existing_regex_candidate(tmp_path):
    path = tmp_path / "t.db"
    sync_inbox(SampleService([A, B]), path, today=TODAY)
    result = sync_inbox(SampleService([A, B]), path, today=TODAY,
                        llm_client=llm_for(["株式会社アルファ"], []))
    assert result.added == []
    assert db.bulk_reject_by_origin("regex", path) == 1
    assert origins(path) == {"株式会社アルファ": ("llm", "candidate"),
                             "株式会社ベータ": ("regex", "rejected")}


def test_inbox_button_rejects_only_regex(tmp_path, monkeypatch):
    testing = pytest.importorskip("streamlit.testing.v1")
    path = tmp_path / "t.db"
    monkeypatch.setenv("GYAKUSAN_DB", str(path))
    db.init_db(path)
    for company, origin in (("a", "regex"), ("b", "regex"), ("c", "llm"), ("d", "manual")):
        db.add_task(task(company, origin), path)
    app = testing.AppTest.from_file("../app.py", default_timeout=30).run()

    def button():
        return next(b for b in app.button if b.label == "正規表現由来の候補を一括却下")

    assert any("承認待ち: 2件" in c.value for c in app.caption)
    button().click().run()
    assert not app.exception
    assert {c: s for c, (_, s) in origins(path).items()} == {
        "a": "rejected", "b": "rejected", "c": "candidate", "d": "candidate"}
    assert button().disabled
