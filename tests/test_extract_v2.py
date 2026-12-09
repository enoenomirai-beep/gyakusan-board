from datetime import date, datetime

import pytest

from gyakusan import db
from gyakusan.extract import (UNKNOWN_COMPANY, Candidate, dedupe_candidates,
                              extract_candidate, extract_deadlines)
from gyakusan.models import Task

TODAY = date(2026, 12, 8)
DUE = datetime(2026, 12, 13, 23, 59)


def first(text, today=TODAY):
    return extract_deadlines(text, today)[0]


@pytest.mark.parametrize("text, expected", [
    ("12月13日まで", DUE),
    ("12月13日(金) 23:59", DUE),
    ("12月13日（日）まで", DUE),
    ("12/13", DUE),
    ("12/13(日) 17:00必着", datetime(2026, 12, 13, 17, 0)),
    ("１２／１３　１７：００必着", datetime(2026, 12, 13, 17, 0)),
    ("締切は12月8日", datetime(2026, 12, 8, 23, 59)),          # 当日は当年
    ("締切は12月7日", datetime(2027, 12, 7, 23, 59)),          # 過去は翌年
    ("1月10日(日) 正午まで", datetime(2027, 1, 10, 12, 0)),
    ("12/10-12/13まで", datetime(2026, 12, 10, 23, 59)),
])
def test_yearless_dates(text, expected):
    found = first(text)
    assert (found.deadline, found.year_inferred) == (expected, True)


def test_explicit_year_is_not_inferred_even_if_past():
    found = first("締切 2025/12/13")
    assert (found.deadline.year, found.year_inferred) == (2025, False)


def test_leap_day():
    assert first("2月29日まで", date(2027, 3, 1)).deadline == datetime(2028, 2, 29, 23, 59)
    assert extract_deadlines("2月29日まで", TODAY) == []


@pytest.mark.parametrize("text", [
    "13月1日まで", "2/30まで", "24/7対応", "2026/12-13", "26/12/13", "12/13/2026",
    "1999年12月13日", "令和8年12月13日", "https://example.com/12/13", "https://example.com/?d=12/13",
])
def test_not_a_yearless_date(text):
    assert extract_deadlines(text, TODAY) == []


def test_keyword_date_wins_and_hissyaku_is_a_keyword():
    found = first("配信 12/9\n\n\n書類は12/13 17:00必着")
    assert (found.deadline, found.has_keyword) == (datetime(2026, 12, 13, 17, 0), True)


def test_candidate_carries_the_flag():
    found = extract_candidate("株式会社サンプル ES 12月13日まで", today=TODAY)
    assert (found.deadline, found.year_inferred) == (DUE, True)
    assert extract_candidate("株式会社サンプル ES 2026/12/13まで", today=TODAY).year_inferred is False


def test_dedupe_candidates():
    items = [
        Candidate("株式会社サンプル", "ES", DUE, "u1", True),
        Candidate("(株) サンプル", "ES", DUE, "u2"),                  # 表記ゆれは同一
        Candidate("株式会社サンプル", "aptitude", DUE),
        Candidate("株式会社サンプル", "ES", datetime(2026, 12, 14, 23, 59)),
        Candidate("サンプル株式会社", "ES", DUE),                     # 後株は別会社
        Candidate(UNKNOWN_COMPANY, "ES", DUE, "mail-a"),
        Candidate(UNKNOWN_COMPANY, "ES", DUE, "mail-b"),              # 不明は元が違えば残す
        Candidate(UNKNOWN_COMPANY, "ES", DUE, "mail-b"),
    ]
    assert dedupe_candidates(items) == [items[0], *items[2:7]]


def task(deadline=DUE, company="株式会社サンプル", kind="ES", **kw):
    return Task(company, kind, deadline, 3, **kw)


def test_import_skips_duplicates_even_after_edit(tmp_path):
    path = tmp_path / "t.db"
    db.init_db(path)
    item = task(status="candidate")
    assert db.import_task(item, path)
    assert db.import_task(task(company="(株)サンプル"), path) is None
    item.deadline, item.status = datetime(2026, 12, 14, 12, 0), "rejected"
    db.update_task(item, path)
    assert db.import_task(task(), path) is None                # 取り込み時の内容
    assert db.import_task(task(item.deadline), path) is None   # 修正後の内容


def test_find_conflicting_task(tmp_path):
    path = tmp_path / "t.db"
    db.init_db(path)
    old = task()
    db.add_task(old, path)
    new = datetime(2026, 12, 20, 23, 59)
    assert db.find_conflicting_task("(株)サンプル", "ES", new, path) == old
    assert db.find_conflicting_task(old.company, "ES", DUE, path) is None
    assert db.find_conflicting_task(old.company, "aptitude", new, path) is None
    assert db.find_conflicting_task(old.company, "ES", new, path, exclude_id=old.id) is None
    old.status = "rejected"
    db.update_task(old, path)
    assert db.find_conflicting_task(old.company, "ES", new, path) is None


def test_migrates_v01_database_without_losing_rows(tmp_path):
    path = tmp_path / "old.db"
    with db.connect(path) as conn:
        conn.execute(
            "CREATE TABLE tasks (id INTEGER PRIMARY KEY AUTOINCREMENT, company TEXT NOT NULL,"
            " kind TEXT NOT NULL, deadline TEXT NOT NULL, effort_hours REAL NOT NULL,"
            " status TEXT NOT NULL DEFAULT 'todo', source_url TEXT NOT NULL DEFAULT '')")
        # 重複行があってもマイグレーションは失敗しない
        for _ in range(2):
            conn.execute("INSERT INTO tasks (company, kind, deadline, effort_hours, status)"
                         " VALUES ('株式会社サンプル', 'ES', '2026-12-13T23:59', 3, 'doing')")
    db.init_db(path)
    db.init_db(path)
    assert [(t.id, t.status, t.deadline) for t in db.list_tasks(path=path)] == [
        (1, "doing", DUE), (2, "doing", DUE)]
    assert db.import_task(task(), path) is None
    assert db.import_task(task(kind="aptitude"), path) == 3
